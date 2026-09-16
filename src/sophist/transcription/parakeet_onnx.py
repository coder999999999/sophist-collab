"""NVIDIA Parakeet TDT transcription backend: onnx-asr on onnxruntime-gpu.

No NeMo toolkit. NeMo's Windows wheels are unreliable and WSL is off-limits,
so we run the ONNX exports (`istupakov/parakeet-tdt-0.6b-v{2,3}-onnx` on Hugging
Face, ~2.5 GB fp32) through `onnx-asr`, which supplies the mel preprocessor
and the TDT greedy decoder as plain numpy + ONNX.

## The Windows DLL problem, and the fix

`onnxruntime-gpu`'s CUDA execution provider is a separate DLL
(`onnxruntime_providers_cuda.dll`) that needs cuBLAS 12, cuFFT 11, cuRAND 10,
CUDA runtime 12 and cuDNN 9 at load time. A stock Windows box with the CUDA
12.4 toolkit on PATH still has no cuDNN, and ONNX Runtime's reaction is to
log `cudnn64_9.dll ... is missing (Error 126)` and *silently fall back to
the CPU provider*. Measured on the reference 4090 machine before the fix.

Our torch wheel (`+cu128`, CUDA 12.8 / cuDNN 9) already ships every one of those DLLs in
`site-packages/torch/lib`. So:

1. `pyproject.toml` pins `onnxruntime-gpu` to 1.24.x, the last PyPI build
   linked against CUDA 12 + cuDNN 9 (1.27+ is CUDA 13 and would need a second
   CUDA runtime), and overrides away the CPU-only `onnxruntime` wheel that
   faster-whisper pulls in (both wheels install the same `onnxruntime`
   package and clobber each other).
2. `_preload_cuda_dlls()` imports torch *before* onnxruntime. On Windows,
   `import torch` loads the CUDA/cuDNN DLLs from `torch/lib` into the
   process, and the loader resolves the provider DLL's dependencies against
   already-loaded modules by name. We then also call
   `onnxruntime.preload_dlls(directory=torch/lib)`, which is a documented
   no-op when a CUDA-compatible torch is already imported and a real preload
   otherwise. No PATH edits, no extra nvidia-* wheels, no duplicate cuDNN.
3. After the session is created we check `get_providers()` on every ONNX
   session and raise if CUDA is not first. There is no CPU fallback.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import structlog

from ..config import TranscriptionConfig
from .base import Transcriber, TranscriptSegment

logger = structlog.get_logger(__name__)

SAMPLE_RATE = 16000
CUDA_PROVIDER = "CUDAExecutionProvider"
# Parakeet's attention cost grows with length and onnx-asr documents a
# ~20-30 s practical limit per call. The VAD caps chunks at 10 s today; this
# guards against a future config change feeding us minutes of audio.
MAX_WINDOW_SECONDS = 20.0
# When a chunk must be split, cut at the quietest 100 ms in the last few
# seconds of the window instead of mid-word.
_SPLIT_SEARCH_SECONDS = 4.0
# One TDT encoder frame is 80 ms (10 ms hop x 8 subsampling). A token's
# timestamp is the frame where it was emitted, so the last token of a
# segment ends roughly one frame later.
_FRAME_SECONDS = 0.08
# Below this RMS the chunk is digital silence; skip the GPU round-trip.
_SILENCE_RMS = 1e-4

_SENTENCE_END = re.compile(r"[.?!]$")
_MULTISPACE = re.compile(r"\s+")

_CUDA_HELP = (
    "Fix: run `uv sync` from the repo root so the pinned onnxruntime-gpu 1.24.x "
    "(CUDA 12 / cuDNN 9) replaces any CPU-only `onnxruntime`, make sure torch is the "
    "CUDA build (`uv run python -c \"import torch; print(torch.cuda.is_available())\"` "
    "prints True), and update the NVIDIA driver. Or set `transcription.backend: "
    "faster_whisper` in config/config.yaml to use Whisper instead."
)


@dataclass(frozen=True, slots=True)
class CudaProbe:
    """Result of checking that onnxruntime can really run on the GPU."""

    ok: bool
    onnxruntime_version: str
    providers: list[str]
    device_name: str
    detail: str = ""


def _preload_cuda_dlls() -> str:
    """Make CUDA 12 + cuDNN 9 DLLs loadable for onnxruntime-gpu. Returns the
    GPU name. Raises RuntimeError with a fix if torch has no CUDA."""
    try:
        import torch  # noqa: F401  -- must be imported BEFORE onnxruntime, see module doc
    except ImportError:
        raise RuntimeError("torch not found. Run: uv sync") from None
    if not torch.cuda.is_available():
        raise RuntimeError(
            "CUDA is not available. Sophist requires an NVIDIA GPU. "
            "Install drivers + CUDA toolkit from https://developer.nvidia.com/cuda-downloads"
        )
    try:
        import onnxruntime as ort  # type: ignore[import-untyped]
    except ImportError:
        raise RuntimeError("onnxruntime-gpu not found. Run: uv sync") from None

    torch_lib = Path(torch.__file__).resolve().parent / "lib"
    preload = getattr(ort, "preload_dlls", None)
    if preload is not None and torch_lib.is_dir():
        # preload_dlls() reports via print(); keep that out of the console.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            preload(cuda=True, cudnn=True, msvc=True, directory=str(torch_lib))
        out = buf.getvalue().strip()
        # "Skip loading CUDA and cuDNN DLLs since torch is imported." is the
        # expected happy path; anything else (e.g. "Failed to load ...") matters.
        if out and not out.startswith("Skip loading"):
            logger.warning("parakeet.preload_dlls", output=out)
    return str(torch.cuda.get_device_name(0))


def probe_cuda_provider() -> CudaProbe:
    """Cheap end-to-end check for `sophist doctor`: create a tiny ONNX session
    (onnx-asr's 1 MB mel preprocessor) on the CUDA provider and report which
    provider ONNX Runtime actually picked. Never raises."""
    try:
        device_name = _preload_cuda_dlls()
        from importlib.resources import files

        import onnx_asr.preprocessors
        import onnxruntime as ort

        model_bytes = (
            files(onnx_asr.preprocessors).joinpath("data").joinpath("nemo128_conv.onnx").read_bytes()
        )
        so = ort.SessionOptions()
        so.log_severity_level = 4  # the fallback warning is what we report ourselves
        session = ort.InferenceSession(model_bytes, sess_options=so, providers=[CUDA_PROVIDER])
        providers = list(session.get_providers())
        ok = bool(providers) and providers[0] == CUDA_PROVIDER
        return CudaProbe(
            ok=ok,
            onnxruntime_version=str(ort.__version__),
            providers=providers,
            device_name=device_name,
            detail="" if ok else "onnxruntime fell back to CPU (cuDNN/cuBLAS DLLs not loadable)",
        )
    except Exception as e:  # doctor must keep going and print the reason
        return CudaProbe(False, "?", [], "?", detail=str(e))


def parakeet_cache_status(model: str, quantization: str) -> tuple[bool, str]:
    """(is the encoder already in the local HF cache?, repo id or reason).
    Never raises and never downloads."""
    try:
        from huggingface_hub import try_to_load_from_cache
        from onnx_asr.resolver import model_repos
    except ImportError as e:
        return False, f"cannot check cache: {e}"
    repo = model if "/" in model else model_repos.get(model)
    if repo is None:
        return False, f"unknown onnx-asr model name {model!r}"
    suffix = "" if quantization == "fp32" else f".{quantization}"
    hit = try_to_load_from_cache(repo, f"encoder-model{suffix}.onnx")
    if isinstance(hit, str):
        return True, str(Path(hit).parent)
    return False, repo


def _session_providers(obj: Any, depth: int = 0) -> dict[str, list[str]]:
    """Find every onnxruntime.InferenceSession hanging off an onnx-asr model
    (encoder, decoder_joint, preprocessor) and return {attr: providers}.
    Walks instance attributes two levels deep so an onnx-asr refactor that
    renames `_encoder` still gets checked instead of silently skipped."""
    found: dict[str, list[str]] = {}
    if depth > 2 or not hasattr(obj, "__dict__"):
        return found
    for name, value in vars(obj).items():
        get = getattr(value, "get_providers", None)
        if callable(get):
            found[name] = list(get())
        elif hasattr(value, "__dict__") and not isinstance(value, type):
            for sub, prov in _session_providers(value, depth + 1).items():
                found[f"{name}.{sub}"] = prov
    return found


def tokens_to_segments(
    tokens: list[str],
    timestamps: list[float],
    logprobs: list[float] | None,
    offset_seconds: float = 0.0,
) -> list[TranscriptSegment]:
    """Group Parakeet SentencePiece tokens into sentence-level segments.

    Tokens carry their own leading space ("▁" already decoded to " "), so the
    correct detokenization is a plain join. (onnx-asr's generic `.text`
    applies a regex that also glues "now $4.2" into "now$4.2".)
    """
    segments: list[TranscriptSegment] = []
    start_idx = 0
    n = min(len(tokens), len(timestamps))

    def emit(end_idx: int) -> None:
        text = _MULTISPACE.sub(" ", "".join(tokens[start_idx:end_idx])).strip()
        if not text:
            return
        lp = logprobs[start_idx:end_idx] if logprobs else []
        segments.append(
            TranscriptSegment(
                text=text,
                start_seconds=round(offset_seconds + timestamps[start_idx], 3),
                end_seconds=round(offset_seconds + timestamps[end_idx - 1] + _FRAME_SECONDS, 3),
                avg_logprob=float(np.mean(lp)) if lp else None,
                no_speech_prob=None,
            )
        )

    for i in range(n):
        # A sentence ends at ./?/! only when the next token starts a new word;
        # otherwise it's a decimal point or similar ("1.30", "r6g.2xlarge").
        next_starts_word = i + 1 >= n or tokens[i + 1][:1].isspace()
        if next_starts_word and _SENTENCE_END.search(tokens[i]):
            emit(i + 1)
            start_idx = i + 1
    if start_idx < n:
        emit(n)
    return segments


def split_windows(audio: np.ndarray, max_seconds: float = MAX_WINDOW_SECONDS) -> list[tuple[int, np.ndarray]]:
    """Split audio into (start_sample, window) pieces no longer than
    `max_seconds`, cutting at the quietest 100 ms near each boundary."""
    max_len = int(max_seconds * SAMPLE_RATE)
    if audio.size <= max_len:
        return [(0, audio)]
    pieces: list[tuple[int, np.ndarray]] = []
    hop = SAMPLE_RATE // 10
    pos = 0
    while audio.size - pos > max_len:
        search_start = pos + max_len - int(_SPLIT_SEARCH_SECONDS * SAMPLE_RATE)
        region = audio[search_start : pos + max_len]
        frames = region[: region.size // hop * hop].reshape(-1, hop)
        cut = search_start + int(np.argmin((frames**2).mean(axis=1))) * hop + hop // 2
        pieces.append((pos, audio[pos:cut]))
        pos = cut
    pieces.append((pos, audio[pos:]))
    return pieces


class ParakeetOnnxTranscriber(Transcriber):
    backend_name = "parakeet"

    def __init__(self, config: TranscriptionConfig) -> None:
        self._config = config
        self._model: Any | None = None
        self._device_name: str | None = None
        self._provider: str | None = None

    def info(self) -> dict[str, str]:
        return {
            "backend": self.backend_name,
            "model": self._config.parakeet_model,
            "precision": self._config.parakeet_quantization,
            "provider": self._provider or CUDA_PROVIDER,
            "device": self._device_name or "cuda:0",
        }

    async def load(self) -> None:
        cfg = self._config
        loop = asyncio.get_running_loop()
        self._device_name = await loop.run_in_executor(None, _preload_cuda_dlls)

        try:
            import onnx_asr
            import onnxruntime as ort
        except ImportError:
            raise RuntimeError("onnx-asr / onnxruntime-gpu not found. Run: uv sync") from None

        quantization = None if cfg.parakeet_quantization == "fp32" else cfg.parakeet_quantization

        def _load() -> Any:
            so = ort.SessionOptions()
            _limit_threads(so)
            # ORT's node-placement chatter ("some nodes were not assigned...")
            # is expected (shape ops live on CPU by design); errors still log.
            so.log_severity_level = 3
            try:
                return onnx_asr.load_model(
                    cfg.parakeet_model,
                    quantization=quantization,
                    sess_options=so,
                    providers=[CUDA_PROVIDER],
                )
            except Exception as e:
                raise RuntimeError(
                    f"Could not load Parakeet model {cfg.parakeet_model!r} "
                    f"({cfg.parakeet_quantization}): {e}. The first start downloads ~2.5 GB "
                    "from Hugging Face into %USERPROFILE%\\.cache\\huggingface; check your "
                    "connection and disk space, or set `transcription.backend: faster_whisper`."
                ) from e

        model = await loop.run_in_executor(None, _load)

        sessions = _session_providers(model.asr)
        not_on_gpu = {k: v for k, v in sessions.items() if not v or v[0] != CUDA_PROVIDER}
        if not sessions or not_on_gpu:
            raise RuntimeError(
                "Parakeet did not start on the GPU: onnxruntime is using "
                f"{not_on_gpu or 'no sessions found'} instead of {CUDA_PROVIDER}. "
                "This usually means cuDNN 9 / cuBLAS 12 DLLs could not be loaded, or the "
                "CPU-only `onnxruntime` wheel shadows `onnxruntime-gpu`. "
                "Sophist has no CPU fallback. " + _CUDA_HELP
            )
        self._model = model
        self._provider = CUDA_PROVIDER

        # First CUDA run pays ~2 s of cuDNN autotuning and arena growth. Do it
        # now, not on the user's first sentence.
        warm = np.zeros(SAMPLE_RATE, dtype=np.float32)
        await loop.run_in_executor(None, lambda: model.with_timestamps().recognize(warm))

        logger.info(
            "transcriber.loaded",
            backend=self.backend_name,
            model=cfg.parakeet_model,
            precision=cfg.parakeet_quantization,
            provider=CUDA_PROVIDER,
            onnxruntime=str(ort.__version__),
            device="cuda:0",
            device_name=self._device_name,
            sessions=sorted(sessions),
        )

    async def transcribe(
        self,
        pcm_bytes: bytes,
        sample_rate: int = 16000,
    ) -> list[TranscriptSegment]:
        if self._model is None:
            raise RuntimeError("Transcriber not loaded. Call load() first.")
        if sample_rate != SAMPLE_RATE:
            raise ValueError(
                f"Parakeet backend expects {SAMPLE_RATE} Hz PCM, got {sample_rate} Hz. "
                "Resample before calling transcribe()."
            )

        audio = np.frombuffer(pcm_bytes, dtype=np.float32).copy()
        if audio.size == 0 or float(np.sqrt(np.mean(audio**2))) < _SILENCE_RMS:
            return []
        adapter = self._model.with_timestamps()

        def _run() -> list[TranscriptSegment]:
            results: list[TranscriptSegment] = []
            for start, window in split_windows(audio):
                r = adapter.recognize(window, sample_rate=SAMPLE_RATE)
                results.extend(
                    tokens_to_segments(
                        list(r.tokens or []),
                        list(r.timestamps or []),
                        list(r.logprobs) if r.logprobs is not None else None,
                        offset_seconds=start / SAMPLE_RATE,
                    )
                )
            return results

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _run)

    async def unload(self) -> None:
        # Dropping the model releases the ONNX sessions and their CUDA arenas.
        self._model = None
        self._provider = None


def _limit_threads(so: Any) -> None:
    """Small ORT thread pools that sleep instead of spin-waiting. Most
    Parakeet work is on the GPU; the CPU ops are tiny."""
    from ..performance import cpu_threads

    so.intra_op_num_threads = min(cpu_threads(), 4)
    so.inter_op_num_threads = 1
    so.add_session_config_entry("session.intra_op.allow_spinning", "0")
    so.add_session_config_entry("session.inter_op.allow_spinning", "0")

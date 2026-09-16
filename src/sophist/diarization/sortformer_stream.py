"""Streaming Sortformer diarizer (WP10). Opt-in via ``diarization.backend: sortformer``.

The app wires the ``nemo_cpp`` backend through ``diarization/factory.py``
(runtime dir, latency mode and GGUF path from ``diarization.sortformer``); the
orchestrator publishes its labels directly and skips the embedding registry.
``sophist doctor`` checks the install via ``probe_runtime`` / ``gguf_status``
and prints ``setup_steps``. The ``nemo`` backend stays a manual reference only.

NVIDIA Streaming Sortformer (``nvidia/diar_streaming_sortformer_4spk-v2``,
CC-BY-4.0) labels up to 4 speakers per 80 ms frame and keeps the labels in
arrival order for the whole stream, so a session gets stable ``Speaker_A..D``
without the embedding + cosine registry in ``speaker_registry.py``. Hard cap:
4 speakers. Findings and numbers: ``docs/spikes/sortformer.md``.

Two backends, neither in pyproject — install one by hand:

``backend="nemo_cpp"`` (recommended, no Python deps beyond numpy)
    NVIDIA NeMo-Speech.cpp prebuilt Windows CUDA release, called through its
    C ABI (``nemo_speech_diar_*`` in ``nemo_speech_asr_c.dll``) with ctypes.
    Needs only the NVIDIA driver (the zip bundles its cuBLAS shim)::

        # 106 MB; compare Get-FileHash with the .sha256 next to it on the release page
        https://github.com/NVIDIA/NeMo-Speech.cpp/releases/download/v0.1.0/nemo-speech-0.1.0-windows-x86_64-cuda.zip
        # unzip so that %LOCALAPPDATA%\\Programs\\NeMoSpeech\\bin\\nemo_speech_asr_c.dll exists
        # (or run NVIDIA's scripts/install.ps1, which installs to the same place)

    The 147 MB Q8_0 GGUF is fetched from the NVIDIA Hugging Face repo on
    first ``load()`` (pinned revision, SHA-256 checked) unless ``gguf_path``
    is given.

``backend="nemo"`` (full-precision reference, heavy)
    The NeMo toolkit on the app's CUDA torch::

        uv pip install "nemo_toolkit[asr]"

    Adds ~60 packages (lightning pinned <=2.4.0, hydra, lhotse, datasets,
    wandb, ...), ~7 s import, ~920 MB VRAM. Works natively on Windows as of
    nemo_toolkit 3.0.0; no WSL.

Two ways to drive it:

* ``await push(pcm)`` — the streaming-native path. Feed continuous 16 kHz
  float32 audio as it is captured (any push size); returns speaker segments
  that closed since the last call, in absolute stream seconds. This is how a
  future orchestrator should use it (VAD only for STT chunking).
* ``await diarize(pcm)`` — ``Diarizer`` protocol compatibility for today's
  VAD-chunk orchestrator. Pushes the chunk plus enough trailing silence to
  flush the model's right context, closes every open segment, returns
  segments relative to the chunk start. ``embeddings`` is always empty: the
  labels are already session-stable, so the caller should use
  ``segment.speaker_label`` directly and skip ``SpeakerRegistry``. VAD bypass
  chunks can go through ``diarize`` too — backchannels are Sortformer's
  strength.

Known upstream issue (NeMo-Speech.cpp v0.1.0): after a model created with the
``ultra_low`` geometry is destroyed, a new model with a different geometry in
the same process returns all-zero probabilities with no error. This class
therefore creates one model per instance and ``reset()`` only opens a new
stream on it. Do not switch latency modes without restarting the process.
"""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

import numpy as np
import structlog

from .base import DiarizationResult, Diarizer, SpeakerSegment

logger = structlog.get_logger(__name__)

LatencyMode = Literal["ultra_low", "low", "high"]
Backend = Literal["nemo_cpp", "nemo"]

SAMPLE_RATE = 16000
FRAME_SECONDS = 0.08
MAX_SPEAKERS = 4
_LETTERS = "ABCD"

# Model-card streaming geometry, in 80 ms frames:
# (chunk, right_context, fifo, spkcache_update_period, spkcache).
# Latency = (chunk + right_context) * 80 ms.
GEOMETRY: dict[str, tuple[int, int, int, int, int]] = {
    "ultra_low": (3, 1, 188, 144, 188),    # 0.32 s
    "low": (6, 7, 188, 144, 188),          # 1.04 s
    "high": (124, 1, 124, 124, 188),       # 10.0 s
}

HF_REPO = "nvidia/diar_streaming_sortformer_4spk-v2"
HF_REVISION = "5240a64075176943f677d30fa2171c780229f341"
GGUF_NAME = "diar_streaming_sortformer_4spk-v2.q8_0.gguf"
GGUF_SHA256 = "0679cfeb1ce356d0dea9470b31274f4bfc7eb927497d82005483770666da998a"
RELEASE_URL = (
    "https://github.com/NVIDIA/NeMo-Speech.cpp/releases/download/v0.1.0/"
    "nemo-speech-0.1.0-windows-x86_64-cuda.zip"
)


RELEASE_PAGE = "https://github.com/NVIDIA/NeMo-Speech.cpp/releases/tag/v0.1.0"
RELEASE_ZIP_SHA256 = "ba024204e76ca2fa4eefa8787506c3c49e418147f627f60cf9206a582b60089c"
C_ABI_DLL = "nemo_speech_asr_c.dll"


def default_nemo_speech_root() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "NeMoSpeech"


def default_nemo_speech_bin() -> Path:
    return default_nemo_speech_root() / "bin"


def resolve_runtime_bin(runtime_dir: Path | None) -> Path:
    """The directory holding nemo_speech_asr_c.dll for a configured
    `diarization.sortformer.runtime_dir` (the unzip root or its bin/)."""
    root = runtime_dir if runtime_dir is not None else default_nemo_speech_root()
    if (root / C_ABI_DLL).is_file():
        return root
    return root / "bin"


def setup_steps(runtime_dir: Path | None) -> list[str]:
    """Exact manual install steps, for `sophist doctor` and load errors.
    Sophist never downloads or runs these executables on its own."""
    root = runtime_dir if runtime_dir is not None else default_nemo_speech_root()
    return [
        f"Download nemo-speech-0.1.0-windows-x86_64-cuda.zip (106 MB) from NVIDIA's release page: {RELEASE_PAGE}",
        f"  direct link: {RELEASE_URL}",
        "Verify it in PowerShell: (Get-FileHash .\\nemo-speech-0.1.0-windows-x86_64-cuda.zip).Hash "
        f"must equal {RELEASE_ZIP_SHA256.upper()}",
        "  (the DLLs are not Authenticode-signed; the checksum is your integrity check)",
        f"Unzip it so that {root}\\bin\\{C_ABI_DLL} exists "
        "(or set diarization.sortformer.runtime_dir to where you unzipped it).",
        "Update the NVIDIA driver to R580 or newer (the runtime needs CUDA 13 driver support; no CUDA Toolkit needed).",
        f"The 147 MB model ({GGUF_NAME}) downloads from https://huggingface.co/{HF_REPO} on first start, "
        "or run `sophist doctor` again after starting once.",
    ]


@dataclass(frozen=True, slots=True)
class RuntimeProbe:
    """Result of checking the NeMo-Speech.cpp install without touching the GPU."""

    dll_path: Path
    dll_found: bool
    loadable: bool
    version: str
    detail: str = ""


def probe_runtime(runtime_dir: Path | None) -> RuntimeProbe:
    """Is the C ABI DLL there, and does Windows load it (with its bundled
    ggml-cuda / cuBLAS shim dependencies)? Only calls the version getter;
    creates no model and no CUDA context. Never raises."""
    bin_dir = resolve_runtime_bin(runtime_dir)
    dll = bin_dir / C_ABI_DLL
    if not dll.is_file():
        return RuntimeProbe(dll, False, False, "", f"{dll} not found")
    try:
        with os.add_dll_directory(str(bin_dir)):
            lib = ctypes.CDLL(str(dll))
            lib.nemo_speech_asr_version.restype = ctypes.c_char_p
            raw = lib.nemo_speech_asr_version()
        version = raw.decode() if raw else "?"
    except OSError as e:
        return RuntimeProbe(
            dll, True, False, "",
            f"Windows could not load {dll}: {e}. Re-extract the full release zip (the "
            "DLLs next to it, e.g. ggml-cuda.dll and cublas64_13.dll, are required) and "
            "update the NVIDIA driver.",
        )
    except AttributeError as e:
        return RuntimeProbe(dll, True, False, "", f"{dll} is not the NeMo-Speech.cpp C ABI: {e}")
    return RuntimeProbe(dll, True, True, version)


def gguf_status(gguf_path: Path | None) -> tuple[bool, str]:
    """(model file available locally?, path or what will happen). Never downloads."""
    if gguf_path is not None:
        if gguf_path.is_file():
            return True, str(gguf_path)
        return False, f"diarization.sortformer.gguf_path points at a missing file: {gguf_path}"
    try:
        from huggingface_hub import try_to_load_from_cache
    except ImportError as e:
        return False, f"cannot check the Hugging Face cache: {e}"
    hit = try_to_load_from_cache(HF_REPO, GGUF_NAME, revision=HF_REVISION)
    if isinstance(hit, str):
        return True, hit
    return False, f"{HF_REPO}/{GGUF_NAME} not downloaded yet (147 MB, fetched on first start)"


# --------------------------------------------------------------------------
# Backends: push audio, expose per-frame speaker probabilities.
# --------------------------------------------------------------------------


class _Backend(Protocol):
    def reset(self) -> None: ...
    def push(self, samples: np.ndarray) -> None: ...
    def frame_count(self) -> int: ...
    def probs(self, start: int) -> np.ndarray: ...  # (frames, 4) for [start, frame_count)
    def close(self) -> None: ...


class _DiarModelConfig(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_size_t),
        ("model_path", ctypes.c_char_p),
        ("gpu", ctypes.c_int32),
        ("preset", ctypes.c_char_p),
        ("chunk_frames", ctypes.c_int32),
        ("right_context_frames", ctypes.c_int32),
        ("left_context_frames", ctypes.c_int32),
        ("fifo_frames", ctypes.c_int32),
        ("spkcache_frames", ctypes.c_int32),
        ("update_period_frames", ctypes.c_int32),
    ]


class _CppBackend:
    """NeMo-Speech.cpp C ABI via ctypes. Streams are single-threaded by contract."""

    def __init__(self, bin_dir: Path, gguf: Path, mode: LatencyMode, gpu: int) -> None:
        dll = bin_dir / C_ABI_DLL
        if not dll.is_file():
            raise RuntimeError(
                f"diarization.backend is 'sortformer' but NeMo-Speech.cpp was not found at {dll}. "
                "Sophist does not download executables; install it by hand: "
                + " | ".join(s.strip() for s in setup_steps(bin_dir.parent))
                + " | Or set diarization.backend: pyannote."
            )
        self._dll_dir = os.add_dll_directory(str(bin_dir))
        lib = ctypes.CDLL(str(dll))
        vp = ctypes.c_void_p
        lib.nemo_speech_asr_last_error.restype = ctypes.c_char_p
        lib.nemo_speech_asr_version.restype = ctypes.c_char_p
        lib.nemo_speech_diar_create.argtypes = [ctypes.POINTER(_DiarModelConfig), ctypes.POINTER(vp)]
        lib.nemo_speech_diar_destroy.argtypes = [vp]
        lib.nemo_speech_diar_num_speakers.argtypes = [vp]
        lib.nemo_speech_diar_stream_open.argtypes = [vp, ctypes.POINTER(vp)]
        lib.nemo_speech_diar_stream_close.argtypes = [vp]
        lib.nemo_speech_diar_stream_push_f32.argtypes = [
            vp, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t, ctypes.c_int32,
        ]
        lib.nemo_speech_diar_frame_count.argtypes = [vp]
        lib.nemo_speech_diar_frame_count.restype = ctypes.c_int64
        lib.nemo_speech_diar_frame_probs_start.argtypes = [vp]
        lib.nemo_speech_diar_frame_probs_start.restype = ctypes.c_int64
        lib.nemo_speech_diar_frame_probs.argtypes = [vp, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t]
        self._lib = lib

        chunk, rc, fifo, update, cache = GEOMETRY[mode]
        cfg = _DiarModelConfig(
            ctypes.sizeof(_DiarModelConfig), str(gguf).encode(), gpu, b"streaming",
            chunk, rc, -1, fifo, cache, update,
        )
        self._model = vp()
        self._check(lib.nemo_speech_diar_create(ctypes.byref(cfg), ctypes.byref(self._model)))
        n_spk = int(lib.nemo_speech_diar_num_speakers(self._model))
        if n_spk != MAX_SPEAKERS:
            raise RuntimeError(f"Expected a {MAX_SPEAKERS}-speaker Sortformer GGUF, got {n_spk} speakers: {gguf}")
        self._stream = vp()
        self._check(lib.nemo_speech_diar_stream_open(self._model, ctypes.byref(self._stream)))
        logger.info("sortformer.cpp_loaded", version=lib.nemo_speech_asr_version().decode(), mode=mode)

    def _check(self, status: int) -> None:
        if status != 0:
            msg = self._lib.nemo_speech_asr_last_error()
            raise RuntimeError(f"NeMo-Speech.cpp error {status}: {msg.decode() if msg else '(no message)'}")

    def reset(self) -> None:
        self._lib.nemo_speech_diar_stream_close(self._stream)
        self._stream = ctypes.c_void_p()
        self._check(self._lib.nemo_speech_diar_stream_open(self._model, ctypes.byref(self._stream)))

    def push(self, samples: np.ndarray) -> None:
        buf = np.ascontiguousarray(samples, dtype=np.float32)
        self._check(self._lib.nemo_speech_diar_stream_push_f32(
            self._stream, buf.ctypes.data_as(ctypes.POINTER(ctypes.c_float)), buf.size, SAMPLE_RATE,
        ))

    def frame_count(self) -> int:
        return int(self._lib.nemo_speech_diar_frame_count(self._stream))

    def probs(self, start: int) -> np.ndarray:
        retained = int(self._lib.nemo_speech_diar_frame_probs_start(self._stream))
        total = self.frame_count()
        out = np.zeros((total - retained) * MAX_SPEAKERS, dtype=np.float32)
        if out.size:
            self._check(self._lib.nemo_speech_diar_frame_probs(
                self._stream, out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)), out.size,
            ))
        # Frames before `retained` were compacted away (streams > ~20 min);
        # callers only ask for recent frames, so clamp.
        return out.reshape(-1, MAX_SPEAKERS)[max(0, start - retained):]

    def close(self) -> None:
        self._lib.nemo_speech_diar_stream_close(self._stream)
        self._lib.nemo_speech_diar_destroy(self._model)
        self._dll_dir.close()


class _NemoBackend:
    """NeMo toolkit: incremental driver around SortformerEncLabelModel.forward_streaming_step."""

    _HOP = 160    # mel hop, 10 ms
    _SUB = 8      # encoder subsampling -> 80 ms frames
    _MARGIN = 16  # extra mel frames each side so STFT edge effects never reach used frames

    def __init__(self, model_name: str, mode: LatencyMode, gpu: int) -> None:
        try:
            import torch
            from nemo.collections.asr.models import SortformerEncLabelModel
        except ImportError as exc:
            raise RuntimeError(
                'NeMo toolkit not installed. Run: uv pip install "nemo_toolkit[asr]" '
                "(or use backend='nemo_cpp')."
            ) from exc
        if not torch.cuda.is_available():
            raise RuntimeError("CUDA is not available to torch. Sophist requires an NVIDIA GPU.")
        self._torch = torch
        self._model: Any = SortformerEncLabelModel.from_pretrained(model_name, map_location=f"cuda:{gpu}")
        self._model.eval()
        chunk, rc, fifo, update, cache = GEOMETRY[mode]
        sm = self._model.sortformer_modules
        sm.chunk_len, sm.chunk_right_context, sm.chunk_left_context = chunk, rc, 1
        sm.fifo_len, sm.spkcache_update_period, sm.spkcache_len = fifo, update, cache
        sm._check_streaming_parameters()
        self._sm = sm
        self.reset()

    def reset(self) -> None:
        m = self._model
        self._state = self._sm.init_streaming_state(batch_size=1, async_streaming=m.async_streaming, device=m.device)
        self._preds = self._torch.zeros((1, 0, self._sm.n_spk), device=m.device)
        self._audio = np.zeros(0, dtype=np.float32)
        self._base = 0      # absolute sample index of _audio[0]
        self._stt_feat = 0  # next mel frame to diarize

    def push(self, samples: np.ndarray) -> None:
        with self._torch.inference_mode():
            self._push(samples)

    def _push(self, samples: np.ndarray) -> None:
        torch, sm, m = self._torch, self._sm, self._model
        hop, sub, margin = self._HOP, self._SUB, self._MARGIN
        self._audio = np.concatenate([self._audio, samples.astype(np.float32, copy=False)])
        while True:
            end = self._stt_feat + sm.chunk_len * sub
            rc = sm.chunk_right_context * sub
            if self._base + len(self._audio) < (end + rc + 4) * hop:
                return
            lc = min(sm.chunk_left_context * sub, self._stt_feat)
            f0 = max(0, self._stt_feat - lc - margin)
            seg = self._audio[f0 * hop - self._base:(end + rc + margin) * hop - self._base]
            x = torch.from_numpy(seg).to(m.device)[None, :]
            feats, _ = m.preprocessor(input_signal=x, length=torch.tensor([x.shape[1]], device=m.device))
            a = self._stt_feat - lc - f0
            chunk = feats[:, :, a:a + lc + (end - self._stt_feat) + rc].transpose(1, 2)
            self._state, self._preds = m.forward_streaming_step(
                processed_signal=chunk,
                processed_signal_length=torch.tensor([chunk.shape[1]], device=m.device),
                streaming_state=self._state, total_preds=self._preds, left_offset=lc, right_offset=rc,
            )
            self._stt_feat = end
            keep_from = max(0, (end - sm.chunk_left_context * sub - margin) * hop)
            if keep_from > self._base:
                self._audio = self._audio[keep_from - self._base:]
                self._base = keep_from

    def frame_count(self) -> int:
        return int(self._preds.shape[1])

    def probs(self, start: int) -> np.ndarray:
        return self._preds[0, start:].float().cpu().numpy()

    def close(self) -> None:
        self._model = None
        self._torch.cuda.empty_cache()


# --------------------------------------------------------------------------
# Frame probabilities -> closed speaker segments.
# --------------------------------------------------------------------------


@dataclass
class _Tracker:
    """Hysteresis + gap filling over finalized frames, per output speaker."""

    onset: float = 0.5
    offset: float = 0.4
    min_gap_frames: int = 4       # 0.32 s silence closes a segment
    min_on_frames: int = 2        # 0.16 s: keep short backchannels ("yeah")
    next_frame: int = 0
    _open_start: list[int | None] = field(default_factory=lambda: [None] * MAX_SPEAKERS)
    _last_active: list[int] = field(default_factory=lambda: [-1] * MAX_SPEAKERS)

    def feed(self, probs: np.ndarray) -> list[SpeakerSegment]:
        closed: list[SpeakerSegment] = []
        for row in probs:
            f = self.next_frame
            for k in range(MAX_SPEAKERS):
                p = float(row[k])
                start = self._open_start[k]
                if start is None:
                    if p >= self.onset:
                        self._open_start[k] = f
                        self._last_active[k] = f
                else:
                    if p >= self.offset:
                        self._last_active[k] = f
                    elif f - self._last_active[k] >= self.min_gap_frames:
                        closed.extend(self._close(k))
            self.next_frame += 1
        return closed

    def _close(self, k: int) -> list[SpeakerSegment]:
        start = self._open_start[k]
        self._open_start[k] = None
        if start is None or self._last_active[k] - start + 1 < self.min_on_frames:
            return []
        return [SpeakerSegment(
            speaker_label=f"Speaker_{_LETTERS[k]}",
            start_seconds=round(start * FRAME_SECONDS, 3),
            end_seconds=round((self._last_active[k] + 1) * FRAME_SECONDS, 3),
        )]

    def flush(self) -> list[SpeakerSegment]:
        out: list[SpeakerSegment] = []
        for k in range(MAX_SPEAKERS):
            out.extend(self._close(k))
        return out

    def reset(self) -> None:
        self.next_frame = 0
        self._open_start = [None] * MAX_SPEAKERS
        self._last_active = [-1] * MAX_SPEAKERS


# --------------------------------------------------------------------------
# Public diarizer
# --------------------------------------------------------------------------


class SortformerStreamDiarizer(Diarizer):
    def __init__(
        self,
        *,
        backend: Backend = "nemo_cpp",
        latency_mode: LatencyMode = "low",
        nemo_speech_bin: Path | None = None,
        gguf_path: Path | None = None,
        nemo_model_name: str = HF_REPO,
        gpu: int = 0,
    ) -> None:
        if latency_mode not in GEOMETRY:
            raise ValueError(f"latency_mode must be one of {sorted(GEOMETRY)}, got {latency_mode!r}")
        self._backend_name = backend
        self._mode: LatencyMode = latency_mode
        self._bin = nemo_speech_bin or default_nemo_speech_bin()
        self._gguf = gguf_path
        self._nemo_model_name = nemo_model_name
        self._gpu = gpu
        self._backend: _Backend | None = None
        self._tracker = _Tracker()
        self._samples_pushed = 0
        # One worker thread: backend streams must not be driven concurrently.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sortformer")
        self._lock = asyncio.Lock()

    @property
    def latency_seconds(self) -> float:
        chunk, rc, *_ = GEOMETRY[self._mode]
        return (chunk + rc) * FRAME_SECONDS

    async def _run(self, fn: Any, *args: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn, *args)

    async def load(self) -> None:
        async with self._lock:
            self._backend = await self._run(self._create_backend)
            # Warm-up: the first streaming step pays CUDA graph / kernel setup
            # (~50-350 ms). Burn it on silence, then start a clean stream.
            await self._run(self._backend.push, np.zeros(int(SAMPLE_RATE * 1.5), dtype=np.float32))
            await self._run(self._backend.reset)
            self._tracker.reset()
            self._samples_pushed = 0

    def _create_backend(self) -> _Backend:
        if self._backend_name == "nemo":
            return _NemoBackend(self._nemo_model_name, self._mode, self._gpu)
        return _CppBackend(self._bin, self._resolve_gguf(), self._mode, self._gpu)

    def _resolve_gguf(self) -> Path:
        if self._gguf is not None:
            if not self._gguf.is_file():
                raise RuntimeError(f"Sortformer GGUF not found: {self._gguf}")
            return self._gguf
        from huggingface_hub import hf_hub_download

        path = Path(hf_hub_download(HF_REPO, GGUF_NAME, revision=HF_REVISION))
        digest = hashlib.sha256()
        with path.open("rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                digest.update(block)
        if digest.hexdigest() != GGUF_SHA256:
            raise RuntimeError(
                f"Sortformer GGUF checksum mismatch at {path}. Delete it and restart to re-download."
            )
        return path

    def reset(self) -> None:
        """Start a new session: fresh stream, labels restart at Speaker_A.

        Synchronous on purpose (called between sessions, not mid-stream).
        """
        if self._backend is not None:
            self._executor.submit(self._backend.reset).result()
        self._tracker.reset()
        self._samples_pushed = 0

    def _push_and_collect(self, samples: np.ndarray) -> list[SpeakerSegment]:
        assert self._backend is not None
        self._backend.push(samples)
        self._samples_pushed += samples.size
        n = self._backend.frame_count()
        if n <= self._tracker.next_frame:
            return []
        return self._tracker.feed(self._backend.probs(self._tracker.next_frame))

    async def push(self, pcm_bytes: bytes, sample_rate: int = SAMPLE_RATE) -> list[SpeakerSegment]:
        """Streaming path: returns segments closed since the last push (absolute stream seconds)."""
        if self._backend is None:
            raise RuntimeError("Diarizer not loaded. Call load() first.")
        if sample_rate != SAMPLE_RATE:
            raise ValueError(f"Sortformer expects {SAMPLE_RATE} Hz mono float32; got {sample_rate} Hz")
        samples = np.frombuffer(pcm_bytes, dtype=np.float32)
        async with self._lock:
            result: list[SpeakerSegment] = await self._run(self._push_and_collect, samples)
            return result

    async def diarize(self, pcm_bytes: bytes, sample_rate: int = SAMPLE_RATE) -> DiarizationResult:
        """Diarizer-protocol path for VAD chunks. See module docstring."""
        if self._backend is None:
            raise RuntimeError("Diarizer not loaded. Call load() first.")
        if sample_rate != SAMPLE_RATE:
            raise ValueError(f"Sortformer expects {SAMPLE_RATE} Hz mono float32; got {sample_rate} Hz")
        samples = np.frombuffer(pcm_bytes, dtype=np.float32)
        # VAD chunks are separated by >= vad_silence_seconds of real silence,
        # so flushing the right context with zeros matches what the stream
        # would have heard anyway.
        pad = np.zeros(int((self.latency_seconds + 0.12) * SAMPLE_RATE), dtype=np.float32)
        async with self._lock:
            chunk_start = self._samples_pushed / SAMPLE_RATE
            chunk_end = chunk_start + samples.size / SAMPLE_RATE

            def _run_chunk() -> list[SpeakerSegment]:
                segs = self._push_and_collect(samples)
                segs += self._push_and_collect(pad)
                return segs + self._tracker.flush()

            segs: list[SpeakerSegment] = await self._run(_run_chunk)
        rel = [
            SpeakerSegment(
                speaker_label=s.speaker_label,
                start_seconds=round(max(0.0, s.start_seconds - chunk_start), 3),
                end_seconds=round(min(chunk_end, s.end_seconds) - chunk_start, 3),
            )
            for s in segs
            if s.end_seconds > chunk_start and s.start_seconds < chunk_end
        ]
        rel.sort(key=lambda s: s.start_seconds)
        return DiarizationResult(segments=rel, embeddings={})

    async def unload(self) -> None:
        async with self._lock:
            if self._backend is not None:
                await self._run(self._backend.close)
                self._backend = None
        self._executor.shutdown(wait=False)

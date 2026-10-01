"""pyannote.audio 4.x speaker diarization on CUDA (Windows-only).

Default pipeline: `pyannote/speaker-diarization-community-1`. The older
`pyannote/speaker-diarization-3.1` is still selectable via
`diarization.pipeline`; both run on pyannote.audio 4.x.

Audio is always passed in memory (`{"waveform", "sample_rate"}`), never as
a file path, so pyannote's torchcodec/FFmpeg decoder is never used. See
`_pyannote_env.py`.
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any

import numpy as np
import structlog

from ..config import DiarizationConfig
from .base import DiarizationResult, Diarizer, SpeakerSegment

logger = structlog.get_logger(__name__)

COMMUNITY_1 = "pyannote/speaker-diarization-community-1"
LEGACY_3_1 = "pyannote/speaker-diarization-3.1"

# Drop diarized segments shorter than this. Both 3.1 and community-1 emit
# sub-200ms blips that produce phantom speaker labels. Re-checked for
# pyannote 4 in docs/diar-eval.md; the orchestrator additionally skips
# anything under 0.6 s before transcription, so this floor mostly keeps
# blips from reaching the embedding registry.
_MIN_SEGMENT_DURATION = 0.5
# Merge consecutive same-speaker segments whose gap is smaller than this.
# Short within-utterance pauses shouldn't create a new diarization segment.
# Was 0.3. At 0.8 each segment carries more audio, so its embedding is
# steadier and the registry spawns far fewer phantom Speaker_X labels
# (docs/diar-eval.md: mean labels 5.7 -> 4.3 with VAD chunks, 7.3 -> 3.7 with
# arbitrary 3-8 s chunks, true count 3, attribution accuracy unchanged or
# better). 1.0 cut labels further but started costing accuracy on hard cuts.
_MERGE_GAP_SECONDS = 0.8

_HF_REPO_URL = re.compile(r"https://(?:huggingface\.co|hf\.co)/([\w.-]+/[\w.-]+)")


def required_repos(pipeline_id: str) -> list[str]:
    """Hugging Face repos whose terms must be accepted for `pipeline_id`.

    community-1 bundles segmentation, embedding and PLDA in one gated repo.
    3.1 pulls two gated repos plus the (public) wespeaker embedding model.
    Unknown ids (e.g. a local path) return just themselves.
    """
    if pipeline_id == COMMUNITY_1:
        return [COMMUNITY_1]
    if pipeline_id == LEGACY_3_1:
        return [LEGACY_3_1, "pyannote/segmentation-3.0"]
    return [pipeline_id]


def _postprocess_segments(
    segments: list[SpeakerSegment],
) -> list[SpeakerSegment]:
    """Drop tiny segments and merge close same-speaker segments.

    Doing it after the fact (rather than via pipeline hyper-parameters) keeps
    the pipeline's tuned parameters intact and works the same for 3.1 and
    community-1.
    """
    if not segments:
        return segments
    # First pass: merge consecutive same-speaker segments with small gaps.
    merged: list[SpeakerSegment] = []
    for seg in segments:
        if merged:
            last = merged[-1]
            gap = seg.start_seconds - last.end_seconds
            if (
                seg.speaker_label == last.speaker_label
                and 0 <= gap < _MERGE_GAP_SECONDS
            ):
                merged[-1] = SpeakerSegment(
                    speaker_label=last.speaker_label,
                    start_seconds=last.start_seconds,
                    end_seconds=seg.end_seconds,
                )
                continue
        merged.append(seg)
    # Second pass: drop any segment shorter than the floor.
    return [
        s for s in merged
        if (s.end_seconds - s.start_seconds) >= _MIN_SEGMENT_DURATION
    ]


def _result_from_output(output: Any, *, exclusive: bool = True) -> DiarizationResult:
    """Convert a pyannote 4 pipeline output into a DiarizationResult.

    `output` is a `DiarizeOutput` with `speaker_diarization`,
    `exclusive_speaker_diarization` and `speaker_embeddings` (one row per
    speaker, in `speaker_diarization.labels()` order, zero-padded when there
    are more labels than clusters). A bare `Annotation` (pipelines built with
    `legacy=True`) is accepted too and yields no embeddings.

    With `exclusive=True` segments come from the exclusive annotation: at
    most one speaker at any instant, so each audio sample is transcribed
    once and segment boundaries line up with STT timestamps.
    """
    full = getattr(output, "speaker_diarization", None)
    if full is None:
        annotation = output
        full = output
        emb_matrix: Any = None
    else:
        exclusive_ann = getattr(output, "exclusive_speaker_diarization", None)
        annotation = exclusive_ann if exclusive and exclusive_ann is not None else full
        emb_matrix = getattr(output, "speaker_embeddings", None)

    segments: list[SpeakerSegment] = []
    for segment, _track, label in annotation.itertracks(yield_label=True):
        segments.append(
            SpeakerSegment(
                speaker_label=str(label),
                start_seconds=float(segment.start),
                end_seconds=float(segment.end),
            )
        )
    segments.sort(key=lambda s: s.start_seconds)

    raw_count = len(segments)
    segments = _postprocess_segments(segments)
    if raw_count != len(segments):
        logger.debug("diarizer.postprocessed", raw=raw_count, kept=len(segments))

    # Per-speaker centroid embeddings, keyed by the labels that survived
    # post-processing. The exclusive annotation shares labels with the full
    # one, so the full annotation's label order indexes the matrix.
    surviving = {s.speaker_label for s in segments}
    embeddings: dict[str, np.ndarray] = {}
    if emb_matrix is not None:
        if hasattr(emb_matrix, "cpu"):
            emb_array = emb_matrix.cpu().numpy()
        else:
            emb_array = np.asarray(emb_matrix)
        for i, label in enumerate(full.labels()):
            key = str(label)
            if key not in surviving or i >= len(emb_array):
                continue
            vec = np.asarray(emb_array[i], dtype=np.float32)
            # Skip padding rows (all zero) and degenerate rows (NaN).
            if vec.size == 0 or not np.isfinite(vec).all() or not vec.any():
                continue
            embeddings[key] = vec
    return DiarizationResult(segments=segments, embeddings=embeddings)


def _gated_error_message(pipeline_id: str, msg: str) -> str | None:
    """Turn a Hugging Face 401/403 into an actionable message, else None."""
    lowered = msg.lower()
    if "401" in msg or "invalid user token" in lowered or "unauthorized" in lowered:
        return (
            "Hugging Face rejected the token (401). Create a new read token at "
            "https://huggingface.co/settings/tokens and save it with: "
            "uv run sophist keys set HF_TOKEN (or Settings → Keys).\n"
            f"  Underlying error: {msg}"
        )
    if "403" in msg or "gated" in lowered or "restricted" in lowered:
        repos = [m for m in _HF_REPO_URL.findall(msg) if not m.startswith("settings/")]
        repo = next((r for r in repos if r in required_repos(pipeline_id)), None)
        if repo is None:
            repo = required_repos(pipeline_id)[0]
        return (
            f"Your Hugging Face account has not accepted the terms for {repo}. "
            f"Open https://huggingface.co/{repo} while logged in, click "
            "'Agree and access repository', then restart Sophist. "
            "(The token in config/config.yaml must belong to that account.)"
            + (
                f"\n  Or switch back with diarization.pipeline: {LEGACY_3_1}"
                if pipeline_id == COMMUNITY_1
                else ""
            )
            + f"\n  Underlying error: {msg}"
        )
    return None


def _inert_plda() -> Any:
    """A PLDA placeholder for pipelines that do not cluster with VBx.

    pyannote 4's SpeakerDiarization.__init__ loads a PLDA from the gated
    community-1 repo by default, even for 3.1 configs whose agglomerative
    clustering never touches it. Handing it an uninitialised PLDA keeps 3.1
    loadable for users who have not accepted the community-1 terms.
    """
    from pyannote.audio.core.plda import PLDA

    return object.__new__(PLDA)


def _load_pipeline(pipeline_id: str, token: str) -> Any:
    import yaml
    from huggingface_hub import hf_hub_download
    from pyannote.audio import Pipeline

    if os.path.exists(pipeline_id):
        return Pipeline.from_pretrained(pipeline_id, token=token)

    config_path = hf_hub_download(pipeline_id, "config.yaml", token=token)
    with open(config_path, encoding="utf-8") as fp:
        config = yaml.safe_load(fp)
    params = config.get("pipeline", {}).get("params", {})
    if (
        params.get("clustering", "VBxClustering") != "VBxClustering"
        and "plda" not in params
    ):
        params["plda"] = _inert_plda()
        return Pipeline.from_pretrained(config, token=token)
    return Pipeline.from_pretrained(pipeline_id, token=token)


class PyannoteDiarizer(Diarizer):
    def __init__(self, config: DiarizationConfig, *, exclusive: bool = True) -> None:
        self._config = config
        self._exclusive = exclusive
        self._pipeline: Any | None = None
        # The pipeline actually loaded. Differs from config when the gated
        # community-1 default falls back to 3.1 (see load()).
        self.active_pipeline: str = config.pipeline
        self.fallback_notice: str | None = None

    @property
    def pipeline_id(self) -> str:
        return self.active_pipeline

    async def load(self) -> None:
        pipeline_id = self._config.pipeline
        if not self._config.hf_token or self._config.hf_token == "YOUR_HUGGINGFACE_TOKEN":
            urls = "\n".join(f"    https://huggingface.co/{r}" for r in required_repos(pipeline_id))
            raise RuntimeError(
                "No Hugging Face token. Get a free read token at "
                "https://huggingface.co/settings/tokens and save it with: "
                "uv run sophist keys set HF_TOKEN (or Settings → Keys, or "
                "diarization.hf_token in config.yaml). Then accept the model terms "
                f"(logged in as the token's account) at:\n{urls}"
            )

        try:
            import torch
        except ImportError:
            raise RuntimeError("torch not found. Run: uv sync") from None

        if not torch.cuda.is_available():
            raise RuntimeError(
                "CUDA is not available to torch. Sophist requires an NVIDIA GPU "
                "with a current driver (https://www.nvidia.com/Download/index.aspx) "
                "and the CUDA build of torch (run: uv sync; torch.__version__ "
                f"should end in +cu128, got {torch.__version__})."
            )

        from ._pyannote_env import import_pyannote

        import_pyannote()
        token = self._config.hf_token

        def _load() -> Any:
            pipe = _load_pipeline(pipeline_id, token)
            if pipe is None:
                raise RuntimeError(
                    f"pyannote could not download {pipeline_id} "
                    "(from_pretrained returned None; see the message printed above)."
                )
            pipe.to(torch.device("cuda"))
            return pipe

        loop = asyncio.get_running_loop()
        try:
            self._pipeline = await loop.run_in_executor(None, _load)
        except Exception as exc:
            msg = str(exc).replace(token, "***")
            logger.error("diarizer.load_failed", pipeline=pipeline_id, error=msg)
            actionable = _gated_error_message(pipeline_id, msg)
            if actionable is None:
                raise
            if pipeline_id != COMMUNITY_1:
                raise RuntimeError(actionable) from exc
            # First-run ease of use: community-1 is the default but gated
            # behind its own terms page. Rather than refusing to start, fall
            # back to 3.1 (which most existing tokens already have) and say
            # loudly how to get the better pipeline.
            logger.warning("diarizer.community1_gated_fallback", fallback=LEGACY_3_1)
            try:
                pipeline_id = LEGACY_3_1
                self._pipeline = await loop.run_in_executor(None, _load)
            except Exception as exc2:
                msg2 = str(exc2).replace(token, "***")
                raise RuntimeError(
                    actionable
                    + " Falling back to pyannote/speaker-diarization-3.1 also failed: "
                    + (_gated_error_message(LEGACY_3_1, msg2) or msg2)
                ) from exc2
            self.fallback_notice = (
                "Using pyannote 3.1 because the default community-1 pipeline is gated. "
                "For better speaker separation accept its terms at "
                "https://huggingface.co/pyannote/speaker-diarization-community-1 "
                "and restart."
            )
        self.active_pipeline = pipeline_id

        vram_mb = torch.cuda.memory_allocated() / 1024 / 1024
        logger.info(
            "diarizer.loaded",
            pipeline=pipeline_id,
            exclusive=self._exclusive,
            device="cuda",
            vram_mb=round(vram_mb, 1),
        )

    def embedding_model(self) -> tuple[Any, str] | None:
        """The loaded pipeline's speaker-embedding model, for sharing.

        Returns `(pyannote Model, description)` or None when the pipeline is
        not loaded or does not expose a pyannote embedding model (e.g. a
        future pipeline that embeds with an external library). The embedder
        uses this to avoid loading a second copy of the same network.
        """
        if self._pipeline is None:
            return None
        wrapper = getattr(self._pipeline, "_embedding", None)
        model = getattr(wrapper, "model_", None)
        if model is None:
            return None
        from pyannote.audio import Model

        if not isinstance(model, Model):
            return None
        source = getattr(self._pipeline, "embedding", None)
        if isinstance(source, dict):
            desc = "/".join(
                str(source[k]) for k in ("checkpoint", "subfolder") if source.get(k)
            )
        else:
            desc = str(source)
        return model, desc

    async def diarize(
        self,
        pcm_bytes: bytes,
        sample_rate: int = 16000,
    ) -> DiarizationResult:
        if self._pipeline is None:
            raise RuntimeError("Diarizer not loaded. Call load() first.")

        import torch

        # In-memory waveform: (channel=1, time) float32. Never a file path
        # (that would route through torchcodec + FFmpeg DLLs).
        audio = torch.from_numpy(
            np.frombuffer(pcm_bytes, dtype=np.float32).copy()
        ).unsqueeze(0)
        input_dict = {"waveform": audio, "sample_rate": sample_rate}
        pipeline = self._pipeline
        max_speakers = self._config.max_speakers
        exclusive = self._exclusive

        def _run() -> DiarizationResult:
            params: dict[str, int] = {}
            if max_speakers is not None:
                params["max_speakers"] = max_speakers
            output = pipeline(input_dict, **params)
            return _result_from_output(output, exclusive=exclusive)

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _run)

    async def unload(self) -> None:
        self._pipeline = None
        try:
            import gc

            import torch
            gc.collect()
            torch.cuda.empty_cache()
        except ImportError:
            pass

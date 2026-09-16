"""Pick the loopback diarizer from config."""

from __future__ import annotations

from ..config import DiarizationConfig
from .base import Diarizer


def uses_stable_labels(config: DiarizationConfig) -> bool:
    """True when the diarizer keeps speaker labels stable for the whole
    session by itself, so the orchestrator must skip the embedding registry."""
    return config.backend == "sortformer"


def build_diarizer(config: DiarizationConfig) -> Diarizer:
    """Return an unloaded diarizer for `config.backend`. Construction is cheap
    and touches no GPU; call `await d.load()` next."""
    if config.backend == "pyannote":
        from .pyannote import PyannoteDiarizer

        return PyannoteDiarizer(config)
    if config.backend == "sortformer":
        from .sortformer_stream import SortformerStreamDiarizer, resolve_runtime_bin

        sf = config.sortformer
        return SortformerStreamDiarizer(
            backend="nemo_cpp",
            latency_mode=sf.latency_mode,
            nemo_speech_bin=resolve_runtime_bin(sf.runtime_dir),
            gguf_path=sf.gguf_path,
        )
    raise ValueError(
        f"Unknown diarization.backend {config.backend!r}. Valid values: 'pyannote', 'sortformer'."
    )

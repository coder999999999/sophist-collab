"""Pick the speech-to-text backend from config."""

from __future__ import annotations

from ..config import TranscriptionConfig
from .base import Transcriber


def build_transcriber(config: TranscriptionConfig) -> Transcriber:
    """Return an unloaded transcriber for `config.backend`.

    Construction is cheap and touches no GPU; call `await t.load()` next.
    Heavy imports (torch, onnxruntime, ctranslate2) happen inside load().
    """
    if config.backend == "parakeet":
        from .parakeet_onnx import ParakeetOnnxTranscriber

        return ParakeetOnnxTranscriber(config)
    if config.backend == "faster_whisper":
        from .faster_whisper import FasterWhisperTranscriber

        return FasterWhisperTranscriber(config)
    # Unreachable through validated config (Literal), but model_construct()
    # or a hand-built config could get here.
    raise ValueError(
        f"Unknown transcription.backend {config.backend!r}. "
        "Valid values: 'parakeet', 'faster_whisper'."
    )

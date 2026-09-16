"""Speech-to-text on CUDA (Windows-only): Parakeet (onnx-asr) or faster-whisper."""

from .base import Transcriber, TranscriptSegment
from .factory import build_transcriber
from .faster_whisper import FasterWhisperTranscriber
from .parakeet_onnx import ParakeetOnnxTranscriber

__all__ = [
    "FasterWhisperTranscriber",
    "ParakeetOnnxTranscriber",
    "Transcriber",
    "TranscriptSegment",
    "build_transcriber",
]

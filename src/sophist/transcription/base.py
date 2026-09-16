"""Speech-to-text interface. Backends run on CUDA only.

Windows + NVIDIA. The 4090 has 24GB VRAM, which is plenty for either backend
(faster-whisper large-v3 or Parakeet TDT 0.6B) plus everything else we run.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TranscriptSegment:
    text: str
    start_seconds: float
    end_seconds: float
    avg_logprob: float | None = None
    no_speech_prob: float | None = None


class Transcriber:
    """Interface implemented by transcription/faster_whisper.py and
    transcription/parakeet_onnx.py. Build one with
    `sophist.transcription.build_transcriber(config)`.

    `transcribe()` takes 16 kHz mono float32 PCM bytes (one VAD chunk) and
    returns segments with start/end relative to the start of that chunk.
    """

    # Short backend id, matches TranscriptionConfig.backend.
    backend_name: str = "unknown"

    def info(self) -> dict[str, str]:
        """Human-readable facts for logs, metrics and `sophist doctor`:
        at least `backend`, `model` and `device`."""
        return {"backend": self.backend_name}

    async def load(self) -> None:
        raise NotImplementedError

    async def transcribe(
        self,
        pcm_bytes: bytes,
        sample_rate: int = 16000,
    ) -> list[TranscriptSegment]:
        raise NotImplementedError

    async def unload(self) -> None:
        raise NotImplementedError

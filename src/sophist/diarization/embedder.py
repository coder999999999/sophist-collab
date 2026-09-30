"""Per-segment speaker embeddings (wespeaker ResNet34 family).

We compute one embedding per diarized segment (directly from segment audio)
instead of relying on pyannote's per-chunk per-cluster centroids, which
inherit pyannote's clustering errors and were the root cause of the
Speaker_A/B/C -> Speaker_26/27/28 fragmentation.

Where the network comes from:

- **Shared (preferred).** When constructed with `shared_from=` a loaded
  `PyannoteDiarizer`, the embedder wraps the diarization pipeline's own
  embedding model: `pyannote/wespeaker-voxceleb-resnet34-LM` for 3.1, the
  `embedding/` subfolder of `pyannote/speaker-diarization-community-1` for
  community-1. No second download, no second copy in VRAM.
- **Standalone (fallback).** Otherwise, or if the pipeline does not expose a
  pyannote model, it loads `pyannote/wespeaker-voxceleb-resnet34-LM` itself.
  The orchestrator's VAD-bypass and mic paths need an embedder even when the
  diarizer is skipped, so this path must keep working.

Embeddings are ~256-dim vectors. Cosine similarity between two embeddings of
the same person typically lands above 0.75; different people fall below 0.5.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import numpy as np
import structlog

from ..config import DiarizationConfig

if TYPE_CHECKING:
    from .pyannote import PyannoteDiarizer

logger = structlog.get_logger(__name__)

STANDALONE_MODEL = "pyannote/wespeaker-voxceleb-resnet34-LM"

# Below this we don't even try — the embedding will be too noisy to be useful.
# wespeaker's receptive field is ~250ms; anything under 400ms is unreliable.
_MIN_EMBED_SECONDS = 0.4


class SpeakerEmbedder:
    """Wraps a wespeaker embedding model in a per-segment inference API."""

    def __init__(
        self,
        config: DiarizationConfig,
        shared_from: PyannoteDiarizer | None = None,
    ) -> None:
        self._config = config
        self._shared_from = shared_from
        self._inference: Any | None = None
        self.source: str = ""

    async def load(self) -> None:
        try:
            import torch
        except ImportError:
            raise RuntimeError("torch not found. Run: uv sync") from None

        if not torch.cuda.is_available():
            raise RuntimeError(
                "CUDA is not available to torch. Sophist requires an NVIDIA GPU "
                "with a current driver and the CUDA build of torch (run: uv sync)."
            )

        from ._pyannote_env import import_pyannote

        import_pyannote()
        from pyannote.audio import Inference, Model

        device = torch.device("cuda")

        shared = self._shared_from.embedding_model() if self._shared_from else None
        if shared is not None:
            model, desc = shared
            # window="whole" -> one embedding for the whole input. The
            # Inference wrapper only calls eval()/to(cuda) on the model, which
            # the pipeline already did; weights are shared, not copied.
            self._inference = Inference(model, window="whole", device=device)
            self.source = f"shared:{desc}"
            logger.info("embedder.loaded", source=self.source)
            return

        token = self._config.hf_token or None
        if token == "YOUR_HUGGINGFACE_TOKEN":
            token = None

        def _load() -> Any:
            model = Model.from_pretrained(STANDALONE_MODEL, token=token)
            if model is None:
                raise RuntimeError(
                    f"pyannote could not download {STANDALONE_MODEL} "
                    "(see the message printed above)."
                )
            model.to(device)
            return Inference(model, window="whole", device=device)

        loop = asyncio.get_running_loop()
        try:
            self._inference = await loop.run_in_executor(None, _load)
        except Exception as exc:
            msg = str(exc)
            if token:
                msg = msg.replace(token, "***")
            logger.error("embedder.load_failed", model=STANDALONE_MODEL, error=msg)
            if "401" in msg or "403" in msg or "gated" in msg.lower():
                raise RuntimeError(
                    f"Hugging Face refused {STANDALONE_MODEL}. Open "
                    f"https://huggingface.co/{STANDALONE_MODEL} while logged in "
                    "and accept any terms shown, and check your Hugging Face token "
                    "(uv run sophist keys list) is a valid read token.\n"
                    f"  Underlying error: {msg}"
                ) from exc
            raise

        self.source = f"standalone:{STANDALONE_MODEL}"
        vram_mb = torch.cuda.memory_allocated() / 1024 / 1024
        logger.info("embedder.loaded", source=self.source, vram_mb=round(vram_mb, 1))

    async def embed(
        self,
        pcm: np.ndarray,
        sample_rate: int = 16000,
    ) -> np.ndarray | None:
        """Compute a single embedding for the given audio.

        Returns None if the audio is too short to embed reliably (under ~400ms)
        or if the model produces a degenerate (NaN) output. Callers should
        treat None as 'no embedding signal — use the fallback path.'
        """
        if self._inference is None:
            raise RuntimeError("Embedder not loaded. Call load() first.")

        duration_s = len(pcm) / float(sample_rate)
        if duration_s < _MIN_EMBED_SECONDS:
            return None

        import torch

        inference = self._inference
        audio_tensor = torch.from_numpy(
            np.ascontiguousarray(pcm, dtype=np.float32)
        ).unsqueeze(0)

        def _run() -> np.ndarray | None:
            try:
                result = inference(
                    {"waveform": audio_tensor, "sample_rate": sample_rate}
                )
            except Exception as exc:
                logger.warning("embedder.embed_failed", error=str(exc), duration_s=duration_s)
                return None
            vec = np.asarray(result, dtype=np.float32)
            if vec.ndim > 1:
                vec = vec.reshape(-1)
            if vec.size == 0 or not np.isfinite(vec).all():
                return None
            return vec

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _run)

    async def unload(self) -> None:
        self._inference = None
        try:
            import torch
            torch.cuda.empty_cache()
        except ImportError:
            pass

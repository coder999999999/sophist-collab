"""Transcription backend selection + config validation.

No GPU needed for anything except the one test at the bottom, which is
skipped unless CUDA, onnxruntime-gpu and the Parakeet weights are all present.
"""

from __future__ import annotations

import numpy as np
import pytest
from pydantic import ValidationError

from sophist.config import Config, TranscriptionConfig
from sophist.transcription import (
    FasterWhisperTranscriber,
    ParakeetOnnxTranscriber,
    Transcriber,
    build_transcriber,
)
from sophist.transcription.parakeet_onnx import split_windows, tokens_to_segments

# ---------------------------------------------------------------- config


def test_default_backend_is_parakeet() -> None:
    cfg = TranscriptionConfig()
    assert cfg.backend == "parakeet"
    assert cfg.parakeet_model == "nemo-parakeet-tdt-0.6b-v3"
    assert cfg.parakeet_quantization == "fp32"
    # `model` keeps meaning the whisper model.
    assert cfg.model == "large-v3"


def test_backend_from_yaml_dict() -> None:
    cfg = Config(**{"transcription": {"backend": "faster_whisper", "model": "distil-large-v3"}})
    assert cfg.transcription.backend == "faster_whisper"
    assert cfg.transcription.model == "distil-large-v3"


@pytest.mark.parametrize("bad", ["whisper", "nemo", "cpu", "", "Parakeet"])
def test_unknown_backend_rejected(bad: str) -> None:
    with pytest.raises(ValidationError):
        TranscriptionConfig(backend=bad)  # type: ignore[arg-type]


def test_bad_quantization_rejected() -> None:
    with pytest.raises(ValidationError):
        TranscriptionConfig(parakeet_quantization="fp16")  # type: ignore[arg-type]


# ---------------------------------------------------------------- factory


def test_factory_builds_parakeet() -> None:
    t = build_transcriber(TranscriptionConfig(backend="parakeet"))
    assert isinstance(t, ParakeetOnnxTranscriber)
    assert isinstance(t, Transcriber)
    info = t.info()
    assert info["backend"] == "parakeet"
    assert info["model"] == "nemo-parakeet-tdt-0.6b-v3"
    assert info["provider"] == "CUDAExecutionProvider"


def test_factory_builds_faster_whisper() -> None:
    t = build_transcriber(TranscriptionConfig(backend="faster_whisper", model="medium"))
    assert isinstance(t, FasterWhisperTranscriber)
    assert t.info()["backend"] == "faster_whisper"
    assert t.info()["model"] == "medium"


def test_factory_rejects_unvalidated_backend() -> None:
    cfg = TranscriptionConfig.model_construct(backend="cpu")  # bypasses validation
    with pytest.raises(ValueError, match="parakeet"):
        build_transcriber(cfg)


async def test_transcribe_before_load_is_loud() -> None:
    t = build_transcriber(TranscriptionConfig(backend="parakeet"))
    with pytest.raises(RuntimeError, match="not loaded"):
        await t.transcribe(np.zeros(16000, dtype=np.float32).tobytes())


class _FakeSession:
    def __init__(self, providers: list[str]) -> None:
        self._providers = providers

    def get_providers(self) -> list[str]:
        return self._providers


class _FakeAsr:
    def __init__(self, encoder: list[str], decoder: list[str]) -> None:
        self._encoder = _FakeSession(encoder)
        self._decoder_joint = _FakeSession(decoder)


class _FakeModel:
    def __init__(self, asr: _FakeAsr) -> None:
        self.asr = asr


async def test_parakeet_refuses_silent_cpu_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """onnxruntime quietly drops to CPU when cuDNN is missing; load() must raise."""
    import onnx_asr

    from sophist.transcription import parakeet_onnx

    monkeypatch.setattr(parakeet_onnx, "_preload_cuda_dlls", lambda: "Fake GPU")
    fake = _FakeModel(_FakeAsr(["CPUExecutionProvider"], ["CUDAExecutionProvider", "CPUExecutionProvider"]))
    monkeypatch.setattr(onnx_asr, "load_model", lambda *a, **k: fake)

    t = build_transcriber(TranscriptionConfig(backend="parakeet"))
    with pytest.raises(RuntimeError, match="did not start on the GPU") as exc:
        await t.load()
    assert "_encoder" in str(exc.value)
    assert "faster_whisper" in str(exc.value)  # the error names a way out


# ---------------------------------------------------------------- token grouping


def test_tokens_to_segments_splits_sentences_not_decimals() -> None:
    tokens = [" We", " moved", " to", " ", "1", ".", "3", "0", ".", " Done", "?"]
    stamps = [0.0, 0.24, 0.48, 0.64, 0.64, 0.72, 0.8, 0.88, 0.96, 1.6, 1.84]
    logprobs = [-0.1] * len(tokens)
    segs = tokens_to_segments(tokens, stamps, logprobs, offset_seconds=2.0)
    assert [s.text for s in segs] == ["We moved to 1.30.", "Done?"]
    assert segs[0].start_seconds == pytest.approx(2.0)
    assert segs[0].end_seconds == pytest.approx(2.0 + 0.96 + 0.08)
    assert segs[1].start_seconds == pytest.approx(3.6)
    assert segs[0].avg_logprob == pytest.approx(-0.1)


def test_tokens_to_segments_keeps_space_before_symbols() -> None:
    # onnx-asr's generic `.text` glues this into "now$4.2"; we must not.
    tokens = [" now", " ", "$", "4", ".", "2", " milli", "on", "."]
    segs = tokens_to_segments(tokens, [0.08 * i for i in range(len(tokens))], None)
    assert [s.text for s in segs] == ["now $4.2 million."]
    assert segs[0].avg_logprob is None


def test_tokens_to_segments_empty() -> None:
    assert tokens_to_segments([], [], None) == []


def test_split_windows_short_audio_untouched() -> None:
    audio = np.ones(16000 * 10, dtype=np.float32)
    pieces = split_windows(audio)
    assert len(pieces) == 1 and pieces[0][0] == 0 and pieces[0][1].size == audio.size


def test_split_windows_cuts_long_audio_at_quiet_spot() -> None:
    rng = np.random.default_rng(0)
    audio = rng.uniform(-0.5, 0.5, 16000 * 45).astype(np.float32)
    audio[16000 * 18 : 16000 * 18 + 1600] = 0.0  # a silent 100 ms at 18 s
    pieces = split_windows(audio, max_seconds=20.0)
    assert sum(p.size for _, p in pieces) == audio.size
    assert all(p.size <= 16000 * 20 for _, p in pieces)
    first_cut = pieces[1][0]
    assert 16000 * 18 <= first_cut <= 16000 * 18 + 1600
    # offsets are contiguous
    for (s0, p0), (s1, _) in zip(pieces, pieces[1:], strict=False):
        assert s0 + p0.size == s1


# ---------------------------------------------------------------- GPU (opt-in by environment)


def _parakeet_ready() -> bool:
    try:
        import torch

        if not torch.cuda.is_available():
            return False
        from sophist.transcription.parakeet_onnx import parakeet_cache_status

        cached, _ = parakeet_cache_status("nemo-parakeet-tdt-0.6b-v2", "fp32")
        return cached
    except Exception:
        return False


@pytest.mark.skipif(not _parakeet_ready(), reason="needs CUDA + cached Parakeet v2 fp32 (default) weights")
async def test_parakeet_loads_on_cuda_and_handles_silence() -> None:
    t = build_transcriber(TranscriptionConfig(backend="parakeet"))
    await t.load()
    try:
        assert t.info()["provider"] == "CUDAExecutionProvider"
        assert await t.transcribe(np.zeros(16000 * 2, dtype=np.float32).tobytes()) == []
    finally:
        await t.unload()

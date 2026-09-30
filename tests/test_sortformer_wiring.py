"""diarization.backend: sortformer wiring with a fake runtime (no GPU, no DLL)."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from pydantic import ValidationError
from rich.console import Console

from sophist import cli
from sophist.config import Config, DiarizationConfig
from sophist.diarization import sortformer_stream as sfs
from sophist.diarization.base import DiarizationResult, SpeakerSegment
from sophist.diarization.factory import build_diarizer, uses_stable_labels
from sophist.diarization.pyannote import PyannoteDiarizer
from sophist.diarization.speaker_registry import SpeakerRegistry
from sophist.event_bus import EventBus, Topics
from sophist.orchestrator import CaptureOrchestrator
from sophist.transcription.base import TranscriptSegment

SR = 16000

# ── Config + factory ────────────────────────────────────────────────────────


def test_default_backend_is_pyannote() -> None:
    cfg = DiarizationConfig()
    assert cfg.backend == "pyannote"
    assert cfg.sortformer.latency_mode == "low"
    assert not uses_stable_labels(cfg)
    assert isinstance(build_diarizer(cfg), PyannoteDiarizer)


def test_sortformer_backend_selected(tmp_path: Path) -> None:
    cfg = Config(diarization={"backend": "sortformer", "sortformer": {"runtime_dir": str(tmp_path), "latency_mode": "ultra_low"}})
    assert uses_stable_labels(cfg.diarization)
    d = build_diarizer(cfg.diarization)
    assert isinstance(d, sfs.SortformerStreamDiarizer)
    assert d._bin == tmp_path / "bin"
    assert d._mode == "ultra_low"
    assert d.latency_seconds == pytest.approx(0.32)


def test_runtime_dir_can_point_at_bin_directly(tmp_path: Path) -> None:
    (tmp_path / sfs.C_ABI_DLL).write_bytes(b"")
    assert sfs.resolve_runtime_bin(tmp_path) == tmp_path


@pytest.mark.parametrize("bad", [{"backend": "nemo"}, {"sortformer": {"latency_mode": "high"}}])
def test_invalid_sortformer_config_rejected(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        DiarizationConfig(**bad)


# ── Fake runtime: frame probabilities -> stable labels ─────────────────────


class _FakeRuntime:
    """Stands in for the NeMo-Speech.cpp stream: emits one 4-speaker
    probability row per 80 ms of pushed audio, from a speaker script."""

    def __init__(self, script: list[int | None]) -> None:
        self.script = script  # speaker index per 80 ms frame, None = silence
        self.samples = 0
        self.closed = False

    def reset(self) -> None:
        self.samples = 0

    def push(self, samples: np.ndarray) -> None:
        self.samples += samples.size

    def frame_count(self) -> int:
        return self.samples // int(SR * sfs.FRAME_SECONDS)

    def probs(self, start: int) -> np.ndarray:
        rows = []
        for f in range(start, self.frame_count()):
            row = np.zeros(sfs.MAX_SPEAKERS, dtype=np.float32)
            spk = self.script[f] if f < len(self.script) else None
            if spk is not None:
                row[spk] = 0.9
            rows.append(row)
        return np.array(rows, dtype=np.float32).reshape(-1, sfs.MAX_SPEAKERS)

    def close(self) -> None:
        self.closed = True


async def test_fake_runtime_arrival_order_labels_are_stable_across_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1 s of speaker 0, 1 s of speaker 2 (arrives second), then speaker 0 again.
    frames_per_s = int(1 / sfs.FRAME_SECONDS)
    script: list[int | None] = [0] * frames_per_s + [2] * frames_per_s + [None] * 30 + [0] * frames_per_s + [None] * 40
    fake = _FakeRuntime(script)
    d = sfs.SortformerStreamDiarizer(latency_mode="low", nemo_speech_bin=Path("unused"))
    monkeypatch.setattr(d, "_create_backend", lambda: fake)
    await d.load()
    fake.samples = 0  # load() warms up with silence, then resets
    try:
        first = await d.diarize(np.zeros(SR * 2, dtype=np.float32).tobytes())
        labels = [s.speaker_label for s in first.segments]
        assert labels == ["Speaker_A", "Speaker_C"]
        assert first.embeddings == {}
        assert first.segments[0].start_seconds == pytest.approx(0.0)
        assert first.segments[1].start_seconds == pytest.approx(1.0, abs=0.09)
    finally:
        await d.unload()
    assert fake.closed


async def test_missing_runtime_error_is_actionable(tmp_path: Path) -> None:
    d = sfs.SortformerStreamDiarizer(nemo_speech_bin=tmp_path / "bin", gguf_path=tmp_path / "x.gguf")
    (tmp_path / "x.gguf").write_bytes(b"")
    with pytest.raises(RuntimeError) as e:
        await d.load()
    msg = str(e.value)
    assert "does not download executables" in msg
    assert sfs.RELEASE_ZIP_SHA256.upper() in msg
    assert "diarization.backend: pyannote" in msg
    await d.unload()


# ── Orchestrator label mapping ──────────────────────────────────────────────


class _ScriptedDiarizer:
    def __init__(self, results: list[list[SpeakerSegment]]) -> None:
        self.results = list(results)
        self.reset_calls = 0

    async def diarize(self, pcm_bytes: bytes, sample_rate: int = 16000) -> DiarizationResult:
        return DiarizationResult(segments=self.results.pop(0), embeddings={})

    def reset(self) -> None:
        self.reset_calls += 1


class _Transcriber:
    async def transcribe(self, pcm_bytes: bytes, sample_rate: int = 16000) -> list[TranscriptSegment]:
        n = len(pcm_bytes) // 4
        return [TranscriptSegment(text=f"words spoken for {n} samples here", start_seconds=0.0, end_seconds=1.0)]


class _ExplodingEmbedder:
    async def embed(self, *_: Any, **__: Any) -> Any:
        raise AssertionError("the embedding registry must be skipped for sortformer")


def _ctx(diarizer: Any, bus: EventBus) -> SimpleNamespace:
    return SimpleNamespace(
        bus=bus,
        config=Config(diarization={"backend": "sortformer"}),
        diarizer=diarizer,
        transcriber=_Transcriber(),
        embedder=_ExplodingEmbedder(),
        speaker_registry=SpeakerRegistry(),
        discord_rpc=None,
        turn_aggregator=None,
        collab_pipeline=None,
        metrics=None,
        recorder=None,
    )


def _seg(label: str, start: float, end: float) -> SpeakerSegment:
    return SpeakerSegment(speaker_label=label, start_seconds=start, end_seconds=end)


def _pcm(seconds: float) -> bytes:
    return np.full(int(SR * seconds), 0.1, dtype=np.float32).tobytes()


async def _utterances_and_errors(bus: EventBus, run: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    q = await bus.open_queue([Topics.TRANSCRIPT_UTTERANCE, Topics.ERROR])
    await run()
    utts, errs = [], []
    while not q.empty():
        ev = q.get_nowait()
        (utts if ev.topic == Topics.TRANSCRIPT_UTTERANCE else errs).append(ev.payload)
    return utts, errs


async def test_orchestrator_uses_sortformer_labels_and_skips_registry_matching() -> None:
    bus = EventBus()
    diar = _ScriptedDiarizer([[_seg("Speaker_A", 0.0, 1.5), _seg("Speaker_B", 1.6, 3.0)]])
    ctx = _ctx(diar, bus)
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    utts, errs = await _utterances_and_errors(bus, lambda: orch._process_chunk(_pcm(3.0)))
    assert [u["speaker_label"] for u in utts] == ["Speaker_A", "Speaker_B"]
    assert all(u["is_user"] is False and u["source"] == "loopback" for u in utts)
    assert errs == []
    # Dev console Speakers tab still lists them; rename applies.
    assert [r["stable_label"] for r in ctx.speaker_registry.snapshot()] == ["Speaker_A", "Speaker_B"]


async def test_merge_in_dev_console_redirects_future_sortformer_labels() -> None:
    bus = EventBus()
    diar = _ScriptedDiarizer([[_seg("Speaker_A", 0.0, 1.0), _seg("Speaker_B", 1.2, 2.2)], [_seg("Speaker_B", 0.0, 1.5)]])
    ctx = _ctx(diar, bus)
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    await orch._process_chunk(_pcm(2.5))
    ctx.speaker_registry.rename("Speaker_A", "Alice")
    ctx.speaker_registry.merge("Speaker_B", "Speaker_A")
    utts, _ = await _utterances_and_errors(bus, lambda: orch._process_chunk(_pcm(1.5)))
    assert [(u["speaker_label"], u["display_name"]) for u in utts] == [("Speaker_A", "Alice")]


async def test_speaker_cap_warning_fires_once() -> None:
    bus = EventBus()
    diar = _ScriptedDiarizer(
        [
            [_seg("Speaker_A", 0.0, 1.0), _seg("Speaker_B", 1.0, 2.0), _seg("Speaker_C", 2.0, 3.0)],
            [_seg("Speaker_D", 0.0, 1.0)],
            [_seg("Speaker_B", 0.0, 1.0), _seg("Speaker_D", 1.0, 2.0)],
        ]
    )
    orch = CaptureOrchestrator(_ctx(diar, bus))  # type: ignore[arg-type]
    _, errs1 = await _utterances_and_errors(bus, lambda: orch._process_chunk(_pcm(3.0)))
    assert errs1 == []
    _, errs2 = await _utterances_and_errors(bus, lambda: orch._process_chunk(_pcm(1.0)))
    assert len(errs2) == 1
    assert errs2[0]["source"] == "diarization"
    assert "diarization.backend: pyannote" in errs2[0]["message"]
    _, errs3 = await _utterances_and_errors(bus, lambda: orch._process_chunk(_pcm(2.0)))
    assert errs3 == []


async def test_bypass_chunk_uses_dominant_sortformer_label() -> None:
    bus = EventBus()
    diar = _ScriptedDiarizer(
        [
            [_seg("Speaker_A", 0.0, 0.3), _seg("Speaker_B", 0.3, 1.2)],
            [],  # no frames: inherit the most recent speaker
        ]
    )
    orch = CaptureOrchestrator(_ctx(diar, bus))  # type: ignore[arg-type]
    utts, _ = await _utterances_and_errors(bus, lambda: orch._process_bypass(_pcm(1.2)))
    assert [u["speaker_label"] for u in utts] == ["Speaker_B"]
    utts, _ = await _utterances_and_errors(bus, lambda: orch._process_bypass(_pcm(1.0)))
    assert [u["speaker_label"] for u in utts] == ["Speaker_B"]


# ── sophist doctor ──────────────────────────────────────────────────────────


def _capture_console(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    buf = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=buf, width=400, force_terminal=False, color_system=None))
    return buf


def test_doctor_prints_setup_steps_when_runtime_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = _capture_console(monkeypatch)
    gguf = tmp_path / "model.gguf"
    gguf.write_bytes(b"")
    cfg = DiarizationConfig(backend="sortformer", sortformer={"runtime_dir": str(tmp_path / "NeMoSpeech"), "gguf_path": str(gguf)})
    assert cli._doctor_sortformer(cfg) is False
    text = out.getvalue()
    assert "runtime not found" in text
    assert sfs.RELEASE_PAGE in text
    assert sfs.RELEASE_ZIP_SHA256.upper() in text
    assert "never downloads executables" in text
    assert str(tmp_path / "NeMoSpeech" / "bin" / sfs.C_ABI_DLL) in text
    assert "Sortformer model:" in text


def test_doctor_reports_unloadable_dll_and_missing_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = _capture_console(monkeypatch)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / sfs.C_ABI_DLL).write_bytes(b"not a dll")
    cfg = DiarizationConfig(
        backend="sortformer",
        sortformer={"runtime_dir": str(tmp_path), "gguf_path": str(tmp_path / "missing.gguf")},
    )
    assert cli._doctor_sortformer(cfg) is False
    text = out.getvalue()
    assert "present but does not load" in text
    assert "missing file" in text


def test_doctor_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = _capture_console(monkeypatch)
    monkeypatch.setattr(
        sfs, "probe_runtime", lambda runtime_dir: sfs.RuntimeProbe(tmp_path / sfs.C_ABI_DLL, True, True, "0.1.0")
    )
    gguf = tmp_path / "model.gguf"
    gguf.write_bytes(b"")
    cfg = DiarizationConfig(backend="sortformer", sortformer={"runtime_dir": str(tmp_path), "gguf_path": str(gguf)})
    assert cli._doctor_sortformer(cfg) is True
    assert "NeMo-Speech.cpp 0.1.0" in out.getvalue()

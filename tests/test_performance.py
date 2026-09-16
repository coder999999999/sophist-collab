from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

import pytest

from sophist.config import DiscordConfig, PerformanceConfig
from sophist.integrations.discord_rpc import DiscordRPCClient
from sophist.orchestrator import CaptureOrchestrator
from sophist.performance import THREADS_ENV, apply_process_limits, cpu_threads


def test_apply_process_limits_sets_threads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    class _Fn:
        def __init__(self, fn: Any) -> None:
            self.fn = fn

        def __call__(self, *a: Any) -> Any:
            return self.fn(*a)

    class _K32:
        GetCurrentProcess = _Fn(lambda: 1)
        SetPriorityClass = _Fn(lambda h, cls: calls.append(cls) or 1)

    import ctypes

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=_K32()), raising=False)
    monkeypatch.delenv(THREADS_ENV, raising=False)
    apply_process_limits(PerformanceConfig(priority="below_normal", cpu_threads=3))
    assert os.environ[THREADS_ENV] == "3" and cpu_threads() == 3
    assert os.environ["OMP_NUM_THREADS"] == "3"
    assert calls == [0x00004000]


def _rpc(history: list[list[Any]]) -> DiscordRPCClient:
    client = DiscordRPCClient(config=DiscordConfig(enabled=True), bus=SimpleNamespace())  # type: ignore[arg-type]
    client._speaking_history = history
    return client


def test_speakers_during_counts_only_real_overlap() -> None:
    rpc = _rpc([[90.0, 99.5, "alice"], [99.8, None, "bob"], [50.0, 60.0, "carol"]])
    assert set(rpc.speakers_during(100.0, 5.0)) == {"alice"}  # bob only 0.2 s
    assert set(rpc.speakers_during(100.0, 5.0, min_overlap_seconds=0.1)) == {"alice", "bob"}


def test_single_discord_speaker_routes_chunk_to_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = SimpleNamespace(is_active=lambda: True, speakers_during=lambda end, dur: ["alice"])
    orch = CaptureOrchestrator(SimpleNamespace(discord_rpc=rpc))  # type: ignore[arg-type]
    pcm = b"\x00" * (4 * 16000 * 3)
    assert orch._discord_single_speaker(pcm) is True
    rpc.speakers_during = lambda end, dur: ["alice", "bob"]
    assert orch._discord_single_speaker(pcm) is False
    rpc.is_active = lambda: False
    assert orch._discord_single_speaker(pcm) is False


def test_speaker_during_unknown_member_still_attributes() -> None:
    rpc = _rpc([[95.0, None, "12345678"]])
    rpc.members = {}
    member = rpc.speaker_during(100.0, 5.0)
    assert member is not None and member.user_id == "12345678"
    assert rpc.attribution_misses.get("unknown_member") == 1


def test_speaker_during_counts_no_event_miss() -> None:
    rpc = _rpc([])
    assert rpc.speaker_during(100.0, 5.0) is None
    assert rpc.attribution_misses.get("no_speaking_event_in_window") == 1

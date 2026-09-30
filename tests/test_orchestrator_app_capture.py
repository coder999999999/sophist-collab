"""CaptureOrchestrator: listening to one app, and the two fallbacks."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from sophist.capture.app_capture import AppCaptureError, AppCaptureUnsupported, AudioApp
from sophist.config import Config
from sophist.diarization.speaker_registry import SpeakerRegistry
from sophist.event_bus import Topics
from sophist.orchestrator import CaptureOrchestrator


class FakeSource:
    def __init__(self, start_result: Any = None, error: Exception | None = None) -> None:
        self.start = AsyncMock(return_value=start_result, side_effect=error)
        self.stop = AsyncMock()

    async def frames(self) -> AsyncIterator[Any]:
        return
        yield


class FakeVad:
    async def segment(self, frames: AsyncIterator[Any]) -> AsyncIterator[Any]:
        async for _ in frames:
            pass
        return
        yield


def _ctx(capture_app: Any) -> SimpleNamespace:
    return SimpleNamespace(
        config=Config(),
        bus=SimpleNamespace(publish=AsyncMock()),
        # _stream_loop asserts these exist; the fake frames are empty, so
        # neither is ever called.
        speaker_registry=SpeakerRegistry(),
        discord_rpc=None,
        collab_pipeline=None,
        synthesizer=None,
        turn_aggregator=None,
        diarizer=None,
        transcriber=SimpleNamespace(),
        capture_loopback=FakeSource(),
        capture_mic=None,
        capture_app=capture_app,
        vad_loopback=FakeVad(),
        vad_mic=None,
    )


def _published(ctx: SimpleNamespace, topic: str) -> list[dict[str, Any]]:
    return [c.args[1] for c in ctx.bus.publish.await_args_list if c.args[0] == topic]


async def test_app_replaces_loopback() -> None:
    ctx = _ctx(FakeSource(AudioApp(pid=7, exe="Discord.exe", active=True)))
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    await orch.start(None, None, app="Discord.exe")
    ctx.capture_app.start.assert_awaited_once_with("Discord.exe")
    ctx.capture_loopback.start.assert_not_awaited()
    state = _published(ctx, Topics.CAPTURE_STATE)[-1]
    assert state["app"] == "Discord.exe"
    assert state["device_name"] == "Discord"
    await orch.stop()
    ctx.capture_app.stop.assert_awaited()


async def test_no_app_uses_loopback() -> None:
    ctx = _ctx(FakeSource())
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    await orch.start(3, None)
    ctx.capture_loopback.start.assert_awaited_once_with(3)
    ctx.capture_app.start.assert_not_awaited()
    assert _published(ctx, Topics.CAPTURE_STATE)[-1]["app"] is None
    await orch.stop()


async def test_old_windows_falls_back_to_everything() -> None:
    ctx = _ctx(FakeSource(error=AppCaptureUnsupported("Listening to one app needs Windows 11.")))
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    await orch.start(None, None, app="Discord.exe")
    ctx.capture_loopback.start.assert_awaited_once_with(None)
    errors = _published(ctx, Topics.ERROR)
    assert any("Windows 11" in e["message"] and "everything you hear" in e["message"] for e in errors)
    assert _published(ctx, Topics.CAPTURE_STATE)[-1]["app"] is None
    await orch.stop()


async def test_missing_helper_falls_back_to_everything() -> None:
    ctx = _ctx(None)
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    await orch.start(None, None, app="Discord.exe")
    ctx.capture_loopback.start.assert_awaited_once_with(None)
    assert any("sophist-capture.exe" in e["message"] for e in _published(ctx, Topics.ERROR))
    await orch.stop()


async def test_app_not_running_fails_start() -> None:
    ctx = _ctx(FakeSource(error=AppCaptureError("Discord isn't running. Open it, or pick Everything you hear.")))
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="Discord isn't running"):
        await orch.start(None, None, app="Discord.exe")
    ctx.capture_loopback.start.assert_not_awaited()
    await orch.stop()


async def test_call_stream_ending_on_its_own_is_reported() -> None:
    ctx = _ctx(FakeSource(AudioApp(pid=7, exe="Discord.exe", active=True)))
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    await orch.start(None, None, app="Discord.exe")
    for _ in range(5):
        await asyncio.sleep(0)
    errors = _published(ctx, Topics.ERROR)
    assert any("stopped unexpectedly" in e["message"] for e in errors)
    await orch.stop()


async def test_stop_does_not_report_the_stream_ending() -> None:
    ctx = _ctx(None)
    ctx.capture_loopback = BlockingSource()
    orch = CaptureOrchestrator(ctx)  # type: ignore[arg-type]
    await orch.start(None, None)
    await orch.stop()
    assert not any("stopped unexpectedly" in e["message"] for e in _published(ctx, Topics.ERROR))


class BlockingSource(FakeSource):
    """Frames end only when stop() is called, like WasapiCapture."""

    def __init__(self) -> None:
        super().__init__()
        self._done = asyncio.Event()
        self.stop = AsyncMock(side_effect=self._done.set)

    async def frames(self) -> AsyncIterator[Any]:
        await self._done.wait()
        return
        yield

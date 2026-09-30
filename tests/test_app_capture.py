"""AppCapture: protocol parsing, conversion, and the subprocess lifecycle."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from sophist.capture.app_capture import (
    AppCapture,
    AppCaptureError,
    AppCaptureUnsupported,
    AppList,
    AudioApp,
    StreamFormat,
    _close_handle,
    _kill_with_parent,
    app_display_name,
    exit_message,
    parse_app_list,
    parse_header,
    pcm_to_mono_f32,
)

FAKE = Path(__file__).with_name("fake_capture_helper.py")
H16 = {"rate": 16000, "channels": 1, "format": "s16"}
DISCORD = {"supported": True, "build": 26200, "apps": [{"pid": 111, "exe": "Discord.exe", "active": True}]}


def test_parse_app_list_sorts_playing_first() -> None:
    raw = json.dumps({"supported": True, "build": 26200, "apps": [
        {"pid": 5, "exe": "chrome.exe", "active": False},
        {"pid": 9, "exe": "Discord.exe", "active": True},
    ]})
    apps = parse_app_list(raw)
    assert apps.supported is True
    assert [a.exe for a in apps.apps] == ["Discord.exe", "chrome.exe"]
    assert apps.apps[0].name == "Discord"


def test_find_is_case_insensitive_and_prefers_playing() -> None:
    apps = AppList(True, [
        AudioApp(pid=1, exe="Discord.exe", active=False),
        AudioApp(pid=2, exe="Discord.exe", active=True),
    ])
    found = apps.find("discord.EXE")
    assert found is not None and found.pid == 2
    assert apps.find("zoom.exe") is None


def test_display_name() -> None:
    assert app_display_name("Discord.exe") == "Discord"
    assert app_display_name("thing") == "thing"
    assert app_display_name(".exe") == ".exe"


def test_parse_header() -> None:
    fmt = parse_header(b'{"rate": 48000, "channels": 2, "format": "s16"}\n')
    assert fmt == StreamFormat(48000, 2)
    assert fmt.frame_bytes == 4


@pytest.mark.parametrize("line", [b"garbage\n", b"[]\n", b'{"rate": 0, "channels": 1, "format": "s16"}\n',
                                  b'{"rate": 16000, "channels": 1, "format": "f32"}\n'])
def test_bad_header_raises(line: bytes) -> None:
    with pytest.raises(AppCaptureError, match="unreadable header"):
        parse_header(line)


def test_pcm_mono_16k_passthrough() -> None:
    pcm = np.array([0, 16384, -32768], dtype="<i2").tobytes()
    out = pcm_to_mono_f32(pcm, StreamFormat(16000, 1), 16000)
    assert out.dtype == np.float32
    np.testing.assert_allclose(out, [0.0, 0.5, -1.0])


def test_pcm_stereo_48k_downmixes_and_resamples() -> None:
    frames = 960  # 20 ms at 48 kHz
    left = np.full(frames, 16384, dtype="<i2")
    right = np.zeros(frames, dtype="<i2")
    pcm = np.column_stack([left, right]).astype("<i2").tobytes()
    out = pcm_to_mono_f32(pcm, StreamFormat(48000, 2), 16000)
    assert len(out) == 320
    assert out.dtype == np.float32
    assert abs(float(np.median(out)) - 0.25) < 0.01


def test_exit_messages_are_actionable() -> None:
    assert "Windows 11" in exit_message(2, "Discord.exe", "")
    assert exit_message(3, "Discord.exe", "") == "Discord isn't running. Open it, or pick Everything you hear."
    assert "wouldn't let Sophist listen to Discord" in exit_message(4, "Discord.exe", "0x80070005")
    assert "exit 6" in exit_message(6, "Discord.exe", "boom")





def _capture(tmp_path: Path, captures: list[dict[str, Any]], listing: dict[str, Any] = DISCORD, **kw: Any) -> tuple[AppCapture, Path]:
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"list": listing, "captures": captures}))
    kw.setdefault("reconnect_s", 0.05)
    return AppCapture(helper=[sys.executable, str(FAKE), str(script)], **kw), script


async def _take(cap: AppCapture, n: int, limit_s: float = 10.0) -> list[Any]:
    got: list[Any] = []

    async def pull() -> None:
        async for f in cap.frames():
            got.append(f)
            if len(got) >= n:
                return

    await asyncio.wait_for(pull(), limit_s)
    return got


async def test_start_streams_16k_frames(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [{"header": H16, "chunks": 5, "hang": True}])
    app = await cap.start("discord.exe")
    assert app.exe == "Discord.exe" and app.pid == 111
    frames = await _take(cap, 5)
    assert all(f.sample_rate == 16000 and f.channels == 1 for f in frames)
    assert all(len(f.pcm) == 320 * 4 for f in frames)
    await cap.stop()


async def test_48k_stereo_is_converted(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [{"header": {"rate": 48000, "channels": 2, "format": "s16"}, "chunks": 3, "hang": True}])
    await cap.start("Discord.exe")
    frames = await _take(cap, 3)
    assert all(len(f.pcm) == 320 * 4 for f in frames)
    await cap.stop()


async def test_not_running_is_a_clear_error(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [], listing={"supported": True, "build": 26200, "apps": []})
    with pytest.raises(AppCaptureError, match="Discord isn't running"):
        await cap.start("Discord.exe")


async def test_old_windows_is_unsupported(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [], listing={**DISCORD, "supported": False})
    with pytest.raises(AppCaptureUnsupported, match="Windows 11"):
        await cap.start("Discord.exe")


async def test_helper_exit_before_header(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [{"header": None, "exit": 4, "stderr": "0x80070005"}])
    with pytest.raises(AppCaptureError, match="wouldn't let Sophist listen to Discord"):
        await cap.start("Discord.exe")


async def test_header_timeout(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [{"header": None, "hang": True}], header_timeout=0.5)
    with pytest.raises(AppCaptureError, match="didn't start"):
        await cap.start("Discord.exe")


async def test_reconnects_when_app_restarts(tmp_path: Path) -> None:
    cap, script = _capture(tmp_path, [
        {"header": H16, "chunks": 3, "exit": 0},
        {"header": H16, "chunks": 3, "hang": True},
    ])
    await cap.start("Discord.exe")
    frames = await _take(cap, 6)
    assert len(frames) == 6
    assert script.with_suffix(".pids").read_text().split() == ["111", "111"]
    await cap.stop()


async def test_stop_ends_frames(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [{"header": H16, "chunks": 1, "hang": True}])
    await cap.start("Discord.exe")
    await _take(cap, 1)

    async def drain() -> None:
        async for _ in cap.frames():
            pass

    drainer = asyncio.create_task(drain())
    await cap.stop()
    await asyncio.wait_for(drainer, 5)


def test_job_object_kills_helper_when_closed() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        job = _kill_with_parent(proc.pid)
        assert job is not None
        t0 = time.monotonic()
        _close_handle(job)
        # Kill-on-close ends it at once (Windows reports exit code 0), long
        # before its 60 s sleep; a surviving process would time out here.
        proc.wait(timeout=5)
        assert time.monotonic() - t0 < 2
    finally:
        if proc.poll() is None:
            proc.kill()


async def test_helper_that_cannot_launch_is_an_actionable_error(tmp_path: Path) -> None:
    cap = AppCapture(helper=[str(tmp_path / "missing" / "sophist-capture.exe")])
    with pytest.raises(AppCaptureError, match="couldn't run sophist-capture.exe"):
        await cap.list_apps()


async def test_reconnect_keeps_trying_when_the_helper_cannot_launch(tmp_path: Path) -> None:
    cap, _ = _capture(tmp_path, [
        {"header": H16, "chunks": 2, "exit": 0},
        {"header": H16, "chunks": 2, "hang": True},
    ])
    good = list(cap._helper)
    await cap.start("Discord.exe")
    await _take(cap, 2)
    # Antivirus holds the exe while Discord restarts: launches fail for a bit.
    cap._helper = [str(tmp_path / "missing" / "sophist-capture.exe")]
    await asyncio.sleep(0.3)
    cap._helper = good
    frames = await _take(cap, 2)
    assert len(frames) == 2
    await cap.stop()

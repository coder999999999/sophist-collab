"""AppCapture: protocol parsing, conversion, and the subprocess lifecycle."""

from __future__ import annotations

import json

import numpy as np
import pytest

from sophist.capture.app_capture import (
    AppCaptureError,
    AppList,
    AudioApp,
    StreamFormat,
    app_display_name,
    exit_message,
    parse_app_list,
    parse_header,
    pcm_to_mono_f32,
)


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

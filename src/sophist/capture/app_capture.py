"""Capture one app's audio through sophist-capture.exe.

Windows can loop back a single process tree's audio (build 20348+, every
Windows 11). The COM activation for that is async and fragile from Python,
so a small native helper does the capture and streams PCM on stdout.
Protocol: docs/superpowers/specs/2026-09-30-app-capture-design.md.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import structlog
from scipy.signal import resample_poly

logger = structlog.get_logger(__name__)

HELPER_PATH = Path(__file__).parent / "bin" / "sophist-capture.exe"

EXIT_TARGET_GONE = 0
EXIT_UNSUPPORTED = 2
EXIT_NO_PROCESS = 3
EXIT_REFUSED = 4


class AppCaptureError(RuntimeError):
    """Listening to one app failed. The message is written for the user."""


class AppCaptureUnsupported(AppCaptureError):
    """This Windows build can't capture a single app."""


@dataclass(frozen=True, slots=True)
class StreamFormat:
    rate: int
    channels: int

    @property
    def frame_bytes(self) -> int:
        return 2 * self.channels  # s16


@dataclass(frozen=True, slots=True)
class AudioApp:
    pid: int
    exe: str
    active: bool

    @property
    def name(self) -> str:
        return app_display_name(self.exe)


@dataclass(frozen=True, slots=True)
class AppList:
    supported: bool
    apps: list[AudioApp]

    def find(self, exe: str) -> AudioApp | None:
        """The app with this exe name, ignoring case. A playing one wins."""
        matches = [a for a in self.apps if a.exe.lower() == exe.lower()]
        matches.sort(key=lambda a: not a.active)
        return matches[0] if matches else None


def app_display_name(exe: str) -> str:
    stem = exe[:-4] if exe.lower().endswith(".exe") else exe
    return stem or exe


def parse_app_list(raw: str | bytes) -> AppList:
    data = json.loads(raw)
    apps = [
        AudioApp(pid=int(a["pid"]), exe=str(a["exe"]), active=bool(a["active"]))
        for a in data.get("apps", [])
    ]
    apps.sort(key=lambda a: (not a.active, a.exe.lower()))
    return AppList(supported=bool(data.get("supported")), apps=apps)


def parse_header(line: bytes) -> StreamFormat:
    try:
        data = json.loads(line)
        fmt = StreamFormat(rate=int(data["rate"]), channels=int(data["channels"]))
        if data.get("format") != "s16" or fmt.rate <= 0 or fmt.channels <= 0:
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise AppCaptureError(
            f"sophist-capture.exe sent an unreadable header: {line[:200]!r}"
        ) from None
    return fmt


def pcm_to_mono_f32(pcm: bytes, fmt: StreamFormat, target_rate: int) -> np.ndarray:
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    if fmt.channels > 1:
        samples = samples.reshape(-1, fmt.channels).mean(axis=1)
    if fmt.rate != target_rate:
        g = math.gcd(fmt.rate, target_rate)
        samples = resample_poly(samples, target_rate // g, fmt.rate // g)
    return np.asarray(samples, dtype=np.float32)


def exit_message(code: int, exe: str, stderr: str) -> str:
    name = app_display_name(exe)
    if code == EXIT_UNSUPPORTED:
        return "Listening to one app needs Windows 11 (or Windows 10 build 20348 or later)."
    if code in (EXIT_NO_PROCESS, EXIT_TARGET_GONE):
        return f"{name} isn't running. Open it, or pick Everything you hear."
    if code == EXIT_REFUSED:
        return f"Windows wouldn't let Sophist listen to {name}. {stderr}".strip()
    return f"sophist-capture.exe stopped (exit {code}). {stderr}".strip()

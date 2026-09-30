"""Capture one app's audio through sophist-capture.exe.

Windows can loop back a single process tree's audio (build 20348+, every
Windows 11). The COM activation for that is async and fragile from Python,
so a small native helper does the capture and streams PCM on stdout.
Protocol: docs/superpowers/specs/2026-09-30-app-capture-design.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import math
import subprocess
import time
from collections.abc import AsyncIterator, Sequence
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import structlog
from scipy.signal import resample_poly  # type: ignore[import-untyped]

from .base import AudioFrame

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


_CHUNK_S = 0.020

# Job Object plumbing: the helper joins a job that Windows kills when
# Sophist's handle to it closes, including when Sophist crashes.
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


class _IoCounters(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _kernel32() -> ctypes.WinDLL:
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.OpenProcess.restype = wintypes.HANDLE
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


def _kill_with_parent(pid: int) -> int | None:
    """Put `pid` in a kill-on-close Job Object. Returns the job handle, or
    None if Windows refused (the helper then only dies via stop())."""
    k = _kernel32()
    job = k.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _ExtendedLimits()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    proc = k.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
    ok = bool(proc) and bool(k.SetInformationJobObject(
        job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)
    )) and bool(k.AssignProcessToJobObject(job, proc))
    if proc:
        k.CloseHandle(proc)
    if not ok:
        logger.warning("app_capture.job_object_failed", error=ctypes.get_last_error())
        k.CloseHandle(job)
        return None
    return int(job)


def _close_handle(handle: int) -> None:
    _kernel32().CloseHandle(handle)


def helper_available() -> bool:
    return HELPER_PATH.is_file()


class AppCapture:
    """Frames from one app's audio, via sophist-capture.exe.

    Same frames() contract as WasapiCapture. If the app exits mid-call
    (Discord restarting), it looks the exe up again every `reconnect_s`
    seconds and carries on without ending the frame stream.
    """

    def __init__(
        self,
        sample_rate: int = 16000,
        helper: Sequence[str] | None = None,
        header_timeout: float = 5.0,
        reconnect_s: float = 2.0,
    ) -> None:
        self._sample_rate = sample_rate
        self._helper = list(helper) if helper is not None else [str(HELPER_PATH)]
        self._header_timeout = header_timeout
        self._reconnect_s = reconnect_s
        self._queue: asyncio.Queue[AudioFrame | None] | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._job: int | None = None
        self._task: asyncio.Task[None] | None = None
        self._exe = ""
        self._start_time = 0.0

    async def _exec(self, *args: str) -> asyncio.subprocess.Process:
        try:
            return await asyncio.create_subprocess_exec(
                *self._helper, *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except OSError as e:
            raise AppCaptureError(
                f"Windows couldn't run sophist-capture.exe ({e.strerror or e}). Check that your "
                "antivirus hasn't quarantined it, or reinstall Sophist."
            ) from e

    async def list_apps(self) -> AppList:
        proc = await self._exec("list")
        try:
            out, err = await asyncio.wait_for(proc.communicate(), 10)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise AppCaptureError("sophist-capture.exe took too long to list apps.") from None
        if proc.returncode != 0:
            raise AppCaptureError(
                f"Couldn't list apps: {err.decode(errors='replace').strip() or f'exit {proc.returncode}'}"
            )
        try:
            return parse_app_list(out)
        except (ValueError, KeyError, TypeError, AttributeError):
            raise AppCaptureError(f"sophist-capture.exe sent an unreadable app list: {out[:200]!r}") from None

    async def start(self, exe: str) -> AudioApp:
        if self._task is not None:
            raise RuntimeError("App capture already started. Call stop() first.")
        apps = await self.list_apps()
        if not apps.supported:
            raise AppCaptureUnsupported(exit_message(EXIT_UNSUPPORTED, exe, ""))
        app = apps.find(exe)
        if app is None:
            raise AppCaptureError(exit_message(EXIT_NO_PROCESS, exe, ""))
        self._exe = app.exe
        self._queue = asyncio.Queue(maxsize=4096)
        self._start_time = time.monotonic()
        fmt = await self._spawn(app.pid)
        self._task = asyncio.create_task(self._run(fmt))
        logger.info("app_capture.started", exe=app.exe, pid=app.pid, rate=fmt.rate, channels=fmt.channels)
        return app

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        logger.info("app_capture.stopped", exe=self._exe)

    async def frames(self) -> AsyncIterator[AudioFrame]:
        if self._queue is None:
            raise RuntimeError("Call start() before iterating frames().")
        queue = self._queue
        while (frame := await queue.get()) is not None:
            yield frame

    async def _spawn(self, pid: int) -> StreamFormat:
        proc = await self._exec("capture", "--pid", str(pid))
        self._proc = proc
        self._job = _kill_with_parent(proc.pid)
        assert proc.stdout is not None
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), self._header_timeout)
        except TimeoutError:
            await self._kill()
            raise AppCaptureError(
                f"sophist-capture.exe didn't start listening to {app_display_name(self._exe)} "
                f"within {self._header_timeout:g} s."
            ) from None
        if not line:
            code = await proc.wait()
            err = await self._stderr(proc)
            await self._kill()
            cls = AppCaptureUnsupported if code == EXIT_UNSUPPORTED else AppCaptureError
            raise cls(exit_message(code, self._exe, err))
        try:
            return parse_header(line)
        except AppCaptureError:
            await self._kill()
            raise

    async def _run(self, fmt: StreamFormat) -> None:
        queue = self._queue
        assert queue is not None
        try:
            while True:
                code, err = await self._pump(fmt)
                logger.info("app_capture.helper_exited", exe=self._exe, code=code, stderr=err)
                if code == EXIT_UNSUPPORTED:
                    return
                fmt = await self._reconnect()
        finally:
            await self._kill()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(None)

    async def _reconnect(self) -> StreamFormat:
        while True:
            await asyncio.sleep(self._reconnect_s)
            try:
                app = (await self.list_apps()).find(self._exe)
                if app is not None:
                    fmt = await self._spawn(app.pid)
                    logger.info("app_capture.reconnected", exe=self._exe, pid=app.pid)
                    return fmt
            except AppCaptureUnsupported:
                raise
            except AppCaptureError as e:
                logger.warning("app_capture.reconnect_failed", exe=self._exe, error=str(e))
            except Exception:
                # Keep trying: ending here would quietly end the call stream.
                logger.exception("app_capture.reconnect_error", exe=self._exe)

    async def _pump(self, fmt: StreamFormat) -> tuple[int, str]:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        chunk = max(1, int(fmt.rate * _CHUNK_S)) * fmt.frame_bytes
        while True:
            try:
                data = await proc.stdout.readexactly(chunk)
            except asyncio.IncompleteReadError as e:
                tail = e.partial[: len(e.partial) - len(e.partial) % fmt.frame_bytes]
                self._emit(tail, fmt)
                break
            self._emit(data, fmt)
        code = await proc.wait()
        err = await self._stderr(proc)
        await self._kill()
        return code, err

    def _emit(self, pcm: bytes, fmt: StreamFormat) -> None:
        if not pcm or self._queue is None:
            return
        samples = pcm_to_mono_f32(pcm, fmt, self._sample_rate)
        frame = AudioFrame(
            pcm=samples.tobytes(),
            sample_rate=self._sample_rate,
            channels=1,
            timestamp_seconds=time.monotonic() - self._start_time,
        )
        # Consumer can't keep up: drop, same as WasapiCapture.
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(frame)

    @staticmethod
    async def _stderr(proc: asyncio.subprocess.Process) -> str:
        if proc.stderr is None:
            return ""
        return (await proc.stderr.read()).decode(errors="replace").strip()

    async def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        job, self._job = self._job, None
        if job is not None:
            _close_handle(job)

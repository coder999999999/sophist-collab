"""The real sophist-capture.exe, run on this machine (Windows only).

These don't play or store any audio. The capture test targets the pytest
process itself, which plays nothing, so it only checks that the helper
keeps a real-time stream of silence flowing.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

HELPER = Path(__file__).resolve().parents[1] / "src" / "sophist" / "capture" / "bin" / "sophist-capture.exe"

pytestmark = pytest.mark.skipif(not HELPER.exists(), reason="helper not built")


def _run(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run([str(HELPER), *args], capture_output=True, timeout=20)


def test_list_prints_json() -> None:
    r = _run("list")
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert isinstance(data["supported"], bool)
    assert data["build"] > 0
    for app in data["apps"]:
        assert app["pid"] > 0
        assert app["exe"]
        assert isinstance(app["active"], bool)


def test_bad_args_exit_5() -> None:
    assert _run("nonsense").returncode == 5
    assert _run("capture", "--pid", "abc").returncode == 5


def test_missing_process_exit_3() -> None:
    supported = json.loads(_run("list").stdout)["supported"]
    r = _run("capture", "--pid", "4000000000")
    assert r.returncode == (3 if supported else 2)
    assert r.stderr.strip()


def test_silent_target_still_streams_real_time() -> None:
    if not json.loads(_run("list").stdout)["supported"]:
        pytest.skip("Windows build too old for per-app capture")
    proc = subprocess.Popen(
        [str(HELPER), "capture", "--pid", str(os.getpid())],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        if not line and proc.wait(timeout=10) == 4:
            # CI runners have no audio endpoint, so Windows refuses the
            # capture. That's the documented exit, not a helper bug.
            pytest.skip("Windows refused process-loopback here (no audio endpoint?)")
        header = json.loads(line)
        assert header["format"] == "s16"
        bytes_per_s = header["rate"] * header["channels"] * 2
        t0 = time.monotonic()
        got = 0
        while time.monotonic() - t0 < 1.5:
            got += len(proc.stdout.read1(65536))
        elapsed = time.monotonic() - t0
        # Silence padding keeps the stream within ~100 ms of real time.
        assert got >= bytes_per_s * (elapsed - 0.35)
    finally:
        proc.kill()
        proc.wait()

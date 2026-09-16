"""Process-level limits so Sophist doesn't slow down the rest of the PC.

Applied once at `sophist start`, before models load:

- Windows priority class (default BELOW_NORMAL).
- torch intra/inter-op thread counts.
- `SOPHIST_CPU_THREADS` for backends that build their own thread pools
  (ONNX Runtime sessions read it; see transcription/parakeet_onnx.py).
- OMP/MKL env caps for libraries that haven't initialised their pools yet.
"""

from __future__ import annotations

import ctypes
import os

import structlog

from .config import PerformanceConfig

logger = structlog.get_logger(__name__)

_PRIORITY_CLASS = {
    "normal": 0x00000020,        # NORMAL_PRIORITY_CLASS
    "below_normal": 0x00004000,  # BELOW_NORMAL_PRIORITY_CLASS
    "idle": 0x00000040,          # IDLE_PRIORITY_CLASS
}
THREADS_ENV = "SOPHIST_CPU_THREADS"


def cpu_threads(default: int = 4) -> int:
    try:
        return max(1, int(os.environ.get(THREADS_ENV, default)))
    except ValueError:
        return default


def apply_process_limits(cfg: PerformanceConfig) -> None:
    n = str(cfg.cpu_threads)
    os.environ[THREADS_ENV] = n
    for var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[var] = n
    # OpenMP workers sleep instead of spinning between parallel regions.
    os.environ.setdefault("OMP_WAIT_POLICY", "PASSIVE")

    try:
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        # HANDLEs are pointer-sized; without these prototypes ctypes passes
        # GetCurrentProcess()'s -1 as a 32-bit int and the call fails.
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetPriorityClass.restype = wintypes.BOOL
        ok = kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), _PRIORITY_CLASS[cfg.priority])
        if not ok:
            logger.warning("performance.priority_failed", priority=cfg.priority)
    except OSError as e:
        logger.warning("performance.priority_failed", priority=cfg.priority, error=str(e))

    try:
        import torch

        torch.set_num_threads(cfg.cpu_threads)
        try:
            torch.set_num_interop_threads(min(2, cfg.cpu_threads))
        except RuntimeError:
            pass  # already set once parallel work started; harmless
    except ImportError:
        pass
    logger.info("performance.applied", priority=cfg.priority, cpu_threads=cfg.cpu_threads)

"""Import pyannote.audio 4.x the way Sophist needs it.

Two things happen here, and every pyannote import in this package goes
through `import_pyannote()` so neither is forgotten:

1. **Telemetry off.** pyannote.audio 4.x ships OpenTelemetry usage metrics
   that are *on by default* and post pipeline/model init events plus the
   duration of every processed file to otel.pyannote.ai. Sophist is
   local-first, so we force `PYANNOTE_METRICS_ENABLED=false`. pyannote reads
   the variable on every call, so setting it here covers later calls too.

2. **No torchcodec / FFmpeg.** pyannote 4 decodes audio *files* with
   torchcodec, which on Windows needs FFmpeg 4-7 shared DLLs on PATH. When
   they are missing, pyannote only warns at import time and file decoding
   fails later. Sophist never hands pyannote a file: every call passes an
   in-memory `{"waveform": (1, T) float32 tensor, "sample_rate": 16000}`
   dict, which bypasses torchcodec entirely. So the warning is noise and we
   silence it. Do NOT start passing file paths to the pipeline; if you ever
   must, install FFmpeg 7 "shared" builds and put their `bin/` on PATH.
"""

from __future__ import annotations

import os
import warnings
from types import ModuleType

TELEMETRY_ENV = "PYANNOTE_METRICS_ENABLED"


def import_pyannote() -> ModuleType:
    """Return the `pyannote.audio` module with telemetry disabled.

    Raises RuntimeError with the fix when the package is missing or broken.
    """
    os.environ[TELEMETRY_ENV] = "false"
    # Targeted, process-wide filters (warnings.catch_warnings is not
    # thread-safe and pipeline calls run in executor threads).
    warnings.filterwarnings("ignore", message=r"\s*torchcodec is not installed correctly")
    # pyannote turns TF32 off for its own reproducibility and warns on every
    # pipeline call. Nothing for the user to act on.
    warnings.filterwarnings("ignore", message=r"\s*TensorFloat-32 \(TF32\) has been disabled")
    from .._torchcodec import guard_torchcodec

    guard_torchcodec()
    try:
        import pyannote.audio
    except ImportError as exc:
        raise RuntimeError(
            "pyannote.audio 4.x could not be imported. Run: uv sync\n"
            f"  Underlying error: {exc}"
        ) from exc
    version = str(getattr(pyannote.audio, "__version__", "0"))
    if not version.startswith("4."):
        raise RuntimeError(
            f"pyannote.audio {version} is installed but Sophist needs 4.x "
            "(pinned in pyproject.toml). Run: uv sync"
        )
    return pyannote.audio

"""Neutralize a torchcodec that cannot load on this machine.

torchcodec (pulled in by pyannote.audio 4 and probed by sentence-transformers)
needs FFmpeg 4-7 shared DLLs on Windows. Without them `import torchcodec`
raises RuntimeError, which sentence-transformers does not catch, so the notes
lookup source could not load at all. Sophist never decodes audio or video
files with it (audio reaches models as in-memory tensors), so when torchcodec
is broken we make it look absent: later imports raise ImportError, which both
libraries already handle.
"""

from __future__ import annotations

import sys

import structlog

logger = structlog.get_logger(__name__)


def guard_torchcodec() -> bool:
    """Return True when torchcodec is usable, False when it was disabled."""
    existing = sys.modules.get("torchcodec", ...)
    if existing is None:
        return False
    if existing is not ...:
        return True
    try:
        import torchcodec.decoders  # noqa: F401
    except ImportError:
        return False
    except Exception as exc:  # RuntimeError / OSError when FFmpeg DLLs are missing
        for name in [m for m in sys.modules if m == "torchcodec" or m.startswith("torchcodec.")]:
            del sys.modules[name]
        sys.modules["torchcodec"] = None  # type: ignore[assignment]
        logger.debug("torchcodec.disabled", reason=type(exc).__name__)
        return False
    return True

from __future__ import annotations

import builtins
import sys
from typing import Any

import pytest

from sophist import _torchcodec


def test_broken_torchcodec_becomes_import_error(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [m for m in sys.modules if m == "torchcodec" or m.startswith("torchcodec.")]:
        monkeypatch.delitem(sys.modules, name)
    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("torchcodec"):
            raise RuntimeError("Could not load libtorchcodec")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert _torchcodec.guard_torchcodec() is False
    monkeypatch.setattr(builtins, "__import__", real_import)
    with pytest.raises(ImportError):
        from torchcodec.decoders import AudioDecoder  # noqa: F401
    assert _torchcodec.guard_torchcodec() is False
    monkeypatch.delitem(sys.modules, "torchcodec")

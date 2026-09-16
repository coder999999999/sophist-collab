r"""Read environment variables the way a fresh terminal would see them.

`setx NAME value` writes HKCU\Environment but does not change the
environment of already-running processes, so a user who sets their API key
and then starts Sophist from the same terminal gets "key not set". Fall back
to the saved user (then machine) environment so setx works immediately.
"""

from __future__ import annotations

import os
import winreg

_SOURCES = (
    (winreg.HKEY_CURRENT_USER, r"Environment"),
    (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
)


def getenv_fresh(name: str) -> str:
    """Process env first, then the saved user/machine environment. '' if unset."""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    for hive, path in _SOURCES:
        try:
            with winreg.OpenKey(hive, path) as key:
                raw, _kind = winreg.QueryValueEx(key, name)
        except OSError:
            continue
        value = os.path.expandvars(str(raw)).strip()
        if value:
            return value
    return ""

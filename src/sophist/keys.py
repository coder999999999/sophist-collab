"""API keys: saved in Windows Credential Manager, or from the environment.

A key entered in Settings → Keys is stored as a generic credential named
`Sophist/<ENV_NAME>` (visible in Control Panel → Credential Manager →
Windows Credentials), encrypted for this Windows user by the OS. It never
touches config.yaml, settings.yaml or the logs.

Lookup order for every key: the saved credential, then (Hugging Face
only) diarization.hf_token in config.yaml, then the environment variable
of the same name (process env, then what `setx` saved). A key saved in the
app wins, so replacing it there always takes effect.

`sophist keys set <NAME>` saves one from the terminal: the only way in
before the first start, since a missing Hugging Face token stops startup
before the web UI is up.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import httpx

from ._winenv import getenv_fresh

if TYPE_CHECKING:
    from .config import Config

KeySource = Literal["saved", "config", "env"]

_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", _FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_CredReadW = _advapi32.CredReadW
_CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(_CREDENTIALW))]
_CredReadW.restype = wintypes.BOOL
_CredWriteW = _advapi32.CredWriteW
_CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
_CredWriteW.restype = wintypes.BOOL
_CredDeleteW = _advapi32.CredDeleteW
_CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
_CredDeleteW.restype = wintypes.BOOL
_CredFree = _advapi32.CredFree
_CredFree.argtypes = [ctypes.c_void_p]
_CredFree.restype = None


class KeyStoreError(OSError):
    """Credential Manager refused a read/write; the message says what to do."""


class CredentialStore:
    """Generic credentials under `<prefix><name>` for the current user.
    Tests pass their own prefix so they never touch the real keys."""

    def __init__(self, prefix: str = "Sophist/") -> None:
        self.prefix = prefix

    def _target(self, name: str) -> str:
        return f"{self.prefix}{name}"

    def read(self, name: str) -> str:
        ptr = ctypes.POINTER(_CREDENTIALW)()
        if not _CredReadW(self._target(name), _CRED_TYPE_GENERIC, 0, ctypes.byref(ptr)):
            err = ctypes.get_last_error()
            if err == _ERROR_NOT_FOUND:
                return ""
            raise KeyStoreError(err, f"Couldn't read {name} from Windows Credential Manager (error {err}).")
        try:
            cred = ptr.contents
            raw = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
            return raw.decode("utf-16-le").strip()
        finally:
            _CredFree(ptr)

    def write(self, name: str, value: str) -> None:
        blob = value.encode("utf-16-le")
        buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
        cred = _CREDENTIALW()
        cred.Type = _CRED_TYPE_GENERIC
        cred.TargetName = self._target(name)
        cred.Comment = "Sophist API key. Remove it here or in Sophist Settings → Keys."
        cred.CredentialBlobSize = len(blob)
        cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
        cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
        cred.UserName = "sophist"
        if not _CredWriteW(ctypes.byref(cred), 0):
            err = ctypes.get_last_error()
            raise KeyStoreError(
                err,
                f"Windows Credential Manager wouldn't save {name} (error {err}). "
                f'Set it with setx {name} "<key>" in PowerShell instead.',
            )

    def delete(self, name: str) -> bool:
        """True when a saved key was removed, False when there wasn't one."""
        if _CredDeleteW(self._target(name), _CRED_TYPE_GENERIC, 0):
            return True
        err = ctypes.get_last_error()
        if err == _ERROR_NOT_FOUND:
            return False
        raise KeyStoreError(err, f"Couldn't remove {name} from Windows Credential Manager (error {err}).")


DEFAULT_STORE = CredentialStore()


def resolve_key(
    name: str, store: CredentialStore = DEFAULT_STORE, *, config_value: str = ""
) -> tuple[str, KeySource | None]:
    """(value, where it came from). ('', None) when the key isn't set.
    `config_value`: a value from config.yaml, which ranks between the saved
    credential and the environment."""
    try:
        saved = store.read(name)
    except KeyStoreError:
        saved = ""  # fall through to the environment rather than fail a call
    if saved:
        return saved, "saved"
    if config_value.strip():
        return config_value.strip(), "config"
    env = getenv_fresh(name)
    return (env, "env") if env else ("", None)


def api_key(name: str) -> str:
    """The key to use for `name` right now, or '' when there isn't one."""
    return resolve_key(name)[0]


# ── Hugging Face token ─────────────────────────────────────────────────────

HF_TOKEN = "HF_TOKEN"
_HF_PLACEHOLDER = "YOUR_HUGGINGFACE_TOKEN"


def hf_config_value(cfg: Config) -> str:
    """diarization.hf_token as written in config.yaml ('' when unset or
    still the example placeholder)."""
    raw = cfg.hf_token_in_file.strip()
    return "" if raw == _HF_PLACEHOLDER else raw


def apply_hf_token(cfg: Config, store: CredentialStore = DEFAULT_STORE) -> KeySource | None:
    """Resolve the Hugging Face token once at startup and put it where the
    diarizer, the embedder and huggingface_hub downloads read it: the
    running config and HF_TOKEN in this process. Never written to a file."""
    import os

    value, source = resolve_key(HF_TOKEN, store, config_value=hf_config_value(cfg))
    cfg.diarization.hf_token = value
    if value:
        os.environ[HF_TOKEN] = value
    return source


def missing_key_hint(name: str, label: str) -> str:
    """One sentence for 'this provider has no key', pointing at the app."""
    return f"Add your {label} key in Settings → Keys (or set the {name} environment variable)."


# ── Which keys Sophist uses ────────────────────────────────────────────────


@dataclass(frozen=True)
class KeySpec:
    name: str  # env var name; also the Credential Manager target suffix
    label: str
    used_for: str
    url: str
    check_url: str
    check_method: Literal["GET", "POST"] = "GET"
    header: str = "Authorization"  # Bearer token unless another header is named
    # HTTP statuses that mean "this key is wrong" (not "something else broke").
    rejected: tuple[int, ...] = (401, 403)
    # Read once at startup (not per call), so a change needs a restart.
    restart: bool = False


def key_specs(cfg: Config) -> list[KeySpec]:
    from .collab.retrieval.web import BRAVE_KEY_ENV

    p = cfg.brain.providers
    return [
        KeySpec(
            name=p.openrouter.api_key_env,
            label="OpenRouter",
            used_for="Cloud models, including the Cloud presets.",
            url="https://openrouter.ai/keys",
            check_url=f"{p.openrouter.base_url.rstrip('/')}/key",
        ),
        KeySpec(
            name=p.openai.api_key_env,
            label="OpenAI",
            used_for="OpenAI models on a lane.",
            url="https://platform.openai.com/api-keys",
            check_url=f"{p.openai.base_url.rstrip('/')}/models",
        ),
        KeySpec(
            name=cfg.brain.jev.api_key_env,
            label="TypeSafe",
            used_for="The Jev gate in front of the fast lane.",
            url="https://typesafe.ai",
            check_url=cfg.brain.jev.endpoint,
            check_method="POST",
        ),
        KeySpec(
            name=HF_TOKEN,
            label="Hugging Face",
            used_for="Downloads the speaker-diarization models. Also accept the model terms on the pyannote pages (see config.example.yaml).",
            url="https://huggingface.co/settings/tokens",
            check_url="https://huggingface.co/api/whoami-v2",
            restart=True,
        ),
        KeySpec(
            name=BRAVE_KEY_ENV,
            label="Brave Search",
            used_for="Web look-ups. Without it, web search falls back to a DuckDuckGo scrape that often gets blocked.",
            url="https://brave.com/search/api/",
            check_url="https://api.search.brave.com/res/v1/web/search?q=sophist&count=1",
            header="X-Subscription-Token",
            rejected=(401, 403, 422),
        ),
    ]


def masked(value: str) -> str:
    """Enough to recognise a key without showing it."""
    return f"…{value[-4:]}" if len(value) > 8 else "…"


async def check_key(spec: KeySpec, value: str, client: httpx.AsyncClient) -> bool | None:
    """True: the service accepted the key. False: it rejected it.
    None: couldn't tell (offline, timeout, unexpected status)."""
    headers = {"Accept": "application/json"}
    if spec.header == "Authorization":
        headers["Authorization"] = f"Bearer {value}"
    else:
        headers[spec.header] = value
    try:
        if spec.check_method == "POST":
            resp = await client.post(spec.check_url, headers=headers, json={}, timeout=8.0)
        else:
            resp = await client.get(spec.check_url, headers=headers, timeout=8.0)
    except httpx.HTTPError:
        return None
    if resp.status_code in spec.rejected:
        return False
    if resp.status_code >= 500:
        return None
    if spec.check_method == "POST":
        # An empty request with a good key fails validation, not auth.
        return True
    return True if resp.is_success else None

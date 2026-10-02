"""Settings changed in the UI, kept across restarts.

`config/settings.yaml` sits next to `config/config.yaml` and is written
only by Sophist. `load_config` lays it over config.yaml, so a model or
consent choice made in the Settings panel survives a restart instead of
quietly reverting. Only these keys are ever written:

- brain.fast / brain.deep: {provider, model}
- brain.cloud_transcript_consent
- brain.jev.enabled
- collab.goal, collab.chattiness
- collab.sources, collab.notes_path, collab.lookup_budget_per_minute,
  collab.glossary (Settings → Lookups)
- collab.line_tags.level (Settings → Conversation)
- recording.enabled, recording.retention_days (Settings → Privacy)
- anything listed in settings_schema.SETTINGS (Settings → Advanced)

Delete the file to go back to config.yaml as written.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import structlog
import yaml

from .event_bus import EventBus, Topics

logger = structlog.get_logger(__name__)

SETTINGS_FILENAME = "settings.yaml"

_HEADER = (
    "# Written by Sophist when you change Settings in the app.\n"
    "# Values here override config.yaml. Delete this file to go back to\n"
    "# config.yaml as written.\n"
)


def settings_path_for(config_path: Path) -> Path:
    return config_path.with_name(SETTINGS_FILENAME)


def read_user_settings(path: Path) -> dict[str, Any]:
    """The saved overrides, or {} when there are none. A file that can't be
    parsed is an error: the user would otherwise lose their choices with no
    word about why."""
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    except yaml.YAMLError as e:
        raise ValueError(
            f"{path} isn't valid YAML ({e}). Fix it, or delete it to go back to config.yaml."
        ) from e
    if not isinstance(raw, dict):
        raise ValueError(f"{path} should be a YAML mapping. Delete it to go back to config.yaml.")
    return raw


def deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def flatten_keys(d: dict[str, Any], prefix: str = "") -> list[str]:
    keys: list[str] = []
    for k, v in d.items():
        name = f"{prefix}{k}"
        if isinstance(v, dict):
            keys.extend(flatten_keys(v, f"{name}."))
        else:
            keys.append(name)
    return keys


class UserSettingsFile:
    """Merges patches into settings.yaml. Writes are serialized and atomic
    (temp file + os.replace), so a crash mid-write leaves the old file."""

    def __init__(self, path: Path, bus: EventBus | None = None) -> None:
        self.path = path
        self._bus = bus
        self._lock = asyncio.Lock()

    async def save(self, patch: dict[str, Any]) -> bool:
        """False when the write failed. The change still applies for this
        session, so the failure is reported (log + `error` event), not raised."""
        async with self._lock:
            try:
                await asyncio.to_thread(self._write, patch)
                return True
            except OSError as e:
                message = (
                    f"Couldn't save settings to {self.path} ({e.strerror or e}). "
                    "The change works until Sophist restarts; check that the config folder is writable."
                )
                logger.error("user_settings.save_failed", path=str(self.path), error=str(e))
                if self._bus is not None:
                    await self._bus.publish(Topics.ERROR, {"source": "settings", "message": message})
                return False

    def saved_paths(self) -> set[str]:
        """Dotted paths currently overridden here."""
        try:
            return set(flatten_keys(read_user_settings(self.path)))
        except ValueError:
            return set()

    async def remove(self, paths: list[str]) -> bool:
        """Drop overrides so config.yaml applies again. False on a failed write."""
        async with self._lock:
            try:
                await asyncio.to_thread(self._remove, paths)
                return True
            except OSError as e:
                logger.error("user_settings.save_failed", path=str(self.path), error=str(e))
                return False

    def _remove(self, paths: list[str]) -> None:
        current = read_user_settings(self.path)
        for path in paths:
            *parents, leaf = path.split(".")
            chain = [current]
            for part in parents:
                nxt = chain[-1].get(part)
                if not isinstance(nxt, dict):
                    break
                chain.append(nxt)
            else:
                chain[-1].pop(leaf, None)
                # Prune the now-empty parents.
                for parent, part in zip(reversed(chain[:-1]), reversed(parents), strict=True):
                    if parent.get(part) == {}:
                        parent.pop(part)
        self._dump(current)
        logger.info("user_settings.removed", path=str(self.path), keys=paths)

    def _write(self, patch: dict[str, Any]) -> None:
        try:
            current = read_user_settings(self.path)
        except ValueError:
            # A broken file was already reported at startup; replace it.
            current = {}
        self._dump(deep_merge(current, patch))
        logger.info("user_settings.saved", path=str(self.path), keys=flatten_keys(patch))

    def _dump(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".yaml.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            f.write(_HEADER)
            yaml.safe_dump(data, f, sort_keys=True, allow_unicode=True)
        os.replace(tmp, self.path)

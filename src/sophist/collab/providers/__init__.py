"""LLM providers + per-lane brain settings.

- `ollama` (local, default) — collab/providers/ollama.py
- `openai`, `openrouter` (cloud, opt-in) — collab/providers/openai_compat.py

`BrainSettings` holds which provider + model each lane uses, the cloud
consent flag, and validation. It is the single place that enforces "no
transcript text goes to a cloud vendor without consent + a key".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import httpx
import structlog

from ...config import CLOUD_PROVIDERS, BrainConfig, DeepLaneConfig, FastLaneConfig, LaneConfig
from ...event_bus import EventBus, Topics
from .base import CallUsage, CompletionResult, LLMProvider, cost_for, parse_json_object
from .ollama import OllamaProvider
from .openai_compat import OpenAICompatProvider

logger = structlog.get_logger(__name__)

Lane = Literal["fast", "deep"]
LANES: tuple[Lane, ...] = ("fast", "deep")

CONSENT_REQUIRED_DETAIL = "Tick 'send transcript text to cloud models' first."


class SettingsError(ValueError):
    """A settings change that must be rejected. `str(e)` is one actionable
    sentence, returned verbatim as the 400 detail."""


@dataclass
class LaneSelection:
    provider: str
    model: str

    def to_payload(self) -> dict[str, str]:
        return {"provider": self.provider, "model": self.model}


def build_providers(
    cfg: BrainConfig,
    client: httpx.AsyncClient | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, LLMProvider]:
    p = cfg.providers
    return {
        "ollama": OllamaProvider(p.ollama, client=client, timeout_seconds=cfg.timeout_seconds),
        "openai": OpenAICompatProvider(
            "openai", p.openai, cfg.prices, client=client, timeout_seconds=cfg.timeout_seconds, env=env
        ),
        "openrouter": OpenAICompatProvider(
            "openrouter",
            p.openrouter,
            cfg.prices,
            client=client,
            timeout_seconds=cfg.timeout_seconds,
            env=env,
        ),
    }


class BrainSettings:
    def __init__(
        self,
        cfg: BrainConfig,
        providers: dict[str, LLMProvider],
        bus: EventBus | None = None,
    ) -> None:
        self._cfg = cfg
        self._providers = providers
        self._bus = bus
        self.selections: dict[Lane, LaneSelection] = {
            "fast": LaneSelection(cfg.fast.provider, cfg.fast.model),
            "deep": LaneSelection(cfg.deep.provider, cfg.deep.model),
        }
        self.cloud_transcript_consent = cfg.cloud_transcript_consent

    # ── Reads ──────────────────────────────────────────────────────────────

    @property
    def providers(self) -> dict[str, LLMProvider]:
        return self._providers

    def lane_config(self, lane: Lane) -> LaneConfig:
        return self._cfg.fast if lane == "fast" else self._cfg.deep

    def resolve(self, lane: Lane) -> tuple[LLMProvider, LaneSelection]:
        """Provider + selection for a lane. Raises SettingsError if the lane
        points at a cloud provider without consent (defence in depth — the
        update path and startup check should make this unreachable)."""
        sel = self.selections[lane]
        provider = self._providers[sel.provider]
        if provider.cloud and not self.cloud_transcript_consent:
            raise SettingsError(CONSENT_REQUIRED_DETAIL)
        return provider, sel

    def startup_errors(self) -> list[str]:
        """Loud, specific config problems that must stop `sophist start`."""
        errors: list[str] = []
        for lane in LANES:
            sel = self.selections[lane]
            provider = self._providers.get(sel.provider)
            if provider is None:
                errors.append(
                    f"brain.{lane}.provider is {sel.provider!r}; use one of: {', '.join(self._providers)}."
                )
                continue
            if not provider.cloud:
                continue
            if not self.cloud_transcript_consent:
                errors.append(
                    f"brain.{lane}.provider is {sel.provider!r} but brain.cloud_transcript_consent is false. "
                    f"That lane would send transcript text to {provider.label}. Set "
                    f"brain.cloud_transcript_consent: true in config/config.yaml to allow it, or set "
                    f"brain.{lane}.provider: ollama to stay local."
                )
            ok, reason = provider.availability()
            if not ok:
                env_name = getattr(getattr(provider, "_preset", None), "api_key_env", "the API key variable")
                errors.append(
                    f"brain.{lane}.provider is {sel.provider!r} but {env_name} is not set. Run "
                    f'setx {env_name} "<your key>" in PowerShell, open a new terminal, and start again '
                    f"(or set brain.{lane}.provider: ollama)."
                )
        return errors

    async def snapshot(self) -> dict[str, Any]:
        providers: list[dict[str, Any]] = []
        for pid, provider in self._providers.items():
            available, reason = provider.availability()
            models: list[str] = []
            try:
                models = await provider.list_models()
            except httpx.HTTPError as e:
                available = False
                endpoint = getattr(provider, "endpoint", "")
                reason = (
                    f"Ollama isn't reachable at {endpoint}. Start Ollama and reopen this menu."
                    if pid == "ollama"
                    else f"Could not list models: {e}"
                )
            providers.append(
                {
                    "id": pid,
                    "label": provider.label,
                    "cloud": provider.cloud,
                    "available": available,
                    "reason": reason,
                    "models": models,
                }
            )
        return {
            "fast": self.selections["fast"].to_payload(),
            "deep": self.selections["deep"].to_payload(),
            "cloud_transcript_consent": self.cloud_transcript_consent,
            "providers": providers,
        }

    # ── Writes ─────────────────────────────────────────────────────────────

    async def update(self, body: dict[str, Any]) -> dict[str, Any]:
        """Apply a partial settings change atomically, publish
        brain.settings_changed, return the new snapshot. Raises
        SettingsError (→ 400) without changing anything on rejection."""
        consent = self.cloud_transcript_consent
        if "cloud_transcript_consent" in body and body["cloud_transcript_consent"] is not None:
            if not isinstance(body["cloud_transcript_consent"], bool):
                raise SettingsError("cloud_transcript_consent must be true or false.")
            consent = body["cloud_transcript_consent"]

        new: dict[Lane, LaneSelection] = {
            lane: LaneSelection(self.selections[lane].provider, self.selections[lane].model)
            for lane in LANES
        }
        for lane in LANES:
            patch = body.get(lane)
            if patch is None:
                continue
            if not isinstance(patch, dict):
                raise SettingsError(f"{lane} must be an object like {{\"provider\": \"ollama\", \"model\": \"…\"}}.")
            provider_id = patch.get("provider", new[lane].provider)
            model = patch.get("model")
            if provider_id not in self._providers:
                raise SettingsError(
                    f"Unknown provider {provider_id!r} for the {lane} lane; use one of: {', '.join(self._providers)}."
                )
            if model is None:
                if provider_id != new[lane].provider:
                    raise SettingsError(f"Pick a model for the {lane} lane when changing its provider.")
                model = new[lane].model
            if not isinstance(model, str) or not model.strip():
                raise SettingsError(f"Pick a model for the {lane} lane.")
            new[lane] = LaneSelection(provider_id, model.strip())

        if not consent:
            for lane in LANES:
                if new[lane].provider not in CLOUD_PROVIDERS:
                    continue
                if isinstance(body.get(lane), dict):
                    # The user is choosing a cloud provider for this lane.
                    raise SettingsError(CONSENT_REQUIRED_DETAIL)
                # Withdrawing consent takes effect immediately: a lane left
                # on a cloud provider falls back to its local default.
                new[lane] = self._local_default(lane)

        for lane in LANES:
            sel = new[lane]
            provider = self._providers[sel.provider]
            if provider.cloud:
                ok, reason = provider.availability()
                if not ok:
                    raise SettingsError(reason or f"{provider.label} is not available.")
            elif sel != self.selections[lane]:
                await self._check_ollama_model(provider, sel.model)

        changed = consent != self.cloud_transcript_consent or any(
            new[lane] != self.selections[lane] for lane in LANES
        )
        self.cloud_transcript_consent = consent
        self.selections = new
        snap = await self.snapshot()
        if changed:
            logger.info(
                "brain.settings_changed",
                fast=new["fast"].to_payload(),
                deep=new["deep"].to_payload(),
                consent=consent,
            )
            if self._bus is not None:
                await self._bus.publish(Topics.BRAIN_SETTINGS_CHANGED, snap)
        return snap

    def _local_default(self, lane: Lane) -> LaneSelection:
        cfg = self.lane_config(lane)
        if cfg.provider == "ollama":
            return LaneSelection("ollama", cfg.model)
        # The built-in local default for this lane.
        default = FastLaneConfig() if lane == "fast" else DeepLaneConfig()
        return LaneSelection("ollama", default.model)

    async def _check_ollama_model(self, provider: LLMProvider, model: str) -> None:
        try:
            installed = await provider.list_models()
        except httpx.HTTPError:
            endpoint = getattr(provider, "endpoint", "")
            raise SettingsError(
                f"Ollama isn't reachable at {endpoint}; start Ollama and try again."
            ) from None
        if model not in installed:
            raise SettingsError(f"Model {model!r} isn't installed in Ollama; run: ollama pull {model}")


__all__ = [
    "CONSENT_REQUIRED_DETAIL",
    "LANES",
    "BrainSettings",
    "CallUsage",
    "CompletionResult",
    "LLMProvider",
    "Lane",
    "LaneSelection",
    "OllamaProvider",
    "OpenAICompatProvider",
    "SettingsError",
    "build_providers",
    "cost_for",
    "parse_json_object",
]

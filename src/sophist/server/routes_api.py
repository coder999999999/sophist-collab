"""REST API routes: persona, speakers, devices, capture control, state."""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..context import Context
from ..event_bus import Topics
from ..persona.presets import PRESETS

logger = structlog.get_logger(__name__)


class PersonaUpdate(BaseModel):
    text: str | None = None
    strict_mode: bool | None = None


class PersonaSave(BaseModel):
    name: str


class SpeakerRename(BaseModel):
    speaker_label: str
    display_name: str


class SpeakerMerge(BaseModel):
    # Folded into `dst_label`. Disappears from the registry.
    src_label: str
    # Survives the merge. Absorbs src's observation count.
    dst_label: str


class CaptureStart(BaseModel):
    # Deprecated alias for loopback_device_index. Older frontends sent this
    # as the sole field; the handler promotes it forward.
    device_index: int | None = None
    loopback_device_index: int | None = None
    mic_device_index: int | None = None


class FollowupRequest(BaseModel):
    fallacy_name: str
    quote: str


class DiscordModeUpdate(BaseModel):
    mode: str  # "auto" | "on" | "off"


class DiscordBotJoin(BaseModel):
    channel_id: int | None = None


class DiscordBotPostToggle(BaseModel):
    enabled: bool


class CaptureSourceUpdate(BaseModel):
    source: str  # "wasapi" | "bot"


class AnalyzeRequest(BaseModel):
    utterance_id: str
    speaker_label: str
    display_name: str = ""
    text: str
    timestamp: str = ""  # ISO format; server falls back to "now" if missing


def build_api_router(ctx: Context) -> APIRouter:
    router = APIRouter()

    @router.get("/state")
    async def state() -> dict:
        active = ctx.persona.active
        return {
            "persona": {
                "text": active.text,
                "strict_mode": active.strict_mode,
            },
            "version": "0.1.0",
        }

    @router.get("/persona")
    async def get_persona() -> dict:
        a = ctx.persona.active
        return {
            "text": a.text,
            "strict_mode": a.strict_mode,
            "history": [
                {"name": h.name, "text": h.text, "strict_mode": h.strict_mode}
                for h in ctx.persona.history
            ],
            "presets": [
                {"name": p.name, "description": p.description, "text": p.text}
                for p in PRESETS
            ],
        }

    @router.put("/persona")
    async def update_persona(update: PersonaUpdate) -> dict:
        snap = ctx.persona.update_active(text=update.text, strict_mode=update.strict_mode)
        await ctx.bus.publish(
            Topics.PERSONA_CHANGED,
            {"text": snap.text, "strict_mode": snap.strict_mode},
        )
        return {"text": snap.text, "strict_mode": snap.strict_mode}

    @router.post("/persona/save")
    async def save_persona(save: PersonaSave) -> dict:
        snap = ctx.persona.save(save.name)
        return {"name": snap.name, "saved_at": snap.updated_at.isoformat()}

    @router.post("/persona/load/{name}")
    async def load_persona(name: str) -> dict:
        snap = ctx.persona.load(name)
        if snap is None:
            raise HTTPException(404, f"No saved persona named {name!r}")
        await ctx.bus.publish(
            Topics.PERSONA_CHANGED,
            {"text": snap.text, "strict_mode": snap.strict_mode},
        )
        return {"text": snap.text, "strict_mode": snap.strict_mode}

    @router.post("/speakers/rename")
    async def rename_speaker(req: SpeakerRename) -> dict:
        if ctx.speaker_registry is not None:
            ctx.speaker_registry.rename(req.speaker_label, req.display_name)
        await ctx.bus.publish(
            Topics.SPEAKER_RENAMED,
            {"speaker_label": req.speaker_label, "display_name": req.display_name},
        )
        return {"ok": True}

    @router.get("/speakers")
    async def list_speakers() -> dict:
        """Current speaker registry state for the dev console."""
        if ctx.speaker_registry is None:
            return {"speakers": []}
        return {"speakers": ctx.speaker_registry.snapshot()}

    @router.post("/speakers/merge")
    async def merge_speakers(req: SpeakerMerge) -> dict:
        """Fold a low-confidence speaker into another. Used by the dev
        console Speakers tab when the user identifies two Speaker_X labels
        as the same real person."""
        if ctx.speaker_registry is None:
            raise HTTPException(503, "Speaker registry not initialized")
        try:
            result = ctx.speaker_registry.merge(req.src_label, req.dst_label)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        await ctx.bus.publish(Topics.SPEAKER_MERGED, result)
        return {"ok": True, **result}

    @router.get("/devices")
    async def list_devices() -> dict:
        devices: list[dict[str, Any]] = []
        if ctx.capture_loopback is not None:
            try:
                for d in await ctx.capture_loopback.list_devices():
                    devices.append({
                        "index": d.index,
                        "name": d.name,
                        "is_loopback": True,
                        "is_default": d.is_default,
                        "sample_rate": d.sample_rate,
                        "channels": d.channels,
                    })
            except RuntimeError as e:
                # Loopback enumeration is the primary path — surface this hard.
                raise HTTPException(500, str(e)) from e
        if ctx.capture_mic is not None:
            try:
                for d in await ctx.capture_mic.list_devices():
                    devices.append({
                        "index": d.index,
                        "name": d.name,
                        "is_loopback": False,
                        "is_default": d.is_default,
                        "sample_rate": d.sample_rate,
                        "channels": d.channels,
                    })
            except RuntimeError as e:
                # Mic is optional — don't fail the whole call. Frontend just
                # won't show any mic options if enumeration breaks.
                logger.warning("api.mic_enum_failed", error=str(e))
        return {"devices": devices}

    @router.post("/capture/start")
    async def start_capture(body: CaptureStart) -> dict:
        # Dispatches by ctx.capture_source. When the user picks "bot"
        # mode (via /api/capture/source or `/sophist start`), this
        # endpoint requires the bot to be in a voice channel already and
        # starts the bot-mode orchestrator instead of WASAPI.
        if ctx.capture_source == "bot":
            if ctx.discord_bot is None:
                raise HTTPException(
                    400,
                    "Bot mode requires discord_bot.enabled=true in config.yaml.",
                )
            if not ctx.discord_bot.in_voice:
                raise HTTPException(
                    400,
                    "Bot is not in a voice channel. Run /sophist join in Discord "
                    "first or POST to /api/discord_bot/join.",
                )
            try:
                await ctx.discord_bot.start_recording_session()
            except RuntimeError as e:
                raise HTTPException(400, str(e)) from e
            return {"ok": True, "source": "bot"}

        if ctx.orchestrator is None:
            raise HTTPException(500, "Pipeline not initialized.")
        loopback_idx = body.loopback_device_index
        if loopback_idx is None and body.device_index is not None:
            loopback_idx = body.device_index
        try:
            await ctx.orchestrator.start(
                loopback_device_index=loopback_idx,
                mic_device_index=body.mic_device_index,
            )
        except RuntimeError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True, "source": "wasapi"}

    @router.post("/capture/stop")
    async def stop_capture() -> dict:
        if ctx.capture_source == "bot":
            if ctx.discord_bot is not None:
                await ctx.discord_bot.stop_recording_session()
            return {"ok": True}
        if ctx.orchestrator is None:
            raise HTTPException(500, "Pipeline not initialized.")
        await ctx.orchestrator.stop()
        return {"ok": True}

    @router.post("/capture/source")
    async def set_capture_source(body: CaptureSourceUpdate) -> dict:
        """Switch between WASAPI and bot capture modes. Capture must be
        stopped first — 400 otherwise."""
        if body.source not in ("wasapi", "bot"):
            raise HTTPException(400, "source must be 'wasapi' or 'bot'")
        if body.source == "bot" and ctx.discord_bot is None:
            raise HTTPException(
                400,
                "Bot mode requires discord_bot.enabled=true in config.yaml.",
            )
        # Reject switching while a capture is mid-flight.
        wasapi_running = (
            ctx.orchestrator is not None
            and any(not t.done() for t in getattr(ctx.orchestrator, "_tasks", []))
        )
        bot_recording = (
            ctx.discord_bot is not None and ctx.discord_bot.recording
        )
        if wasapi_running or bot_recording:
            raise HTTPException(
                400,
                "Stop capture before switching source. POST /api/capture/stop.",
            )
        ctx.capture_source = body.source  # type: ignore[assignment]
        logger.info("api.capture_source_set", source=body.source)
        return {"ok": True, "source": body.source}

    @router.get("/config")
    async def get_config() -> dict:
        """Active config with secrets masked. Read-only for the dev console."""
        return _serialize_config_masked(ctx.config.model_dump())

    @router.get("/logs")
    async def get_logs(limit: int = 500) -> dict:
        """Snapshot of the in-memory log ring buffer for the dev console."""
        if ctx.log_buffer is None:
            return {"entries": []}
        return {"entries": ctx.log_buffer.snapshot(limit=limit)}

    @router.get("/llm/calls")
    async def list_llm_calls(limit: int = 50) -> dict:
        """Recent LLM calls (without full prompts) for the dev console list view."""
        if ctx.llm_log is None:
            return {"calls": []}
        return {"calls": ctx.llm_log.list_recent(limit=limit)}

    @router.get("/llm/calls/{utterance_id}")
    async def get_llm_call(utterance_id: str) -> dict:
        """Full prompts + response for the dev console's modal."""
        if ctx.llm_log is None:
            raise HTTPException(404, "LLM log not initialized")
        entry = ctx.llm_log.get(utterance_id)
        if entry is None:
            raise HTTPException(404, f"No LLM call recorded for {utterance_id!r}")
        return entry

    @router.post("/analyze")
    async def force_analyze(req: AnalyzeRequest) -> dict:
        """User-initiated analysis for a card that didn't get one naturally.

        Bypasses the cool-down + rate limit (it's a deliberate click), but
        still respects the concurrency cap so spammy clicks can't blow past
        Ollama's timeout window. Returns 503 when the LLM is at capacity
        so the frontend can surface a 'try again' tooltip.
        """
        if ctx.pipeline is None:
            raise HTTPException(503, "Analysis pipeline not initialized")
        # Pre-check the concurrency cap so we can return 503 cleanly. There's
        # a small race here (another in-flight call may finish before we
        # actually fire), but worst case the pipeline emits a skip event
        # and the UI clears its shimmer — same as natural overload.
        if ctx.pipeline._inflight_llm >= ctx.pipeline.config.max_concurrent_llm_calls:
            raise HTTPException(503, "LLM is at capacity — retry in a moment")

        # Reconstruct an Utterance. The UUID has to round-trip cleanly so
        # the resulting analysis.result event attaches to the right card.
        from uuid import UUID
        from datetime import datetime
        try:
            uid = UUID(req.utterance_id)
        except ValueError as e:
            raise HTTPException(400, f"Invalid utterance_id: {e}") from e
        try:
            ts = datetime.fromisoformat(req.timestamp) if req.timestamp else datetime.utcnow()
        except ValueError:
            ts = datetime.utcnow()

        from ..analysis.types import Utterance
        utterance = Utterance(
            id=uid,
            speaker_label=req.speaker_label,
            display_name=req.display_name,
            text=req.text,
            timestamp=ts,
        )
        await ctx.pipeline.handle_utterance(utterance, force=True)
        return {"ok": True}

    @router.post("/followup")
    async def followup(req: FollowupRequest) -> dict:
        """Generate a short rebuttal question for a flagged fallacy.

        Used by the 'try angle' button on fallacy tags — turns Sophist from
        a passive observer into something the user can actually wield."""
        if ctx.pipeline is None or ctx.pipeline.llm is None:
            raise HTTPException(503, "LLM not initialized")
        question = await ctx.pipeline.llm.generate_followup(
            fallacy_name=req.fallacy_name,
            quote=req.quote,
            persona=ctx.persona.active,
        )
        if not question:
            raise HTTPException(502, "LLM did not return a question")
        return {"question": question}

    @router.get("/discord/state")
    async def discord_state() -> dict:
        """Current Discord RPC state for the frontend toggle + dev console."""
        if ctx.discord_rpc is None:
            return {
                "enabled": False,
                "connected": False,
                "mode": "off",
                "is_active": False,
                "channel_id": None,
                "channel_name": None,
                "members": [],
            }
        return ctx.discord_rpc.snapshot()

    @router.post("/discord/mode")
    async def set_discord_mode(req: DiscordModeUpdate) -> dict:
        """User-driven mode switch from the top-bar pill."""
        if ctx.discord_rpc is None:
            raise HTTPException(503, "Discord RPC not initialized (set discord.enabled in config)")
        if req.mode not in ("auto", "on", "off"):
            raise HTTPException(400, "mode must be one of: auto, on, off")
        ctx.discord_rpc.set_mode(req.mode)  # type: ignore[arg-type]
        await ctx.bus.publish(Topics.DISCORD_STATE, ctx.discord_rpc.snapshot())
        return {"ok": True, "mode": req.mode}

    @router.get("/metrics")
    async def get_metrics() -> dict:
        """Current stage metrics snapshot for the dev console Pipeline tab."""
        if ctx.metrics is None:
            return {"stages": {}}
        return {"stages": ctx.metrics.snapshot()}

    # ── Discord bot integration (server-side) ───────────────────────────────

    @router.get("/discord_bot/state")
    async def discord_bot_state() -> dict:
        """Snapshot of the bot's gateway/voice/recording state for the
        frontend Bot pill and the dev console Bot tab."""
        if ctx.discord_bot is None:
            return {
                "enabled": False,
                "connected": False,
                "in_voice": False,
                "voice_channel_id": None,
                "voice_channel_name": None,
                "recording": False,
                "post_results": False,
                "results_channel_id": 0,
                "members": [],
            }
        return ctx.discord_bot.snapshot()

    @router.post("/discord_bot/join")
    async def discord_bot_join(req: DiscordBotJoin) -> dict:
        if ctx.discord_bot is None:
            raise HTTPException(503, "Bot not initialized (discord_bot.enabled=false)")
        if req.channel_id is None:
            raise HTTPException(400, "channel_id is required from the web UI path")
        try:
            await ctx.discord_bot.join_voice(req.channel_id)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:
            raise HTTPException(502, f"Voice connect failed: {e}") from e
        return {"ok": True, **ctx.discord_bot.snapshot()}

    @router.post("/discord_bot/leave")
    async def discord_bot_leave() -> dict:
        if ctx.discord_bot is None:
            raise HTTPException(503, "Bot not initialized (discord_bot.enabled=false)")
        await ctx.discord_bot.leave_voice()
        return {"ok": True}

    @router.post("/discord_bot/start")
    async def discord_bot_start() -> dict:
        """Start the bot-mode capture pipeline. Switches capture source
        to 'bot' if it wasn't already."""
        if ctx.discord_bot is None:
            raise HTTPException(503, "Bot not initialized (discord_bot.enabled=false)")
        if not ctx.discord_bot.in_voice:
            raise HTTPException(
                400,
                "Bot is not in a voice channel. POST /api/discord_bot/join first.",
            )
        ctx.capture_source = "bot"
        try:
            await ctx.discord_bot.start_recording_session()
        except RuntimeError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True, **ctx.discord_bot.snapshot()}

    @router.post("/discord_bot/stop")
    async def discord_bot_stop() -> dict:
        if ctx.discord_bot is None:
            raise HTTPException(503, "Bot not initialized (discord_bot.enabled=false)")
        await ctx.discord_bot.stop_recording_session()
        return {"ok": True}

    @router.post("/discord_bot/post_results")
    async def discord_bot_post_results(req: DiscordBotPostToggle) -> dict:
        if ctx.discord_bot is None:
            raise HTTPException(503, "Bot not initialized (discord_bot.enabled=false)")
        effective = ctx.discord_bot.set_post_results(req.enabled)
        if req.enabled and not effective:
            raise HTTPException(
                400,
                "Set discord_bot.results_text_channel_id in config first.",
            )
        return {"ok": True, "enabled": effective}

    return router


# Fields whose values are masked when surfaced to the dev console.
# `token` covers the Discord bot token (discord_bot.token) — anyone with
# it can control the bot, so never let it slip into /api/config.
_MASKED_KEYS = frozenset(
    {"hf_token", "auth_token", "api_key", "password", "token", "client_secret"}
)


def _serialize_config_masked(obj: Any) -> Any:
    """Recursively walk the config dict, masking sensitive values."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k in _MASKED_KEYS and isinstance(v, str) and v:
                # Show enough prefix to confirm it's the right secret without leaking it.
                out[k] = v[:3] + "*" * max(0, len(v) - 3) if len(v) > 3 else "***"
            else:
                out[k] = _serialize_config_masked(v)
        return out
    if isinstance(obj, list):
        return [_serialize_config_masked(v) for v in obj]
    return obj

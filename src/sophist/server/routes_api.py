"""REST API routes: speakers, devices, capture control, Discord, state.

The sidekick brain endpoints (/api/collab/*, /api/brain/*) implement the
frozen contract in docs/sidekick-contract.md.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
import structlog
from fastapi import APIRouter, Body, HTTPException, Response
from pydantic import BaseModel, Field

from ..capture.app_capture import EXIT_UNSUPPORTED, AppCaptureError, exit_message
from ..config import Config, load_config, masked_config_dump
from ..context import Context
from ..event_bus import Topics
from ..keys import (
    DEFAULT_STORE,
    HF_TOKEN,
    CredentialStore,
    KeySpec,
    KeyStoreError,
    check_key,
    hf_config_value,
    key_specs,
    masked,
    resolve_key,
)
from ..recording import forget_sessions, session_dirs, sessions_summary
from ..settings_schema import (
    BY_PATH,
    SettingsSchemaError,
    as_tree,
    describe,
    get_value,
    set_value,
    validate_changes,
)

logger = structlog.get_logger(__name__)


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
    # Exe name of the one app to listen to (e.g. "Discord.exe"); null =
    # everything the output device plays.
    app: str | None = None


class DiscordModeUpdate(BaseModel):
    mode: str  # "auto" | "on" | "off"


class DiscordBotJoin(BaseModel):
    channel_id: int | None = None


class DiscordBotPostToggle(BaseModel):
    enabled: bool


class CaptureSourceUpdate(BaseModel):
    source: str  # "wasapi" | "bot"


class CollabGoalUpdate(BaseModel):
    # Any subset. `mode_override: null` clears the override (auto mode);
    # omitting the key leaves it alone.
    text: str | None = None
    mode_override: str | None = None
    chattiness: str | None = None
    # Same null-vs-omitted rule as mode_override.
    tone_override: str | None = None


class PrivacyUpdate(BaseModel):
    recording_enabled: bool | None = None
    # 0 keeps sessions forever; ten years is plenty of "forever".
    retention_days: int | None = Field(default=None, ge=0, le=3650)


class SettingsPatch(BaseModel):
    # {path: value} to change, and paths to reset to config.yaml. Separate
    # so null can be a real value (e.g. max_speakers: null = no cap).
    set: dict[str, Any] = Field(default_factory=dict)
    reset: list[str] = Field(default_factory=list)


class KeyUpdate(BaseModel):
    value: str


class BrainAct(BaseModel):
    action: Literal["lookup", "fact_check", "respond", "explain", "catch_up", "followup"]
    anchor_utterance_id: str | None = None
    text: str | None = None
    # followup only: the card the question is about.
    play_id: str | None = None


class PlayFeedback(BaseModel):
    play_id: str
    vote: Literal["up", "down", "pin", "dismiss"]


def build_api_router(
    ctx: Context,
    *,
    key_store: CredentialStore = DEFAULT_STORE,
    key_client: httpx.AsyncClient | None = None,
) -> APIRouter:
    """`key_store` / `key_client`: tests pass a throwaway Credential Manager
    prefix and a mocked HTTP client for the key checks."""
    router = APIRouter()

    def _pipeline() -> Any:
        if ctx.collab_pipeline is None:
            raise HTTPException(503, "Collab pipeline not initialized")
        return ctx.collab_pipeline

    @router.get("/state")
    async def state() -> dict:
        p = ctx.collab_pipeline
        if p is not None:
            collab_block = p.goal.to_payload()
            topic = p.topic
            topics = p.topics
            capture = p.capture_state
        else:
            collab_block = {
                "text": ctx.config.collab.goal,
                "mode_override": None,
                "chattiness": ctx.config.collab.chattiness,
                "tone_override": None,
            }
            topic = None
            topics = []
            capture = {"state": "stopped"}
        return {
            "collab": collab_block,
            "topic": topic,
            "topics": topics,
            "capture": capture,
            "version": "0.1.0",
        }

    # ── Collab brain (sidekick v3, docs/sidekick-contract.md) ──────────────

    @router.get("/collab/goal")
    async def get_collab_goal() -> dict:
        return _pipeline().goal.to_payload()  # type: ignore[no-any-return]

    @router.put("/collab/goal")
    async def put_collab_goal(update: CollabGoalUpdate) -> dict:
        from ..collab.goal import _UNSET, GoalError

        p = _pipeline()
        mode_override = update.mode_override if "mode_override" in update.model_fields_set else _UNSET
        tone_override = update.tone_override if "tone_override" in update.model_fields_set else _UNSET
        try:
            new = await p.goal_store.update(
                text=update.text,
                mode_override=mode_override,
                chattiness=update.chattiness,
                tone_override=tone_override,
            )
        except GoalError as e:
            raise HTTPException(400, str(e)) from e
        return new.to_payload()  # type: ignore[no-any-return]

    @router.get("/collab/topic")
    async def get_collab_topic() -> dict:
        return _pipeline().topic or {}  # type: ignore[no-any-return]

    @router.get("/collab/topics")
    async def get_collab_topics() -> dict:
        return {"topics": _pipeline().topics}

    @router.get("/collab/plays")
    async def get_collab_plays(limit: int = 50) -> dict:
        return {"plays": _pipeline().plays(max(0, min(limit, 500)))}

    @router.get("/collab/utterances")
    async def get_collab_utterances(limit: int = 300) -> dict:
        return {"utterances": _pipeline().utterances(max(0, min(limit, 1000)))}

    @router.get("/collab/wrap")
    async def get_collab_wrap() -> dict:
        return _pipeline().wrap_payload or {}  # type: ignore[no-any-return]

    @router.get("/collab/prizes")
    async def get_collab_prizes() -> dict:
        return _pipeline().prizes_payload  # type: ignore[no-any-return]

    @router.post("/brain/act", status_code=202)
    async def brain_act(body: BrainAct) -> dict:
        p = _pipeline()
        if body.action == "followup":
            if not body.play_id or not (body.text or "").strip():
                raise HTTPException(400, "Open a card and type a question first.")
        # catch_up, and respond with nothing tapped (chime in on the topic), need no line.
        elif body.action not in ("catch_up", "respond") and not body.anchor_utterance_id and not (body.text or "").strip():
            raise HTTPException(400, "Tap a line or select some text first.")
        request_id = p.act(body.action, body.anchor_utterance_id, body.text, play_id=body.play_id)
        return {"request_id": request_id}

    @router.post("/collab/feedback", status_code=204)
    async def collab_feedback(body: PlayFeedback) -> Response:
        """WP9: append the vote (+ a snapshot of the play) to the current
        session's feedback.jsonl. No-op when not recording."""
        p = ctx.collab_pipeline
        play = p.state.find_play(body.play_id) if p is not None else None
        if ctx.recorder is not None:
            ctx.recorder.append_feedback(
                {
                    "play_id": body.play_id,
                    "vote": body.vote,
                    "ts": datetime.now(UTC).isoformat(),
                    "play": play,
                }
            )
        return Response(status_code=204)

    # ── Brain providers + ledger (sidekick v3) ─────────────────────────────

    @router.get("/brain/settings")
    async def get_brain_settings() -> dict:
        return await _pipeline().settings.snapshot()  # type: ignore[no-any-return]

    @router.put("/brain/settings")
    async def put_brain_settings(body: dict[str, Any] = Body(...)) -> dict:
        from ..collab.providers import SettingsError

        try:
            return await _pipeline().settings.update(body)  # type: ignore[no-any-return]
        except SettingsError as e:
            raise HTTPException(400, str(e)) from e

    # ── All settings (Settings → Advanced), generated from the config models ─
    # `pending`: settings changed this session that apply at the next start.
    # The running app keeps its values; the UI shows the saved one plus a
    # "restart needed" marker.

    pending: dict[str, Any] = {}

    def _persist() -> Any:
        return getattr(ctx.collab_pipeline, "persist", None)

    def _schema() -> dict[str, Any]:
        persist = _persist()
        saved = persist.saved_paths() if persist is not None else set()
        out = describe(ctx.config, saved=saved, pending=pending)
        out["saved_to"] = str(persist.path) if persist is not None else None
        return out

    def _apply(path: str, value: Any) -> None:
        if BY_PATH[path].live:
            set_value(ctx.config, path, value)
        elif value == get_value(ctx.config, path):
            pending.pop(path, None)
        else:
            pending[path] = value

    @router.get("/settings/schema")
    async def get_settings_schema() -> dict[str, Any]:
        return _schema()

    @router.patch("/settings")
    async def patch_settings(body: SettingsPatch) -> dict[str, Any]:
        try:
            values = validate_changes(ctx.config, body.set)
        except SettingsSchemaError as e:
            raise HTTPException(400, str(e)) from e
        bad = [p for p in body.reset if p not in BY_PATH]
        if bad:
            raise HTTPException(400, f"{bad[0]} can't be changed from Settings.")
        persist = _persist()
        if values:
            for path, value in values.items():
                _apply(path, value)
            if persist is not None:
                await persist.save(as_tree(values))
            logger.info("settings.changed", keys=sorted(values))
        if body.reset:
            if persist is not None:
                await persist.remove(body.reset)
            # What applies without the override: config.yaml (as saved now).
            fallback = load_config(ctx.config.config_path) if ctx.config.config_path else Config()
            for path in body.reset:
                _apply(path, get_value(fallback, path))
            logger.info("settings.reset", keys=sorted(body.reset))
        return _schema()

    # ── Lookups (Settings → Lookups) ───────────────────────────────────────

    @router.get("/collab/lookups")
    async def get_lookups() -> dict[str, Any]:
        return _pipeline().lookups.snapshot()  # type: ignore[no-any-return]

    @router.put("/collab/lookups")
    async def put_lookups(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        from ..collab.lookups import LookupSettingsError

        try:
            return await _pipeline().lookups.update(body)  # type: ignore[no-any-return]
        except LookupSettingsError as e:
            raise HTTPException(400, str(e)) from e

    # ── Line tags (Settings → Conversation) ────────────────────────────────

    @router.get("/collab/line_tags")
    async def get_line_tags() -> dict[str, Any]:
        from ..collab.line_tags import disabled_snapshot

        tagger = _pipeline().line_tags
        return tagger.snapshot() if tagger is not None else disabled_snapshot()

    @router.put("/collab/line_tags")
    async def put_line_tags(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        from ..collab.line_tags import LineTagsError

        tagger = _pipeline().line_tags
        if tagger is None:
            raise HTTPException(
                409,
                "Line tags are switched off (collab.line_tags.enabled is false). "
                "Turn them on in Settings → Advanced, then restart Sophist.",
            )
        if "level" not in body:
            raise HTTPException(400, "Send {\"level\": \"off\" | \"fun\" | \"all\"}.")
        try:
            return await tagger.set_level(body["level"])  # type: ignore[no-any-return]
        except LineTagsError as e:
            raise HTTPException(400, str(e)) from e

    # ── Privacy (Settings → Privacy) ───────────────────────────────────────

    def _sessions_root() -> Path:
        return Path(ctx.config.recording.dir).resolve()

    def _privacy() -> dict[str, Any]:
        rec = ctx.config.recording
        current = ctx.recorder.current_dir if ctx.recorder is not None else None
        return {
            "recording_enabled": rec.enabled,
            "retention_days": rec.retention_days,
            "dir": str(_sessions_root()),
            "sessions": sessions_summary(_sessions_root()),
            "recording_now": current is not None,
        }

    @router.get("/privacy")
    async def get_privacy() -> dict[str, Any]:
        return _privacy()

    @router.put("/privacy")
    async def put_privacy(body: PrivacyUpdate) -> dict[str, Any]:
        rec = ctx.config.recording
        saved: dict[str, Any] = {}
        if body.retention_days is not None and body.retention_days != rec.retention_days:
            rec.retention_days = body.retention_days
            saved["retention_days"] = body.retention_days
        if body.recording_enabled is not None and body.recording_enabled != rec.enabled:
            if ctx.recorder is not None:
                await ctx.recorder.set_enabled(body.recording_enabled)
            else:
                rec.enabled = body.recording_enabled
            saved["enabled"] = body.recording_enabled
        persist = getattr(ctx.collab_pipeline, "persist", None)
        if saved and persist is not None:
            await persist.save({"recording": saved})
        return _privacy()

    @router.post("/privacy/forget")
    async def forget_transcripts() -> dict[str, Any]:
        """Delete every saved session except the one being written now."""
        root = _sessions_root()
        current = ctx.recorder.current_dir if ctx.recorder is not None else None
        found = [p for p in session_dirs(root) if current is None or p.resolve() != current.resolve()]
        deleted = forget_sessions(root, keep=current)
        return {
            "deleted": len(deleted),
            "failed": len(found) - len(deleted),
            "kept_current": current is not None,
            **_privacy(),
        }

    @router.post("/privacy/open-folder", status_code=204)
    async def open_sessions_folder() -> Response:
        root = _sessions_root()
        root.mkdir(parents=True, exist_ok=True)
        os.startfile(root)  # noqa: S606 — opens File Explorer on this PC
        return Response(status_code=204)

    # ── API keys (Settings → Keys) ─────────────────────────────────────────
    # Values are write-only: responses carry the source and the last four
    # characters, never the key.

    def _spec(name: str) -> KeySpec:
        for spec in key_specs(ctx.config):
            if spec.name == name:
                return spec
        raise HTTPException(404, f"Sophist doesn't use a key called {name}.")

    def _key_entry(spec: KeySpec) -> dict[str, Any]:
        config_value = hf_config_value(ctx.config) if spec.name == HF_TOKEN else ""
        value, source = resolve_key(spec.name, key_store, config_value=config_value)
        return {
            "name": spec.name,
            "label": spec.label,
            "used_for": spec.used_for,
            "url": spec.url,
            "source": source,
            "hint": masked(value) if value else None,
            "restart": spec.restart,
        }

    async def _keys_changed() -> None:
        # Provider availability depends on keys; push a fresh snapshot so
        # the Models section and the cloud chip update without a reload.
        if ctx.collab_pipeline is not None:
            snap = await ctx.collab_pipeline.settings.snapshot()
            await ctx.bus.publish(Topics.BRAIN_SETTINGS_CHANGED, snap)

    @router.get("/keys")
    async def list_keys() -> dict[str, Any]:
        return {"keys": [_key_entry(s) for s in key_specs(ctx.config)]}

    @router.put("/keys/{name}")
    async def put_key(name: str, body: KeyUpdate) -> dict[str, Any]:
        spec = _spec(name)
        value = body.value.strip()
        if not value or len(value) > 512 or any(c.isspace() for c in value):
            raise HTTPException(400, "Paste the whole key, with no spaces or line breaks.")
        if key_client is None:
            async with httpx.AsyncClient() as client:
                verified = await check_key(spec, value, client)
        else:
            verified = await check_key(spec, value, key_client)
        if verified is False:
            raise HTTPException(
                400, f"{spec.label} didn't accept this key. Check you copied all of it, or make a new one at {spec.url}."
            )
        try:
            key_store.write(spec.name, value)
        except KeyStoreError as e:
            raise HTTPException(500, str(e.strerror)) from e
        logger.info("keys.saved", name=spec.name, verified=verified)
        await _keys_changed()
        return {**_key_entry(spec), "verified": verified}

    @router.delete("/keys/{name}")
    async def delete_key(name: str) -> dict[str, Any]:
        spec = _spec(name)
        try:
            removed = key_store.delete(spec.name)
        except KeyStoreError as e:
            raise HTTPException(500, str(e.strerror)) from e
        if removed:
            logger.info("keys.removed", name=spec.name)
            await _keys_changed()
        return _key_entry(spec)

    @router.get("/brain/ledger")
    async def get_brain_ledger(recent: int = 50) -> dict:
        p = _pipeline()
        return p.ledger.snapshot(p.settings, recent=max(0, min(recent, 500)))  # type: ignore[no-any-return]

    @router.get("/brain/gate")
    async def get_brain_gate(limit: int = 50) -> dict:
        """Recent `brain.gate` traces, oldest first (dev console Gate tab)."""
        return {"decisions": _pipeline().gate_log(max(0, min(limit, 100)))}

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

    @router.get("/capture/apps")
    async def list_capture_apps() -> dict[str, Any]:
        """Apps with an audio session right now, for the "Call audio" picker."""
        if ctx.capture_app is None:
            return {"supported": False, "reason": "sophist-capture.exe is missing.", "apps": []}
        try:
            found = await ctx.capture_app.list_apps()
        except AppCaptureError as e:
            logger.warning("api.app_list_failed", error=str(e))
            return {"supported": False, "reason": str(e), "apps": []}
        return {
            "supported": found.supported,
            "reason": None if found.supported else exit_message(EXIT_UNSUPPORTED, "", ""),
            "apps": [
                {"exe": a.exe, "name": a.name, "pid": a.pid, "active": a.active}
                for a in found.apps
            ],
        }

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
                app=body.app,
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
        return masked_config_dump(ctx.config)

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

    @router.get("/discord/state")
    async def discord_state() -> dict:
        """Current Discord RPC state for the frontend toggle + dev console."""
        if ctx.discord_rpc is None:
            return {
                "enabled": False,
                "connected": False,
                "connecting": False,
                "last_error": None,
                "mode": "off",
                "is_active": False,
                "channel_id": None,
                "channel_name": None,
                "members": [],
            }
        return ctx.discord_rpc.snapshot()

    @router.post("/discord/connect")
    async def discord_connect() -> dict:
        """(Re)try the Discord RPC connection. Returns immediately; progress
        and the result arrive as discord.state events (connecting, connected,
        last_error). Discord shows its Authorize dialog if needed."""
        if ctx.discord_rpc is None:
            raise HTTPException(
                503, "Discord integration is off. Set discord.enabled: true in config/config.yaml and restart."
            )
        if not ctx.discord_rpc.connected:
            asyncio.create_task(ctx.discord_rpc.start())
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

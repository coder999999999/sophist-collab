"""Bot-mode capture orchestrator. Sibling of `CaptureOrchestrator`.

When `ctx.capture_source == "bot"`, this class owns the audio → analysis
flow instead of the WASAPI orchestrator. The key shape differences:

- Audio source: per-user PCM queues populated by `AudioRouter`, not
  WASAPI loopback frames.
- Speaker identity: known per stream (Discord user_id). No pyannote
  diarization, no embedding registry consultation, no centroid math.
- Concurrency: N parallel per-user streams. Each gets its own VAD
  instance and processing task. The shared GPU semaphore still caps
  total transcribe concurrency (same as WASAPI mode).
- `Utterance.source` field reuses "loopback" — the analysis pipeline
  treats `source` opaquely downstream of capture, and adding a "bot"
  literal forces touching `Utterance` + tests with zero behavioral payoff.

When a user joins the voice channel mid-session, a new processing task is
spawned for them. When they leave (VOICE_STATE_DELETE), their task is
cancelled cleanly.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import TYPE_CHECKING

import structlog

from ...analysis.types import Utterance
from ...capture.vad import VadChunk, VadSegmenter
from ...event_bus import Topics

if TYPE_CHECKING:
    from ...context import Context
    from .audio_router import AudioRouter

logger = structlog.get_logger(__name__)

# Shared GPU pressure cap — matches CaptureOrchestrator's
# _MAX_CONCURRENT_CHUNKS = 2. With diarization skipped in bot mode the
# 4090 has headroom, but transcribe is still the bottleneck and we don't
# want to flood Whisper's worker queue.
_MAX_CONCURRENT_CHUNKS = 2


class BotCaptureOrchestrator:
    """Per-user audio → analysis pipeline for bot mode.

    Lifecycle: build once at startup. `start(router, members_provider)` is
    called when the user kicks off recording (via /sophist start or
    POST /api/discord_bot/start). `stop()` halts processing but leaves the
    router intact — the bot client tears that down at the voice level.
    """

    def __init__(self, ctx: "Context") -> None:
        self._ctx = ctx
        self._router: AudioRouter | None = None
        self._members: Mapping[int, str] | None = None
        self._self_user_id: int = 0
        self._mic_display_name: str = ctx.config.capture.mic_display_name
        self._per_user_tasks: dict[int, asyncio.Task[None]] = {}
        self._sem: asyncio.Semaphore | None = None
        self._running: bool = False

    async def start(
        self,
        router: "AudioRouter",
        members_provider: Mapping[int, str],
    ) -> None:
        """Begin processing per-user audio from the router.

        `members_provider` is a live dict-like mapping user_id → display
        name owned by `DiscordBotClient`. We read it at utterance-construction
        time so display-name changes (member nickname updates fired via
        `on_voice_state_update`) land on subsequent utterances without us
        having to subscribe to per-member events here.
        """
        if self._running:
            logger.info("bot_orchestrator.restarting")
            await self.stop()

        ctx = self._ctx
        if ctx.transcriber is None:
            raise RuntimeError(
                "Transcriber not initialized. Bot mode still needs the "
                "shared faster-whisper instance — make sure cli.py loaded it."
            )

        self._router = router
        self._members = members_provider
        self._self_user_id = ctx.config.discord_bot.self_user_id
        self._sem = asyncio.Semaphore(_MAX_CONCURRENT_CHUNKS)

        # Drain any open turns from a prior session.
        if ctx.turn_aggregator is not None:
            await ctx.turn_aggregator.stop()

        # Start the collab brain.
        if ctx.collab_pipeline is not None:
            await ctx.collab_pipeline.start()
        # v1 synthesizer guard — noop in v2 but kept for safety.
        if ctx.synthesizer is not None:
            await ctx.synthesizer.start()

        # Spawn processing tasks for every user already known to the
        # router. Late joiners are picked up via ensure_user_task().
        self._running = True
        for user_id in router.known_users:
            self.ensure_user_task(user_id)

        await ctx.bus.publish(
            Topics.CAPTURE_STATE,
            {
                "state": "listening",
                "device_name": "Discord Bot",
                "loopback_device_name": "",
                "mic_device_name": "",
                "mic_enabled": False,
                "source": "bot",
            },
        )
        logger.info(
            "bot_orchestrator.started",
            initial_users=len(self._per_user_tasks),
            self_user_id=self._self_user_id,
        )

    async def stop(self) -> None:
        """Cancel all per-user tasks. The router itself isn't touched —
        the bot client manages its lifecycle (recording start/stop)."""
        ctx = self._ctx
        self._running = False
        if ctx.collab_pipeline is not None:
            await ctx.collab_pipeline.stop()
        if ctx.synthesizer is not None:
            await ctx.synthesizer.stop()
        if ctx.turn_aggregator is not None:
            await ctx.turn_aggregator.stop()
        tasks = list(self._per_user_tasks.values())
        self._per_user_tasks.clear()
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await ctx.bus.publish(
            Topics.CAPTURE_STATE,
            {"state": "stopped", "device_name": ""},
        )
        logger.info("bot_orchestrator.stopped")

    # ── Per-user task management ────────────────────────────────────────────

    def ensure_user_task(self, user_id: int) -> None:
        """Start a processing task for `user_id` if one isn't running.

        Called when a user starts speaking for the first time in the
        session (via `DiscordBotClient.on_voice_state_update`) or when the
        bot joins a channel with existing members.
        """
        if not self._running or self._router is None:
            return
        if user_id in self._per_user_tasks and not self._per_user_tasks[user_id].done():
            return
        task = asyncio.create_task(self._user_loop(user_id), name=f"bot_user_{user_id}")
        self._per_user_tasks[user_id] = task
        task.add_done_callback(lambda t, uid=user_id: self._on_user_task_done(uid, t))
        logger.info("bot_orchestrator.user_task_spawned", user_id=user_id)

    def release_user(self, user_id: int) -> None:
        """Cancel a user's processing task and remove them from the router."""
        task = self._per_user_tasks.pop(user_id, None)
        if task is not None and not task.done():
            task.cancel()
        if self._router is not None:
            self._router.remove_user(user_id)

    def _on_user_task_done(self, user_id: int, task: asyncio.Task[None]) -> None:
        self._per_user_tasks.pop(user_id, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None and not isinstance(exc, asyncio.CancelledError):
            logger.exception(
                "bot_orchestrator.user_task_crashed",
                user_id=user_id,
                exc_info=exc,
            )

    # ── Inner processing loop ───────────────────────────────────────────────

    async def _user_loop(self, user_id: int) -> None:
        """Per-user audio → utterance loop. One per Discord user.

        Each user gets their own silero VAD instance — silero's
        `model.reset_states()` between chunks would corrupt other users'
        state if shared. Builds the VAD lazily so unused users don't
        cost RAM.
        """
        ctx = self._ctx
        assert self._router is not None
        assert self._sem is not None
        assert ctx.transcriber is not None

        cfg = ctx.config.transcription
        vad = VadSegmenter(
            silence_threshold_seconds=cfg.vad_silence_seconds,
            min_chunk_seconds=cfg.min_chunk_seconds,
            min_bypass_seconds=cfg.min_bypass_seconds,
        )
        # silero load is sync ~100ms — do it in a thread to avoid blocking.
        await asyncio.get_running_loop().run_in_executor(None, vad.load)
        logger.info("bot_orchestrator.vad_loaded", user_id=user_id)

        try:
            async for chunk in vad.segment(self._router.frames(user_id)):
                task = asyncio.create_task(
                    self._process_chunk(user_id, chunk),
                    name=f"bot_chunk_{user_id}",
                )
                # Fire-and-forget — same pattern as CaptureOrchestrator
                # uses for in-flight chunk processing.
                task.add_done_callback(self._log_chunk_exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("bot_orchestrator.user_loop_error", user_id=user_id)

    @staticmethod
    def _log_chunk_exc(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.exception(
                "bot_orchestrator.chunk_task_crashed",
                exc_info=exc,
            )

    async def _process_chunk(self, user_id: int, chunk: VadChunk) -> None:
        """Transcribe one chunk and publish an utterance.

        No diarize. No speaker_registry. Discord supplies ground-truth
        identity per stream, so the speaker label is a direct function
        of user_id.
        """
        ctx = self._ctx
        assert self._sem is not None
        assert ctx.transcriber is not None

        import time
        sample_rate = 16000
        # Chunk PCM is already 16k mono float32 (AudioRouter resampled it).
        duration_s = len(chunk.pcm) / (sample_rate * 4)

        async with self._sem:
            t_trans = time.monotonic()
            try:
                transcript_segments = await ctx.transcriber.transcribe(chunk.pcm)
            except Exception:
                logger.exception(
                    "bot_orchestrator.transcribe_error",
                    user_id=user_id,
                )
                return
            if ctx.metrics is not None:
                ctx.metrics.stage("transcribe").record(time.monotonic() - t_trans)

        text = " ".join(s.text.strip() for s in transcript_segments).strip()
        # Filter trivial transcriptions — same threshold as WASAPI path.
        if len(text) < 10:
            return

        display = self._resolve_display(user_id)
        # `Discord_{user_id}` matches the label format used by the RPC
        # integration so /api/speakers/rename works consistently across
        # bot and RPC modes (same registry key namespace).
        stable_label = f"Discord_{user_id}"

        # Reuse "loopback" — the downstream pipeline treats this opaquely
        # for display routing, and adding a "bot" literal forces touching
        # Utterance + a wave of tests with zero behavioral payoff.
        utterance = Utterance(
            speaker_label=stable_label,
            display_name=display,
            text=text,
            duration_seconds=duration_s,
            source="loopback",
        )

        await ctx.bus.publish(
            Topics.TRANSCRIPT_UTTERANCE,
            {
                "id": str(utterance.id),
                "speaker_label": utterance.speaker_label,
                "display_name": utterance.display_name,
                "text": utterance.text,
                "timestamp": utterance.timestamp.isoformat(),
                "source": utterance.source,
            },
        )

        if ctx.turn_aggregator is not None:
            await ctx.turn_aggregator.add(utterance)

    def _resolve_display(self, user_id: int) -> str:
        """Apply the self-user-id override before the member-cache lookup.

        If the user is the local operator (`self_user_id`), use the
        configured mic display name ("You" by default) so they're labeled
        consistently with WASAPI mic-mode capture. Otherwise fall back to
        the live member-cache name.
        """
        if self._self_user_id and user_id == self._self_user_id:
            return self._mic_display_name
        members = self._members
        if members is not None:
            name = members.get(user_id)
            if name:
                return name
        return f"Discord {user_id}"

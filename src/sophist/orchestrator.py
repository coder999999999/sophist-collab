"""Capture-to-analysis pipeline orchestrator."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Literal

import numpy as np
import structlog

from .analysis.types import Utterance
from .capture.app_capture import AppCaptureUnsupported
from .capture.vad import VadChunk, VadSegmenter
from .diarization.base import SpeakerSegment
from .diarization.factory import uses_stable_labels
from .diarization.speaker_registry import USER_LABEL
from .diarization.unnamed_voices import UnnamedVoices
from .event_bus import Topics
from .integrations.discord_rpc import discord_speaker_label
from .transcription.partials import PartialGate, PartialStreamer

if TYPE_CHECKING:
    from .capture.base import FrameSource
    from .context import Context

logger = structlog.get_logger(__name__)

# Limit concurrent GPU work (diarization + transcription compete for VRAM).
# Shared across both capture streams — the cap is on total GPU pressure,
# not per stream.
_MAX_CONCURRENT_CHUNKS = 2

# Streaming Sortformer's hard cap. When the 4th label shows up, any further
# voice gets folded into one of the four; warn once per session.
_SORTFORMER_MAX_SPEAKERS = 4

Source = Literal["loopback", "mic"]


class CaptureOrchestrator:
    """Owns the capture -> VAD -> diarize -> transcribe -> analyze lifecycle.

    Supports two parallel streams: a loopback stream (system audio, possibly
    several speakers, full diarize path) and an optional mic stream (the
    local user, known single speaker, skips diarization).

    Optional low-priority side path per stream: streaming partials
    (`transcription.partials`), see transcription/partials.py.
    """

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx
        self._tasks: list[asyncio.Task[None]] = []
        self._pending: set[asyncio.Task[None]] = set()
        self._sem: asyncio.Semaphore | None = None
        # Final chunks spawned but not finished (queued on the semaphore or
        # on the GPU). Partials skip their tick while this is non-zero.
        self._inflight_chunks = 0
        self._partials: dict[Source, PartialStreamer] = {}
        self._partial_tasks: list[asyncio.Task[None]] = []
        self._sortformer_labels: set[str] = set()
        self._sortformer_cap_warned = False
        self._last_stable_label: str | None = None
        # Fallback labels Discord couldn't name yet (see unnamed_voices.py).
        self._unnamed = UnnamedVoices()
        # True from stop() until the next start(): a stream ending then is
        # expected; ending any other time means the audio source died.
        self._stopping = False

    async def start(
        self,
        loopback_device_index: int | None,
        mic_device_index: int | None,
        app: str | None = None,
    ) -> None:
        # If already running, stop gracefully before restarting.
        if self._tasks and any(not t.done() for t in self._tasks):
            logger.info("orchestrator.restarting")
            await self.stop()

        ctx = self._ctx
        self._stopping = False

        # Fresh capture session = fresh speaker table. The speakers from a
        # previous session are almost certainly different people, and keeping
        # their centroids would force-merge new voices into old identities.
        if ctx.speaker_registry is not None:
            ctx.speaker_registry.reset()
            # Pre-register the user's display name so the very first mic
            # utterance already carries "You" (or whatever the user configured)
            # rather than the raw "Speaker_USER" stable label.
            ctx.speaker_registry.rename(
                USER_LABEL, ctx.config.capture.mic_display_name
            )
        self._unnamed.clear()

        # Start the sidekick brain (fast-lane loop). It reads
        # TRANSCRIPT_UTTERANCE from the bus.
        # Discord RPC gives exact speaker names. If it isn't connected yet
        # (Discord started late, or the Authorize dialog was dismissed), try
        # again now in the background; capture doesn't wait for it.
        if ctx.discord_rpc is not None and not ctx.discord_rpc.connected:
            asyncio.create_task(ctx.discord_rpc.start())

        if ctx.collab_pipeline is not None:
            await ctx.collab_pipeline.start()
        # Start the v1 synthesizer if any consumer still wires one up. With
        # Phase 0 in place this is a noop, but the guard stays so future
        # changes don't silently break the lifecycle.
        if ctx.synthesizer is not None:
            await ctx.synthesizer.start()

        # Stable-label diarizers (Sortformer) keep their own per-session
        # stream state: labels restart at Speaker_A with a fresh stream.
        self._sortformer_labels = set()
        self._sortformer_cap_warned = False
        self._last_stable_label = None
        reset = getattr(ctx.diarizer, "reset", None)
        if uses_stable_labels(ctx.config.diarization) and callable(reset):
            await asyncio.get_running_loop().run_in_executor(None, reset)

        self._sem = asyncio.Semaphore(_MAX_CONCURRENT_CHUNKS)
        self._tasks = []
        self._partials = {}
        self._inflight_chunks = 0
        loopback_name = ""
        mic_name = ""
        gate = PartialGate(self._other_gpu_work)

        # Call stream: one app's audio when asked (and Windows can), else
        # everything the output device plays. Either way it's the
        # "loopback" stream downstream.
        if ctx.capture_loopback is None or ctx.vad_loopback is None:
            raise RuntimeError("Loopback capture not initialized.")
        loop_source: FrameSource | None = None
        app_exe: str | None = None
        if app:
            if ctx.capture_app is None:
                await self._app_fallback(
                    "sophist-capture.exe is missing, so Sophist can't listen to just one app. "
                    "Reinstall, or run scripts/build_app_capture.ps1."
                )
            else:
                # AppCaptureError other than "unsupported" (e.g. "Discord
                # isn't running") propagates: silently hearing everything
                # is what the user picked an app to avoid.
                try:
                    started = await ctx.capture_app.start(app)
                except AppCaptureUnsupported as e:
                    await self._app_fallback(str(e))
                else:
                    loop_source = ctx.capture_app
                    app_exe = started.exe
                    loopback_name = started.name
        if loop_source is None:
            await ctx.capture_loopback.start(loopback_device_index)
            loop_source = ctx.capture_loopback
        self._start_partials("loopback", ctx.vad_loopback, gate)
        self._tasks.append(asyncio.create_task(
            self._stream_loop(loop_source, ctx.vad_loopback, "loopback")
        ))

        # Mic stream — optional. If the user didn't pick a device, leave it off.
        # If the device errors at open time (in use, unplugged), keep loopback
        # running and surface an actionable error.
        if mic_device_index is not None and ctx.capture_mic is not None and ctx.vad_mic is not None:
            try:
                await ctx.capture_mic.start(mic_device_index)
                self._start_partials("mic", ctx.vad_mic, gate)
                self._tasks.append(asyncio.create_task(
                    self._stream_loop(ctx.capture_mic, ctx.vad_mic, "mic")
                ))
            except Exception as e:
                logger.warning("orchestrator.mic_start_failed", error=str(e))
                await ctx.bus.publish(Topics.ERROR, {
                    "source": "mic_capture",
                    "message": f"Mic capture failed; continuing without mic: {e}",
                })

        await ctx.bus.publish(
            Topics.CAPTURE_STATE,
            {
                "state": "listening",
                "device_name": loopback_name,
                "loopback_device_name": loopback_name,
                "mic_device_name": mic_name,
                "mic_enabled": mic_device_index is not None,
                "app": app_exe,
            },
        )

    async def _app_fallback(self, reason: str) -> None:
        logger.warning("orchestrator.app_capture_fallback", reason=reason)
        await self._ctx.bus.publish(Topics.ERROR, {
            "source": "app_capture",
            "message": f"{reason} Listening to everything you hear instead.",
        })

    async def stop(self) -> None:
        ctx = self._ctx
        self._stopping = True
        if ctx.collab_pipeline is not None:
            await ctx.collab_pipeline.stop()
        if ctx.synthesizer is not None:
            await ctx.synthesizer.stop()
        # Drain any open turns so their analysis fires before we shut down.
        if ctx.turn_aggregator is not None:
            await ctx.turn_aggregator.stop()
        if ctx.capture_loopback is not None:
            await ctx.capture_loopback.stop()
        if ctx.capture_app is not None:
            await ctx.capture_app.stop()
        if ctx.capture_mic is not None:
            await ctx.capture_mic.stop()
        for t in self._partial_tasks:
            t.cancel()
        if self._partial_tasks:
            await asyncio.gather(*self._partial_tasks, return_exceptions=True)
            self._partial_tasks = []
        for streamer in self._partials.values():
            await streamer.clear()
        self._partials = {}
        for t in self._tasks:
            if not t.done():
                t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks = []
        # Cancel any in-flight chunk processing tasks.
        for t in self._pending:
            t.cancel()
        if self._pending:
            await asyncio.gather(*self._pending, return_exceptions=True)
            self._pending.clear()
        await ctx.bus.publish(
            Topics.CAPTURE_STATE,
            {"state": "stopped", "device_name": ""},
        )
        logger.info("orchestrator.stopped")

    async def _stream_loop(
        self,
        capture: FrameSource,
        vad: VadSegmenter,
        source: Source,
    ) -> None:
        ctx = self._ctx
        assert self._sem is not None
        assert ctx.transcriber is not None
        assert ctx.speaker_registry is not None

        try:
            async for chunk in vad.segment(capture.frames()):
                self._spawn_chunk(chunk, source)
            if not self._stopping:
                logger.error("orchestrator.stream_ended", source=source)
                name = "Call audio" if source == "loopback" else "Your mic"
                await ctx.bus.publish(Topics.ERROR, {
                    "source": "orchestrator",
                    "message": f"{name} stopped unexpectedly. Press Stop, then Start to try again.",
                })
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("orchestrator.loop_error", source=source)
            await ctx.bus.publish(
                Topics.ERROR,
                {"source": "orchestrator", "message": f"{source} pipeline crashed."},
            )

    def _spawn_chunk(self, chunk: VadChunk, source: Source) -> asyncio.Task[None]:
        """Spawn final processing for a VAD chunk as a background task so the
        VAD loop keeps consuming frames while GPU work runs. Synchronous up
        to the spawn, so partial bookkeeping sees the chunk before any other
        task can run."""
        assert self._sem is not None
        streamer = self._partials.get(source)
        if streamer is not None:
            streamer.chunk_closed(chunk.generation)
        self._inflight_chunks += 1
        task = asyncio.create_task(self._guarded_process(chunk, source, self._sem))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        return task

    def _discord_single_speaker(self, pcm: bytes, ended_at: float | None = None) -> bool:
        rpc = self._ctx.discord_rpc
        if rpc is None or not rpc.is_active():
            return False
        import time

        duration_s = len(pcm) / 4 / 16000.0  # float32 mono @ 16 kHz
        end = time.monotonic() if ended_at is None else ended_at
        return len(rpc.speakers_during(end, duration_s)) == 1

    def _log_discord_lit(self, chunk: VadChunk, route: str) -> None:
        """One line per chunk: who Discord had lit during it, for how long,
        and which path it took ("split" = per-segment attribution). Data for
        tuning `discord.blip_filter_seconds` against real mic blinks."""
        rpc = self._ctx.discord_rpc
        if rpc is None or not rpc.is_active():
            return
        import time

        duration_s = len(chunk.pcm) / 4 / 16000.0
        end = time.monotonic() if chunk.ended_at is None else chunk.ended_at
        logger.info(
            "discord.chunk_lit",
            chunk_s=round(duration_s, 2),
            route=route,
            lit=rpc.lit_during(end, duration_s),
        )

    async def _guarded_process(
        self,
        chunk: VadChunk,
        source: Source,
        sem: asyncio.Semaphore,
    ) -> None:
        """Process a chunk with concurrency limit and error isolation."""
        try:
            async with sem:
                try:
                    if source == "mic":
                        await self._process_mic_chunk(chunk.pcm)
                        return
                    single = chunk.bypass_diarize or self._discord_single_speaker(
                        chunk.pcm, chunk.ended_at
                    )
                    self._log_discord_lit(
                        chunk, "short" if chunk.bypass_diarize else "single" if single else "split"
                    )
                    if single:
                        # One known Discord speaker covers the whole chunk:
                        # skip the GPU diarizer + embedder, attribute directly.
                        await self._process_bypass(chunk.pcm, chunk.ended_at)
                    else:
                        await self._process_chunk(chunk.pcm, chunk.ended_at)
                except Exception:
                    logger.exception("orchestrator.chunk_error", source=source)
        finally:
            self._inflight_chunks -= 1
            # The final utterances (if any) are out: retire the live line.
            streamer = self._partials.get(source)
            if streamer is not None:
                try:
                    await streamer.chunk_done(chunk.generation)
                except Exception:
                    logger.exception("orchestrator.partial_clear_error", source=source)

    # ── Streaming partials ────────────────────────────────────────────────

    def _start_partials(self, source: Source, vad: VadSegmenter, gate: PartialGate) -> None:
        ctx = self._ctx
        tcfg = ctx.config.transcription
        if not tcfg.partials or ctx.transcriber is None:
            return
        streamer = PartialStreamer(
            bus=ctx.bus,
            transcriber=ctx.transcriber,
            vad=vad,
            stream=source,
            is_user=source == "mic",
            gate=gate,
            interval_seconds=tcfg.partial_interval_ms / 1000.0,
        )
        self._partials[source] = streamer
        self._partial_tasks.append(asyncio.create_task(streamer.run()))
        logger.info("partials.started", stream=source, interval_ms=tcfg.partial_interval_ms)

    def _other_gpu_work(self) -> bool:
        """True while anything else wants the GPU: final chunks on any stream,
        or a brain round on a local (Ollama) model. Partials yield to all of it."""
        if self._inflight_chunks > 0:
            return True
        pipe = self._ctx.collab_pipeline
        if pipe is None:
            return False
        settings = getattr(pipe, "settings", None)
        for lane in ("fast", "deep"):
            worker = getattr(pipe, lane, None)
            if worker is None or not getattr(worker, "busy", False):
                continue
            try:
                provider = settings.selections[lane].provider if settings is not None else "ollama"
            except (AttributeError, KeyError):
                provider = "ollama"
            if provider == "ollama":
                return True
        return False

    # ── Speaker labels from stable-label diarizers (Sortformer) ───────────

    async def _stable_label(self, raw_label: str) -> str:
        """Map a Sortformer arrival-order label to the published label (via
        the registry so rename/merge keep working) and warn once when the
        diarizer reaches its 4-speaker cap."""
        ctx = self._ctx
        assert ctx.speaker_registry is not None
        if raw_label not in self._sortformer_labels:
            self._sortformer_labels.add(raw_label)
            if len(self._sortformer_labels) >= _SORTFORMER_MAX_SPEAKERS and not self._sortformer_cap_warned:
                self._sortformer_cap_warned = True
                message = (
                    f"Streaming Sortformer is now tracking {_SORTFORMER_MAX_SPEAKERS} speakers, its "
                    "maximum. If a fifth person talks, their words will be attributed to one of "
                    "these four. For calls with more than 4 speakers set "
                    "diarization.backend: pyannote in config/config.yaml and restart."
                )
                logger.warning("sortformer.speaker_cap_reached", labels=sorted(self._sortformer_labels))
                await ctx.bus.publish(Topics.ERROR, {"source": "diarization", "message": message})
        label = ctx.speaker_registry.observe_external(raw_label)
        self._last_stable_label = label
        return label

    async def _bypass_stable_label(self, chunk_bytes: bytes) -> str | None:
        """Label a short (bypass) chunk with the stable-label diarizer: the
        speaker with the most frames wins; no frames means the most recent
        speaker. None only if nobody has been labelled yet."""
        raw = await self._dominant_raw_label(chunk_bytes)
        if raw is None:
            return self._last_stable_label
        return await self._stable_label(raw)

    async def _dominant_raw_label(self, chunk_bytes: bytes) -> str | None:
        """The stable-label diarizer's label with the most frames in the
        chunk, or None (no frames, or the diarizer failed)."""
        ctx = self._ctx
        assert ctx.diarizer is not None
        try:
            diar = await ctx.diarizer.diarize(chunk_bytes)
        except Exception:
            logger.exception("orchestrator.bypass_diarize_error")
            return None
        totals: dict[str, float] = {}
        for seg in diar.segments:
            totals[seg.speaker_label] = totals.get(seg.speaker_label, 0.0) + (
                seg.end_seconds - seg.start_seconds
            )
        if not totals:
            return None
        return max(totals, key=lambda k: totals[k])

    # ── Late names: lines Discord couldn't name when they were said ───────

    async def _track_name(
        self,
        stable_label: str,
        discord_display: str | None,
        audio: np.ndarray,
        raw_label: str | None = None,
    ) -> None:
        """After a loopback line goes out while Discord is on: remember a
        line Discord couldn't name, or, when it named this one, check
        whether it's the same voice as an unnamed one and rename those
        earlier lines (`speaker.merged`). `raw_label` is the stable-label
        diarizer's label for this audio when the caller has it."""
        ctx = self._ctx
        rpc = ctx.discord_rpc
        if rpc is None or not rpc.is_active():
            return
        if discord_display is None:
            self._unnamed.note(stable_label)
            return
        pending = self._unnamed.pending()
        if not pending:
            return
        voice = await self._voice_label(audio, raw_label)
        if voice is None or voice not in pending:
            return
        assert ctx.speaker_registry is not None
        ctx.speaker_registry.alias(voice, stable_label, discord_display)
        self._unnamed.named(voice)
        await ctx.bus.publish(
            Topics.SPEAKER_MERGED,
            {"src_label": voice, "dst_label": stable_label, "dst_display": discord_display},
        )

    async def _voice_label(self, audio: np.ndarray, raw_label: str | None) -> str | None:
        """The fallback label this audio's voice goes by, or None when we
        can't tell with the same confidence the fallback itself needs."""
        ctx = self._ctx
        registry = ctx.speaker_registry
        assert registry is not None
        if uses_stable_labels(ctx.config.diarization):
            if raw_label is None:
                raw_label = await self._dominant_raw_label(audio.tobytes())
            return registry.canonical(raw_label) if raw_label is not None else None
        if ctx.embedder is None or len(audio) / 16000.0 < registry.short_segment_seconds:
            return None
        try:
            embedding = await ctx.embedder.embed(audio, 16000)
        except Exception:
            logger.exception("orchestrator.late_name_embed_error")
            return None
        if embedding is None:
            return None
        label, similarity = registry.closest(embedding)
        return label if similarity >= registry.threshold else None

    async def _guarded_analyze(self, utterance: Utterance) -> None:
        """Run analysis on one utterance with error isolation.

        Spawned as a background task per segment so the segment loop never
        waits for the brain. Short-circuits when ctx.collab_pipeline is None
        — that's the Phase 0 state, capture still runs end-to-end but
        nothing analyzes.
        """
        ctx = self._ctx
        if ctx.collab_pipeline is None:
            return
        try:
            await ctx.collab_pipeline.handle_utterance(utterance)
        except Exception:
            logger.exception(
                "orchestrator.analysis_error",
                text=utterance.text[:80],
            )

    async def _process_chunk(self, chunk_bytes: bytes, ended_at: float | None = None) -> None:
        ctx = self._ctx
        assert ctx.diarizer is not None
        assert ctx.transcriber is not None
        assert ctx.speaker_registry is not None
        # Sortformer labels are already session-stable: no embeddings, no
        # cosine registry for loopback.
        stable_labels = uses_stable_labels(ctx.config.diarization)
        if not stable_labels:
            assert ctx.embedder is not None

        # Metrics: track diarize timing for the Pipeline tab (§5f).
        import time
        # When the chunk's first sample was heard, on the Discord RPC clock.
        # Captured before any GPU work so queueing never shifts it.
        chunk_start = (time.monotonic() if ended_at is None else ended_at) - (
            len(chunk_bytes) / 4 / 16000.0
        )
        t_diar = time.monotonic()
        try:
            diar = await ctx.diarizer.diarize(chunk_bytes)
            segments = diar.segments
        except Exception:
            logger.exception("orchestrator.diarize_error")
            segments = []
        if ctx.metrics is not None:
            ctx.metrics.stage("diarize").record(time.monotonic() - t_diar)

        if not segments:
            return

        audio = np.frombuffer(chunk_bytes, dtype=np.float32).copy()
        sample_rate = 16000

        # Track text we've already emitted in this chunk so overlapping
        # speaker segments don't produce duplicate cards.
        emitted_texts: set[str] = set()

        for seg in segments:
            start_sample = int(seg.start_seconds * sample_rate)
            end_sample = int(seg.end_seconds * sample_rate)
            seg_audio = audio[start_sample:end_sample]

            # Skip segments under 0.6s — too short to transcribe meaningfully
            # and they produce noisy single-word output ("Oh.", "Yeah.").
            if len(seg_audio) < 9600:
                continue

            # Resolve the speaker. Discord RPC wins when active and has a
            # current speaker — we then SKIP the embedding registry entirely
            # so the registry doesn't get polluted with phantom centroids on
            # every chunk Discord already answered. The pollution mattered
            # because once we have 30+ stale Speaker_X entries from chunks
            # Discord handled, the embedding fallback finds wrong matches
            # for the chunks where Discord legitimately doesn't know.
            stable_label: str | None = None
            display_override: str | None = None
            discord_display: str | None = None  # set only when Discord named it
            embedding = None  # only computed if we need the registry

            if ctx.discord_rpc is not None and ctx.discord_rpc.is_active():
                # Ask about the moment this segment was spoken, not "now":
                # by now the chunk has queued behind the GPU and the next
                # person may already be talking.
                seg_duration = seg.end_seconds - seg.start_seconds
                discord_member = ctx.discord_rpc.speaker_during(
                    chunk_start + seg.end_seconds,
                    window_duration_seconds=seg_duration,
                )
                if discord_member is not None:
                    stable_label = discord_speaker_label(discord_member.user_id)
                    display_override = discord_member.display
                    discord_display = discord_member.display
                elif ctx.discord_rpc.mode == "on":
                    stable_label = "Discord_unknown"
                    display_override = "(Discord — unknown speaker)"

            # Embedding-registry fallback. Runs whenever Discord didn't pin
            # a label (Discord off / auto + no current speaker / on + a moment
            # without an active SPEAKING_START). Only NOW do we pay the GPU
            # cost of computing an embedding and consulting the registry.
            if stable_label is None and stable_labels:
                stable_label = await self._stable_label(seg.speaker_label)
            if stable_label is None:
                assert ctx.embedder is not None
                try:
                    embedding = await ctx.embedder.embed(seg_audio, sample_rate)
                except Exception:
                    logger.exception("orchestrator.embed_error")
                    embedding = None
                # canonical: a voice since named by Discord keeps that name.
                stable_label = ctx.speaker_registry.canonical(
                    ctx.speaker_registry.resolve_segment(seg, embedding)
                )

            t_trans = time.monotonic()
            try:
                transcript_segments = await ctx.transcriber.transcribe(
                    seg_audio.tobytes()
                )
            except Exception:
                logger.exception("orchestrator.transcribe_error")
                continue
            if ctx.metrics is not None:
                ctx.metrics.stage("transcribe").record(time.monotonic() - t_trans)

            text = " ".join(s.text.strip() for s in transcript_segments).strip()
            # Filter trivial transcriptions that produce false-positive analysis.
            if len(text) < 10:
                continue

            # Dedupe overlapping/duplicate segments within this chunk.
            norm = text.lower()[:60]
            if norm in emitted_texts:
                continue
            emitted_texts.add(norm)

            display = display_override or ctx.speaker_registry.get_display_name(stable_label)
            utterance = Utterance(
                speaker_label=stable_label,
                display_name=display,
                text=text,
                duration_seconds=seg.end_seconds - seg.start_seconds,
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
                    "is_user": utterance.speaker_label == USER_LABEL,
                },
            )
            await self._track_name(
                stable_label,
                discord_display,
                seg_audio,
                seg.speaker_label if stable_labels else None,
            )

            # Route the utterance to the turn aggregator. The aggregator
            # buffers same-speaker chunks and fires analysis on the whole
            # turn — not on every fragment — once the speaker pauses or
            # someone else jumps in. The TRANSCRIPT_UTTERANCE event is
            # already published, so the UI renders the card immediately;
            # analysis lands on the speaker's most recent card when their
            # turn closes.
            if ctx.turn_aggregator is not None:
                await ctx.turn_aggregator.add(utterance)

        # Surface the latest registry state to the dev console (P5 §5d).
        # Published once per chunk after all segments resolve, so the
        # Speakers tab shows a consistent snapshot.
        await ctx.bus.publish(
            Topics.SPEAKER_CONFIDENCE,
            {"speakers": ctx.speaker_registry.snapshot()},
        )

    async def _process_bypass(self, chunk_bytes: bytes, ended_at: float | None = None) -> None:
        """Fast path for chunks too short for stable diarization.

        Embeds the whole chunk as a single segment and lets the speaker
        registry resolve it (either a cosine match, the recency fallback,
        or — for genuinely new short speech — a fresh label). Transcribes
        the chunk as one utterance. Saves the chunk from being dropped
        without paying the diarizer's stability tax on bad input.
        """
        ctx = self._ctx
        assert ctx.transcriber is not None
        assert ctx.speaker_registry is not None
        stable_labels = uses_stable_labels(ctx.config.diarization)

        import time
        sample_rate = 16000
        audio = np.frombuffer(chunk_bytes, dtype=np.float32).copy()
        duration_s = len(audio) / float(sample_rate)

        # Resolve speaker — Discord first, then the stable-label diarizer
        # (Sortformer handles short backchannels well, so bypass chunks go
        # through it too), embedding registry only as fallback.
        stable_label: str | None = None
        display_override: str | None = None
        discord_display: str | None = None  # set only when Discord named it

        if ctx.discord_rpc is not None and ctx.discord_rpc.is_active():
            discord_member = ctx.discord_rpc.speaker_during(
                time.monotonic() if ended_at is None else ended_at,
                window_duration_seconds=duration_s,
            )
            if discord_member is not None:
                stable_label = discord_speaker_label(discord_member.user_id)
                display_override = discord_member.display
                discord_display = discord_member.display
            elif ctx.discord_rpc.mode == "on":
                stable_label = "Discord_unknown"
                display_override = "(Discord — unknown speaker)"

        if stable_label is None and stable_labels:
            # Nobody labelled yet and Sortformer heard no frames: the stream's
            # first arrival label is the only honest guess.
            stable_label = await self._bypass_stable_label(chunk_bytes) or await self._stable_label(
                "Speaker_A"
            )

        if stable_label is None:
            assert ctx.embedder is not None
            # Embedding fallback. Pass noisy=True so the registry uses the
            # strict-threshold + recency path regardless of nominal duration
            # — bypass chunks are audio we didn't trust enough for full
            # diarization, so we shouldn't let their embedding spawn a
            # phantom speaker on a single weak match.
            try:
                embedding = await ctx.embedder.embed(audio, sample_rate)
            except Exception:
                logger.exception("orchestrator.bypass_embed_error")
                embedding = None
            seg = SpeakerSegment(
                speaker_label="BYPASS",
                start_seconds=0.0,
                end_seconds=duration_s,
            )
            stable_label = ctx.speaker_registry.canonical(
                ctx.speaker_registry.resolve_segment(seg, embedding, noisy=True)
            )

        t_trans = time.monotonic()
        try:
            transcript_segments = await ctx.transcriber.transcribe(chunk_bytes)
        except Exception:
            logger.exception("orchestrator.bypass_transcribe_error")
            return
        if ctx.metrics is not None:
            ctx.metrics.stage("transcribe").record(time.monotonic() - t_trans)

        text = " ".join(s.text.strip() for s in transcript_segments).strip()
        if len(text) < 10:
            # No useful text — bail without publishing.
            return

        display = display_override or ctx.speaker_registry.get_display_name(stable_label)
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
                "is_user": utterance.source == "mic" or utterance.speaker_label == USER_LABEL,
            },
        )
        await self._track_name(stable_label, discord_display, audio)

        # Route through the turn aggregator (same path as the full-chunk
        # flow) so bypass utterances get folded into the same turn as
        # their neighboring full-chunk utterances when continuous.
        if ctx.turn_aggregator is not None:
            await ctx.turn_aggregator.add(utterance)

        await ctx.bus.publish(
            Topics.SPEAKER_CONFIDENCE,
            {"speakers": ctx.speaker_registry.snapshot()},
        )

    async def _process_mic_chunk(self, chunk_bytes: bytes) -> None:
        """Mic path: known single speaker (the local user). Skip diarize and
        registry-resolve entirely; seed the user's centroid so loopback echo
        matches to Speaker_USER instead of spawning a phantom speaker.
        """
        ctx = self._ctx
        assert ctx.transcriber is not None
        assert ctx.speaker_registry is not None

        import time
        sample_rate = 16000
        audio = np.frombuffer(chunk_bytes, dtype=np.float32).copy()
        duration_s = len(audio) / float(sample_rate)
        logger.info("mic.chunk_received", duration_s=round(duration_s, 2))

        # Seed the registry's USER centroid so the loopback diarizer matches
        # the user's own voice (e.g. via sidetone or call-app echo) to the
        # same label rather than minting Speaker_B/C/...
        if ctx.embedder is not None:
            try:
                embedding = await ctx.embedder.embed(audio, sample_rate)
                if embedding is not None:
                    ctx.speaker_registry.seed_user(embedding)
            except Exception:
                logger.exception("orchestrator.mic_embed_error")

        t_trans = time.monotonic()
        try:
            transcript_segments = await ctx.transcriber.transcribe(chunk_bytes)
        except Exception:
            logger.exception("orchestrator.mic_transcribe_error")
            return
        if ctx.metrics is not None:
            ctx.metrics.stage("transcribe").record(time.monotonic() - t_trans)

        text = " ".join(s.text.strip() for s in transcript_segments).strip()
        logger.info("mic.transcribed", text_chars=len(text))
        # The user's own mic is a single known speaker with no diarization to
        # confuse, so keep short replies ("Yes, sure.", "Okay.") that the
        # loopback path drops as noise. Only a lone character is discarded.
        if len(text.strip(" .,!?-")) < 2:
            return

        display = ctx.speaker_registry.get_display_name(USER_LABEL)
        utterance = Utterance(
            speaker_label=USER_LABEL,
            display_name=display,
            text=text,
            duration_seconds=duration_s,
            source="mic",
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
                "is_user": utterance.source == "mic" or utterance.speaker_label == USER_LABEL,
            },
        )
        logger.info("mic.utterance_published", id=str(utterance.id))

        if ctx.turn_aggregator is not None:
            await ctx.turn_aggregator.add(utterance)

        await ctx.bus.publish(
            Topics.SPEAKER_CONFIDENCE,
            {"speakers": ctx.speaker_registry.snapshot()},
        )

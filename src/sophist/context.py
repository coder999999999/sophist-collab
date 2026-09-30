"""Shared dependency container passed through the application."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from .config import Config
from .event_bus import EventBus

if TYPE_CHECKING:
    from .analysis.synthesizer import ConversationSynthesizer
    from .analysis.turn_aggregator import TurnAggregator
    from .capture.app_capture import AppCapture
    from .capture.vad import VadSegmenter
    from .capture.windows import WasapiCapture
    from .diarization.embedder import SpeakerEmbedder
    from .diarization.base import Diarizer
    from .diarization.speaker_registry import SpeakerRegistry
    from .integrations.discord_bot import DiscordBotClient
    from .integrations.discord_bot.orchestrator import BotCaptureOrchestrator
    from .integrations.discord_rpc import DiscordRPCClient
    from .orchestrator import CaptureOrchestrator
    from .recording import SessionRecorder
    from .server.llm_log import LLMCallLog
    from .server.log_buffer import LogRingBuffer
    from .server.metrics import MetricsCollector
    from .transcription.base import Transcriber


CaptureSource = Literal["wasapi", "bot"]


@dataclass
class Context:
    config: Config
    bus: EventBus
    capture_loopback: WasapiCapture | None = field(default=None, repr=False)
    capture_mic: WasapiCapture | None = field(default=None, repr=False)
    # Per-app capture (sophist-capture.exe). None when the helper exe is
    # missing; the orchestrator then listens to everything instead.
    capture_app: AppCapture | None = field(default=None, repr=False)
    transcriber: Transcriber | None = field(default=None, repr=False)
    diarizer: Diarizer | None = field(default=None, repr=False)
    embedder: SpeakerEmbedder | None = field(default=None, repr=False)
    speaker_registry: SpeakerRegistry | None = field(default=None, repr=False)
    # v2 collab brain. Phase 1 will populate this with a CollabPipeline
    # instance; until then it stays None and the orchestrators short-circuit.
    # Typed as Any so importing the collab package doesn't become a hard
    # dependency until that package actually exists.
    collab_pipeline: Any | None = field(default=None, repr=False)
    turn_aggregator: TurnAggregator | None = field(default=None, repr=False)
    synthesizer: ConversationSynthesizer | None = field(default=None, repr=False)
    vad_loopback: VadSegmenter | None = field(default=None, repr=False)
    vad_mic: VadSegmenter | None = field(default=None, repr=False)
    orchestrator: CaptureOrchestrator | None = field(default=None, repr=False)
    log_buffer: LogRingBuffer | None = field(default=None, repr=False)
    llm_log: LLMCallLog | None = field(default=None, repr=False)
    metrics: MetricsCollector | None = field(default=None, repr=False)
    discord_rpc: DiscordRPCClient | None = field(default=None, repr=False)
    # Server-side Discord bot integration. Created at startup when
    # config.discord_bot.enabled is true; None otherwise. Lifecycle owned
    # by cli.py:_run.
    discord_bot: DiscordBotClient | None = field(default=None, repr=False)
    # Bot-mode capture orchestrator. Sibling of `orchestrator` (the WASAPI
    # one). Both are built at startup; the one matching ctx.capture_source
    # is active. Mutually exclusive in v1.
    bot_orchestrator: BotCaptureOrchestrator | None = field(default=None, repr=False)
    # Which capture pipeline is active. Initialized from
    # config.capture.capture_source; flipped at runtime via
    # POST /api/capture/source or /sophist start.
    capture_source: CaptureSource = "wasapi"
    # Session recorder (WP0). Follows capture.state; None when not wired
    # (tests) — callers must handle that.
    recorder: SessionRecorder | None = field(default=None, repr=False)

    @classmethod
    def create(cls, config: Config) -> Context:
        return cls(
            config=config,
            bus=EventBus(),
            capture_source=config.capture.capture_source,
        )

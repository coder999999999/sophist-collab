"""Configuration loading and validation. Windows + NVIDIA, no other options."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import structlog
import yaml
from pydantic import BaseModel, Field, PrivateAttr, field_validator

from .user_settings import deep_merge, flatten_keys, read_user_settings, settings_path_for

logger = structlog.get_logger(__name__)


class CaptureConfig(BaseModel):
    # Deprecated alias for `loopback_device_index`. Older configs set this;
    # `load_config` migrates the value forward and logs a one-line warning.
    # Will be removed in v0.2.
    device_index: int | None = None
    # WASAPI loopback device index. null = default playback device's loopback.
    # Run `sophist list-devices` to see all options.
    loopback_device_index: int | None = None
    # WASAPI input (microphone) device index. null = mic capture disabled —
    # Sophist hears only other parties through your speakers. Set this if you
    # want Sophist to see both sides of the conversation (your own voice AND
    # the other parties' voices).
    mic_device_index: int | None = None
    # Display name used in transcript cards for the local user's voice. Can
    # also be changed at runtime via the speakers tab.
    mic_display_name: str = "You"
    sample_rate: int = 16000
    # Which capture pipeline runs when the user clicks Start. Two modes are
    # mutually exclusive in v1:
    #   "wasapi"  — system audio + optional mic (the original path). Works
    #               while you're physically at the machine with Discord/Zoom
    #               playing through your speakers.
    #   "bot"     — Discord bot joins a voice channel and receives per-user
    #               PCM streams over the voice gateway. No WASAPI capture.
    #               Requires `discord_bot.enabled: true` and a valid token.
    # Can be flipped at runtime from the web UI via POST /api/capture/source
    # (only while capture is stopped) or from Discord via /sophist start.
    capture_source: Literal["wasapi", "bot"] = "wasapi"


class TranscriptionConfig(BaseModel):
    # Which speech-to-text engine turns VAD chunks into text. Both run on
    # CUDA only; neither has a CPU fallback.
    #   parakeet       - NVIDIA Parakeet TDT 0.6B via onnx-asr + onnxruntime-gpu
    #                    (no NeMo toolkit). ~5x faster per chunk than whisper
    #                    large-v3 at the same WER on our eval set;
    #                    punctuation + token timestamps built in.
    #   faster_whisper - OpenAI Whisper via CTranslate2. The long-standing
    #                    backend; kept as the fallback.
    # See docs/stt-eval.md for the numbers behind the default.
    backend: Literal["parakeet", "faster_whisper"] = "parakeet"
    # faster-whisper model (only used when backend == "faster_whisper").
    # Default `large-v3` is the right choice on a 4090.
    # Other valid values: tiny, base, small, medium, distil-large-v3.
    model: str = "large-v3"
    # Parakeet model (only used when backend == "parakeet"). Any onnx-asr
    # model name or Hugging Face repo id works; these two are the tested ones:
    #   nemo-parakeet-tdt-0.6b-v3 - default. Trained on 25 European languages;
    #                               fewest errors on accented English (EdAcc)
    #                               in docs/stt-eval.md, same speed as v2
    #   nemo-parakeet-tdt-0.6b-v2 - English-only; a hair better on native-
    #                               speaker TTS, worse on real accented speech
    parakeet_model: str = "nemo-parakeet-tdt-0.6b-v3"
    # Parakeet ONNX weights. fp32 runs fully on the GPU. int8 is 1/4 the
    # download but its quantized MatMul ops have no CUDA kernels, so ONNX
    # Runtime runs them on the CPU: ~20x slower per chunk. Keep fp32.
    parakeet_quantization: Literal["fp32", "int8"] = "fp32"
    # Whisper: forces language="en". Parakeet has no language switch (v2 is
    # English-only by construction; v3 auto-detects among 25 languages).
    english_only: bool = True
    # float16 for CUDA. We don't ship a CPU fallback. (faster-whisper only.)
    compute_type: Literal["float16", "int8_float16", "float32"] = "float16"
    vad_silence_seconds: float = Field(default=0.8, ge=0.2, le=5.0)
    # Minimum chunk duration before *full diarization*. pyannote 3.1 needs
    # several seconds of context to discriminate speakers reliably; shorter
    # windows produce phantom labels. 3.0 is the sweet spot now that the
    # per-segment embedding registry catches the residual fragmentation.
    min_chunk_seconds: float = Field(default=3.0, ge=1.0, le=15.0)
    # Floor for the bypass path: chunks between this and `min_chunk_seconds`
    # are too short for stable diarization but too long to discard outright.
    # They skip the diarizer entirely and get attributed to the most-recent
    # speaker via the registry's recency fallback (or, for clearly distinct
    # voices, get a new label via the lenient cosine threshold).
    # Chunks below this duration are pure noise — still dropped.
    min_bypass_seconds: float = Field(default=0.8, ge=0.3, le=2.0)
    # Streaming partials (transcript.partial): while someone is still talking,
    # re-run the transcriber on the VAD's in-progress speech every
    # `partial_interval_ms` and show it as a provisional live line, replaced
    # by the final utterance. A tick is skipped whenever other GPU work is in
    # flight (final chunks, a local LLM round), so partials never delay final
    # utterances. Off by default until measured on live calls (the GPU cost
    # is one ~0.1 s Parakeet call per tick per talking stream); see
    # docs/realtime-speech.md. Parakeet only in practice: faster-whisper is
    # ~5x slower per call.
    partials: bool = False
    partial_interval_ms: int = Field(default=600, ge=250, le=3000)


class SortformerConfig(BaseModel):
    # NVIDIA NeMo-Speech.cpp runtime (prebuilt Windows CUDA release, not on
    # PyPI, not code-signed; Sophist never downloads executables). Download
    # the release zip yourself, check its SHA-256, and unzip it so that
    # <runtime_dir>\bin\nemo_speech_asr_c.dll exists. `sophist doctor` prints
    # the exact steps. null = %LOCALAPPDATA%\Programs\NeMoSpeech (where
    # NVIDIA's own install script puts it).
    runtime_dir: Path | None = None
    # Label latency. low = 1.04 s (recommended by docs/spikes/sortformer.md),
    # ultra_low = 0.32 s at ~2x the GPU steps and slightly more confusion.
    # Changing it needs a restart (NeMo-Speech.cpp v0.1.0 geometry bug).
    latency_mode: Literal["low", "ultra_low"] = "low"
    # Optional local GGUF. null = fetch the pinned 147 MB Q8_0 model from the
    # official nvidia/diar_streaming_sortformer_4spk-v2 Hugging Face repo on
    # first start (SHA-256 checked).
    gguf_path: Path | None = None


class DiarizationConfig(BaseModel):
    # Which diarizer labels loopback speakers.
    #   pyannote   - pyannote.audio per VAD chunk + embedding registry (default).
    #   sortformer - NVIDIA Streaming Sortformer 4spk-v2 on NeMo-Speech.cpp.
    #                Opt-in: stable arrival-order labels, much better on 2-4
    #                person calls, HARD CAP of 4 speakers. Needs a manual
    #                runtime install (see `sortformer` below and
    #                docs/spikes/sortformer.md). Mic stays "You"; Discord
    #                RPC/bot attribution is unchanged.
    backend: Literal["pyannote", "sortformer"] = "pyannote"
    sortformer: SortformerConfig = SortformerConfig()
    # Required, but best kept out of this file: `sophist keys set HF_TOKEN`
    # saves it in Windows Credential Manager (keys.apply_hf_token resolves
    # saved > this field > HF_TOKEN env at startup). Get a free token at
    # https://huggingface.co/settings/tokens and accept the model terms for
    # the selected pipeline (gated repos):
    #   community-1: https://huggingface.co/pyannote/speaker-diarization-community-1
    #   3.1:         https://huggingface.co/pyannote/speaker-diarization-3.1
    #                https://huggingface.co/pyannote/segmentation-3.0
    # Per-segment embeddings reuse the pipeline's embedding model; the
    # standalone fallback (pyannote/wespeaker-voxceleb-resnet34-LM) is public.
    hf_token: str = ""
    # pyannote pipeline (pyannote.audio 4.x). 3.1 is the default because it
    # beat community-1 on our VAD-chunked eval (docs/diar-eval.md) despite
    # community-1's lower published DER. "pyannote/speaker-diarization-
    # community-1" is still supported; if its terms aren't accepted Sophist
    # falls back to 3.1 with a notice.
    pipeline: str = "pyannote/speaker-diarization-3.1"
    # Estimated max distinct speakers. Helps stability. null = let pyannote decide.
    max_speakers: int | None = 6
    # Cosine-similarity threshold for matching a segment to an existing
    # speaker via per-segment embeddings. This is the most sensitive knob
    # in the system; the right value depends on your audio source.
    #
    #   0.50-0.55  too permissive — different speakers get merged into one
    #              label (typical on heavily compressed Discord/Zoom audio
    #              where unrelated voices still cosine 0.55+).
    #   0.60-0.65  sweet spot for most real conversations. Default 0.62
    #              splits the difference between same-speaker fragmentation
    #              and different-speaker merging.
    #   0.70-0.75  strict — only confident matches. Use for clean studio
    #              audio or single-channel-per-speaker setups.
    #
    # Watch the dev console Speakers tab + Logs (debug) to see actual
    # cosine scores under `speaker.matched`. Tune from there.
    embedding_threshold: float = Field(default=0.62, ge=0.3, le=0.95)
    # Tighter threshold for short utterances (backchannels like "yeah", "right").
    # Their embeddings are noisier; require stronger evidence to match.
    # Slightly stricter than the main threshold so a borderline backchannel
    # cosine doesn't get force-matched to the wrong centroid.
    embedding_threshold_short: float = Field(default=0.78, ge=0.5, le=0.99)
    # Anything shorter than this gets the short-utterance threshold + recency
    # fallback. Tuned to the typical "yeah" / "right" / "mhm" duration.
    short_segment_seconds: float = Field(default=1.5, ge=0.5, le=3.0)
    # If a short segment fails to match a centroid above the high threshold,
    # inherit whoever spoke within the last N seconds rather than creating a
    # new label. 4s covers most natural turn-taking gaps; longer windows
    # start bleeding backchannels into the wrong speaker on rapid turn
    # changes.
    recent_fallback_seconds: float = Field(default=4.0, ge=0.5, le=10.0)
    # Stabilization: only let the EWMA centroid update on confident matches.
    # Borderline matches (similarity between embedding_threshold and this
    # value) get the speaker label but DON'T move the centroid. This
    # prevents runaway centroid drift where a wrong-but-above-threshold
    # match pulls the centroid toward the wrong identity, making subsequent
    # wrong matches even more likely. Set equal to embedding_threshold to
    # disable (update on every match).
    centroid_update_threshold: float = Field(default=0.75, ge=0.3, le=0.99)


ProviderId = Literal["ollama", "openai", "openrouter"]
CLOUD_PROVIDERS: frozenset[str] = frozenset({"openai", "openrouter"})


class LaneConfig(BaseModel):
    provider: ProviderId = "ollama"
    model: str
    max_tokens: int = Field(ge=32, le=4096)
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)


class FastLaneConfig(LaneConfig):
    """The fast lane: ONE small structured call per round (topic, mode,
    triggers, at most one play). Must stay cheap and quick."""

    # Measured on the reference 4090 (18-line meeting transcript, warm):
    #   qwen2.5:3b-instruct         p50 ~1.6-1.8 s, valid JSON, but 0/24
    #                               catchup quotes verifiable and mode stuck
    #                               at "unknown" (so no triggers/plays ever)
    #   llama3.1:8b-instruct-q4_K_M p50 ~1.7-3.7 s (GPU shared), 24/24
    #                               quotes verifiable, correct mode, triggers
    #   qwen2.5:14b-instruct-q4_K_M p50 ~5.0-5.4 s
    # → 8B is the fastest model whose rounds survive the quote checks.
    model: str = "llama3.1:8b-instruct-q4_K_M"
    max_tokens: int = Field(default=350, ge=32, le=4096)
    # Cadence: a round fires when this many new words arrived since the
    # last round, OR a speaker turn closed, OR `max_interval_seconds`
    # passed with any new text. Silent rounds are skipped entirely.
    min_new_words: int = Field(default=25, ge=1, le=500)
    max_interval_seconds: float = Field(default=8.0, ge=1.0, le=120.0)
    # Transcript lines sent per round.
    buffer_lines: int = Field(default=40, ge=5, le=200)
    # The topic line moves only on a beat break and at most once per this
    # many seconds (measured: without it the line is reworded every round
    # and 8 of 10 "topic changes" on the Atlas fixture were false). 60 s
    # looked better on timing alone but left a stale topic on screen: 50-56%
    # of lines with a correct topic vs 59-63% at 30 s on a 33-minute real
    # call (scripts/jev_spike/topic_quality.py).
    min_topic_gap_seconds: float = Field(default=30.0, ge=0.0, le=600.0)
    # Start of a session: the first round waits for this many words or this
    # many seconds since the first line, whichever comes first. Eight
    # seconds of a joined-mid-sentence call was too little to title it, and
    # speaker names are least certain in the first seconds.
    warmup_words: int = Field(default=40, ge=1, le=500)
    warmup_seconds: float = Field(default=20.0, ge=0.0, le=300.0)
    # The first topic line is a draft for this long: each round may rewrite
    # it (no beat break, no divider) instead of waiting for the topic gap.
    topic_settle_seconds: float = Field(default=60.0, ge=0.0, le=600.0)


class DeepLaneConfig(LaneConfig):
    """The deep lane: bigger model for lookups, fact-checks and tap actions."""

    model: str = "qwen2.5:14b-instruct-q4_K_M"
    max_tokens: int = Field(default=500, ge=32, le=4096)
    temperature: float = Field(default=0.3, ge=0.0, le=2.0)


class OllamaProviderConfig(BaseModel):
    # 127.0.0.1, not localhost: on this class of Windows machine `localhost`
    # resolves to ::1 first and Ollama listens on IPv4 only.
    endpoint: str = "http://127.0.0.1:11434"
    # KV cache size per request. The fast-lane prompt is ~2k tokens and the
    # deep lane's catch-up a few k; 8192 keeps both lanes loaded side by
    # side on a 24 GB card next to the speech models.
    num_ctx: int = Field(default=8192, ge=2048, le=131072)
    # How long Ollama keeps a model in VRAM after a call. Long enough that
    # both lanes stay warm for a whole conversation.
    keep_alive: str = "30m"


class OpenAICompatPresetConfig(BaseModel):
    base_url: str
    # Name of the environment variable holding the key. Keys are NEVER read
    # from YAML.
    api_key_env: str
    # Suggestions for the UI model picker; any model string is accepted.
    models: list[str] = Field(default_factory=list)
    # OpenRouter only: which upstream host serves each request. "latency"
    # picks the fastest-responding provider (best for the fast lane),
    # "throughput" the highest tokens/s, "price" the cheapest. Structured
    # output support is required of the chosen host either way.
    route: Literal["latency", "throughput", "price"] = "latency"
    # OpenRouter only: allowlist of upstream provider slugs (e.g.
    # "anthropic", "google-ai-studio") this preset is pinned to — see
    # openrouter.ai/models/<model>/providers for the slug of each model's
    # actual hosts. Empty = no extra restriction beyond zero-data-retention
    # (see OpenAICompatProvider, which always sends data_collection: deny).
    # A model with no host in this list will fail rather than fall back, so
    # keep it in sync with the models each lane actually uses.
    only_providers: list[str] = Field(default_factory=list)


class ProvidersConfig(BaseModel):
    ollama: OllamaProviderConfig = OllamaProviderConfig()
    openai: OpenAICompatPresetConfig = OpenAICompatPresetConfig(
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
        models=["gpt-5.4-mini", "gpt-5.6-luna"],
    )
    openrouter: OpenAICompatPresetConfig = OpenAICompatPresetConfig(
        base_url="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
        models=[
            # fast-lane picks (cheap, low latency)
            "openai/gpt-oss-120b",
            "google/gemini-2.5-flash-lite",
            "deepseek/deepseek-v4-flash",
            "google/gemini-3.1-flash-lite",
            "anthropic/claude-haiku-4.5",
            # deep-lane picks (smarter, slower)
            "anthropic/claude-sonnet-5",
            "google/gemini-3.5-flash",
            "openai/gpt-5.4-mini",
            "anthropic/claude-opus-5",
        ],
    )


class ModelPrice(BaseModel):
    """USD per 1M tokens. YAML keys: `in`, `out`, optional `cache_read`."""

    model_config = {"populate_by_name": True}

    input: float = Field(default=0.0, ge=0.0, alias="in")
    output: float = Field(default=0.0, ge=0.0, alias="out")
    cache_read: float | None = Field(default=None, ge=0.0)


def _default_prices() -> dict[str, ModelPrice]:
    # OpenRouter list prices fetched 2026-09-16 (openrouter.ai/api/v1/models).
    # OpenRouter also reports the real billed cost per call, which the ledger
    # prefers; these are the fallback and the source for estimates.
    # Keys match the model string; an OpenRouter "vendor/model" id also
    # matches a key equal to the part after the slash.
    return {
        "gpt-oss-120b": ModelPrice(input=0.037, output=0.17),
        "gemini-2.5-flash-lite": ModelPrice(input=0.10, output=0.40),
        "deepseek-v4-flash": ModelPrice(input=0.084, output=0.168),
        "gemini-3.1-flash-lite": ModelPrice(input=0.25, output=1.50),
        "claude-haiku-4.5": ModelPrice(input=1.00, output=5.00, cache_read=0.10),
        "claude-sonnet-5": ModelPrice(input=2.00, output=10.00, cache_read=0.20),
        "gemini-3.5-flash": ModelPrice(input=1.50, output=9.00, cache_read=0.15),
        "gpt-5.4-mini": ModelPrice(input=0.75, output=4.50, cache_read=0.075),
        "claude-opus-5": ModelPrice(input=5.00, output=25.00, cache_read=0.50),
        "gpt-5.6-luna": ModelPrice(input=0.20, output=1.20),
        "gemini-3.5-flash-lite": ModelPrice(input=0.30, output=2.50),
    }


class JevGateConfig(BaseModel):
    """Jev decision gate in front of the fast lane (WP11). TypeSafe's Jev
    answers typed yes/no / choice questions in ~0.2 s; the gate uses it to
    decide mode, topic change, lookups and plays, and only runs the
    fast-lane text call when something needs writing. Cloud: needs
    cloud_transcript_consent and the key in `api_key_env`. Toggle at
    runtime from the settings panel; this only seeds it."""

    enabled: bool = False
    endpoint: str = "https://api.typesafe.ai/v1/systemone"
    # Pinned: the thresholds below were tuned against this version.
    model: str = "jev-1.13.0"
    api_key_env: str = "TYPESAFE_API_KEY"
    # USD per 1M input tokens; output is free.
    price_per_mtok: float = Field(default=0.042, ge=0.0)
    # A slow gate is worse than none: past this the round runs ungated.
    timeout_seconds: float = Field(default=3.0, ge=0.5, le=30.0)
    beat_break_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    lookup_threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    play_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    # Still run a full text round at least this often so gist/catchup
    # stay fresh while the gate says "nothing to write".
    refresh_seconds: float = Field(default=60.0, ge=10.0, le=600.0)


class BrainConfig(BaseModel):
    """Two-lane brain + LLM providers (sidekick v3, WP1/WP2).

    Provider + model per lane can also be switched at runtime from the UI
    (PUT /api/brain/settings); those changes are saved to settings.yaml.
    """

    fast: FastLaneConfig = FastLaneConfig()
    deep: DeepLaneConfig = DeepLaneConfig()
    # Must be true before any cloud provider (openai / openrouter) is used:
    # with a cloud lane, the TEXT of the transcript window is sent to that
    # vendor. Audio never leaves the machine.
    cloud_transcript_consent: bool = False
    providers: ProvidersConfig = ProvidersConfig()
    jev: JevGateConfig = JevGateConfig()
    prices: dict[str, ModelPrice] = Field(default_factory=_default_prices)
    # Per-call HTTP timeout.
    timeout_seconds: float = Field(default=60.0, ge=5.0, le=600.0)

    @field_validator("prices", mode="after")
    @classmethod
    def _merge_default_prices(cls, v: dict[str, ModelPrice]) -> dict[str, ModelPrice]:
        # User entries add to / override the built-in table.
        return {**_default_prices(), **v}


class TurnConfig(BaseModel):
    """Speaker-turn aggregation knobs.

    The TurnAggregator buffers same-speaker utterances into a logical "turn"
    so the brain analyzes a full thought rather than VAD fragments. A turn
    closes on speaker change, sustained silence, or the hard duration cap.
    Used by both the v1 surviving aggregator and the v2 collab pipeline.
    """

    # Silence threshold to close an open turn. Lower = more responsive
    # analysis but more fragmentation; higher = better context but slower
    # arrival. 8s covers natural turn-taking on most conversations.
    turn_silence_seconds: float = Field(default=8.0, ge=0.01, le=60.0)
    # Hard cap on turn duration. A monologue still gets summarized every N
    # seconds rather than waiting indefinitely for the speaker to stop.
    turn_max_seconds: float = Field(default=30.0, ge=0.1, le=300.0)
    # Skip the brain entirely for turns under this word count. Higher =
    # more selective (substantive turns only), lower = more coverage but
    # more noise on filler.
    turn_min_words: int = Field(default=12, ge=1, le=100)


SourceName = Literal["notes", "web", "wikipedia"]
Chattiness = Literal["quiet", "normal", "chatty"]
LineTagLevel = Literal["off", "fun", "all"]


class LineTagsConfig(BaseModel):
    """Small tags on transcript lines: joking / sarcastic, and at `all`
    also excited / worried / frustrated / unsure. Spec:
    docs/superpowers/specs/2026-10-02-line-tags-design.md."""

    # The feature switch. False: no tagger is built, no model calls, and
    # the UI hides the Line tags choice. Needs a restart.
    enabled: bool = True
    # The user's choice (Settings → Conversation), saved to settings.yaml.
    # off = no tags and no calls.
    level: LineTagLevel = "off"
    # Tag the user's own lines too. Off: nobody wants their jokes graded.
    tag_user: bool = False
    # A round runs after this many new lines...
    min_new_lines: int = Field(default=3, ge=1, le=20)
    # ...or after this long with at least one new line.
    max_interval_seconds: float = Field(default=10.0, ge=2.0, le=120.0)
    # Recent lines the model reads per round (only new ones can be tagged).
    context_lines: int = Field(default=10, ge=2, le=40)
    # Turning tags on mid-call tags this many recent lines straight away.
    lookback_lines: int = Field(default=6, ge=0, le=40)
    min_confidence: float = Field(default=0.75, ge=0.0, le=1.0)
    max_per_round: int = Field(default=3, ge=1, le=10)


class CollabConfig(BaseModel):
    """Sidekick context: goal, lookup sources, chattiness. The LLM lanes
    live under `brain:`. Goal-driven (no persona), plays are suggestions
    (never "say this"), quote-don't-paraphrase. See PRODUCT.md and
    docs/sidekick-plan.md.
    """

    # Free-text goal: "1:1 with my manager", "customer call with Acme",
    # "brainstorm with design team — look up references they mention." The
    # brain reads this on every fast-lane round and deep-lane action.
    goal: str = ""
    # Which retrieval backends to consult. Defaults skip web (off by default
    # until the user opts in, since it hits the internet).
    sources: list[SourceName] = Field(default_factory=lambda: ["notes", "wikipedia"])
    # How often the brain offers plays and auto lookups: quiet doubles the
    # per-mode play cooldowns and halves the lookup budget, chatty does the
    # opposite. Adjustable live from the UI.
    chattiness: Chattiness = "normal"
    # Cap on AUTO lookups / fact-checks per rolling 60s at normal chattiness
    # (tap actions are not capped — you asked). Each one is a retrieval +
    # a deep-lane call.
    lookup_budget_per_minute: int = Field(default=6, ge=1, le=60)
    # Markdown directory indexed at startup for the notes lookup source.
    # None disables the notes source even if it's listed above.
    notes_path: Path | None = None
    # Names and terms this room uses that speech-to-text tends to mishear
    # ("Jev", "Claude", "Sonnet"). Merged with names read from the Discord
    # server; the brain writes these spellings in topics and plays.
    glossary: list[str] = Field(default_factory=list)
    # Optional tags on transcript lines (joking, sarcastic, feelings).
    line_tags: LineTagsConfig = LineTagsConfig()
    # Turn aggregation knobs — nested so the collab block stays coherent
    # while the v1-surviving TurnAggregator can read its own config object.
    turn: TurnConfig = TurnConfig()


class DiscordConfig(BaseModel):
    # When true, Sophist attempts to connect to the local Discord client via
    # its RPC IPC pipe. When Discord is running AND you're in a voice channel,
    # Sophist will use Discord's own speaker IDs (real usernames) instead of
    # the embedding-based diarization. Falls back gracefully to the embedding
    # registry when Discord isn't running or you're not in a voice channel.
    enabled: bool = False
    # Discord application Client ID.
    # LEAVE EMPTY (default) → Streamkit mode. Sophist uses Streamkit's
    # allowlisted client_id (207646673902501888). The Discord authorization
    # dialog will say "Authorize Streamkit?" — Streamkit is Discord's own
    # official streamer-overlay tool, and reusing its client_id is the
    # working pattern used by every Discord-overlay app on GitHub
    # (trigg/Discover, overlayed, etc.) because the rpc.voice.read scope
    # is allowlist-gated by Discord for new apps. Zero setup needed.
    #
    # SET to your own ID → custom-app mode. Use this only if Discord has
    # explicitly approved your app for rpc.voice.read (a slow, often-
    # rejected support process). You must also fill client_secret and have
    # `http://localhost` registered on OAuth2 → Redirects.
    client_id: str = ""
    # Required only when client_id is set (custom-app mode). Treat like a
    # password — anyone with this can impersonate your app.
    client_secret: str = ""
    # Required only when client_id is set. Must match a URI registered
    # under your Discord app's "OAuth2 → Redirects". The IPC flow doesn't
    # actually load this URL — Discord just validates the string.
    redirect_uri: str = "http://localhost"
    # Default behavior when capture starts:
    #   "auto" — use Discord IDs if RPC is connected and you're in a voice
    #            channel; fall back to embedding diarization otherwise
    #   "on"   — force Discord IDs (utterances skip diarization even when
    #            RPC has no current speaker — for those, label as "unknown")
    #   "off"  — ignore Discord entirely (use embedding diarization always);
    #            for analyzing non-Discord audio while Discord is open
    default_mode: Literal["auto", "on", "off"] = "auto"
    # Fallback window: when no Discord user is *currently* speaking (i.e.
    # _speaking_starts is empty because Discord fired SPEAKING_STOP), how
    # far back to look in the history for the most recent speaker before
    # giving up and falling through to embedding diarization.
    #
    # Discord emits SPEAKING_STOP very aggressively — any pause longer
    # than ~0.5 s mid-sentence triggers it, even though the same person is
    # about to continue speaking. With a tight window (the old 2.5 s)
    # every micro-pause caused the next audio chunk to fall through to
    # embedding diarization, spawning phantom Speaker_B / Speaker_C cards
    # even though Discord knew who was talking. 10 s covers natural
    # speech pauses without being so generous that we attribute notification
    # sounds or system audio to whoever last talked.
    speaker_attribution_window_seconds: float = Field(default=10.0, ge=0.5, le=30.0)
    # Drop SPEAKING events shorter than this duration as noise. Discord's
    # voice-activity detector fires SPEAKING_START on tiny mic blips (a
    # breath, a key tap, the noise gate flickering) — without filtering,
    # those blips can win out over the actual sustained speaker when chunks
    # overlap multiple lit-up users. 0.5 s catches accidental triggers
    # while still admitting short legitimate utterances like "yeah", "right".
    blip_filter_seconds: float = Field(default=0.5, ge=0.0, le=3.0)
    # A Discord name goes on a line only if that person was lit up for at
    # least min(attribution_min_overlap_seconds, attribution_min_coverage x
    # the line's length). Discord only reports changes, so someone already
    # talking when Sophist connects has no SPEAKING_START yet; without this
    # a 0.6 s mic blip from someone else "won" their whole 10 s line.
    # Below the bar the line falls back to voice matching ("Speaker A"),
    # which is renamed once Discord does recognise that voice.
    attribution_min_coverage: float = Field(default=0.3, ge=0.0, le=1.0)
    attribution_min_overlap_seconds: float = Field(default=1.5, ge=0.0, le=10.0)
    # OAuth2 scopes to request during AUTHORIZE.
    #
    # PER DISCORD'S DOCS, `rpc.voice.read` (the scope that actually gives
    # us SPEAKING_START / SPEAKING_STOP events) is "only available to
    # approved partners" — i.e. allowlist-gated. Discord removed the
    # self-serve allowlist application form years ago; the only path now
    # is emailing developer support (weeks to months, often rejected).
    # Without allowlisting, AUTHORIZE fails with a misleading
    # "Missing redirect_uri" error even when no redirect_uri is sent.
    #
    # The plain `rpc` scope IS auto-granted to app owners. Switch to
    # `["rpc"]` to verify the IPC plumbing works while you wait on the
    # allowlist (or to confirm allowlist is what's actually blocking you).
    # With `rpc` alone you won't get voice events — just confirmation that
    # AUTHORIZE returns a code and Sophist's integration is wired right.
    scopes: list[str] = Field(default_factory=lambda: ["rpc", "rpc.voice.read"])


class DiscordBotConfig(BaseModel):
    """Server-side Discord bot integration. Orthogonal to DiscordConfig (RPC):
    the bot is a separate Discord application that joins a voice channel and
    receives per-user audio over the voice gateway. Use this when Sophist
    needs to operate WITHOUT the user being physically at the machine with
    the Discord desktop client open, or when you want ground-truth per-user
    audio streams that bypass diarization entirely.
    """

    # When true, the bot connects to Discord's gateway at startup and waits
    # for `/sophist join` or `POST /api/discord_bot/join` to enter voice.
    enabled: bool = False
    # Discord bot token. Generate one at https://discord.com/developers/
    # applications → New Application → Bot tab. Treat like a password —
    # masked in /api/config and elided from __repr__ so tracebacks can't
    # leak it. REQUIRED when enabled=true.
    token: str = ""
    # Snowflake ID of the guild the bot operates in. v1 is single-guild
    # (slash commands register here only — instant registration vs the
    # hour-long global propagation). REQUIRED when enabled=true.
    guild_id: int = 0
    # Snowflake ID of the text channel that receives analysis posts when
    # `post_results_enabled` is true. If 0, posting is auto-disabled
    # regardless of the toggle. Right-click a channel in Discord (with
    # Developer Mode on) → Copy Channel ID.
    results_text_channel_id: int = 0
    # Default for the post-results toggle. Can be flipped at runtime via
    # `/sophist post-results <on|off>` or the web UI.
    post_results_enabled: bool = False
    # Required by Discord's developer terms for any bot that receives voice,
    # and by all-party-consent laws. Posted publicly right after the bot
    # joins voice; if it can't be posted anywhere the bot leaves again.
    # Keep it true: say what's kept (transcripts) and what isn't (audio).
    disclosure_message: str = (
        "Heads up: the person who invited me is running Sophist Collab, a "
        "note-taking tool, in this voice channel. While my name shows "
        "[TRANSCRIBING], what's said here is transcribed on their PC. "
        "Transcripts are saved there; audio is not. If you'd rather not be "
        "transcribed, say so, or ask them to run /sophist stop."
    )
    # Snowflake ID of the text channel where the disclosure lands.
    # 0 = the voice channel's own text chat, falling back to the channel
    # `/sophist join` was run from. Never an ephemeral reply.
    disclosure_text_channel_id: int = 0
    # Nickname marker shown for as long as the bot is transcribing (the
    # Craig-bot convention). The bot needs the Change Nickname permission;
    # without it, it refuses to transcribe.
    recording_nickname: str = Field(default="[TRANSCRIBING]", min_length=1, max_length=20)
    # Min interval between analysis-result posts in seconds. Throttles
    # bursty analysis events so the channel isn't flooded. Discord's own
    # rate limit (5 msgs / 5s per channel) is the hard wall above this.
    min_post_interval_seconds: float = Field(default=8.0, ge=1.0, le=300.0)
    # Min interval between conversation-synthesis posts. Synthesis is
    # already periodic (every analysis.synthesis_interval_seconds) so the
    # default here just defends against rare double-fires.
    min_synthesis_interval_seconds: float = Field(default=60.0, ge=5.0, le=3600.0)
    # The user's own Discord user ID. When set, utterances from this
    # user_id get the `capture.mic_display_name` ("You" by default)
    # treatment so the local user is labeled consistently with WASAPI
    # mic-mode capture. 0 = no override (user shows as their Discord
    # display name like everyone else in the channel).
    self_user_id: int = 0
    # Discord user IDs allowed to run `/sophist *` slash commands.
    # REQUIRED when enabled=true — the command surface fails CLOSED, so an
    # empty list makes every command inert. Discord's default for a command
    # group is @everyone, and these commands can move the bot into a voice
    # channel and transcribe it through your machine; an open default would
    # let any guild member record a conversation on your hardware.
    # `self_user_id` is granted implicitly when set.
    authorized_user_ids: list[int] = Field(default_factory=list)

    def __repr__(self) -> str:
        # Never let the raw token leak via tracebacks or default reprs.
        token_repr = "***" if self.token else "(unset)"
        return (
            f"DiscordBotConfig(enabled={self.enabled}, "
            f"guild_id={self.guild_id}, "
            f"results_text_channel_id={self.results_text_channel_id}, "
            f"post_results_enabled={self.post_results_enabled}, "
            f"token={token_repr})"
        )


class ServerConfig(BaseModel):
    # Localhost only by default. Change to 0.0.0.0 if you want LAN access.
    host: str = "127.0.0.1"
    port: int = 8765
    auth_token: str | None = None
    auto_open_browser: bool = True


class RecordingConfig(BaseModel):
    """Session recording (WP0). On capture start the recorder creates
    `<dir>/<local-timestamp>/` with `meta.json` (masked config snapshot),
    `transcript.jsonl` (every transcript.utterance) and `events.jsonl`
    (every collab.* and brain.* event). Feedback votes land in
    `feedback.jsonl`. Transcript text only — audio is never written unless
    `audio: true` (reserved for the STT bench; not wired yet).
    """

    enabled: bool = True
    # Relative paths resolve against the current working directory (the
    # repo root when launched via `uv run sophist start`). Gitignored.
    dir: str = "sessions"
    audio: bool = False
    # Sessions older than this many days are deleted at startup and when a
    # new session starts. 0 keeps them forever. Transcripts are other
    # people's words; don't keep them longer than you need them.
    retention_days: int = Field(default=30, ge=0)


class PerformanceConfig(BaseModel):
    """Keep Sophist from getting in the way of whatever else you're doing.

    Speech-to-text, diarization and voice detection run in this process.
    Their averages are small, but by default torch and ONNX Runtime start a
    busy-waiting worker thread per CPU core, which shows up as stutter in
    games, Discord, and IDEs. These defaults trade a little transcription
    latency for staying out of the way.
    """

    # Windows process priority. below_normal: your apps always win CPU time.
    # idle: only runs when the machine is otherwise idle (more lag).
    priority: Literal["normal", "below_normal", "idle"] = "below_normal"
    # CPU threads for torch / ONNX Runtime math. Most work is on the GPU;
    # 4 is plenty. Worker threads never spin-wait.
    cpu_threads: int = Field(default=4, ge=1, le=64)


class LoggingConfig(BaseModel):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    format: Literal["pretty", "json"] = "pretty"
    file: str | None = None


class Config(BaseModel):
    capture: CaptureConfig = CaptureConfig()
    transcription: TranscriptionConfig = TranscriptionConfig()
    diarization: DiarizationConfig = DiarizationConfig()
    brain: BrainConfig = BrainConfig()
    collab: CollabConfig = CollabConfig()
    discord: DiscordConfig = DiscordConfig()
    discord_bot: DiscordBotConfig = DiscordBotConfig()
    server: ServerConfig = ServerConfig()
    recording: RecordingConfig = RecordingConfig()
    performance: PerformanceConfig = PerformanceConfig()
    logging: LoggingConfig = LoggingConfig()

    # Where the Settings panel saves its changes (config/settings.yaml next
    # to the loaded config). None for a Config built in code: nothing saves.
    _user_settings_path: Path | None = PrivateAttr(default=None)
    # The config.yaml this was loaded from, to re-read it on a reset.
    _config_path: Path | None = PrivateAttr(default=None)
    # diarization.hf_token as written in the file. The running value is
    # replaced at startup by keys.apply_hf_token (a key saved in Settings →
    # Keys wins), so Settings needs the original to say where it came from.
    _hf_token_in_file: str | None = PrivateAttr(default=None)

    @property
    def user_settings_path(self) -> Path | None:
        return self._user_settings_path

    @property
    def config_path(self) -> Path | None:
        return self._config_path

    @property
    def hf_token_in_file(self) -> str:
        return self._hf_token_in_file if self._hf_token_in_file is not None else self.diarization.hf_token


def load_config(path: str | Path = "config/config.yaml") -> Config:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(
            f"Config not found at {p}. Run:\n"
            f"  copy config\\config.example.yaml config\\config.yaml\n"
            f"then save your Hugging Face token with: uv run sophist keys set HF_TOKEN"
        )
    # Force UTF-8. Python's default text mode on Windows uses the ANSI code
    # page (cp1252), which chokes on the em-dashes, arrows, and ≈ in the
    # example config. Any editor that writes UTF-8 (VS Code, most others)
    # produces bytes cp1252 rejects — so an unspecified encoding is a
    # first-run trap on Windows.
    with p.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    _warn_retired_keys(raw)
    settings_path = settings_path_for(p)
    saved = read_user_settings(settings_path)
    if saved:
        # Say so: an edit to config.yaml for one of these keys has no effect
        # while the saved value is here.
        logger.info("config.user_settings", path=str(settings_path), overrides=flatten_keys(saved))
        raw = deep_merge(raw, saved)
    cfg = Config(**raw)
    # Back-compat for the pre-mic config field `capture.device_index`. If the
    # user hasn't set the new `loopback_device_index`, promote the old value
    # and warn loudly once. Drop the alias entirely in v0.2.
    if cfg.capture.device_index is not None and cfg.capture.loopback_device_index is None:
        logger.warning(
            "config.deprecated_field",
            field="capture.device_index",
            replacement="capture.loopback_device_index",
            value=cfg.capture.device_index,
        )
        cfg = cfg.model_copy(update={
            "capture": cfg.capture.model_copy(update={
                "loopback_device_index": cfg.capture.device_index,
            }),
        })
    cfg._user_settings_path = settings_path
    cfg._config_path = p
    cfg._hf_token_in_file = cfg.diarization.hf_token
    return cfg


def _warn_retired_keys(raw: dict[str, object]) -> None:
    """Old keys are ignored (pydantic drops unknown fields); say so once so
    someone editing them isn't left wondering why nothing changes."""
    if "llm" in raw:
        logger.warning(
            "config.retired_block",
            block="llm",
            replacement="brain (brain.fast / brain.deep / brain.providers.ollama.endpoint)",
        )
    collab = raw.get("collab")
    if isinstance(collab, dict):
        for key, repl in (
            ("verbosity", "collab.chattiness"),
            ("argue_mode", "debate mode (detected automatically, or pinned from the UI)"),
            ("summary_interval_seconds", "brain.fast.max_interval_seconds"),
        ):
            if key in collab:
                logger.warning("config.retired_key", key=f"collab.{key}", replacement=repl)


# Fields whose values are masked whenever config is surfaced (dev console
# /api/config, session meta.json). `token` covers the Discord bot token.
_MASKED_KEYS = frozenset(
    {"hf_token", "auth_token", "api_key", "password", "token", "client_secret"}
)


def mask_secrets(obj: object) -> object:
    """Recursively walk a config dump, masking sensitive string values."""
    if isinstance(obj, dict):
        out: dict[str, object] = {}
        for k, v in obj.items():
            if k in _MASKED_KEYS and isinstance(v, str) and v:
                # Enough prefix to recognise the secret without leaking it.
                out[k] = v[:3] + "*" * max(0, len(v) - 3) if len(v) > 3 else "***"
            else:
                out[k] = mask_secrets(v)
        return out
    if isinstance(obj, list):
        return [mask_secrets(v) for v in obj]
    return obj


def masked_config_dump(cfg: Config) -> dict[str, object]:
    dumped = mask_secrets(cfg.model_dump(mode="json"))
    assert isinstance(dumped, dict)
    return dumped

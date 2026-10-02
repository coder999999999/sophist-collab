"""Sophist CLI."""

from __future__ import annotations

import asyncio
import sys
import webbrowser
from pathlib import Path
from urllib.parse import urlencode

import click
import httpx
import structlog
import uvicorn
from rich.console import Console
from rich.table import Table

from .capture.app_capture import (
    EXIT_UNSUPPORTED,
    HELPER_PATH,
    AppCapture,
    AppCaptureError,
    exit_message,
    helper_available,
)
from .capture.vad import VadSegmenter
from .capture.windows import WasapiCapture
from .config import Config, DiarizationConfig, TranscriptionConfig, load_config
from .context import Context
from .diarization.embedder import SpeakerEmbedder
from .diarization.factory import build_diarizer
from .diarization.pyannote import PyannoteDiarizer
from .diarization.speaker_registry import SpeakerRegistry
from .keys import KeySpec
from .orchestrator import CaptureOrchestrator
from .server import create_app
from .server.llm_log import LLMCallLog
from .server.log_buffer import LogRingBuffer, build_log_processor
from .server.metrics import MetricsCollector
from .server.security import APP_HOST
from .transcription import build_transcriber

console = Console()
logger = structlog.get_logger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_STATIC = REPO_ROOT / "web" / "static"


@click.group()
def main() -> None:
    """Sophist Collab — a local conversation sidekick."""
    _force_utf8_stdio()


def _force_utf8_stdio() -> None:
    """Make ✓/✗ output safe when stdout is not a UTF-8 console.

    Launched from a shortcut, a service, or with output redirected, Windows
    hands Python a cp1252 stream and rich crashes on the first check mark.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _require_windows() -> None:
    """Bail immediately if we're not on Windows. Sophist is Windows-only."""
    if sys.platform != "win32":
        console.print("[red]✗ Sophist is Windows-only.[/red]")
        console.print(f"  Detected platform: {sys.platform}")
        console.print("  See PRODUCT.md for the explicit non-goal policy.")
        sys.exit(1)


@main.command()
@click.option("--config", "config_path", default="config/config.yaml", show_default=True)
def start(config_path: str) -> None:
    """Start Sophist: load config, spin up the server, begin capture pipeline."""
    _require_windows()
    try:
        cfg = load_config(config_path)
    except FileNotFoundError as e:
        console.print(f"[red]✗[/red] {e}")
        sys.exit(1)
    except Exception as e:
        console.print(f"[red]✗ Invalid config:[/red] {e}")
        _print_user_settings_hint(Path(config_path))
        sys.exit(1)

    from .keys import apply_hf_token
    from .performance import apply_process_limits

    apply_hf_token(cfg)
    apply_process_limits(cfg.performance)

    # Brain provider check BEFORE loading any models: a cloud lane without
    # consent or without a key is a config error, not a runtime surprise.
    from .collab.jev import JevClient
    from .collab.providers import BrainSettings, build_providers
    brain_errors = BrainSettings(
        cfg.brain, build_providers(cfg.brain), jev=JevClient(cfg.brain.jev)
    ).startup_errors()
    if brain_errors:
        for err in brain_errors:
            console.print(f"[red]✗[/red] {err}")
        _print_user_settings_hint(Path(config_path))
        sys.exit(1)

    ctx = Context.create(cfg)

    try:
        asyncio.run(_run(ctx))
    except KeyboardInterrupt:
        console.print("\n[yellow]Shutting down.[/yellow]")
    except RuntimeError as e:
        console.print(f"[red]✗[/red] {e}")
        sys.exit(1)


def _print_user_settings_hint(config_path: Path) -> None:
    """A value that fails may come from the Settings panel, not config.yaml."""
    from .user_settings import settings_path_for

    saved = settings_path_for(config_path)
    if saved.exists():
        console.print(
            f"[dim]Choices made in the Settings panel are saved in {saved} and override "
            f"config.yaml. Delete that file to go back to config.yaml as written.[/dim]"
        )


async def _run(ctx: Context) -> None:
    cfg = ctx.config

    # Wire the structlog log capture for the dev console (P5 §5c). Adding
    # the processor here means anything logged during model loading is
    # already in the buffer by the time the UI opens.
    ctx.log_buffer = LogRingBuffer(maxlen=2000)
    structlog.configure(
        processors=[
            *structlog.get_config()["processors"][:-1],
            build_log_processor(ctx.log_buffer, ctx.bus.publish),
            structlog.get_config()["processors"][-1],
        ]
    )

    console.print("[bold]Loading models...[/bold]")

    # Build both capture instances + both VADs unconditionally. Whether the
    # mic is actually opened is decided at start() time by mic_device_index;
    # this way the user can pick a mic from the UI without restarting the app
    # even if their config has mic_device_index: null.
    ctx.capture_loopback = WasapiCapture(sample_rate=cfg.capture.sample_rate, kind="loopback")
    ctx.capture_mic = WasapiCapture(sample_rate=cfg.capture.sample_rate, kind="input")
    if helper_available():
        ctx.capture_app = AppCapture(sample_rate=cfg.capture.sample_rate)
    else:
        logger.warning("app_capture.helper_missing", path=str(HELPER_PATH))

    ctx.transcriber = build_transcriber(cfg.transcription)
    await ctx.transcriber.load()
    stt = ctx.transcriber.info()
    console.print(
        f"[green]✓[/green] Transcriber loaded ({stt['backend']}: {stt.get('model', '?')}, "
        f"{stt.get('provider', '?')} on {stt.get('device', '?')})"
    )

    diarizer_model: str
    if cfg.diarization.backend == "sortformer":
        # Opt-in. Stable arrival-order labels, so no embedder and no
        # cosine registry matching for loopback (orchestrator skips them).
        sf = cfg.diarization.sortformer
        sortformer = build_diarizer(cfg.diarization)
        await sortformer.load()
        ctx.diarizer = sortformer
        diarizer_model = f"streaming sortformer 4spk-v2 ({sf.latency_mode})"
        console.print(
            f"[green]✓[/green] Diarizer loaded ({diarizer_model}, NeMo-Speech.cpp on cuda, "
            "max 4 speakers)"
        )
    else:
        diarizer = PyannoteDiarizer(cfg.diarization)
        await diarizer.load()
        ctx.diarizer = diarizer
        diarizer_model = diarizer.active_pipeline
        console.print(
            f"[green]✓[/green] Diarizer loaded ({diarizer.active_pipeline}, cuda, exclusive output)"
        )
        if diarizer.fallback_notice:
            console.print(f"[yellow]![/yellow] {diarizer.fallback_notice}")

        # Reuses the diarization pipeline's embedding network when it exposes
        # one; falls back to loading wespeaker standalone.
        embedder = SpeakerEmbedder(cfg.diarization, shared_from=diarizer)
        await embedder.load()
        ctx.embedder = embedder
        console.print(f"[green]✓[/green] Speaker embedder loaded ({embedder.source})")

    ctx.speaker_registry = SpeakerRegistry(
        threshold=cfg.diarization.embedding_threshold,
        threshold_short=cfg.diarization.embedding_threshold_short,
        short_segment_seconds=cfg.diarization.short_segment_seconds,
        recent_fallback_seconds=cfg.diarization.recent_fallback_seconds,
        centroid_update_threshold=cfg.diarization.centroid_update_threshold,
        max_speakers=cfg.diarization.max_speakers,
    )

    # Two VAD instances — one per stream. silero's `model.reset_states()` is
    # called at every silence boundary, so sharing one model between streams
    # would corrupt state. Each is ~17 MB on CPU, loads in well under a second.
    ctx.vad_loopback = VadSegmenter(
        silence_threshold_seconds=cfg.transcription.vad_silence_seconds,
        min_chunk_seconds=cfg.transcription.min_chunk_seconds,
        min_bypass_seconds=cfg.transcription.min_bypass_seconds,
    )
    ctx.vad_loopback.load()
    ctx.vad_mic = VadSegmenter(
        silence_threshold_seconds=cfg.transcription.vad_silence_seconds,
        min_chunk_seconds=cfg.transcription.min_chunk_seconds,
        # Your own short replies ("yes", "sure") matter; loopback noise
        # filtering doesn't apply to a single known speaker.
        min_bypass_seconds=min(cfg.transcription.min_bypass_seconds, 0.4),
    )
    ctx.vad_mic.load()
    console.print("[green]✓[/green] VAD loaded (silero, CPU, x2)")
    if cfg.transcription.partials:
        console.print(
            f"[green]✓[/green] Streaming partials on (every {cfg.transcription.partial_interval_ms} ms, "
            "yields to final chunks and local LLM rounds)"
        )

    # Dev console (P5 §5e): track LLM calls server-side so the modal can
    # fetch full prompts. Bus + log are wired into the brain once Phase 1
    # lands the collab pipeline.
    ctx.llm_log = LLMCallLog(maxlen=200)

    # Dev console (§5f): stage metrics collector. Tabs subscribe to its
    # pipeline.stage_metrics events at 2Hz.
    ctx.metrics = MetricsCollector(ctx.bus)
    # Static stage info — model names, devices, etc.
    ctx.metrics.stage("transcribe").set_info(**ctx.transcriber.info())
    ctx.metrics.stage("diarize").set_info(model=diarizer_model, device="cuda")
    ctx.metrics.stage("llm").set_info(
        model=f"fast {cfg.brain.fast.provider}:{cfg.brain.fast.model} · "
        f"deep {cfg.brain.deep.provider}:{cfg.brain.deep.model}"
    )

    # Sidekick brain: fast lane + deep lane. open() starts the always-on
    # listener (utterance ring, capture state); the fast-lane loop starts
    # with capture.
    from .collab import CollabPipeline
    ctx.collab_pipeline = CollabPipeline(ctx_config=cfg, bus=ctx.bus)
    # Dev console LLM tab: full prompts/replies keyed by ledger call id.
    ctx.collab_pipeline.ledger.llm_log = ctx.llm_log
    await ctx.collab_pipeline.open()
    fast, deep = cfg.brain.fast, cfg.brain.deep
    console.print(
        f"[green]✓[/green] Brain ready · fast {fast.provider}:{fast.model} · deep {deep.provider}:{deep.model}"
    )

    ctx.orchestrator = CaptureOrchestrator(ctx)

    # Session recording (WP0): follows capture.state, writes
    # sessions/<ts>/{meta.json,transcript.jsonl,events.jsonl}.
    from .recording import SessionRecorder
    ctx.recorder = SessionRecorder(ctx.bus, cfg)
    await ctx.recorder.open()
    if cfg.recording.enabled:
        console.print(f"[green]✓[/green] Session recording on → {cfg.recording.dir}/")

    # Discord RPC: optional, fails open. If the user configured Discord
    # credentials we attempt to connect; if Discord isn't running, we log
    # and continue — the embedding-based pipeline still works.
    if cfg.discord.enabled:
        from .integrations.discord_rpc import DiscordRPCClient
        ctx.discord_rpc = DiscordRPCClient(config=cfg.discord, bus=ctx.bus)
        try:
            await ctx.discord_rpc.start()
            if ctx.discord_rpc.connected:
                console.print(
                    f"[green]✓[/green] Discord RPC connected"
                    f"{' · in voice channel: ' + (ctx.discord_rpc.current_channel_name or '?') if ctx.discord_rpc.current_channel_id else ' · not in a voice channel'}"
                )
            else:
                console.print(
                    "[yellow]![/yellow] Discord RPC: not connected (Discord client not running, or credentials missing). "
                    "Falling back to embedding diarization."
                )
        except Exception as e:
            console.print(f"[yellow]![/yellow] Discord RPC failed to start: {e}")

    # Discord bot (server-side): optional, orthogonal to RPC. Joins voice
    # channels as its own application and receives per-user PCM streams.
    # See `config/config.example.yaml`'s discord_bot block for setup.
    if cfg.discord_bot.enabled:
        # Fail-fast on missing credentials — opaque py-cord errors are
        # worse than a clear "set this in config" message.
        if not cfg.discord_bot.token:
            console.print(
                "[red]✗ discord_bot.enabled=true but token is empty.[/red] "
                "Set it in config.yaml or disable the integration."
            )
            sys.exit(1)
        if not cfg.discord_bot.guild_id:
            console.print(
                "[red]✗ discord_bot.enabled=true but guild_id is 0.[/red] "
                "Set it in config.yaml (right-click your server → Copy Server ID "
                "with Developer Mode on)."
            )
            sys.exit(1)

        from .integrations.discord_bot import DiscordBotClient
        from .integrations.discord_bot.orchestrator import BotCaptureOrchestrator

        ctx.discord_bot = DiscordBotClient(
            ctx=ctx,
            bus=ctx.bus,
            config=cfg.discord_bot,
        )
        ctx.bot_orchestrator = BotCaptureOrchestrator(ctx)
        try:
            await ctx.discord_bot.start()
            if ctx.discord_bot.connected:
                console.print(
                    f"[green]✓[/green] Discord bot online "
                    f"(guild_id={cfg.discord_bot.guild_id})"
                )
            else:
                console.print(
                    "[yellow]![/yellow] Discord bot: gateway not ready after timeout. "
                    "Check the token + intents on the developer portal."
                )
        except Exception as e:
            console.print(f"[red]✗[/red] Discord bot failed to start: {e}")
            # Don't exit — let the user still use WASAPI capture if they want.

    app = create_app(ctx, static_dir=WEB_STATIC)

    url = f"http://{APP_HOST}:{cfg.server.port}"
    console.print(f"\n[green]✓[/green] Ready. Web UI: [link]{url}[/link]")
    console.print("  Select an audio device and click Start in the browser.")

    if cfg.server.auto_open_browser:
        try:
            # With server.auth_token set, the first visit carries it once and
            # the server swaps it for a cookie (server/security.py).
            auth = cfg.server.auth_token
            webbrowser.open(f"{url}/?{urlencode({'auth': auth})}" if auth else url)
        except Exception:
            pass

    # Start the 2Hz metrics publisher for the Pipeline tab.
    await ctx.metrics.start()

    server_config = uvicorn.Config(
        app,
        host=cfg.server.host,
        port=cfg.server.port,
        log_level=cfg.logging.level.lower(),
    )
    server = uvicorn.Server(server_config)
    try:
        await server.serve()
    finally:
        # Shut down the metrics publisher cleanly when uvicorn exits.
        if ctx.metrics is not None:
            await ctx.metrics.stop()
        if ctx.collab_pipeline is not None:
            await ctx.collab_pipeline.close()
        if ctx.recorder is not None:
            await ctx.recorder.close()
        if ctx.discord_rpc is not None:
            await ctx.discord_rpc.stop()
        if ctx.discord_bot is not None:
            await ctx.discord_bot.stop()


@main.command()
@click.option("--config", "config_path", default="config/config.yaml", show_default=True)
def doctor(config_path: str) -> None:
    """Check the install: config valid? ollama reachable? models pulled?"""
    asyncio.run(_doctor(config_path))


async def _doctor(config_path: str) -> None:
    ok = True

    if sys.platform == "win32":
        console.print("[green]✓[/green] platform: Windows")
    else:
        console.print(f"[red]✗[/red] platform: {sys.platform} (Sophist is Windows-only)")
        ok = False

    try:
        import torch
        if torch.cuda.is_available():
            name = torch.cuda.get_device_name(0)
            vram = torch.cuda.get_device_properties(0).total_memory / 1024 / 1024
            console.print(f"[green]✓[/green] CUDA available: {name} ({vram:.0f} MB)")
        else:
            console.print("[red]✗[/red] CUDA not available. Install the CUDA build of torch.")
            ok = False
    except ImportError:
        console.print("[yellow]![/yellow] torch not installed yet. Run install.ps1 first.")
        ok = False

    from .keys import apply_hf_token

    try:
        cfg = load_config(config_path)
        console.print("[green]✓[/green] config loaded")
    except FileNotFoundError as e:
        console.print(f"[red]✗[/red] {e}")
        return
    except Exception as e:
        console.print(f"[red]✗ Invalid config:[/red] {e}")
        return

    if not await _doctor_brain(cfg):
        ok = False

    if not _doctor_transcription(cfg.transcription):
        ok = False

    if cfg.transcription.partials:
        console.print(
            f"[green]✓[/green] streaming partials: on, every {cfg.transcription.partial_interval_ms} ms "
            "(skipped while other GPU work runs)"
        )
    else:
        console.print("[dim]·[/dim] streaming partials: off (transcription.partials: false)")

    if cfg.diarization.backend == "sortformer":
        if not _doctor_sortformer(cfg.diarization):
            ok = False
    elif (hf_source := apply_hf_token(cfg)) is None:
        console.print(
            "[yellow]![/yellow] No Hugging Face token; diarization will fail. Get a read token at "
            "https://huggingface.co/settings/tokens, then run: uv run sophist keys set HF_TOKEN"
        )
        ok = False
    else:
        where = {"saved": "saved in Settings → Keys", "config": "diarization.hf_token in config.yaml",
                 "env": "HF_TOKEN environment variable"}[hf_source]
        console.print(f"[green]✓[/green] Hugging Face token ({where})")
        if not await _doctor_diarization(cfg.diarization.pipeline, cfg.diarization.hf_token):
            ok = False

    if ok:
        console.print("\n[green]All checks passed. Ready to start.[/green]")
    else:
        console.print("\n[yellow]Fix the issues above before running 'sophist start'.[/yellow]")


def _doctor_transcription(tcfg: TranscriptionConfig) -> bool:
    """Report the STT backend, the execution provider it will really get, and
    the GPU. Cheap: no full model load (Parakeet is probed with a 1 MB ONNX
    session, faster-whisper with CTranslate2's CUDA device count)."""
    if tcfg.backend == "parakeet":
        from .transcription.parakeet_onnx import parakeet_cache_status, probe_cuda_provider

        label = f"parakeet ({tcfg.parakeet_model}, {tcfg.parakeet_quantization})"
        probe = probe_cuda_provider()
        if not probe.ok:
            console.print(f"[red]✗[/red] transcription backend: {label}: CUDA provider unavailable")
            console.print(f"  {probe.detail or 'providers: ' + ', '.join(probe.providers)}")
            console.print(
                "  Fix: run `uv sync` (installs onnxruntime-gpu 1.24.x for CUDA 12 / cuDNN 9 "
                "and removes CPU-only onnxruntime), or set transcription.backend: faster_whisper"
            )
            return False
        console.print(
            f"[green]✓[/green] transcription backend: {label} on {probe.providers[0]} "
            f"(onnxruntime-gpu {probe.onnxruntime_version}) — {probe.device_name}"
        )
        cached, where = parakeet_cache_status(tcfg.parakeet_model, tcfg.parakeet_quantization)
        if cached:
            console.print(f"[green]✓[/green] Parakeet weights cached: {where}")
        else:
            console.print(
                f"[yellow]![/yellow] Parakeet weights not downloaded yet ({where}). "
                "The first `sophist start` downloads them from Hugging Face "
                "(~2.5 GB fp32, ~0.7 GB int8)."
            )
        return True

    label = f"faster_whisper ({tcfg.model}, {tcfg.compute_type})"
    try:
        import ctranslate2  # type: ignore[import-untyped]
        import torch
    except ImportError as e:
        console.print(f"[red]✗[/red] transcription backend: {label}: {e}. Run: uv sync")
        return False
    if ctranslate2.get_cuda_device_count() < 1 or not torch.cuda.is_available():
        console.print(f"[red]✗[/red] transcription backend: {label}: CTranslate2 sees no CUDA device")
        console.print("  Fix: update the NVIDIA driver, then run `uv sync`.")
        return False
    console.print(
        f"[green]✓[/green] transcription backend: {label} on CUDA "
        f"(CTranslate2 {ctranslate2.__version__}) — {torch.cuda.get_device_name(0)}"
    )
    return True


def _doctor_sortformer(dcfg: DiarizationConfig) -> bool:
    """diarization.backend: sortformer. Check the hand-installed NeMo-Speech.cpp
    runtime (dir, DLL loads) and the model file. Never downloads anything and
    never creates a CUDA context."""
    from .diarization.sortformer_stream import (
        gguf_status,
        probe_runtime,
        resolve_runtime_bin,
        setup_steps,
    )

    sf = dcfg.sortformer
    console.print(
        f"[green]✓[/green] diarization backend: sortformer (streaming 4spk-v2, latency_mode {sf.latency_mode}, "
        "max 4 speakers; mic stays 'You', Discord attribution unchanged)"
    )
    ok = True
    probe = probe_runtime(sf.runtime_dir)
    if probe.loadable:
        console.print(f"[green]✓[/green] NeMo-Speech.cpp {probe.version}: {probe.dll_path}")
    else:
        where = sf.runtime_dir or resolve_runtime_bin(None).parent
        if not probe.dll_found:
            console.print(f"[red]✗[/red] NeMo-Speech.cpp runtime not found in {where}")
        else:
            console.print(f"[red]✗[/red] NeMo-Speech.cpp runtime is present but does not load: {probe.detail}")
        console.print("  Sophist never downloads executables. Install it by hand:")
        for i, step in enumerate(setup_steps(sf.runtime_dir), 1):
            console.print(f"  {step}" if step.startswith("  ") else f"  {i}. {step}")
        console.print("  Or set diarization.backend: pyannote in config/config.yaml.")
        ok = False

    have_model, where_model = gguf_status(sf.gguf_path)
    if have_model:
        console.print(f"[green]✓[/green] Sortformer model: {where_model}")
    elif sf.gguf_path is not None:
        console.print(f"[red]✗[/red] {where_model}")
        ok = False
    else:
        console.print(f"[yellow]![/yellow] Sortformer model: {where_model}")
    return ok


async def _doctor_diarization(pipeline_id: str, token: str) -> bool:
    """Report the diarization pipeline + device and check gated-repo access.

    Uses huggingface_hub.auth_check (metadata only, no weight download), so
    it is cheap and tells the user exactly which terms page to accept.
    """
    from .diarization.pyannote import required_repos

    ok = True
    try:
        import torch
        device = (
            f"cuda:0 ({torch.cuda.get_device_name(0)})"
            if torch.cuda.is_available()
            else "none (CUDA unavailable, diarization will fail)"
        )
    except ImportError:
        device = "none (torch not installed)"
    console.print(f"[green]✓[/green] diarization pipeline: {pipeline_id} · device: {device}")

    try:
        from .diarization._pyannote_env import import_pyannote
        pa = import_pyannote()
        console.print(f"[green]✓[/green] pyannote.audio {pa.__version__} (telemetry disabled)")
    except RuntimeError as e:
        console.print(f"[red]✗[/red] {e}")
        return False

    try:
        from huggingface_hub import auth_check
        from huggingface_hub.errors import GatedRepoError, RepositoryNotFoundError
    except ImportError:
        console.print("[yellow]![/yellow] huggingface_hub too old to check model access. Run: uv sync")
        return False

    def _check(repo: str) -> str | None:
        try:
            auth_check(repo, token=token)
        except GatedRepoError:
            return (
                f"terms not accepted for {repo}. Open https://huggingface.co/{repo} "
                "while logged in and click 'Agree and access repository'."
            )
        except RepositoryNotFoundError:
            return (
                f"{repo} not found or hf_token is invalid. Check diarization.pipeline "
                "and create a read token at https://huggingface.co/settings/tokens"
            )
        except Exception as e:  # network etc.
            return f"could not check access to {repo}: {e}"
        return None

    from .diarization.pyannote import COMMUNITY_1, LEGACY_3_1

    loop = asyncio.get_running_loop()
    for repo in required_repos(pipeline_id):
        problem = await loop.run_in_executor(None, _check, repo)
        if problem is None:
            console.print(f"[green]✓[/green] Hugging Face access: {repo}")
            continue
        if pipeline_id == COMMUNITY_1 and "terms not accepted" in problem:
            fallback_problems = [
                p for p in [await loop.run_in_executor(None, _check, r) for r in required_repos(LEGACY_3_1)] if p
            ]
            if not fallback_problems:
                console.print(
                    f"[yellow]![/yellow] Hugging Face access: {problem} "
                    f"Until then Sophist falls back to {LEGACY_3_1}, which you already have."
                )
                continue
        console.print(f"[red]✗[/red] Hugging Face access: {problem}")
        ok = False
    return ok


async def _doctor_brain(cfg: Config) -> bool:
    """Provider availability for the two-lane brain, in doctor's style."""
    import os

    from .collab.providers import BrainSettings, build_providers

    ok = True
    brain = cfg.brain
    endpoint = brain.providers.ollama.endpoint
    local_models: list[str] | None = None
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            r = await client.get(f"{endpoint}/api/tags")
            r.raise_for_status()
            local_models = [m["name"] for m in r.json().get("models", [])]
            console.print(f"[green]✓[/green] ollama reachable at {endpoint}")
        except Exception:
            console.print(
                f"[red]✗[/red] ollama not reachable at {endpoint}. Start Ollama "
                "(or fix brain.providers.ollama.endpoint; use 127.0.0.1, not localhost)."
            )

    for lane_name, lane in (("fast", brain.fast), ("deep", brain.deep)):
        label = f"brain.{lane_name}: {lane.provider} · {lane.model}"
        if lane.provider != "ollama":
            console.print(f"[green]✓[/green] {label} (cloud)")
            continue
        if local_models is None:
            console.print(f"[red]✗[/red] {label} — Ollama unreachable")
            ok = False
        elif lane.model in local_models:
            # Exact match only: a family-prefix match would pass qwen2.5:3b
            # when the lane wants qwen2.5:14b and then 404 at runtime.
            console.print(f"[green]✓[/green] {label}")
        else:
            console.print(f"[yellow]![/yellow] {label} — model not installed. Run: ollama pull {lane.model}")
            if local_models:
                console.print(f"  Installed models: {', '.join(local_models)}")
            ok = False

    from .collab.retrieval.web import BRAVE_KEY_ENV
    from .keys import resolve_key

    def key_from(name: str) -> str | None:
        source = resolve_key(name)[1]
        return {"saved": "saved in Settings → Keys", "env": f"{name} is set"}.get(source or "")

    for pid in ("openai", "openrouter"):
        preset = getattr(brain.providers, pid)
        found = key_from(preset.api_key_env)
        if found:
            console.print(f"[green]✓[/green] {pid}: key {found} (cloud, opt-in)")
        else:
            console.print(f"[dim]·[/dim] {pid}: no key (cloud provider unavailable; optional — add one in Settings → Keys)")

    found = key_from(BRAVE_KEY_ENV)
    if found:
        console.print(f"[green]✓[/green] web lookups: Brave Search (key {found})")
    else:
        console.print(
            "[dim]·[/dim] web lookups: no Brave key; falling back to DuckDuckGo scrape "
            "(often bot-blocked). Free key: https://brave.com/search/api/, then Settings → Keys"
        )

    if brain.cloud_transcript_consent:
        console.print("[yellow]![/yellow] brain.cloud_transcript_consent: true — transcript text may be sent to cloud lanes")
    else:
        console.print("[green]✓[/green] brain.cloud_transcript_consent: false (transcript text stays local)")

    found = key_from(brain.jev.api_key_env)
    if found:
        state = "on" if brain.jev.enabled else "off (switch it on in Settings → Models)"
        console.print(f"[green]✓[/green] Jev gate: key {found} (cloud, opt-in); {state}")
    else:
        console.print("[dim]·[/dim] Jev gate: no TypeSafe key (optional; https://typesafe.ai, then Settings → Keys)")

    from .collab.jev import JevClient

    for err in BrainSettings(brain, build_providers(brain), jev=JevClient(brain.jev)).startup_errors():
        console.print(f"[red]✗[/red] {err}")
        ok = False
    return ok


@main.command()
@click.option("--config", "config_path", default="config/config.yaml", show_default=True)
@click.option(
    "--session",
    default=None,
    help="sessions\\<ts> folder, transcript.jsonl, or a 'Name: line' script (.txt/.md). "
    "Default: newest recorded session, else the bundled fixture.",
)
@click.option("--fixture", is_flag=True, help="Use the bundled 5-minute Atlas meeting fixture.")
@click.option("--fast", multiple=True, metavar="PROVIDER:MODEL", help="Fast lane to try (repeatable).")
@click.option("--deep", multiple=True, metavar="PROVIDER:MODEL", help="Deep lane to try (repeatable).")
@click.option("--judge", default=None, metavar="PROVIDER:MODEL", help="Judge model. Default: the configured deep lane.")
@click.option("--no-judge", is_flag=True, help="Skip quality scoring.")
@click.option("--taps", type=click.IntRange(0, 30), default=0, show_default=True, help="Tap actions to fire per combo (exercises the deep lane).")
@click.option(
    "--speed",
    type=click.FloatRange(min=0.0),
    default=1.0,
    show_default=True,
    help="Brain time charged to the conversation clock (1 = like a live call, 0 = ignore model latency). Silence is always skipped.",
)
@click.option("--max-combos", type=click.IntRange(1, 100), default=12, show_default=True)
@click.option("--sources", default=None, help="Comma list of notes,wikipedia,web or 'none'. Default: collab.sources.")
@click.option("--goal", default=None, help="Override the conversation goal.")
@click.option("--yes-send-transcript", is_flag=True, help="Allow cloud lanes to receive transcript text for this run.")
@click.option("--dry-run", is_flag=True, help="Estimate rounds, tokens and $ per combo without calling any model.")
@click.option("--no-warmup", is_flag=True, help="Don't pre-load local models before timing them.")
@click.option("--out", "out_dir", default="bench", show_default=True, help="Where report.md and results.json go.")
@click.option("-v", "--verbose", is_flag=True, help="Show brain logs while replaying.")
def bench(
    config_path: str,
    session: str | None,
    fixture: bool,
    fast: tuple[str, ...],
    deep: tuple[str, ...],
    judge: str | None,
    no_judge: bool,
    taps: int,
    speed: float,
    max_combos: int,
    sources: str | None,
    goal: str | None,
    yes_send_transcript: bool,
    dry_run: bool,
    no_warmup: bool,
    out_dir: str,
    verbose: bool,
) -> None:
    """Replay a conversation through model combos: speed, $ and quality side by side.

    \b
    Examples:
      sophist bench --fast openrouter:google/gemini-3.5-flash-lite --yes-send-transcript
      sophist bench --fast ollama:qwen2.5:3b-instruct --fast ollama:llama3.1:8b-instruct-q4_K_M --taps 3
      sophist bench --dry-run --fast openrouter:deepseek/deepseek-v4-flash --deep openrouter:anthropic/claude-haiku-4.5
    """
    import logging

    from .bench import BenchError, BenchOptions, run_bench

    if not verbose:
        structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))
    try:
        cfg = load_config(config_path)
    except FileNotFoundError:
        console.print(f"[dim]No config at {config_path}; using built-in defaults.[/dim]")
        cfg = Config()
    except Exception as e:
        console.print(f"[red]✗ Invalid config:[/red] {e}")
        sys.exit(1)

    opts = BenchOptions(
        session=session,
        fixture=fixture,
        fast=fast,
        deep=deep,
        judge=judge,
        no_judge=no_judge,
        taps=taps,
        speed=speed,
        max_combos=max_combos,
        sources=sources,
        goal=goal,
        yes_send_transcript=yes_send_transcript,
        warmup=not no_warmup,
        dry_run=dry_run,
        out_dir=Path(out_dir),
    )
    try:
        outcome = asyncio.run(run_bench(cfg, opts, console=console))
    except BenchError as e:
        console.print(f"[red]✗[/red] {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        console.print("\n[yellow]Stopped.[/yellow]")
        sys.exit(130)
    if outcome.interrupted:
        sys.exit(130)


@main.group()
def keys() -> None:
    """API keys, saved in Windows Credential Manager (same as Settings → Keys)."""


def _key_spec(config_path: str, name: str) -> tuple[Config, KeySpec]:
    from .keys import key_specs

    try:
        cfg = load_config(config_path)
    except FileNotFoundError:
        cfg = Config()
    specs = key_specs(cfg)
    wanted = name.strip().lower()
    for spec in specs:
        if wanted in (spec.name.lower(), spec.label.lower()):
            return cfg, spec
    console.print(f"[red]✗[/red] Sophist doesn't use a key called {name}. Use one of: {', '.join(s.name for s in specs)}")
    sys.exit(2)


@keys.command("list")
@click.option("--config", "config_path", default="config/config.yaml", show_default=True)
def keys_list(config_path: str) -> None:
    """Show each key and where it comes from (never the key itself)."""
    from .keys import HF_TOKEN, hf_config_value, key_specs, masked, resolve_key

    try:
        cfg = load_config(config_path)
    except FileNotFoundError:
        cfg = Config()
    where = {"saved": "saved", "config": "config.yaml", "env": "environment"}
    for spec in key_specs(cfg):
        value, source = resolve_key(spec.name, config_value=hf_config_value(cfg) if spec.name == HF_TOKEN else "")
        state = f"{where[source]} · {masked(value)}" if source else "[dim]not set[/dim]"
        console.print(f"{spec.label:<14} {spec.name:<22} {state}")


@keys.command("set")
@click.argument("name")
@click.option("--config", "config_path", default="config/config.yaml", show_default=True)
def keys_set(name: str, config_path: str) -> None:
    """Save a key (e.g. HF_TOKEN, OPENROUTER_API_KEY). Asks for it without echoing."""
    from .keys import DEFAULT_STORE, KeyStoreError, check_key

    _, spec = _key_spec(config_path, name)
    console.print(f"{spec.label}: {spec.used_for}\nGet one at {spec.url}")
    value = click.prompt(f"Paste your {spec.label} key", hide_input=True).strip()
    if not value or any(c.isspace() for c in value):
        console.print("[red]✗[/red] Paste the whole key, with no spaces or line breaks.")
        sys.exit(1)

    async def _check() -> bool | None:
        async with httpx.AsyncClient() as client:
            return await check_key(spec, value, client)

    verified = asyncio.run(_check())
    if verified is False:
        console.print(f"[red]✗[/red] {spec.label} didn't accept this key. Check you copied all of it, or make a new one at {spec.url}")
        sys.exit(1)
    try:
        DEFAULT_STORE.write(spec.name, value)
    except KeyStoreError as e:
        console.print(f"[red]✗[/red] {e.strerror}")
        sys.exit(1)
    checked = f"{spec.label} accepted it" if verified else f"couldn't reach {spec.label} to check it"
    console.print(f"[green]✓[/green] Saved in Windows Credential Manager as Sophist/{spec.name} ({checked}).")


@keys.command("remove")
@click.argument("name")
@click.option("--config", "config_path", default="config/config.yaml", show_default=True)
def keys_remove(name: str, config_path: str) -> None:
    """Remove a saved key. The environment variable (if any) applies again."""
    from .keys import DEFAULT_STORE

    _, spec = _key_spec(config_path, name)
    if DEFAULT_STORE.delete(spec.name):
        console.print(f"[green]✓[/green] Removed the saved {spec.label} key.")
    else:
        console.print(f"No saved {spec.label} key.")


@main.command()
@click.option("--config", "config_path", default="config/config.yaml", show_default=True)
@click.option("--yes", is_flag=True, help="Don't ask for confirmation.")
def forget(config_path: str, yes: bool) -> None:
    """Delete every saved session transcript (recording.dir)."""
    from .recording import forget_sessions, session_dirs

    try:
        cfg = load_config(config_path)
    except FileNotFoundError as e:
        console.print(f"[red]✗[/red] {e}")
        sys.exit(1)
    except Exception as e:
        console.print(f"[red]✗ Invalid config:[/red] {e}")
        sys.exit(1)
    root = Path(cfg.recording.dir)
    found = session_dirs(root)
    if not found:
        console.print(f"Nothing to delete: no sessions in {root.resolve()}.")
        return
    console.print(
        f"{len(found)} session(s) in {root.resolve()} ({found[0].name} … {found[-1].name}). "
        "Stop Sophist first if it's running."
    )
    if not yes and not click.confirm("Permanently delete them?", default=False):
        console.print("Kept everything.")
        return
    deleted = forget_sessions(root)
    console.print(f"[green]✓[/green] Deleted {len(deleted)} session(s).")
    if len(deleted) < len(found):
        console.print(
            f"[yellow]![/yellow] {len(found) - len(deleted)} couldn't be deleted — a file is probably "
            "still open. Stop Sophist and run `sophist forget` again."
        )
        sys.exit(1)


@main.command("list-devices")
def list_devices() -> None:
    """List available WASAPI loopback and input (microphone) devices."""
    _require_windows()
    asyncio.run(_list_devices())


async def _list_devices() -> None:
    # Loopback (system audio / what you hear)
    try:
        loopback_cap = WasapiCapture(kind="loopback")
        loopback_devices = await loopback_cap.list_devices()
    except RuntimeError as e:
        console.print(f"[red]✗ Loopback:[/red] {e}")
        loopback_devices = []

    if loopback_devices:
        table = Table(title="WASAPI Loopback Devices (system audio)")
        table.add_column("Index", style="cyan")
        table.add_column("Name")
        table.add_column("Rate", justify="right")
        table.add_column("Ch", justify="right")
        table.add_column("Default", justify="center")
        for d in loopback_devices:
            table.add_row(
                str(d.index),
                d.name,
                str(d.sample_rate),
                str(d.channels),
                "✓" if d.is_default else "",
            )
        console.print(table)

    # Apps (listen to just one of them: the Call audio picker in the UI)
    if not helper_available():
        console.print(f"[yellow]! Apps:[/yellow] {HELPER_PATH} is missing, so Sophist can't listen to just one app.")
    else:
        try:
            apps = await AppCapture().list_apps()
        except AppCaptureError as e:
            console.print(f"[red]✗ Apps:[/red] {e}")
        else:
            if not apps.supported:
                console.print(f"[yellow]! Apps:[/yellow] {exit_message(EXIT_UNSUPPORTED, '', '')}")
            elif apps.apps:
                table = Table(title="Apps playing audio (pick one under Call audio)")
                table.add_column("Name")
                table.add_column("Exe")
                table.add_column("PID", justify="right", style="cyan")
                table.add_column("Playing", justify="center")
                for a in apps.apps:
                    table.add_row(a.name, a.exe, str(a.pid), "✓" if a.active else "")
                console.print(table)

    # Input (microphones)
    try:
        mic_cap = WasapiCapture(kind="input")
        mic_devices = await mic_cap.list_devices()
    except RuntimeError as e:
        console.print(f"[red]✗ Input:[/red] {e}")
        mic_devices = []

    if mic_devices:
        table = Table(title="WASAPI Input Devices (microphone)")
        table.add_column("Index", style="cyan")
        table.add_column("Name")
        table.add_column("Rate", justify="right")
        table.add_column("Ch", justify="right")
        table.add_column("Default", justify="center")
        for d in mic_devices:
            table.add_row(
                str(d.index),
                d.name,
                str(d.sample_rate),
                str(d.channels),
                "✓" if d.is_default else "",
            )
        console.print(table)


if __name__ == "__main__":
    main()

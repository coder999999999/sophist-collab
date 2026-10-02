Read these files first, in this order:
   1. PRODUCT.md
   2. docs/dev-console.md  (inherited from v1, still relevant for the WS event stream)
   3. The rest of this file

# Claude Code instructions for Sophist Collab

Read `PRODUCT.md` first. Source of truth.

## What this codebase is — and what it isn't

This is **Sophist Collab** — a local Windows listener that
summarizes a conversation, looks things up, and surfaces soft
suggestions to the user. It is NOT the fallacy detector.

The fallacy detector is the **original Sophist** — a separate
product, separate repo, at
`..\sophist\` (a sibling checkout). The two share
capture/STT/diarization/Discord bot infrastructure but have
completely different brains and UIs. They were intentionally split
into separate repos so that work on one never bleeds into the
other.

If you find yourself writing:
- regex fallacy patterns
- persona prompts ("argue from a fiscal conservative perspective")
- strict-mode toggles
- counter-argument or "steelman" features
- per-utterance chat-card analysis output

...you are in the wrong codebase. Open the original sophist repo
instead.

This codebase is about: **rolling conversation summary, retrieval
(web/notes/wiki) on triggered references, and quiet suggestions.**

## Current state: collab phases 1–4 shipped; next is the "sidekick" plan

This repo was forked from the original sophist at commit `b0d96dd`
and the v1 brain (regex matcher, llm_analyzer, persona, patterns) was
deleted. Since then the collab brain and a first UI were built
(commits `3b1944e` → `d481b4b`): rolling summary, LLM-evaluated
lookups (notes / web / wikipedia), soft suggestions, argue mode,
observer gating, and a single-column web UI with inline cards.

**The current roadmap is `docs/sidekick-plan.md`.** Read it before
touching `src/sophist/collab/` or `web/static/`. It defines the
two-lane brain (fast/deep), pluggable metered LLM providers (Ollama
default, cloud opt-in), the conversation-first UI, the speech-stack
upgrade (Parakeet TDT v3, pyannote community-1, Nemotron streaming,
Streaming Sortformer spike), and the work packages to hand off.

Things worth knowing that the code does not say:
- `analysis/synthesizer.py` and `analysis/turn_aggregator.py` are the
  v1 seeds the summarizer was lifted from; the synthesizer is unused.
- There are no tests for `collab/` yet. Inherited tests cover capture,
  diarization post-processing, the speaker registry, turn aggregation,
  the Discord bot, and WS routes.
- `web/static/stack.html` still describes the v1 fallacy layer.
- UI is the hangout view (transcript first); see
  `docs/superpowers/specs/2026-09-29-hangout-view-design.md`. UI logic
  lives in `web/static/js/logic/` with `node --test "web/tests/*.test.js"`.

## CRITICAL: this is a Windows-only project

Same hard rules as the original sophist:

- Windows 10/11
- NVIDIA GPU with CUDA (RTX 4090 is the reference machine)
- Python 3.11+ via uv
- Ollama installed locally

Do NOT add macOS support. Do NOT add Linux support. Do NOT add CPU
fallback. Do NOT add platform detection. Do NOT suggest building a
Mac app. Do NOT add cross-platform abstractions.

If a user asks for macOS or Linux support, tell them it's an
explicit non-goal and point them at PRODUCT.md.

## Project shape

- Python 3.11+, single package at `src/sophist/`
- `uv` for deps; lockfile is `uv.lock`
- `pyproject.toml` is the source of truth
- **No selfbot.** Selfbots violate Discord ToS.
- Two capture paths (inherited from v1, mutually exclusive per session):
  - WASAPI loopback (default) via `pyaudiowpatch`
  - Server-side Discord bot via `py-cord` (opt-in: `discord_bot.enabled`)
  - WASAPI loopback can be narrowed to one app (process loopback, Windows
    build 20348+) through `sophist-capture.exe`: C++ in
    `native/app_capture/`, built by `scripts/build_app_capture.ps1`,
    committed under `src/sophist/capture/bin/`, driven by
    `capture/app_capture.py`. Spec:
    `docs/superpowers/specs/2026-09-30-app-capture-design.md`.
- Local Discord RPC integration (orthogonal to the bot) for pulling
  speaker IDs from the user's local Discord client
- Audio capture: `pyaudiowpatch` (WASAPI loopback)
- STT: `faster-whisper` on CUDA
- Diarization: `pyannote.audio` on CUDA
- LLM: Ollama over HTTP, default `llama3.1:8b-instruct-q4_K_M`
- Embeddings (NEW for collab): `bge-small-en-v1.5` via sentence-
  transformers on CUDA, for the local-notes retrieval source
- Web: FastAPI + uvicorn + WebSocket
- Config: YAML in `config/`

## Conventions (same as original sophist)

- **Async everywhere.** Capture is sync at the portaudio layer;
  bridge to async via `asyncio.Queue` and `call_soon_threadsafe`.
- **Type hints + mypy strict.** `from __future__ import annotations`.
- **No global state.** Pass dependencies via the `Context` dataclass.
- **structlog** for logging. Pretty in dev, JSON in prod.
- **Errors should be loud, specific, actionable.** First-run users on
  a fresh Windows install need to know exactly what's wrong.
- **Quote, don't paraphrase.** Summaries and suggestions must reference
  what was actually said, not a fabricated rewording.

## Things NOT to do

- No fallacy detection. That's the original sophist's job.
- No persona. No strict-mode toggle. No counter-arguments. No "steelman."
- No regex pattern matcher against utterances. No `patterns/*.yaml`.
- No per-utterance analysis cards. The UX is two-pane (summary +
  lookups), not a chat stream of judgments.
- No macOS code. Not even "for future use."
- No Linux code.
- No CPU fallback.
- No selfbot. (Server-side py-cord bot is fine — that's its own
  Discord application.)
- No cloud LLM as default.
- No database. Stateless v0.1.
- No multi-language support. English only.
- No platform detection (`platform.system()`, `sys.platform`, etc.).
- No agent/LLM **speaking** back into the call. The bot can post text
  to a channel (opt-in); it never plays audio.

## Module map (target shape)

```
src/sophist/
├── __main__.py
├── cli.py                # sophist start | doctor | list-devices  (needs v2 cleanup)
├── config.py             # pydantic models  (drop persona/patterns, add collab)
├── context.py            # shared Context  (mostly fine)
├── event_bus.py          # async pub/sub  (fine)
│
├── capture/              # ← INHERITED, USE VERBATIM
│   ├── base.py
│   └── windows.py        # WasapiLoopbackCapture
│
├── transcription/        # ← INHERITED, USE VERBATIM
│   ├── base.py
│   └── faster_whisper.py
│
├── diarization/          # ← INHERITED, USE VERBATIM
│   ├── base.py
│   ├── pyannote.py
│   └── speaker_registry.py
│
├── analysis/             # v1 brain gone; only seeds remain
│   ├── synthesizer.py        # seed of collab/summarizer.py
│   └── turn_aggregator.py    # generic, keep
│
├── collab/               # ← NEW, TO BE BUILT — the entire v2 brain lives here
│   ├── __init__.py
│   ├── goal.py               # goal/context model (replaces v1 persona)
│   ├── summarizer.py         # rolling summary loop (lifted from analysis/synthesizer.py)
│   ├── retrieval/
│   │   ├── base.py           # LookupSource interface
│   │   ├── notes.py          # local markdown + embeddings
│   │   ├── web.py            # search + fetch
│   │   └── wikipedia.py
│   ├── triggers.py           # decide-when-to-look-up logic
│   ├── llm.py                # LLM wrapper with tool-use for lookups
│   └── pipeline.py           # orchestrates utterance → summary + lookups
│
├── integrations/         # ← INHERITED, USE VERBATIM
│   ├── discord_rpc.py
│   └── discord_bot/
│
├── server/               # ← INHERITED shell; routes need v2 swap
│   ├── app.py
│   ├── routes_api.py     # drop persona endpoints, add /api/collab/*
│   └── routes_ws.py      # drop analysis.* topics, add collab.* topics
│
└── orchestrator.py       # wire-up — needs reworking for collab pipeline
```

## Implementation priority

> Steps 1–11 below shipped as collab phases 1–4. They are kept as
> history. The live roadmap is `docs/sidekick-plan.md` (§7 work
> packages); the event list and non-goals below are updated there.

In order:

1. **Stub `src/sophist/collab/` package.** Empty modules with the
   right shape so imports work. Goal model, summarizer skeleton,
   pipeline skeleton, retrieval base.

2. **Lift `analysis/synthesizer.py` → `collab/summarizer.py`.** Strip
   the persona-state framing ("where does my side stand"). The
   rolling-summary loop itself (subscribe to TRANSCRIPT_UTTERANCE,
   maintain rolling buffer, periodically ask LLM to summarize) is
   exactly what we need.

3. **Fix the import graph.** `analysis/__init__.py` is already empty.
   Check `orchestrator.py`, `cli.py`, `config.py`, `server/routes_*`
   for references to the deleted v1 modules and remove them.

4. **`sophist collab start` CLI subcommand.** Walking skeleton:
   capture → STT → diarize → summarizer → log summary to stdout.
   NO retrieval, NO UI yet. Prove the loop runs end-to-end.

5. **Local-notes retrieval source.** Index a configured markdown
   directory at startup with bge-small embeddings; expose a `query`
   method that returns top-k passages.

6. **LLM tool-use for lookups.** Wrap the Ollama call with a tool
   schema (`lookup(query, source)`); when the LLM emits a tool call,
   route it through the registered LookupSource backends.

7. **Trigger heuristic.** The LLM decides whether to look up, but it
   needs prompting that lists trigger categories (proper nouns,
   acronyms, factual claims, doc references, questions). Cap at N
   lookups per minute.

8. **Web search source.** DuckDuckGo HTML scrape as the zero-config
   default. Top result fetched, summarized inline.

9. **Wikipedia source.** Direct API.

10. **Two-pane web UI.** Replace `web/static/index.html`. Left pane:
    rolling summary. Right pane: lookup/suggestion stream with
    dismiss/pin affordances.

11. **Soft suggestions.** Once summary + lookups are solid, layer in
    the "you could ask / you could mention" suggestion stream, gated
    by a verbosity slider that defaults to "off."

## Event topics

Inherited from v1, still used:
- `transcript.utterance` — `{id, speaker_label, display_name, text, ts}`
- `capture.state` — `{state, device_name, source: "wasapi"|"bot", app}` (`app`: exe name when listening to one app, else null)
- `speaker.renamed` — `{speaker_label, display_name}`
- `discord.state` — RPC integration snapshot
- `discord_bot.state`, `discord_bot.audio_activity`, `discord_bot.post`
- `error` — `{source, message}`

Sidekick v3 (payloads in `docs/sidekick-contract.md`, the source of truth):
- `collab.topic`, `collab.play`, `collab.goal_changed` (`{text, mode_override, chattiness}`)
- `collab.line_tags` (`{level, tags: [{utterance_id, tag, quote}]}`; optional, off by default; spec `docs/superpowers/specs/2026-10-02-line-tags-design.md`)
- `brain.call`, `brain.act_state`, `brain.settings_changed`
- `transcript.utterance` also carries `is_user` and `source: loopback|mic|bot`

Retired with v3: `collab.summary`, `collab.lookup`, `collab.suggestion`.

Gone (do NOT add):
- `analysis.result`
- `analysis.fallacy_hit`
- `analysis.counter`
- `analysis.talking_point`
- `analysis.concession`
- `persona.changed`

## Testing

- pytest + pytest-asyncio
- Inherited tests that still pass: capture/diarization/discord_bot tests.
- Inherited tests that were deleted with their subjects:
  `test_regex_matcher.py`, `test_prompt_builder.py`, `test_llm_analyzer.py`,
  `test_pipeline.py`.
- Capture/transcription/diarization itself is NOT tested in CI — needs
  real hardware and models. Manual checklist in `docs/manual-testing.md`
  (inherited; needs updating for collab UX).

## When in doubt

- Optimize for first-run experience on a fresh Windows install with a
  4090. Every error tells the user what to do.
- Quiet beats noisy. If the right pane is going off every few seconds,
  the trigger threshold is wrong, not "user should learn to ignore it."
- This is a Windows app. Act like it.
- If you're tempted to add a persona field, a strict toggle, or a
  fallacy chip — you're in the wrong repo. Open the original sophist.

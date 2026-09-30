# Sophist Collab — Product Definition

## What it is

A local Windows app that listens to a conversation you're in — a
Discord call, Meet, Zoom, whatever's playing through your speakers
— and helps you participate in real time:

1. **Rolling summary.** A live "what's actually being discussed"
   pane that updates every few seconds. Catches you up if you zoned
   out, gives you the forest view if the conversation went deep.
2. **Lookups.** When something is referenced that you'd plausibly
   want context on — a person, a project, a term, a claim, a date,
   a ticket — surface a quick answer. From your local notes, from
   the web, from whatever sources you wire in.
3. **Soft suggestions.** Quiet "things you could say or ask"
   prompts, not scripted lines. The user is doing the talking; this
   is a co-pilot, not a coach.

Runs entirely on your machine. Conversation audio never leaves the
box. Lookups can hit the internet (that's the whole point of the
retrieval layer) but the transcript stays local.

Think Cluely / Final Round / the interview-helper genre — but
inverted. You're not being interrogated, you're collaborating, and
the AI is a quiet co-pilot, not a tactical coach.

## Relationship to the original Sophist

This is the **second product** in the Sophist family. The original
Sophist is a logical-fallacy detector built for debates —
adversarial, persona-driven, every utterance gets a fallacy/counter-
argument card. It lives in a separate repo at
`C:\Users\user1\Documents\source\sophist\`.

The two products **share infrastructure** (audio capture, speech-to-
text, speaker diarization, Discord bot integration, Ollama wrapper)
but have **completely different brains and UIs**. They were split
into separate repos to avoid cross-contamination — if you're working
on collab, you should never be touching fallacy patterns or persona
prompts.

## Platform: Windows only

Sophist Collab is a Windows + NVIDIA RTX application. It uses:

- **WASAPI loopback** for system audio capture (native to Windows,
  no virtual audio cable needed)
- **faster-whisper on CUDA** for transcription
- **pyannote.audio on CUDA** for speaker diarization
- **Ollama** for local LLM inference

No macOS, no Linux, no CPU-only mode. The system requires a recent
NVIDIA GPU (8GB+ VRAM minimum, 16GB+ recommended).

## Who it's for

- People in long Discord / Meet / Zoom calls — work syncs, design
  reviews, pair-programming sessions — who want quiet shoulder-
  surfing help without alt-tabbing.
- People who join calls mid-stream and need to catch up without
  asking "wait, what are we talking about."
- People in conversations where someone keeps name-dropping
  projects, tickets, people, or jargon they don't quite know.
- People who'd benefit from a sidecar that occasionally surfaces
  "you might want to mention X" without being a coach.

## Core principles

1. **Local-first.** STT, diarization, LLM all on the host. Lookups
   CAN hit the internet but the conversation audio never leaves
   the machine.
2. **Quiet by default.** Most seconds should produce no output.
   When something useful surfaces, it's because it was actually
   useful — not because the app feels obligated to talk. Signal
   over noise.
3. **Goal-driven, not persona-driven.** The user fills in *what
   they're doing*, not *what to argue*. Example goals:
   - "I'm onboarding to project Atlas — flag anything I should
     ask about."
   - "1:1 with my manager. Surface my recent work if relevant."
   - "Brainstorm with the design team. Look up references they
     mention."
   - "Customer call with Acme Corp. Tell me what I should know."
4. **Suggestions are soft.** No "say this." Use "you could ask",
   "you might want to mention", "they referenced X, here's what
   it is." The user is the one talking.
5. **Quote, don't paraphrase.** Suggestions should reference what
   was actually said, not a fabricated rewording.

## The capture story

Identical to the original Sophist. WASAPI loopback by default; opt-
in Discord bot mode for headless / per-user-stream operation. The
`src/sophist/capture/` and `src/sophist/integrations/discord_bot/`
trees were inherited from v1 and used verbatim.

The opt-in Discord bot path joins a voice channel as its own
application and receives per-user PCM streams. Useful when:

- You're not physically at the Sophist machine.
- You want per-user ground-truth audio streams (zero diarization).
- You want the lookup pane mirrored back into a Discord text channel.

Bot mode is mutually exclusive with WASAPI mode per session.

## The UX

Web UI on `localhost:8765`. Two-pane:

```
┌──────────────────────────────────────────────────────────────────┐
│ Sophist Collab    [⚙ goal] [🎙 source: Discord ▾] [● live]       │
├──────────────────────────────────────────────────────────────────┤
│  Speakers: [Alice] [Bob] [me]                                    │
├──────────────────────────────────┬───────────────────────────────┤
│                                  │                               │
│  ROLLING SUMMARY                 │  LOOKUPS & SUGGESTIONS        │
│                                  │                               │
│  Now: Alice and Bob are debating │  ─ "Atlas"                    │
│  whether to ship the Atlas       │    Project from your notes,   │
│  migration this sprint. Bob      │    Q3 OKR. Owner: Bob.        │
│  thinks the rollback plan is     │                               │
│  too thin.                       │  ─ "the Stripe webhook bug"   │
│                                  │    Ticket #4421 closed last   │
│  Last 30s:                       │    Friday by you.             │
│  - Alice: "we tested rollback    │                               │
│    on staging, it works"         │  💡 You could mention you     │
│  - Bob: "staging traffic isn't   │     fixed the webhook issue   │
│    realistic"                    │     — sounds relevant to      │
│                                  │     Bob's reliability worry.  │
│                                  │                               │
└──────────────────────────────────┴───────────────────────────────┘
```

Left pane: continuously-refreshed summary (every ~10s of new audio,
the LLM rewrites the "now" + the "last 30s" bullets). Right pane:
stream of lookup cards and soft suggestions, newest on top. Each
card has a "dismiss" / "pin" affordance.

No persistent chat-card stream. No fallacy tags. No counter-
argument boxes. No persona editor.

## Goal / context system

One free-text box plus a couple of optional structured hints:

- **Goal** (free text). What you're doing in this conversation.
- **Sources** (multi-select). Which retrieval backends to use:
  local notes path, web search, Wikipedia, etc.
- **Verbosity** (slider). How chatty the suggestion stream should
  be — from "lookups only, no suggestions" to "anything potentially
  useful."

## The retrieval layer (the new thing)

This is what makes Collab a different product from the original
Sophist. The LLM gets a tool-use interface with a small set of
lookup functions. After each utterance batch the LLM decides
whether anything is worth a lookup; if so, it calls a tool, the
result gets formatted into a card and pushed to the right pane.

**v0.1 lookup sources, in priority order:**

1. **Local notes.** A configured directory of markdown
   (Obsidian-compatible). Indexed at startup via local embeddings
   (`bge-small-en` or similar, runs on the same GPU). Returns
   top-k passages with source filenames.
2. **Web search + fetch.** A pluggable search backend (DuckDuckGo
   HTML scrape is the zero-config default; SearXNG or Brave Search
   via API as opt-in). Top result gets fetched and summarized
   inline.
3. **Wikipedia.** Direct API. Cheap, fast, no key.

**Out of scope for v0.1** (might be later):

- Slack / Discord message search (needs per-user auth, big setup
  tax — defer)
- Notion / Confluence / Linear (MCP-style integrations, defer)
- Personal email / calendar (privacy questions, defer)
- Long-term conversation memory across sessions (defer)

**Lookup triggers** (the LLM decides, but it's prompted to look
for these):

- A proper-noun person/project/company that hasn't been introduced
  this session.
- An acronym or jargon term used as if known.
- A specific factual claim ("we lost 30% of users", "the deadline
  is Friday") where you'd want to verify or recall details.
- A reference to a doc/ticket/decision/date.
- An explicit question someone asks that has a lookup-able answer.

**Lookup budget.** Each lookup is a real cost (model time, maybe a
network call). Cap at N per minute by default to keep the right
pane scannable and the GPU honest.

## What "done v0.1" looks like

1. User runs `uv run sophist start` (or `sophist collab start`).
2. Browser opens to the two-pane UI.
3. User picks an audio source, types a goal, hits Start.
4. User joins a call. Within ~15s, the rolling summary populates.
5. Over the next few minutes, lookup cards appear on the right when
   proper nouns / claims / unknown terms come up. Maybe one soft
   suggestion every few minutes.
6. User can mark cards "useful" / "not useful" — feeds back into
   the trigger heuristic next session.

## Architecture

Inherited from v1 (kept verbatim):

```
src/sophist/capture/           ← WASAPI loopback
src/sophist/transcription/     ← faster-whisper
src/sophist/diarization/       ← pyannote + speaker_registry
src/sophist/integrations/      ← Discord bot, Discord RPC
src/sophist/event_bus.py
src/sophist/context.py
src/sophist/server/            ← reusable FastAPI/WS shell
```

Surviving v1 analysis seeds:

```
src/sophist/analysis/synthesizer.py     ← rolling-summary loop, will become collab/summarizer.py
src/sophist/analysis/turn_aggregator.py ← generic utterance batching
```

To be built (the collab package):

```
src/sophist/collab/
├── __init__.py
├── goal.py                          ← goal/context model
├── summarizer.py                    ← rolling summary loop (lifted from analysis/synthesizer.py)
├── retrieval/
│   ├── base.py                      ← LookupSource interface
│   ├── notes.py                     ← local markdown + embeddings
│   ├── web.py                       ← search + fetch
│   └── wikipedia.py
├── triggers.py                      ← decide-when-to-look-up logic
├── llm.py                           ← LLM wrapper w/ tool-use for lookups
└── pipeline.py                      ← orchestrates utterance → summary + lookups
```

Modified from v1:

```
src/sophist/cli.py                   ← drop fallacy framing; add collab subcommand
src/sophist/config.py                ← drop persona/patterns blocks; add collab block
src/sophist/server/routes_api.py     ← drop /api/persona, add /api/collab/*
src/sophist/server/routes_ws.py      ← drop analysis.* topics, add collab.* topics
web/static/                          ← replace fallacy chat-card UI with two-pane collab UI
```

Already deleted (from v1):

```
src/sophist/analysis/regex_matcher.py
src/sophist/analysis/llm_analyzer.py
src/sophist/analysis/pipeline.py
src/sophist/analysis/types.py
src/sophist/persona/
src/sophist/patterns/
```

## Event topics

- `transcript.utterance` — `{id, speaker_label, display_name, text, ts}` (same as v1)
- `collab.summary` — `{now, recent_bullets, ts}` — rolling summary update
- `collab.lookup` — `{trigger_text, source, title, body, url, ts}`
- `collab.suggestion` — `{kind, text, anchor_utterance_id, ts}`
- `collab.goal_changed` — `{goal_text, sources, verbosity}`
- `capture.state`, `discord_bot.*`, `discord.state`, `speaker.renamed` — same as v1

The old `analysis.*` topics from v1 (fallacy_hit, counter, talking_point,
concession, result) are gone.

## Non-goals

- **No fallacy detection.** That's the original Sophist's job, not
  this product.
- **No persona, no "argue from this view," no strict mode.** If you
  want adversarial, use the original Sophist.
- **No automated talking.** Sophist Collab never speaks audio back
  into the call. The Discord bot mode can post lookups/suggestions
  as text in a configured channel; that's opt-in, off by default.
- **No selfbot integration.** Selfbots violate Discord ToS.
- **No long-term memory across sessions in v0.1.** Stateless.
- **No multi-language.** English only.
- **No mobile, no Mac, no Linux, no CPU mode.**
- **No cloud LLM as default.** Maybe opt-in later.

## Open questions

These need real conversations / experiments, not pre-emptive
answers:

1. **Trigger model.** Is "LLM decides whether to look up" good
   enough, or do we need a cheap classifier (proper-noun NER +
   "have we seen this token before this session" check) gating
   it? Probably start LLM-only, add NER as an optimization later
   if latency is bad.
2. **Verbosity baseline.** How often is "occasional" — once a
   minute? Once per topic change? Tune against real calls.
3. **Self-relevance.** "Surface my recent work if relevant" is a
   great goal but needs a source — probably git log of the user's
   recent commits + their notes folder. v0.2.
4. **The "you could ask" suggestions.** Easy to make these feel
   like a bad coach. May want to default verbosity to "lookups
   only" and require an opt-in to enable suggestions.
5. **Discord bot mode + right-pane posting?** Mirror lookups as
   Discord text? Probably off by default; it's noise-prone.

## Legal / ethical notes

Recording voice conversations is regulated. All-party-consent
states in the US (CA, FL, IL, MD, MA, MT, NV, NH, PA, WA; CT for
civil claims) and much of the EU require everyone to consent. With
loopback capture there is no bot in the call to announce itself, so
**the user is responsible for telling the other participants.** The
product is built for calls where everyone knows, never as a covert
recorder; don't describe it as "silent" or "undetectable" anywhere.

What ships to support that (details in `docs/recording-and-consent.md`
and `PRIVACY.md`):
- First-run acknowledgment that everyone knows and is OK with it,
  plus a one-click heads-up message to paste in the call chat.
- The Discord bot posts a public notice on join and wears a
  `[TRANSCRIBING]` nickname; it refuses to run if it can't do either.
- Transcripts auto-delete after `recording.retention_days` (30);
  `sophist forget` deletes them all. Audio is written only with the
  opt-in `recording.audio` (per-utterance clips for STT evaluation),
  under the same retention; the bot's notice and the heads-up say so.
- Voice embeddings stay in memory for the session only (Illinois
  BIPA treats voiceprints as biometric data). Persisting them would
  need opt-in, a notice and a delete control.
- "AI-generated, can be wrong" notes on recap and lookup surfaces.

# Sophist v2 — Collaborator mode (draft)

This is a forward-looking spec, not built yet. Sophist v1 (see
`PRODUCT.md`) is the "logical-fallacy detector" — adversarial,
persona-driven, optimized for debates. **v2 is the same plumbing
pointed at a completely different brain.**

If v1 is "argue my side better," v2 is "help me keep up and be a
better participant."

Same repo. v1 lives on `main`. v2 will live on a `v2` branch when
code work starts. This doc lives on `main` next to `PRODUCT.md` so
both visions are co-located.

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
   prompts, not scripted lines. No coaching voice, no fallacy
   tags, no "argue back."

Think Cluely / Final Round / the interview-helper genre — but
inverted. You're not being interrogated, you're collaborating, and
the AI is a quiet co-pilot, not a tactical coach.

## How it differs from v1

Same capture, STT, diarization, Discord bot integration, Ollama
wrapper. Different analysis layer, different UI, different config.

| | v1 (sophist)                          | v2 (collab)                           |
|-|---------------------------------------|---------------------------------------|
| Framing      | adversarial — find fallacies, fight back | collaborative — summarize, support |
| Output       | fallacy tags, counter-args, talking points | rolling summary, lookups, suggestions |
| User input   | persona text + strict toggle          | goal/context text                     |
| Trigger      | every utterance gets analyzed         | only surface when worth it            |
| Lookups      | none                                  | yes — the new capability              |
| Steelman btn | yes                                   | n/a                                   |

The persona system, strict mode, fallacy patterns, counter-argument
prompts, and the analysis chat-card stream — **all gone in v2.**

## Platform

Windows 10/11 + NVIDIA RTX, same as v1. Same hard constraints:

- No macOS, no Linux, no CPU fallback.
- Local-first. No cloud LLM as default. Same Ollama assumption.
- English only.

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

1. **Local-first, same as v1.** STT, diarization, LLM all on the
   host. Lookups CAN hit the internet (that's the whole point of
   the retrieval layer) but the conversation audio never leaves
   the machine.
2. **Quiet by default.** v1 produces an analysis card per
   utterance. v2 should produce *nothing* most seconds and
   something useful occasionally. Signal over noise.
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
5. **Quote, don't paraphrase.** Same v1 rule. Suggestions should
   reference what was actually said, not a fabricated rewording.

## The capture story

Identical to v1. WASAPI loopback by default; opt-in Discord bot
mode for headless / per-user-stream operation. The whole
`src/sophist/capture/` and `src/sophist/integrations/discord_bot/`
tree gets reused verbatim.

## The UX

Web UI on `localhost:8765`, same as v1, but a different layout.
Two-pane:

```
┌──────────────────────────────────────────────────────────────────┐
│ Sophist v2          [⚙ goal] [🎙 source: Discord ▾] [● live]     │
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

Left pane: continuously-refreshed summary (every ~10s of new
audio, the LLM rewrites the "now" + the "last 30s" bullets).
Right pane: stream of lookup cards and soft suggestions, newest
on top. Each card has a "dismiss" / "pin" affordance.

No persistent chat-card stream. No fallacy tags. No counter-
argument boxes.

## Goal / context system

Replaces v1's persona system entirely. One free-text box plus a
couple of optional structured hints:

- **Goal** (free text). What you're doing in this conversation.
- **Sources** (multi-select). Which retrieval backends to use:
  local notes path, web search, Wikipedia, etc.
- **Verbosity** (slider). How chatty the suggestion stream
  should be — from "lookups only, no suggestions" to "anything
  potentially useful."

No strict toggle. No "defend my view." If you want adversarial,
you use v1.

## The retrieval layer (the new part)

This is what makes v2 different from "v1 minus the persona." The
LLM gets a tool-use interface with a small set of lookup
functions. After each utterance batch the LLM decides whether
anything is worth a lookup; if so, it calls a tool, the result
gets formatted into a card and pushed to the right pane.

**v0.1 lookup sources, in priority order:**

1. **Local notes.** A configured directory of markdown
   (Obsidian-compatible). Indexed at startup via local embeddings
   (`bge-small-en` or similar, runs on the same GPU). Returns
   top-k passages with source filenames.
2. **Web search + fetch.** A pluggable search backend
   (DuckDuckGo HTML scrape is the zero-config default; SearXNG
   or Brave Search via API as opt-in). Top result gets fetched
   and summarized inline.
3. **Wikipedia.** Direct API. Cheap, fast, no key.

**Out of scope for v2 v0.1** (might be later):

- Slack / Discord message search (needs per-user auth, big
  setup tax — defer)
- Notion / Confluence / Linear (same, MCP-style integrations
  later)
- Personal email / calendar (privacy questions, defer)
- Long-term conversation memory across sessions (defer)

**Lookup triggers** (the LLM decides, but it's prompted to look
for these):

- A proper-noun person/project/company that hasn't been
  introduced this session.
- An acronym or jargon term used as if known.
- A specific factual claim ("we lost 30% of users", "the
  deadline is Friday") where you'd want to verify or recall
  details.
- A reference to a doc/ticket/decision/date.
- An explicit question someone asks that has a lookup-able
  answer.

**Lookup budget.** Each lookup is a real cost (model time,
maybe a network call). Cap at N per minute by default to keep
the right pane scannable and the GPU honest.

## What "done v0.1" looks like

1. User checks out `v2` branch, runs the same install script.
2. User runs `uv run sophist start --mode v2` (or `sophist
   collab start`, TBD).
3. Browser opens to the two-pane UI.
4. User picks an audio source, types a goal, hits Start.
5. User joins a call. Within ~15s, the rolling summary populates.
6. Over the next few minutes, lookup cards appear on the right
   when proper nouns / claims / unknown terms come up. Maybe one
   soft suggestion every few minutes.
7. User can mark cards "useful" / "not useful" — feeds back into
   the trigger heuristic next session.

## Architecture — what's reused, what's new

Reused verbatim from v1:

```
src/sophist/capture/           ← WASAPI loopback
src/sophist/transcription/     ← faster-whisper
src/sophist/diarization/       ← pyannote + speaker_registry
src/sophist/integrations/      ← Discord bot, Discord RPC
src/sophist/event_bus.py
src/sophist/context.py
src/sophist/server/app.py      ← reusable shell
```

New for v2:

```
src/sophist/collab/                  ← v2 lives in its own subpackage
├── __init__.py
├── goal.py                          ← goal/context model (replaces persona)
├── summarizer.py                    ← rolling summary loop (lifted+rewritten from v1's analysis/synthesizer.py)
├── retrieval/
│   ├── base.py                      ← LookupSource interface
│   ├── notes.py                     ← local markdown + embeddings
│   ├── web.py                       ← search + fetch
│   └── wikipedia.py
├── triggers.py                      ← decide-when-to-look-up logic
├── llm.py                           ← LLM wrapper w/ tool-use for lookups
└── pipeline.py                      ← orchestrates utterance → summary + lookups
```

Modified:

```
src/sophist/cli.py                   ← add `collab start` subcommand
src/sophist/config.py                ← add `collab:` block (goal, sources, verbosity, lookup budget)
src/sophist/server/routes_api.py     ← add /api/collab/* endpoints
src/sophist/server/routes_ws.py      ← add new event topics
web/static/                          ← new collab.html + collab.js, two-pane layout
```

Deleted (on the `v2` branch — `main` keeps them):

```
src/sophist/analysis/regex_matcher.py
src/sophist/analysis/llm_analyzer.py
src/sophist/analysis/pipeline.py
src/sophist/persona/
src/sophist/patterns/
```

The `analysis/synthesizer.py` already in v1 is the closest seed
of v2's summarizer — most of v2's `collab/summarizer.py` is that
file rewritten without the persona-state framing.

## New event topics

- `collab.summary` — `{now, recent_bullets, ts}` — rolling
  summary update
- `collab.lookup` — `{trigger_text, source, title, body, url, ts}`
- `collab.suggestion` — `{kind, text, anchor_utterance_id, ts}`
- `collab.goal_changed` — `{goal_text, sources, verbosity}`

`transcript.utterance`, `capture.state`, `discord_bot.*` etc.
stay identical to v1.

## Non-goals (v2)

- No fallacy detection. That's literally v1.
- No persona. No "argue from this view."
- No automated talking — Sophist still never speaks back into
  the call (same rule as v1, applies double here since suggestions
  are now the whole point of the right pane and it'd be tempting).
- No selfbot integration. Same Discord ToS line as v1.
- No long-term memory across sessions in v0.1. Stateless.
- No multi-language. English only.
- No mobile, no Mac, no Linux, no CPU mode.

## Open questions

These need real conversations / experiments, not pre-emptive
answers:

1. **Trigger model.** Is "LLM decides whether to look up" good
   enough, or do we need a cheap classifier (proper-noun NER +
   "have we seen this token before this session" check) gating
   it? Probably start LLM-only, add NER as an optimization
   later if latency is bad.
2. **Verbosity baseline.** How often is "occasional" — once a
   minute? Once per topic change? Needs to be tuned against
   real calls, same way v1 needed real debate audio.
3. **Self-relevance.** "Surface my recent work if relevant" is
   a great goal but needs a source — probably git log of the
   user's recent commits + their notes folder. Could be a
   v0.2 feature.
4. **The "you could ask" suggestions.** Easy to make these
   feel like a bad coach. May want to default verbosity to
   "lookups only" and require an opt-in to enable
   suggestions.
5. **Discord bot mode + right-pane posting?** v1's bot can post
   analysis results back to a text channel. v2 equivalent
   would be… posting lookups? Probably off by default; it's
   noise-prone.

## Why not just bolt this onto v1

Considered and rejected:

- The persona system is load-bearing in v1 — every prompt,
  every event, every UI card flows through it. Adding a "collab
  mode" toggle that disables persona, swaps the prompt, and
  swaps the UI is functionally a rewrite of the analysis layer
  + the frontend with an extra branch through the codebase.
- The chat-card UX (one card per utterance) is wrong for the
  collab use case — the right answer is "mostly empty pane,
  occasional useful interjection." Reusing the card stream
  would actively hurt.
- Branch separation lets v1 keep iterating (fallacy patterns,
  persona tuning) without v2's churn destabilizing it, and
  vice-versa.

Cheap to undo: if v2 ends up substantially overlapping v1, we
merge it back. The infra (capture/STT/diarization/Discord) was
written to be reused either way.

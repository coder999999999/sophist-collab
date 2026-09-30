# Sophist Sidekick — design + handoff plan (v3)

Status: proposal, 2026-09-16. Supersedes the build order in CLAUDE.md
(collab phases 1–4 shipped; this is what comes next). PRODUCT.md's
principles still hold except where this doc explicitly changes them.

This document is written to be handed to other models/agents. Each
work package (§7) is self-contained: goal, files, acceptance, deps.
Read §0, §9 and your WP; skim the rest.

---

## 0. TL;DR

- **The product reframe.** Collab today is a "quiet co-pilot": summary
  + occasional lookup + rare suggestion. The next version is a
  **sidekick**: it locks onto what the conversation is about within
  ~15 seconds, hands you *plays* (facts, questions, points) you could
  actually use, adapts to the register (casual / debate / interview /
  meeting), and does deeper work when you tap on something.
- **The brain gets two lanes.** A *fast lane* (one small structured
  call every few seconds: topic + mode + triggers + at most one play)
  and a *deep lane* (bigger model, runs on trigger or on tap). Today's
  3–4 serial LLM calls per round on a 14B local model is why the app
  can't "know quickly"; one consolidated call fixes that regardless of
  provider.
- **Providers become pluggable and metered.** Ollama stays the default.
  Anthropic and any OpenAI-compatible endpoint (OpenAI, Groq,
  Cerebras, Gemini, OpenRouter) are opt-in per lane. Every call is
  logged with tokens, latency, and dollars; the UI shows a live meter;
  a `sophist bench` command replays a recorded call through N
  providers and prints speed/cost/quality side by side.
- **The UI becomes conversation-first.** One column, but the unit is a
  *beat* (a speaker turn / topic chunk), not an utterance row. Plays
  attach to beats as one-line chips that expand on tap. Tap any
  sentence → action bar (look up · fact-check · help me respond ·
  catch me up). Speaker names shrink to a tint + a name on change.
- **Speech stack.** Swap faster-whisper → **NVIDIA Parakeet TDT 0.6B
  v3** via ONNX Runtime (no NeMo toolkit needed on Windows). Upgrade
  pyannote 3.1 → **community-1** (same API, lower DER). Spike
  **Nemotron Speech Streaming** for live partial transcripts and
  **Streaming Sortformer** for streaming diarization, both behind the
  existing protocols; Sortformer has a hard 4-speaker cap.
- **Nine work packages** (§7), three of which can start today in
  parallel: providers+ledger (WP1), Parakeet STT (WP5), pyannote
  community-1 (WP6).

---

## 1. Where the repo actually is

CLAUDE.md and README.md say "v2 not yet built". That is stale. As of
`d481b4b` the collab brain and a first UI exist:

| Piece | File | State |
|---|---|---|
| Goal store + REST | `src/sophist/collab/goal.py`, `server/routes_api.py` | done |
| Rolling summary (10 s timer, 30-line buffer) | `collab/summarizer.py` | done |
| Lookup eval (LLM picks 0–2 lookups/round) + budget/dedup | `collab/llm.py`, `collab/triggers.py` | done |
| Retrieval: notes (bge-small), web (DDG scrape), wikipedia | `collab/retrieval/` | done |
| Soft suggestions, verbosity cooldown | `collab/suggestions.py` | done |
| Argue mode (steelman / push_back / devils_advocate) | `collab/argue.py` | done, but see §2.4 |
| Observer gating (no mic ⇒ no suggestions) | `collab/pipeline.py` | done |
| UI: single column, sticky summary pill, inline lookup cards + suggestion pills, goal modal, argue dropdown | `web/static/` | done |
| Dev console (pipeline / speakers / LLM / logs / config tabs) | `web/static/js/dev-console*.js` | inherited, hidden |
| Tests | `tests/` (11 files, capture/diarization/discord/turn) | pass; **no collab tests** |

Known weaknesses that motivate this plan:

1. **Latency.** Each summary round can fan out into summary → lookups
   → suggestion → argue, serially, on `qwen2.5:14b`. That is 10–15 s
   of LLM time per 10 s of audio. The summary lags reality.
2. **Speaker-centric UI.** Every utterance is a row with speaker and
   timestamp. The eye reads *who*, not *what*.
3. **Nothing is tappable.** The user cannot ask for work on a line.
4. **No cost/speed instrumentation** beyond the dev console's LLM tab.
5. **Argue mode contradicts PRODUCT.md** ("no steelman, no counter-
   arguments") — it was added because real calls needed it. §2.4
   resolves this properly.
6. **STT is chunked whisper**: 3 s minimum chunks + diarize + transcribe
   before the brain sees a word.

---

## 2. Product reframe: the sidekick

### 2.1 Three jobs, in priority order

1. **Lock the topic fast.** Within ~15 s of joining (or of a topic
   shift) the top line says what is being discussed, in one sentence,
   present tense, and what register the conversation is in.
2. **Hand you plays.** A play is one concrete thing you could use
   *right now*: a fact, a question to ask, a point to make, a counter,
   an answer scaffold. It is anchored to an exact quote from the
   transcript and it is one line until tapped.
3. **Work on tap.** Tap a sentence, a beat, or a play → the sidekick
   goes deeper (look up, fact-check, draft a response, explain a term)
   using the deep lane. This is where a slower/smarter model is fine
   because the user asked.

### 2.2 Registers (modes) and what each surfaces

The fast lane classifies the conversation's register every round. The
user can override with one tap on the mode chip. Mode changes what
"useful" means; it does not change the UI.

| Mode | Detected from | Plays emphasized | Quietness |
|---|---|---|---|
| `casual` | banter, jokes, stories, loose plans; the default for friends talking, even about work | a fun follow-up, a callback to something said earlier, a light take, a name someone dropped | quiet |
| `debate` | disagreement markers, claims + rebuttals | evidence for/against, weak-claim flags, counters, steelman of *your* last point | medium |
| `interview_candidate` | Q&A rhythm, you answering | answer scaffolds (3 bullets, not a script), "ask them" questions, facts about the company/product mentioned | medium |
| `interview_interviewer` | you asking, they answering | follow-ups, inconsistencies with earlier answers, unexplored areas | medium |
| `meeting` | someone is visibly running one: agenda, round the room, explicit action items or tickets | lookups for names/tickets/terms, "you said earlier…", a question that moves it along (never assigning owners) | medium |
| `support` | customer/account language | account facts from notes, next steps | medium |
| `unknown` | first 15 s or ambiguous | topic + auto lookups, no plays | quiet |

`debate` absorbs the old argue mode. Steelman/push-back/devil's-
advocate become *play kinds* the fast lane may emit when mode is
`debate` (or when the user forces it), not a dropdown.

### 2.3 Principles (delta from PRODUCT.md)

Kept: local-first audio; quiet by default; quote-don't-paraphrase;
goal-driven not persona-driven; no speaking into the call; no selfbot;
Windows + NVIDIA only.

Changed:
- *"No counter-arguments / no steelman"* → allowed **as plays in
  debate mode**, always grounded in a quote, never imperative ("you
  could…", never "say…").
- *"No cloud LLM as default"* → still true. Cloud is **opt-in per
  lane** and requires an explicit `cloud_transcript_consent: true`
  because transcript text (not audio) leaves the box.
- *Two-pane UI* → **one column of beats with inline chips** (see
  memory note: the two-pane mock was rejected as too complicated).

### 2.4 What goes away

- `collab/argue.py` as a separate pass and the header dropdown.
- `collab/summarizer.py` and `collab/suggestions.py` as separate
  loops (their logic folds into the fast lane).
- Events `collab.summary`, `collab.lookup`, `collab.suggestion`
  (replaced by `collab.topic` and `collab.play`).
- Per-utterance rows in the UI.

---

## 3. Brain architecture: two lanes, one fast call

```
transcript.utterance / transcript.partial
        │
        ▼
  ┌─────────────────────────────┐   every N s OR on turn close OR on beat break
  │ FAST LANE  (collab/fastlane.py)                                        │
  │ one structured call: {topic, mode, beat_break, catchup[], triggers[], play?} │
  │ small model, hard 2 s target                                            │
  └───────┬──────────────────────┘
          │ publishes collab.topic, collab.play (fast plays)
          │ triggers[] → budget/dedup → deep lane
          ▼
  ┌─────────────────────────────┐   on trigger OR on user tap
  │ DEEP LANE  (collab/deeplane.py)                                         │
  │ actions: lookup · fact_check · respond · explain · catch_up             │
  │ bigger model + retrieval sources; 3–8 s acceptable                      │
  └───────┬──────────────────────┘
          │ publishes collab.play (deep plays, origin=auto|tap)
          ▼
   brain.call ledger (tokens, ms, $) → /api/brain/ledger + UI meter
```

### 3.1 Fast-lane contract

Input: last ~40 lines (ids + speaker + text), current mode + topic,
goal text, user speaker name, recent play titles (to avoid repeats),
enabled sources, the bodies of the last few lookup cards (fact / check /
explain / answer, so a question can build on what we already found
out), and the lane's own *room notes* from the previous round.

Room notes (added 2026-09-29): the model returns a `notes` string each
round, under 280 characters, that it rewrites from the previous notes:
who these people are to each other, what keeps coming up, and what it
knows about names they dropped. It is internal to the lane (never on
the wire), reset with the session, and kept when a round returns "".
The prompt also tells the model to use world knowledge for anything
named in the call; only quotes, ids and words attributed to a speaker
must be verbatim. Without that, a question like "what is Hell's
Kitchen?" was the safest thing a cloud model could write.

Output (strict JSON; use Ollama `format: <schema>` and Anthropic
`output_config.format` / OpenAI structured outputs):

```json
{
  "topic": "One present-tense sentence about what is being discussed now.",
  "mode": "casual | debate | interview_candidate | interview_interviewer | meeting | support | unknown",
  "mode_confidence": 0.0,
  "beat_break": false,
  "catchup": ["2-4 bullets, each an exact short quote with speaker"],
  "triggers": [
    {"kind": "lookup | fact_check", "query": "1-6 words", "source": "notes | web | wikipedia",
     "quote": "exact ≤80 chars", "anchor_id": "utterance id"}
  ],
  "play": {
    "kind": "fact | ask | point | counter | steelman | scaffold | remind",
    "text": "≤180 chars, phrased as you could…",
    "quote": "exact ≤80 chars", "anchor_id": "utterance id"
  }
}
```

Rules carried over from `collab/llm.py` and kept as *code* checks, not
prompt hopes: `quote` must appear in the buffer (`_quote_present`),
`anchor_id` must be a real id, `triggers` capped at 2, `play` may be
null and usually is. Observer gating stays: no user line in buffer ⇒
`play` kinds `point/steelman/scaffold` (built on the user's own words)
are dropped. `ask` and `counter` stay, so a listener still gets
something to jump in with (see `docs/stream-plan.md`, PR 6).

Cadence: fire when ≥ `min_new_words` (default 25) arrived since the
last call **or** a turn closed **or** 8 s passed with any new text.
Skip silent rounds entirely (this is the cheapest cost lever).

### 3.2 Deep-lane actions

| Action | Trigger | Does | Output |
|---|---|---|---|
| `lookup(query, source)` | fast-lane trigger or tap "Look up" | existing `LookupSource.query` + one LLM pass to compress to ≤3 lines relevant to the quote | play kind `fact` with `body`, `url` |
| `fact_check(claim)` | trigger or tap | web/wikipedia lookup + verdict {supports, contradicts, unclear} with source | play kind `fact` with `verdict` |
| `respond(beat_id, stance)` | tap "Help me respond" | 3 bullet scaffold, grounded in quotes, stance from mode | play kind `scaffold` |
| `explain(term)` | tap a word/phrase | 2-line definition, prefers notes | play kind `fact` |
| `catch_up(range)` | tap "Catch me up" | full summary of the last N minutes | play kind `catchup` |

Deep lane is where `output_config.effort` / thinking is allowed; the
fast lane never thinks.

### 3.3 Events (new)

- `collab.topic` — `{topic, mode, mode_confidence, beat_break, catchup, provider, latency_ms, ts}`
- `collab.play` — `{id, kind, text, body?, quote, anchor_utterance_id, source?, url?, verdict?, origin: "auto"|"tap", lane, provider, latency_ms, cost_usd, ts}`
- `collab.play_feedback` — `{play_id, vote: "up"|"down"|"pin"|"dismiss"}` (client → server, WP9)
- `brain.call` — `{lane, action, provider, model, input_tokens, output_tokens, cache_read_tokens, ttft_ms, total_ms, cost_usd, ok, error?}`
- `transcript.partial` — `{speaker_label, text, ts}` (WP7, streaming STT)

Kept: `transcript.utterance`, `capture.state`, `speaker.*`,
`discord*.*`, `error`, dev-console topics.

### 3.4 Gating

Reuse `LookupBudget` (per-minute cap) and `LookupDedup` (TTL) for
deep-lane triggers. Add a per-mode play cooldown table (replaces
`SuggestionGate` + `ArgueGate`): casual 240 s, meeting/interview 60 s,
debate 30 s. Tap-originated work bypasses cooldowns and budget (the
user asked).

---

## 4. Providers, cost, speed

### 4.1 Provider protocol

```python
class LLMProvider(Protocol):
    name: str
    async def complete_json(self, *, system: str, user: str, schema: dict,
                            max_tokens: int, temperature: float) -> tuple[dict, CallUsage]: ...

@dataclass(frozen=True)
class CallUsage:
    input_tokens: int; output_tokens: int; cache_read_tokens: int
    ttft_ms: float; total_ms: float; cost_usd: float; model: str; provider: str
```

Backends (`src/sophist/collab/providers/`):
- `ollama.py` — existing `_chat_json` moved here; use `format: <json schema>`; cost 0.
- `anthropic.py` — **deferred** (see §10). Anthropic models are reachable through OpenRouter meanwhile.
- `openai_compat.py` — `base_url` + key; covers OpenAI, Groq, Cerebras, Gemini's OpenAI-compatible endpoint, OpenRouter, LM Studio. Structured output via `response_format: json_schema` where supported, else `json_object` + validation.

Per-lane config:

```yaml
brain:
  fast: { provider: ollama, model: "qwen2.5:7b-instruct-q4_K_M", max_tokens: 300, min_new_words: 25, max_interval_seconds: 8 }
  deep: { provider: ollama, model: "qwen2.5:14b-instruct-q4_K_M", max_tokens: 500 }
  cloud_transcript_consent: false      # must be true before any non-ollama provider is used
  providers:
    anthropic:     { api_key_env: ANTHROPIC_API_KEY }
    openai_compat: { base_url: "https://api.groq.com/openai/v1", api_key_env: GROQ_API_KEY }
  prices:   # USD per 1M tokens; editable, used by the ledger
    "claude-haiku-4-5":  { in: 1.00, out: 5.00, cache_read: 0.10 }
    "claude-sonnet-5":   { in: 3.00, out: 15.00, cache_read: 0.30 }
    "claude-opus-5":     { in: 5.00, out: 25.00, cache_read: 0.50 }
```

Secrets come from env vars only; never in `config.yaml`; masked in
`/api/config`.

### 4.2 Ledger and meter

`BrainLedger` (in-memory ring, plus append to `sessions/<id>/brain.jsonl`)
records every `brain.call`. `/api/brain/ledger` returns totals and
p50/p95 latency per lane/provider. The UI header shows
`$0.04 · fast 1.3s · deep 4.8s`. The dev console LLM tab reads the
same ledger (it currently keys on utterance id; key on call id).

### 4.3 What the cloud costs (estimate; measure with the bench)

Assumptions: fast lane ~1,500 input tokens (600 system + 900
transcript) and 150 output; fires ~every 8 s during speech ⇒ 450
calls per busy hour ⇒ 675k in / 68k out. Silence skips rounds, so a
normal hour is 40–60 % of this. Prices as of Sept 2026 (verify at
implementation; Anthropic prices from the claude-api skill table and
the Sept 1 Sonnet 5 change reported by third parties; others from an
Aug 16, 2026 comparison).

| Fast-lane model | $/1M in / out | Busy-hour cost (no cache) | Notes |
|---|---|---|---|
| Local Ollama (7B / 14B) | 0 / 0 | $0 | ~2 s / ~3.5 s per call on a 4090 |
| DeepSeek V4-Flash | 0.14 / 0.28 | ~$0.11 | |
| GPT-5.6 Luna | 0.20 / 1.20 | ~$0.22 | |
| Gemini 3.5 Flash-Lite | 0.30 / 2.50 | ~$0.37 | ~280 ms TTFT class |
| GPT-5.4-mini | 0.75 / 4.50 | ~$0.81 | |
| Claude Haiku 4.5 | 1.00 / 5.00 | ~$1.00 | ~$0.45 with system-prompt cache hits |
| Claude Sonnet 5 | 3.00 / 15.00 | ~$3.05 | |
| Claude Opus 5 | 5.00 / 25.00 | ~$5.05 | deep lane only |
| Groq / Cerebras hosted open models | vendor-set, cheap | < $0.50 | lowest TTFT (~120–150 ms) |

Deep lane at ~10 calls/hour × 3k in / 400 out is negligible on any
model (Opus 5 ≈ $0.25/hour). **Put the money in the deep lane, keep
the fast lane cheap and fast.**

### 4.4 What the cloud buys in speed

Expected fast-lane wall time per call (TTFT + ~150 output tokens):
local 7B ≈ 1.5–2 s, local 14B ≈ 3–4 s, Haiku 4.5 ≈ 1.5–2.5 s, Gemini
Flash-Lite ≈ 1–2 s, Groq/Cerebras ≈ 0.5–1 s. Local wins on privacy and
$0; cloud fast providers win on latency *and* free the GPU for
STT/diarization. These are estimates; the bench (§4.5) is the truth.

### 4.5 Bench harness (`sophist bench`)

```
sophist bench --session sessions/2026-09-16T20-11/ \
              --fast ollama:qwen2.5:7b-instruct-q4_K_M anthropic:claude-haiku-4-5 openai_compat:llama-3.3-70b \
              --deep ollama:qwen2.5:14b-instruct-q4_K_M anthropic:claude-opus-5 \
              --judge anthropic:claude-opus-5
```

Replays a recorded session's `transcript.jsonl` at real or ×N speed
through the brain with each provider combo, collects the ledger, and
prints per combo: p50/p95 latency by lane, total $, plays emitted,
and a **quality score** from an LLM judge (Opus 5, rubric: grounded in
quote? useful to the user given goal + mode? not redundant?) plus
agreement with any human 👍/👎 recorded in `feedback.jsonl` (WP9).
Output: markdown table + `bench/<ts>.json`. Requires session
recording (WP0).

### 4.6 Privacy rule

Audio never leaves the box (unchanged). With a cloud provider enabled,
**transcript text** of the buffer window is sent to that vendor. The
UI shows a persistent chip `cloud: anthropic (fast)` while any cloud
lane is active, and the first-run consent screen gains a second
checkbox. `cloud_transcript_consent: false` (default) makes any cloud
provider selection a loud config error.

---

## 5. UI / UX spec: conversation-first

### 5.1 Layout (desktop ≥ 900 px and phone ≥ 375 px share one DOM)

```
┌────────────────────────────────────────────────────────────────────┐
│ ◈  [debate ▾]  Whether to ship the Atlas migration this sprint     │  topbar: mode chip · topic line
│                                   $0.04 · 1.3s   ● live   [Stop]   │  meter · status · one button
├────────────────────────────────────────────────────────────────────┤
│ ▲ Catch me up (2 min unread)                                       │  only when scrolled up / joined late
├────────────────────────────────────────────────────────────────────┤
│ ● Alice  we tested rollback on staging, it works. the plan is to   │  BEAT: one speaker turn, flowing text,
│   flip the flag friday and watch error rates for an hour…          │  tint dot + name only on speaker change
│   ▸ fact  Rollback tested on staging only (Alice, 14:43) · notes   │  PLAY CHIP: one line, tap to expand
│ ● Bob    staging traffic isn't realistic, we saw that with the     │
│   stripe webhook bug last quarter                                  │
│   ▸ fact  Stripe webhook bug — ticket #4421, closed by you Fri     │
│   ▸ ask   You could ask what error budget they'd accept for Friday │
│ ● You    I fixed the webhook thing, the retry path was the issue   │
│   ▸ point You could mention the retry fix covers Bob's concern     │
│                                                                    │
│   ┌ selected sentence ─────────────────────────────────────────┐   │  TAP-TO-WORK action bar
│   │ Look up · Fact-check · Help me respond · Explain · Pin     │   │
│   └────────────────────────────────────────────────────────────┘   │
├────────────────────────────────────────────────────────────────────┤
│                                                     ★ 3 pinned  ⌥ │  tray (collapsed) · dev console pill
└────────────────────────────────────────────────────────────────────┘
```

### 5.2 Elements

- **Topbar.** Mode chip (auto; tap to override, shows confidence as
  opacity), topic line (from `collab.topic`, cross-fades on change),
  cost/latency meter (tap → ledger popover), live dot, Start/Stop.
  Goal lives behind the mode chip's popover as one optional line.
  Audio source picker moves into the same popover (set once).
- **Beats.** Consecutive utterances from one speaker merge into one
  paragraph. A `beat_break` from the fast lane inserts a thin topic
  divider with the new topic. Timestamps on hover only. Speaker tint
  is a 6 px dot + name in 11 px, shown only when the speaker changes.
  Your own lines get a slightly different background, no name.
- **Play chips.** One line: kind glyph + ≤ 80 chars + source tag.
  Tap → expands in place to the body, quote, source link, and actions
  (pin · 👍 · 👎 · dismiss). Max 2 unexpanded chips visible per beat;
  older chips collapse into `+2`. Chips fade after 5 minutes unless
  pinned. `origin: tap` chips are highlighted (you asked for it).
- **Tap-to-work.** Tap a sentence → it highlights, an action bar
  appears under the beat. Actions call `POST /api/brain/act`
  `{action, anchor_utterance_id, text?}` → deep lane → `collab.play`
  with `origin: tap`. Long-press/right-click a word → Explain.
- **Catch-me-up.** A pill appears at the top when the user is
  scrolled up or when capture was running before the tab opened; tap
  → expands the `catchup` bullets + full topic. Replaces the always-
  present summary pill.
- **Pinned tray.** Bottom-right `★ n`; tap → list overlay. Not a
  pane.
- **Stream first.** The default view is the headline strip + the
  plays, newest first, with a tool bar (Catch me up · Help me respond
  · Look up · Transcript). The transcript is behind the toggle (or
  `?transcript=1`). Narrow widths (an always-on-top window
  `chrome --app=http://localhost:8765/` next to Discord, or a phone on
  the LAN with `server.host: 0.0.0.0`) get the same layout, tighter.
  Superseded the earlier `?compact=1` overlay; see
  `docs/stream-plan.md`.
- **Empty / first-run.** Consent reminder → pick source → Start.
  Then the headline says "listening… topic in ~15 s" and the stream
  shows ghost cards where plays will land, not a blank spine.

### 5.3 Removed

Argue dropdown, verbosity radio (replaced by mode + a single
"quieter / chattier" slider in the popover), summary pill as a
permanent element, per-utterance rows and per-row timestamps.

### 5.4 Non-functional

Vanilla ES modules + CSS, no bundler (unchanged). Phone width with
16 px gutters. Dark by default, light via `prefers-color-scheme`.
60 fps scroll with 2,000 utterances (virtualise beats if needed).
All state re-derivable from `/api/state` + ring buffers on reconnect.

### 5.5 UI build notes (WP4/WP8 as built)

Where the shipped UI differs from the text above, and why:

- **Settings sit behind a gear next to the mode chip**, not inside the
  mode popover. Mode is changed mid-call; goal/audio/models are set once.
  Mixing them made the mode popover long and slow to use.
- **Chattiness is a quiet/normal/chatty segmented control** (the
  contract's enum), not a slider.
- **No right-click/long-press Explain.** Hijacking the context menu
  breaks copy on desktop and phones. Selecting a word and tapping
  Explain does the same thing.
- **Action bar "Pin" pins the line locally** (localStorage, per capture
  session); the contract's `pin` vote only applies to plays.
- **Auto-follow pauses while a line is selected**, so the action bar
  doesn't scroll away; the catch-up pill counts what arrives meanwhile.
- **The "joined mid-call" catch-up nudge retires after 3 minutes** or
  once opened.
- **Topic dividers after a reconnect:** only the latest topic's divider
  can be rebuilt (`GET /api/collab/topic` has no history). Earlier
  dividers survive WS blips in the same page, not page reloads.
- **Contrast:** `--faint` is `#838b98` (mockup `#7d8592`) to keep 4.5:1
  on hover surfaces. Stale auto chips fade to 0.55 opacity on purpose;
  hover/focus restores them.
- Demo mode replays `web/static/fixtures/demo-session.json` (one JSON
  file with prelude, timeline, and canned tap responses) rather than
  `.jsonl` files.

---

## 6. Speech stack upgrade

### 6.1 Findings (Sept 2026)

STT:

| Model | WER (Open ASR avg) | Streaming | Runs on Windows via | Notes |
|---|---|---|---|---|
| faster-whisper large-v3 (current) | ~7.4 % | no (chunks) | native | 99 languages; slowest of the set |
| **NVIDIA Parakeet TDT 0.6B v3** | **6.34 %** | no (chunked + VAD) | `onnx-asr` or `sherpa-onnx` on onnxruntime-gpu; **no NeMo toolkit needed** | CC-BY-4.0; punctuation + word timestamps; ~2 GB; 25 European languages; RTFx ≈ 3,300 |
| NVIDIA Nemotron Speech Streaming EN 0.6B | 6.93 % @ 1.12 s chunk, 7.07 % @ 0.56 s, 8.43 % @ 80 ms | **yes** (cache-aware FastConformer-RNNT) | HF Transformers ≥ 5.13 (plain torch, Windows OK); NeMo-Speech.cpp; NeMo (painful on Windows) | NVIDIA Open Model License; English only (fine) |
| NVIDIA Nemotron 3.5 ASR Streaming 0.6B (June 2026) | multilingual | yes | same | not needed; English only |

Diarization:

| Model | Quality | Streaming | Runs on Windows via | Notes |
|---|---|---|---|---|
| pyannote speaker-diarization-3.1 (current) | baseline | per chunk | native | gated HF token |
| **pyannote community-1** | AMI 17.0 vs 18.8 DER; AliMeeting 20.3 vs 24.5 | per chunk | native, `pyannote.audio` 4.x | gated, CC-BY-4.0, adds `exclusive_speaker_diarization` (cleaner alignment with STT timestamps) |
| **NVIDIA Streaming Sortformer 4spk-v2** | strong ≤ 4 speakers, degrades above | **yes**: 0.32 s / 1.04 s / 10 s latency modes (RTF 0.18 / 0.09 / 0.005 on RTX 6000 Ada) | NeMo toolkit (native pip on Windows is flaky: texterrors/kaldialign wheel builds; WSL is off-limits per CLAUDE.md); NeMo-Speech.cpp GGUF (C++); sherpa-onnx has diarization but Sortformer support is unconfirmed | CC-BY-4.0; arrival-order labels stay stable across the stream, which is exactly what `speaker_registry.py` exists to fake today |
| pyannoteAI Precision-2 | best published DER | cloud API | n/a | violates local-first; skip |

Reminder of what already exists: the Discord **bot** path gives
per-user PCM (perfect diarization, no model), and Discord **RPC**
gives speaker IDs for the WASAPI path. Diarization quality matters
most for Teams/Meet/web calls, least for Discord.

### 6.2 Recommendation

1. **Now — Parakeet TDT v3 via `onnx-asr` (onnxruntime-gpu).** New
   `transcription/parakeet_onnx.py` behind the existing `Transcriber`
   interface; `transcription.backend: parakeet | faster_whisper`.
   Expect lower WER, punctuation for free, and transcribe time that
   stops being the bottleneck. Keep whisper as fallback.
2. **Now — pyannote community-1.** Bump `pyannote.audio` to 4.x,
   pipeline id `pyannote/speaker-diarization-community-1`, use
   `exclusive_speaker_diarization` output. Check the embedder
   (`diarization/embedder.py`, wespeaker) still loads under 4.x; if
   community-1 exposes embeddings, use those and drop the second
   model.
3. **Next — Nemotron Speech Streaming for partials.** Via Transformers
   (torch native on Windows). Emits `transcript.partial` every ~0.5 s
   so the fast lane can lock topic before turns close. Final text
   still comes from Parakeet on the closed turn (or from Nemotron's
   final if WER is acceptable; bench it).
4. **Experimental — Streaming Sortformer.** Only if NeMo-Speech.cpp
   (or a confirmed sherpa-onnx build) runs on Windows with CUDA. 4-
   speaker cap makes it wrong for big Discord calls but ideal for
   1:1s, interviews, and Teams. Keep behind `Diarizer`; select via
   `diarization.backend`.

Both NVIDIA models are CC-BY-4.0 / NVIDIA Open Model License; note
attribution in `web/static/stack.html` (which still describes the v1
fallacy layer and needs updating anyway).

---

## 7. Work packages

Each WP is sized for one agent. "Touches" lists files; "Acceptance"
is what the reviewer checks. Follow §9 rules.

### WP0 — Truth + recording (small, first)

Goal: make the repo honest for other agents and lay the foundation
for the bench.
- Touches: `CLAUDE.md`, `README.md`, `docs/manual-testing.md`, new
  `src/sophist/recording.py`, `cli.py`, `config.py` (`recording:`).
- Do: fix stale status text; add session recording: on capture start
  create `sessions/<iso-ts>/`, append `transcript.jsonl` (every
  `transcript.utterance`), `events.jsonl` (all `collab.*` +
  `brain.*`), `meta.json` (config snapshot, masked). Opt-out via
  `recording.enabled: false`. Add `sessions/` to `.gitignore`.
- Acceptance: run a capture, stop it, files exist and replay-parse;
  `pytest` green.

### WP1 — Provider layer + ledger (medium)

- Touches: new `src/sophist/collab/providers/{__init__,base,ollama,anthropic,openai_compat}.py`, `collab/ledger.py`, `config.py` (`brain:` block, `prices`), `server/routes_api.py` (`GET /api/brain/ledger`), `event_bus.py` (`BRAIN_CALL`), `pyproject.toml` (`anthropic`, `openai` SDKs as optional extras `cloud`).
- Do: implement §4.1 protocol; move `CollabLLM._chat_json` into `ollama.py`; Anthropic backend per the claude-api skill (async client, structured output, cache_control on system, no thinking on fast lane, adaptive thinking + effort on deep); OpenAI-compatible backend; `CallUsage` + cost from price table; ledger ring + jsonl; consent gate.
- Acceptance: unit tests with a fake HTTP transport for each backend (JSON parse, usage math, error → `ok=false`); `sophist doctor` reports which providers are configured and whether consent is set; misconfigured cloud without consent fails loudly at startup.
- Depends on: nothing (WP0 for the jsonl path; stub if absent).

### WP2 — Two-lane brain (large)

- Touches: new `collab/fastlane.py`, `collab/deeplane.py`, `collab/plays.py` (dataclasses + validation, moved from `llm.py`), `collab/modes.py` (mode enum + per-mode prompt fragments + cooldowns); rewrite `collab/pipeline.py`; delete `summarizer.py`, `suggestions.py`, `argue.py`; `event_bus.py` topics; `routes_api.py` (`POST /api/brain/act`, `GET /api/collab/topic`); `routes_ws.py` topic list.
- Do: §3 exactly. One fast-lane prompt with mode fragments; strict schema; code-level quote/anchor checks; cadence rules; deep-lane actions over existing `retrieval/`; budget/dedup/cooldowns; observer gating.
- Acceptance: `tests/test_fastlane.py` with a scripted fake provider proves: rounds skip on silence; fabricated quotes rejected; observer mode drops participant plays; mode override respected; ≤ 2 triggers. Live: topic line appears within 20 s on a real call with local models; a tap action returns a play in < 10 s.
- Depends on: WP1.

### WP3 — Bench harness (medium)

- Touches: new `src/sophist/bench/{__init__,replay,judge,report}.py`, `cli.py` (`sophist bench`), `docs/bench.md`.
- Do: §4.5. Replay `transcript.jsonl` into the bus at ×N speed with a fake clock; run the brain per provider combo; judge with a rubric prompt; join with `feedback.jsonl`; markdown + json report.
- Acceptance: `sophist bench --session <recorded> --fast ollama:… --deep ollama:…` runs offline and prints the table; with `--fast anthropic:claude-haiku-4-5` it prints real $ from the ledger.
- Depends on: WP0, WP1, WP2 (can start on WP1 with the old pipeline and switch).

### WP4 — UI rewrite (large)

- Touches: `web/static/index.html`, `web/static/js/app.js` (rewrite; split into `beats.js`, `plays.js`, `topbar.js`, `actions.js`), `web/static/css/main.css`, keep `dev-console*.js`, update `stack.html`.
- Do: §5. Build against fixture JSON first (`web/static/fixtures/*.jsonl` replayed by a `?demo=1` flag) so it can proceed in parallel with WP2; then wire to real events.
- Acceptance: demo mode shows beats, chips, expand, tap-to-work bar, catch-me-up, pinned tray, meter, mode override, compact mode; phone width (375) has no horizontal scroll; screenshot both in the PR; no framework, no build step.
- Depends on: event schema from §3.3 (frozen by this doc); WP2 for live.

### WP5 — Parakeet STT backend (medium, can start now)

- Touches: new `transcription/parakeet_onnx.py`, `transcription/__init__.py` factory, `config.py` (`transcription.backend`), `pyproject.toml` (`onnx-asr`, `onnxruntime-gpu`), `docs/manual-testing.md`, `stack.html`.
- Do: spike first: install, load `nemo-parakeet-tdt-0.6b-v3` on CUDA, transcribe a recorded session's audio (WP0 can also dump `audio/*.wav` per chunk behind `recording.audio: true`), compare text + wall time vs whisper. Then implement the backend with word timestamps → `TranscriptSegment`.
- Acceptance: doctor shows the backend + device; side-by-side WER/time numbers in the PR on ≥ 10 min of real call audio; whisper path unchanged.
- Depends on: nothing.

### WP6 — pyannote community-1 (medium, can start now)

- Touches: `pyannote.py`, `embedder.py`, `config.py` (`diarization.pipeline`), `pyproject.toml`, `config.example.yaml` (new gated model URL to accept).
- Do: upgrade to `pyannote.audio` 4.x; switch pipeline; use exclusive output; verify wespeaker embedder still loads or replace with the pipeline's embeddings; re-tune `_MIN_SEGMENT_DURATION` if needed.
- Acceptance: `tests/test_diarization_postprocess.py` + `test_speaker_registry.py` green; a real 3-speaker call shows no more phantom speakers than 3.1 did (dev console Speakers tab screenshot).
- Depends on: nothing.

### WP7 — Streaming partials (large, after WP2/WP5)

- Touches: new `transcription/nemotron_stream.py`, `orchestrator.py` (parallel partial path off the VAD stream), `event_bus.py` (`TRANSCRIPT_PARTIAL`), UI live line.
- Do: §6.2 step 3. Partials feed the fast lane's buffer as a provisional last line (never quoted from; quotes must come from final utterances).
- Acceptance: live line updates ≤ 1 s behind speech; topic lock time measured before/after on the same recorded audio.

### WP8 — Compact / overlay + phone (small, after WP4)

- Do: `?compact=1` layout, topbar toggle, LAN host note, README section on `chrome --app=` next to Discord.
- Acceptance: screenshots at 380 × 700 and 1920 × 1080.

### WP9 — Feedback loop (small, after WP4)

- Do: 👍/👎/pin/dismiss → `POST /api/collab/feedback` → `feedback.jsonl` in the session dir; bench judge reports agreement.
- Acceptance: votes appear in the file; bench table gains an "agree %" column.

### WP10 — Streaming Sortformer spike (experimental, timeboxed 1 day)

- Do: try NeMo-Speech.cpp on Windows + CUDA with `diar_streaming_sortformer_4spk-v2`; if it runs, wrap as `diarization/sortformer_stream.py` behind `Diarizer` with `latency_mode: ultra_low|low|high`. If it does not run natively, write up why and stop. No WSL.

### WP11 — Jev decision gate in front of the fast lane (medium, opt-in feature switch)

Why: every fast round today is a ~4 s text call that re-decides mode,
topic change, lookups and plays from scratch, and it over-fires (spike
on the Atlas fixture: 10 topic changes for 2 real ones; lookups asked in
44/45 rounds, 55 of 66 anchored on old lines; `debate` called for ~90
rounds of a casual hangout). TypeSafe's Jev (`jev-1.13.0`, `POST
https://api.typesafe.ai/v1/systemone`) answers typed questions (noul
yes/no, choice, score) with calibrated probabilities in ~175 ms p50 for
$0.042 / 1M input tokens (output free). Spike code and reports:
`scripts/jev_spike/`, `bench/jev-spike/*/report-v3.md`,
`beat_break*.md` (2026-09-29).

Shape: **the gate decides, the text model writes.** Each round Jev gets
one request; the fast-lane text call only runs when there is something
to write, and only for that thing.

| Decision | Question (tuned in the spike) | Rule in code |
|---|---|---|
| mode | choice over the 7 modes | replaces the text model's self-rated `mode_confidence`; user override still wins; same hysteresis |
| topic change | noul "do `new_lines` move to a clearly different subject than `current_topic`?" | fire at > 0.6 and ≥ 30 s (`brain.fast.min_topic_gap_seconds`) since the last change. On a fire the text call gets a note that the subject changed in the lines from <NEW onward and to name the new subject (written from the whole buffer alone, the topic names the old subject still filling it and the change shows 10–30 lines late). A rewrite that names the same subject (`same_subject`: a third of the shorter line's content words shared) is dropped and doesn't use the gap. Scored by `topic_quality.py` (a judge checks, line by line, whether the topic on screen names the reference segment) on the 33-min real call, 3 runs each: 62–71% of lines correct, most changes named within 0–2 lines; guard alone 59–63% (10–30 lines late); 60 s gap 50–56% (tried in #33, reverted); a 4-line segment writer 59–69% |
| lookup | code extracts candidate terms (capitalised names, acronyms, ticket ids), drops ones already said / speakers / already fired; Jev noul per term "public thing with its own web/Wikipedia page?" + per line "checkable claim about the world?" | fire at > 0.5; the text model only writes query/quote for the picked line. Household names count as "false". Gate on or off, the trigger prompt asks for a named thing someone might not know that the conversation is about (no household names, descriptions or misheard words), and code drops a lookup whose quote has no name. Judged on the 33-min real call (`scripts/jev_spike/lookups.py`, 2 runs each): gate off 75 → 40–45 lookups/h, noise 24–27 → 9–14, useful share 36–41% → 44–59%; gate on 38–49 → 35–36/h, useful share 33–41% → 45–47% |
| play | code gates: not while the user is the latest speaker, not on lines < 6 words, `fact` left to lookups; Jev noul per allowed kind per line (literal conditions, e.g. `ask` = "a sweeping claim nobody has questioned") with kinds from the *gate's* mode | fire at > 0.6; the text model may only write that kind |

Spike numbers (fixture meeting / 33-min real hangout): text model needed
in ~33% of rounds; topic changes 2/2 caught with 0 false (fast lane: 8
false) and 7–8/8 caught vs 4/8; plays 5 on real sweeping claims / 1 on
the hangout; Jev ≈ $0.05–0.08 per hour of talk vs $0.26 for the
`gpt-oss-120b` fast lane.

- Touches: new `collab/jev.py` (HTTP client: auth, retries on 429/529,
  timeout, usage → `CallUsage`), new `collab/gate.py` (request builder,
  candidate terms, `GateDecision`); `collab/fastlane.py` (consult the
  gate, skip or narrow the text call); `collab/providers/__init__.py`
  (`BrainSettings`: `jev` in snapshot + `update`); `collab/ledger.py`
  (`gate` lane); `config.py` (`brain.jev`); `cli.py` (doctor line);
  web `settings.js` (switch), `topbar.js` (ledger row), `capture.js`
  (cloud disclosure), `demo.js`; `docs/sidekick-contract.md`.
- Feature switch: `brain.jev.enabled` (default **false**) seeds it; the
  settings panel toggles it at runtime via `PUT /api/brain/settings
  {"jev": {"enabled": bool}}`. It is cloud: needs
  `cloud_transcript_consent` and `TYPESAFE_API_KEY` (read like the
  other keys, `setx` works without restart); unticking consent turns it
  off. Off = today's behaviour exactly.
- Fail open: a Jev error or timeout (default 3 s) runs the normal
  full round, logged, never a silent skip.
- Refresh: with the gate on, still run one full text round at least
  every `brain.jev.refresh_seconds` (60) so gist/catchup don't go stale.
- Debug: each gate call publishes `brain.gate` (every term / claim /
  play score, beat break vs threshold and gap, mode, and what the round
  wrote or skipped), kept in a ring of 100 behind `GET /api/brain/gate`,
  shown in the dev console's Gate tab (`dev-console-gate.js`,
  `logic/gate-trace.js`). Use it to tune the thresholds on real calls.
- Acceptance: `tests/test_jev_gate.py` with a scripted Jev fake proves:
  switch off = no Jev calls; nothing to write ⇒ no text call; topic kept
  unless beat break + gap; only the gated play kind reaches the prompt;
  triggers only from gated lines; Jev failure ⇒ full round; settings
  toggle needs consent + key and publishes `brain.settings_changed`;
  gate calls land in the ledger as lane `gate`. Live: toggle in the
  settings panel on a real call; ledger shows `gate` rows at ~0.2 s.
- Open (not in this WP): a salience question so places ("Miami",
  "Mars") in casual chat don't fire; a `notes`-source question for
  internal names (ticket ids should match the user's notes); Jev does
  not know very new names (it rejected "Jev" itself).
- Depends on: WP1, WP2.

---

## 8. Sequencing

```
week 1   WP0 ──► WP1 ────────────► WP2 ───────────► WP3
         WP5 (spike → impl)                         WP7
         WP6                        WP4 (demo mode) ─► WP4 (live) ─► WP8, WP9
         WP10 (timeboxed)
```

Three agents can start today on WP1, WP5, WP6 without touching each
other's files. WP4 can start immediately in demo mode because the
event schema is frozen here. Merge order: WP0 → WP1 → (WP5, WP6) →
WP2 → WP4 → WP3 → rest.

---

## 9. Rules for agents working this plan

- Read `CLAUDE.md` first. Windows 11 + NVIDIA only. No macOS, no
  Linux, no WSL, no CPU fallback, no `platform.system()`.
- This repo is **not** the fallacy detector. Steelman/counter plays
  exist here only as grounded, quote-anchored plays in debate mode.
- Async everywhere; `Context` dataclass, no globals; structlog; type
  hints + mypy strict; loud, specific, actionable errors.
- **Quote, don't paraphrase.** Every play/topic bullet carries an
  exact quote that the code verifies against the buffer.
- Secrets only via env vars. Cloud providers need
  `cloud_transcript_consent: true`.
- One WP per branch/PR. Run `uv run pytest -q` before opening. For UI
  work include screenshots at desktop and 375 px. For model work
  include measured numbers on real audio, not benchmarks from blogs.
- Don't rewrite files outside your WP's "Touches" list; if you must,
  say so in the PR.
- Verification tooling: `.claude/launch.json` has `sophist-running`
  (attach to a running `uv run sophist start` on 8765) and
  `static-preview` (serve `web/static` on 8766 for demo-mode UI work).

---

## 10. Decisions (made 2026-09-16)

1. **Providers.** Local Ollama stays the default for both lanes. The
   only cloud backend for now is **OpenAI-compatible** (`openai_compat`),
   with built-in presets for **OpenAI** (`https://api.openai.com/v1`,
   key `OPENAI_API_KEY`) and **OpenRouter**
   (`https://openrouter.ai/api/v1`, key `OPENROUTER_API_KEY`, which also
   reaches Anthropic/Google/Groq-hosted models). No native Anthropic
   backend in this round; §4.1's `anthropic.py` is deferred.
2. **Argue mode** folds into `debate`-mode plays. The dropdown goes.
3. **Session recording** is on by default (transcript + events only,
   never audio unless `recording.audio: true`), stored under
   `sessions/`, gitignored. Opt out with `recording.enabled: false`.
4. **Compact overlay + phone** ship with the UI rewrite (WP4 absorbs WP8).
5. **Sortformer** gets the timeboxed spike (WP10); no WSL.

Ease-of-use defaults that follow from these:
- Zero-config start still works: no keys, no cloud, no notes path.
- Provider + model per lane is switchable **from the UI** (settings
  popover behind the mode chip), not only YAML. Cloud choices are
  disabled with a one-line reason until a key env var is present and
  consent is ticked in the same popover.
- Ollama endpoint defaults to `http://127.0.0.1:11434` (not
  `localhost`, which resolves to IPv6 first on this machine and fails).

## 11. Sources consulted (Sept 2026)

- NVIDIA Streaming Sortformer 4spk-v2 model card — latency modes, RTF, 4-speaker cap, NeMo / NeMo-Speech.cpp: https://huggingface.co/nvidia/diar_streaming_sortformer_4spk-v2
- Streaming Sortformer paper: https://arxiv.org/pdf/2507.18446
- NVIDIA Parakeet TDT 0.6B v3 model card — WER 6.34, RTFx, license: https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3
- Parakeet v3 ONNX packages: https://huggingface.co/istupakov/parakeet-tdt-0.6b-v3-onnx , https://huggingface.co/csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8
- onnx-asr (Windows, CUDA, VAD, timestamps): https://github.com/istupakov/onnx-asr
- Nemotron Speech Streaming EN 0.6B — chunk/WER table, Transformers runtime: https://huggingface.co/nvidia/nemotron-speech-streaming-en-0.6b
- Parakeet vs Whisper vs Nemotron comparison: https://openwhispr.com/blog/parakeet-vs-whisper-vs-nemotron
- pyannote community-1 model card — DER vs 3.1, exclusive mode: https://huggingface.co/pyannote/speaker-diarization-community-1
- pyannoteAI benchmark / Sortformer envelope notes: https://www.pyannote.ai/benchmark , https://soniqo.audio/benchmarks/diarization
- NeMo on Windows issues: https://github.com/NVIDIA-NeMo/NeMo/discussions/6515 , https://github.com/MahmoudAshraf97/whisper-diarization/issues/312
- LLM API latency (Groq/Cerebras/Gemini TTFT): https://www.edenai.co/post/llm-api-latency-benchmarks-speed-comparison-across-providers , https://www.kunalganglani.com/blog/llm-api-latency-benchmarks-2026
- LLM API pricing, Aug 16 2026: https://www.spheron.network/blog/llm-api-pricing-comparison-gpt-claude-gemini-deepseek-2026/
- Anthropic pricing/model IDs: the bundled claude-api skill (cached 2026-06-24); verify at https://docs.anthropic.com before hard-coding prices.

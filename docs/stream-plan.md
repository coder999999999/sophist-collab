# Stream plan: plays-first sidekick

Supersedes the UI half of `docs/sidekick-plan.md`. The brain contract
(`docs/sidekick-contract.md`) stays; the events don't change.

## Why

Live use on 2026-09-16 showed the app as a transcript with a topic line.
The brain emitted one auto play in a 40-minute call, and the two cards it
did produce were bad (an `explain` that paraphrased the transcript, a
`remind` that quoted the explain card). The compact overlay exists but is
empty for the same reason: nothing to show.

Diagnosis (fastlane.py / modes.py / deeplane.py, current branch):

1. Mode `unknown` = no plays and no triggers, and the prompt fragment
   `"Too early to tell. Only name the topic; triggers [] and play null."`
   is pasted every round, so the model stays unknown. The screenshot
   session never left "detecting".
2. `casual` is the catch-all (240 s cooldown, `fact`/`remind` only). A
   29-person AGI argument classified as casual.
3. Observer gating drops `ask/point/counter/steelman/scaffold` when the
   user hasn't spoken. Too broad: replaying the AGI call showed debate
   was detected in 120 of 184 rounds, but the user spoke 2 of 231 lines,
   so debate allowed only `fact` for the whole call (4 plays in 29 min).
   Fixed in PR 6.
4. Triggers (auto lookup / fact-check) are mode-gated, though a named
   thing or a checkable claim is worth looking up in any register.
5. `explain` retrieved nothing and summarized the buffer instead of
   saying "nothing found". `remind`/`catchup` can quote plays.

## Target

Not a transcript. A live **headline** (topic + rolling summary), a
**stream** of plays shaped by the mode, a persistent **tool bar**, and a
**drawer** for going deeper on one card. The transcript is one tap away,
never the default.

```
┌──────────────────────────────────────────────────────────────┐
│ ◈  🥊 debate   Whether AGI needs a "standard" for what it does │  ← headline
│    « "who gives a shit about benchmarks" · "what is your       │     (ticker of
│       function every day" · Vlad: models inherit skills »      │      catchup quotes)
├──────────────────────────────────────────────────────────────┤
│  COUNTER  Vlad's "every AI inherits the skill" skips …    ▸   │  ← stream
│  FACT     Claude is Anthropic's LLM family · wikipedia    ▸   │     (mode-shaped,
│  ASK      You could ask what "standard" would measure …   ▸   │      newest first)
│  CHECK    "AGI will hack competition" — no source found   ▸   │
├──────────────────────────────────────────────────────────────┤
│ [Catch me up] [Help me respond] [Look up ▁▁▁▁▁]  · transcript │  ← tool bar
└──────────────────────────────────────────────────────────────┘
        ▸ opens a drawer: full body, sources, "dig deeper" box
```

Principles kept from memory: one column, inline, no permanent second
pane. The drawer slides over and closes; it is not a sidebar.

Mode shapes the stream, not the layout:

| Mode | Stream emphasis | Accent / emoji |
|---|---|---|
| debate | counter, steelman, check, fact | 🥊 red-orange |
| meeting | remind (decisions, actions), fact, ask | 📋 blue |
| interview_candidate | scaffold, ask, fact | 🎯 green |
| interview_interviewer | ask, remind, point | 🔍 green |
| support | fact (notes), ask | 🛟 teal |
| casual | fact, remind — rare | ☕ warm gray |
| unknown | headline only, "listening…" | 👂 gray |

## PRs

Each is mergeable alone and verifiable without a live call: PR 1 via
bench replay of `sessions/2026-09-16T*`, the UI PRs via `?demo=1` and
the recorded session replayed into the UI.

### PR 1 — Brain: make the stream exist (backend only)

- `modes.py`: drop the "too early" fragment; unknown means *classify
  now*. Leave unknown on the first answer with confidence ≥ 0.5. Lines
  that are mic checks / under 4 words don't count toward classification.
- `fastlane.py`: triggers allowed in every mode, throttled only by
  `LookupBudget`; `chattiness` scales the budget (quiet ½, chatty 2×) as
  well as the play cooldown.
- `modes.py`: `casual` cooldown 240 → 120 s; prompt makes "disagreement
  between strangers" `debate`, "banter with no claims" `casual`.
- `plays.py`: `remind` and `catchup` quotes must match a transcript
  line, never a play title/body (they currently can via recent titles).
- `deeplane.py`: `explain`/`lookup` with empty retrieval return a
  one-line "nothing found for X" play, never a paraphrase. Fast lane
  gets `min_confidence` on plays; below it the play is dropped.
- Tests for each rule in `tests/test_fastlane.py`, `tests/test_plays.py`.
- Check: replay today's session; expect ≥ 1 play / 3 min in debate,
  0 plays quoting cards, 0 explain cards without a source.

### PR 2 — Headline strip

- Replace `#topic-btn` with a `#headline` block under the topbar:
  mode emoji + label, topic as a headline, and a ticker of the latest
  round's `catchup` quotes scrolling sideways (CSS `@keyframes`, pauses
  on hover, `prefers-reduced-motion` → static list).
- Mode accent color drives the headline border and card kind chips
  (`--accent-mode` set on `<body data-mode>`).
- Topic change animates (old slides up, new slides in); `beat_break`
  pulses the strip once.
- Files: `index.html`, `js/topbar.js` → `js/headline.js`, `css/main.css`.
- No backend change; data already in `collab.topic`.

### PR 3 — Stream-first layout

- Make today's compact mode the default and delete the toggle:
  `body.compact` → always; `#spine` (transcript) hidden behind
  "Transcript" in the tool bar and a `?transcript=1` param.
- Stream = `#latest` promoted to the main column: newest first, kind
  chip colored by mode accent, one-line title, `▸` affordance. Cards
  older than 10 min fade; dismissed ones go.
- Per-mode emphasis: kinds in the mode's list (and anything you asked
  for) get the mode accent; the rest stay dim. Order stays newest first
  so a new card is always at the top.
- Tool bar (`.footer`) becomes: Catch me up · Help me respond ·
  Look up [text] · Transcript. "Look up" runs `deep.lookup` with the
  typed query and the latest anchor. Pins and console move to overflow.
- First run: no transcript placeholder. The headline reads "👂 listening
  — topic in ~15 s", the stream shows three example cards greyed out
  with "plays land here".
- Files: `app.js`, `plays.js`, `beats.js`, `actions.js`, `index.html`,
  `main.css`. Delete `COMPACT_KEY` and the compact button.

### PR 4 — Drawer: dig deeper

- Tap a card → `<dialog id="drawer">` slides in from the right (max
  420 px, full height on phone). Shows kind, full body, quote with
  speaker, sources as links, meta line, Pin / Useful / Not useful.
- "Dig deeper" input at the bottom: a follow-up question. Backend:
  `POST /api/collab/act` gains action `followup` with
  `{play_id, question}`; deep lane runs a lookup/answer with the card
  and its quote as context, emits a child play (`parent_id`) shown
  inside the drawer as a thread.
- Files: `deeplane.py` (one action), `routes_api.py`, `js/drawer.js`,
  `store.js` (`parent_id`), `main.css`.

### PR 5 — Polish pass

- Motion: cards enter with a 120 ms rise; ticker easing; drawer spring.
- Color: one palette in `:root`, mode accents as tokens, dark/light.
- Keyboard: `↑/↓` moves through stream, `Enter` opens drawer, `Esc`
  closes, `/` focuses Look up, `c` catch me up, `r` help me respond.
- Empty and error states written, not placeholders. Fonts and spacing
  audited at phone width.
- Update `docs/manual-testing.md` for the new flow.

### PR 6 — Listener-friendly plays

- `modes.py`: observer gating drops only `point`, `steelman` and
  `scaffold`, the kinds built on the user's own words. `ask` and
  `counter` need only what others said, and they are what a listener
  wants before deciding to jump in.
- Fast-lane prompt says the user may jump in, instead of "only listening".
- Tests: observer debate allows `fact/counter/ask`; a `point` is still
  rejected with no user line in the buffer.

## Order

1 → 2 → 3 → 4 → 5. 2 and 3 can run in parallel once 1 is merged. Don't
start 2 or 3 before 1: a nicer empty stream is the mock again.

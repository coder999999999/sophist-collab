# Session wrap: highlights

Status: design, direction agreed in chat 2026-09-29 ("subtle, like the AI
apps", not 8-bit). Experimental: lives on `feat/wrap-awards` until it has
been tried on a real hangout.
Builds on: `docs/superpowers/specs/2026-09-29-hangout-view-design.md`.
Contract: `docs/sidekick-contract.md`, one event and one route added (§7).

## 1. Why

Hangouts end with nothing to show for them. A small, funny-but-true
"that's a wrap" card gives people something to laugh at and share,
without turning the app into a scoreboard or a judge.

## 2. Principles

1. **Every highlight has a receipt.** A count from the transcript, or an
   exact quote with its clock time. Never the model's opinion of who was
   right.
2. **Celebrate, never grade.** No "least words", no "wrong", no winner of
   an argument. Disagreements always end "called a draw".
3. **Quiet.** Nothing appears during the call. One card, after Stop.
4. **Looks like the app.** Same tokens, type and spacing as the recap
   (`main.css`). Speaker colors from `--spk-*`, quotes in `--serif`.
5. **Everyone who talked gets one, if we can.** At most one highlight per
   person until everyone eligible has one.

Not this: fallacy detection, persona, scoring arguments, per-utterance
judgments (see CLAUDE.md). Not persistent: no lifetime stats, nothing
written to disk. The tally is cleared when a new session starts.

## 3. What it looks like

After capture stops, the card is added as the last item in the
transcript, below the final line, and the view scrolls to it.

```
Tonight · 1h 52m · 4 topics
┌───────────────────────────────────────────────── ✦ Highlights ┐
│ That's a wrap                                                  │
│ (S) Sam · Most words                                           │
│     4,812 words, about a short story                           │
│ (J) Jo · Best question                                         │
│     "Wait, why does the bus even matter?" · got 8 min of answers│
│ (A) Alex · The line everyone picked up                         │
│     "The bus is the whole point." · 41:12                      │
│ (R) Rio · Last word                                            │
│     "Ok but who's bringing snacks."                            │
│ ┌ ⇄ Friendly disagreement ─────────────────────────────────┐  │
│ │ Sam and Alex went back and forth 14 times on pizza.       │  │
│ │ Alex said "fair point" 3 times. Called a draw.            │  │
│ └───────────────────────────────────────────────────────────┘  │
│                                         Copy as text   Dismiss │
└────────────────────────────────────────────────────────────────┘
```

- Card: `--surface` on `--bg`, 0.5 px `--line` border, 12 px radius, the
  same width as transcript text.
- Row: initial dot in the speaker's `--spk-N` / `--spk-N-tint`, name in
  500 weight, award name in `--text-2`, receipt below in 13 px `--text-3`.
  Quotes in `--serif` italic, `--text-2`.
- Disagreement block: `--sunk` fill, 8 px radius, only when §5 fires.
- "Copy as text" copies a plain-text version (for pasting into Discord).
  "Dismiss" removes the card for this session.
- Motion: 150 ms fade in, none under `prefers-reduced-motion`.
- No card when the session was under 10 minutes or fewer than 2 people
  spoke. Starting a new session removes the old card.

## 4. Highlights

Eligibility thresholds keep tiny numbers off the card ("Most questions:
2" isn't a highlight). All counts exclude backchannel turns (the list in
`beats.js`).

### 4.1 Counted (deterministic, server-side tally)

| Highlight | Rule | Receipt | Threshold |
|---|---|---|---|
| Most words | max total words | "4,812 words, about a short story" (flavor text by bucket) | ≥ 500 |
| Longest turn | max words in one turn (consecutive utterances, same speaker, gaps < 4 s) | "Talked for ~3 min straight" (duration = last ts − first ts of the turn) | ≥ 150 words |
| Most questions | utterances ending in `?` | "Asked 23 questions" | ≥ 5 |
| Best question | the question followed by the most words from *other* speakers before the asker speaks again (max 10 min window) | the quote + "got 8 min of answers" | ≥ 100 answer words |
| Started the most topics | speaker of `anchor_utterance_id` on `beat_break: true` topics | "Kicked off 3 of 4 topics" | ≥ 2 |
| Icebreaker | the utterance after the longest gap between utterances | "Broke a 42-second silence" | gap ≥ 20 s |
| Sparked lookups | plays with `source` in notes/web/wikipedia, credited to the anchor utterance's speaker | "Sent us to Wikipedia 5 times" | ≥ 3 |
| Numbers person | utterances containing digits or number words + `%` | "Dropped 17 numbers" | ≥ 8 |
| "Actually" | count of `\bactually\b` | "Said \"actually\" 19 times" | ≥ 8 |
| Last word | final non-backchannel utterance of the session | the quote | always eligible |

Filler words (um, uh) and laughter are **not** counted: faster-whisper
drops them, so counts would be wrong.

### 4.2 Picked by the model (one deep-lane call after Stop)

| Highlight | What the model does | Receipt |
|---|---|---|
| The line everyone picked up | picks the line others echoed or built on most | quote + clock time |

The model receives pseudonymized candidate lines (same pseudonyms as the
fast lane; real names never reach a model), returns a candidate index and
nothing else. The server re-checks that the quote is an exact substring
of a real utterance, as it does for plays. If the call fails, times out
(15 s) or the provider is unavailable, the highlight is skipped; the
card never waits on it for more than 15 s and shows the counted rows
first.

Candidates: up to 40 utterances with ≥ 8 words, chosen by a cheap echo
score (content words that reappear in other speakers' next 2 minutes).
With the echo score alone the pick is often already right; the model call
only breaks ties and filters out lines that are echoed but dull.

### 4.3 Choosing what shows

1. Collect every eligible highlight with its winner.
2. Walk the priority order: Line everyone picked up, Best question, Most
   words, Longest turn, Started the most topics, Most questions, Sparked
   lookups, Icebreaker, Numbers person, "Actually", Last word.
3. Take a highlight if its winner has none yet. Stop at 5 rows.
4. Second pass: anyone who spoke ≥ 5% of words and still has nothing gets
   their best remaining highlight they won, else "Last word" if theirs,
   else nothing (never invent one).
5. Ties: the earlier speaker wins, so the result is stable.

The user ("You") is eligible like anyone else.

## 5. Friendly disagreement

Shown only when a real back-and-forth happened.

- **Rally**: a run of turns alternating between the same two speakers,
  each turn starting < 8 s after the previous, with at most one other
  person's backchannel in between. Length = number of turns.
- **Fires when** the longest rally is ≥ 8 turns **and** either
  `collab.topic.mode` was `debate` at any point during the rally, or ≥ 30%
  of the rally's turns start with or contain a disagreement marker (`no`,
  `but`, `that's not`, `i disagree`, `nah`, `wait`).
- **Topic**: the `collab.topic.topic` active at the rally's midpoint,
  shortened to ≤ 40 chars.
- **Lines** (each only if it applies, max 2):
  - Good sport: counts of `fair point`, `you're right`, `that's true`,
    `ok true`, `good point` by either rallier during the rally. "Alex said
    \"fair point\" 3 times."
  - Receipts: a lookup play anchored to a rally utterance. "Sam brought
    receipts from Wikipedia."
  - Peacemaker: a third person spoke the utterance that ended the rally
    and a `beat_break` followed within 60 s. "Rio changed the subject."
- Always ends "Called a draw." No verdicts, no "double down" quotes (they
  read as mocking once they're on a shareable card).

## 6. Architecture

```
transcript.utterance ─┐
collab.topic ─────────┼─► collab/wrap.py  WrapTally (O(speakers) memory)
collab.play ──────────┘        │
capture.state stopped ─────────┴─► finalize() ─► select() ─► optional model pick
                                                        │
                                   publish collab.wrap ◄┘  + GET /api/collab/wrap
UI: store.js keeps store.wrap ─► wrap.js renders card ─► logic/wrap.js formats text
```

- **Why server-side**: the utterance ring holds 300 lines and a long
  hangout has more; a page reload mid-call would also lose a client-side
  tally. `WrapTally` keeps running counters per speaker plus a small
  bounded set of candidates (current best question, top 40 echo
  candidates, longest turn, longest gap, rallies), so memory doesn't grow
  with session length.
- `collab/wrap.py`: `WrapTally.add_utterance`, `add_topic`, `add_play`,
  `finalize(now) -> WrapResult`, `select(result) -> list[Highlight]`. Pure
  functions over plain data; no I/O. Model pick lives in
  `WrapPicker` using the deep-lane provider.
- `pipeline.py`: feed the tally from `ingest`, the topic publish path and
  `publish_play`; reset it in `start()`; on `capture.state` → `stopped`,
  finalize, publish `collab.wrap` with the counted rows, then (if the pick
  succeeds) publish again with the extra row.
- UI: `store.js` stores the latest `collab.wrap`; `wrap.js` renders the
  card at the end of the transcript through the `beats.js` frame batcher
  (the one writer rule); `logic/wrap.js` holds formatting (flavor text,
  durations, copy-as-text) with no DOM.
- Setting: "Session highlights" toggle in the settings popover, stored in
  `localStorage`, default **on** for this branch. The server always
  computes; the UI decides whether to show.
- Demo: `?demo=1` gains a stop at the end of the script that emits a
  `collab.wrap` with every highlight type and a disagreement block.

## 7. Contract additions

### `collab.wrap` (new, server → UI)
```json
{"session_started":"…","session_ended":"…","duration_s":6720,"topics":4,
 "highlights":[
   {"kind":"most_words","speaker_label":"Speaker_A","display_name":"Sam","is_user":false,
    "value":4812,"quote":null,"utterance_id":null,"ts":null},
   {"kind":"best_question","speaker_label":"Speaker_B","display_name":"Jo","is_user":false,
    "value":480,"quote":"Wait, why does the bus even matter?","utterance_id":"u212","ts":"…"}
 ],
 "disagreement":{"a":"Speaker_A","b":"Speaker_C","turns":14,"topic":"Pineapple on pizza",
   "good_sport":{"speaker_label":"Speaker_C","phrase":"fair point","count":3},
   "receipts":{"speaker_label":"Speaker_A","source":"wikipedia"},
   "peacemaker":null},
 "complete":false}
```
`kind`: `line_picked_up | best_question | most_words | longest_turn |
topic_starter | most_questions | sparked_lookups | icebreaker | numbers |
actually | last_word`. `value` is the count, seconds or words the receipt
needs. `disagreement` is null when §5 doesn't fire. `complete: false` means
a model pick may still follow in a second `collab.wrap` for the same
session; the UI replaces the card in place.

### `GET /api/collab/wrap`
The latest `collab.wrap` for this server run, or `{}`.

## 8. Testing

- `tests/collab/test_wrap.py` (first tests under `collab/`): each counter,
  every threshold edge, turn merging across the 4 s gap, best-question
  window, rally detection (alternation, backchannel tolerance, 8 s gap,
  marker ratio, debate mode), selection order, one-per-person, the
  second pass, tie stability, reset on `start()`, a 2,000-utterance
  session staying within bounded memory.
- Model pick: a fake provider returns an index; out-of-range, non-exact
  quote, timeout and provider error all skip the row.
- `web/tests/wrap.test.js`: flavor text buckets, duration words,
  copy-as-text output, a highlight with a missing quote, name resolution
  after `speaker.renamed`.
- Manual: `?demo=1` shows the card in light and dark at 4.5:1 contrast;
  one real hangout before any merge decision.

## 9. Build order (on `feat/wrap-awards`)

1. Contract (§7) and demo fixture, so the UI can be built against it.
2. `WrapTally` counters + `select()` with tests.
3. Pipeline wiring and `GET /api/collab/wrap`.
4. UI card, setting, copy as text, both themes.
5. Friendly disagreement.
6. Model pick for "the line everyone picked up".
7. Try on a real hangout; tune thresholds; decide on merge.

## 10. Open questions

- Should the bot post the card's text to the Discord channel (opt-in,
  like `discord_bot.post`)? Out of scope for the first cut.
- Flavor text ("about a short story") is fun but could get stale. Start
  with ~5 buckets for word counts only.
- Default on or off once merged: decide after the real-hangout test.

# Hangout view: transcript first

Status: design, approved direction "D · Script, round 2"
Mockup: https://claude.ai/artifact/PUQrkFi7dKWygoyQKdv4HH (row "Round 2", frames D light and D dark)
Supersedes: the UI half of `docs/stream-plan.md` (PR 3's "stream is the default, transcript one tap away").
Contract: `docs/sidekick-contract.md`, one optional field added (§7).

## 1. Why

The app is for someone who hops into a call with people they know,
follows along, and chimes in with a good question or a counterpoint. It
is not a fact checker. Live use (screenshots, 2026-09-28) showed:

- The Cards view is a list of lookups cut off from the lines that caused
  them. Nobody uses it. The transcript is what people read.
- The ticker under the topic scrolls sideways and is hard to read.
- Wikipedia facts dominate the callouts, so the app reads like
  annotation, not help joining in.
- The transcript lags: new text lands at the very bottom, the view
  scrolls late or jumps, and the live line sits against the toolbar.
- The look (mono uppercase labels, left-border cards, emoji tile, dots
  everywhere) reads as generic AI UI.

## 2. Goal and success criteria

One column: a short recap, then the live transcript, with a few callouts
placed next to the lines that caused them.

Success means:

1. Someone opening the page mid-call knows the topic and where it stands
   within 5 seconds, without scrolling.
2. New words appear within one frame of the event arriving. The view never
   jumps or re-scrolls in steps, and the newest line sits above the
   composer with room below it.
3. At most one "you could say" callout is on screen at a time. Terms are
   quiet until tapped.
4. Light and dark both meet 4.5:1 contrast for all text.
5. `?demo=1` shows every state in this spec with no backend.

## 3. Layout

Top to bottom, one column, max content width 820 px, 40 px side padding
(16 px under 600 px wide).

```
┌ top bar ───────────────────────────────────────────────────────┐
│ Sophist                     (S)(N)(P●) +16 listening  $0.01 ⚙ [● Stop] │
├ recap ─────────────────────────────────────────────────────────┤
│ Casual hangout · 14 min · updated just now          Hide recap │
│ Whether to stream video on this channel          (serif, 30px) │
│ • siaarzh thinks streaming here makes sense, since …           │
│ • PabloGFX is prepping for the stream: …                        │
│ • On the side, siaarzh says Adobe subscriptions …               │
│ [Still open · Is the lighting on Pablo real, or generated?]     │
├ transcript (scrolls) ──────────────────────────────────────────┤
│ ─────────────── You joined at 17:56 ───────────────             │
│    siaarzh │ …to stream video on this channel because …         │
│      17:57 │                                                    │
│     n060dy │ Mm-hmm.                               (backchannel)│
│   PabloGFX │ Yes, let me show, because it's HDR (dotted) …      │
│   ● talking│ [HDR, high dynamic range: … · Wikipedia]  (opened) │
│            │ Auto exposure … background changing and▌ (partial) │
│            │ ┌ Ask Pablo · Pablo, 17:58 ──────────────────────┐  │
│            │ │ “What are you using for the background swap?” │  │
│            │ │   he named the effect, not the tool           │  │
│            │ │ Copy  Riff  Another  Ask            Dismiss   │  │
│            │ └───────────────────────────────────────────────┘  │
│                         (breathing room)                        │
├ composer ──────────────────────────────────────────────────────┤
│ ( Look something up, or ask about the conversation  [Catch me up] [Help me chime in] ) │
└────────────────────────────────────────────────────────────────┘
```

### 3.1 Top bar (`topbar.js`, `index.html`)

- Left: "Sophist" in the serif face. No logo glyph.
- Right, in order: presence (§6), cost, settings icon button, Stop/Start.
- Live state is a small pulsing clay dot inside the Stop button. No
  separate "Live" label; stopped shows "Start" with no dot.
- The cloud chip and Discord connect chip stay, restyled as quiet text
  buttons. They show only when they need attention.

### 3.2 Recap (`headline.js` rewritten as `recap.js`)

- Meta line: mode name in words ("Casual hangout", "Meeting", "Debate"…),
  minutes since the session started, and "updated just now / 40 s ago".
  The mode name is a button that opens the existing mode popover. The
  emoji tile goes.
- Topic: `collab.topic.topic`, serif 30/1.25, `text-wrap: balance`.
  It cross-fades on change (150 ms opacity only, none under
  `prefers-reduced-motion`).
- Bullets: `collab.topic.gist` (0 to 3 points), speaker pseudonyms
  resolved to real names with `store.resolveSpeaker`. Names bold in the
  speaker color. This replaces the ticker.
- Still open: `collab.topic.open_question` (§7), shown in a sunk row. It
  is hidden when null.
- "Hide recap" / "Show recap" collapses to the meta line plus topic,
  saved in localStorage. It auto-collapses under 700 px tall.
- Empty states: before any topic, show "Listening. The topic shows up
  after a few lines." When stopped with no lines, show "Press Start to
  listen in."

### 3.3 Transcript (`beats.js`, `partials.js`)

- Script layout: CSS grid, a 96 px name column right-aligned and the text
  column. The name is in the speaker color with the clock time under it
  (12 px, secondary gray). A continuing turn by the same speaker hides
  the name cell but keeps the column.
- Backchannels: a turn with 3 words or fewer that is only filler ("mm-hmm",
  "yeah", "right", "ok", "uh huh") renders compact: 14 px, secondary gray,
  pulled up 10 px. The list lives in `beats.js`; the text is still the
  real text.
- Your own lines: name "You" in the accent-text color. No background
  band.
- Topic dividers: kept for `beat_break`, restyled as the hairline
  separator with centered 12 px text, the same style as "You joined".
- "You joined at HH:MM" separator: placed before the first utterance that
  arrives after a mid-session load (`store.loadedMidSession`). It isn't
  shown when the page was open from the start.
- The Cards view, the `t` shortcut, `?transcript=`, the view switch, and
  `body.show-transcript` are removed. The transcript is the only view.

### 3.4 Live line (`partials.js` merged into `beats.js`)

The partial renders inside the conversation as the tail of a turn, not in
a separate box under the list:

- If the newest beat's source matches the partial's `stream`, the beat is
  not sealed, and it is under 20 s old, append the partial as a
  `<span class="partial">` to that beat's text.
- Otherwise render a pending turn: the name cell shows the speaker the
  Discord RPC reports as speaking (§6). Failing that, it shows "…" in
  secondary gray.
- Partial text is secondary gray, not italic. A 2 px clay caret blinks
  after it; it is steady under reduced motion.
- When the final `transcript.utterance` arrives, the partial span is
  replaced in place by the final `.utt` span, so there's no reflow jump.
  If the final lands in a different beat (a speaker change), the pending
  turn is removed in the same frame the new beat is added.
- The "talking" label under the name (pulsing clay dot) shows on the beat
  that holds a partial.

### 3.5 Composer (`app.js` toolbar)

One rounded box: a text input ("Look something up, or ask about the
conversation"), a "Catch me up" button (sunk fill), and a "Help me chime
in" button (inverse fill, the one primary action). Behavior is unchanged
from today's Look up / Catch me up / Respond. Pins and the dev console
move into the settings popover.

## 4. Real-time scrolling

### 4.1 What causes the lag today

1. `.beat { content-visibility: auto; contain-intrinsic-size: auto 64px }`
   means a new beat's real height is only known after layout, so
   `scrollHeight` changes after we pin. `scrollToBottom` then re-pins for
   up to 10 animation frames, and the view visibly steps.
2. Two owners scroll the same element: `beats.js` (the rAF re-pin loop)
   and `partials.js` (its own `scrollTop = scrollHeight` on every partial,
   with a different 120 px threshold). They fight when a partial and a
   final land together.
3. The live line lives in `.live-lines` after `#spine`, detached from its
   speaker. When the final arrives, the line is removed and a beat grows
   above it, so the text visually jumps up and back.
4. Pinning to `scrollHeight` puts the newest text flush against the
   toolbar.

### 4.2 The fix

- **Native bottom anchoring.** Make the transcript scroller a
  `flex-direction: column-reverse` container whose single child holds
  the content in normal order. Browsers keep a column-reverse scroller
  pinned to the end as content grows, with no JS. This deletes the rAF
  re-pin loop, the `scrollQueued` logic, and the scroll in
  `partials.js`.
- **Breathing room.** The content gets `padding-bottom: clamp(96px, 22vh,
  220px)`, so the newest line sits roughly a fifth of the way up from the
  composer. The "you could say" callout fills that space when present.
- **content-visibility only on old beats.** Apply `content-visibility:
  auto` through a `.beat.settled` class, added to a beat once 30 newer
  beats exist. Recent beats always have real heights.
- **One writer.** All transcript DOM changes (beats, partial spans,
  callouts, dividers) go through `beats.js`, batched per animation frame:
  events queue, and one `requestAnimationFrame` applies them all. A burst
  of partial plus final plus play costs one layout.
- **Leaving live.** Keep today's intent tracking (wheel, touch, keys,
  scrollbar drag). When the user is away from the end, new content must
  not move what they're reading. In a column-reverse scroller, content
  added at the end can shift the lines above it. So when away, the
  per-frame batcher measures the height it added and moves `scrollTop` by
  the same amount in that frame. The first task of pr10 is a 30-minute
  spike in Chrome/Edge (the only Windows targets) to confirm this and
  whether native scroll anchoring already covers it. If column-reverse
  misbehaves, fall back to a normal-direction scroller that pins only
  when at the end, using the same batcher (one write per frame, no
  re-pin loop). The "N new · Live" pill stays.
- **Budget.** At demo speed 4×, the Performance panel shows no frame over
  16 ms in the transcript, and no layout shift on existing lines when a
  final replaces a partial.

## 5. Callouts

Callouts are `collab.play` cards, placed inline under the beat that holds
`anchor_utterance_id` (today's `beat-plays` slot). Five looks, quietest
first:

| Look | Plays | Rendering |
|---|---|---|
| Term | `fact`, `explain` whose `quote` is 1 to 4 words | The quoted words in the beat get a dotted clay underline (a real `<button>`). Tapping opens a small surface under the paragraph: bold term, `title`, source label. Nothing shows until tapped. |
| Came up earlier | `remind` | One sentence under the beat: "Earlier, **name** said "quote"" with the time as a link that scrolls to and flashes that line. No card. |
| Say it | `ask`, `point`, `scaffold` | Card (surface, hairline border, soft shadow, a brief accent pulse as it lands). Label by move ("Ask **Name**", "Try this", "Ways in") in accent text, then who and when in gray. The line itself in serif 21 px behind an accent opening quote, as something you could read aloud; the brain's one-line *why* under it in gray. A scaffold lists its three lines, each a tap-to-copy row. Actions: Copy, Riff (asks for the same point another way, threaded under the card), Another (the next unseen card of the same group), Ask (opens the in-place detail with the ask box focused), Dismiss. |
| Another angle | `counter`, `steelman`, `check` with verdict `contradicts` or `unclear` | Same card, label "Push back on **Name**" / "Sharpen it" / "Worth a check" in primary text color. |
| You were away | `catchup`, and the client-side away detector | A sunk row with one sentence and a "Catch up" primary button. It appears when the tab was hidden for over 2 minutes or the user scrolled up for over 2 minutes. |

Other kinds: a `fact` or `explain` whose quote is longer than 4 words, or
a `check` that supports the claim, renders as a one-line quiet row (13 px,
secondary gray, source label) that expands in place. `answer` plays
thread under their parent card's detail.

There is no side panel. Every callout opens its detail in place under
the line: the source link, the quoted line (tap to flash it in the
transcript), follow-up answers, an ask box and the Pin / Useful / Not
useful buttons. Esc closes whichever detail is open.

Quiet rules (client side; the brain's cooldowns are unchanged):

- At most one card-style callout (you could / another angle) is expanded
  in the whole view. When a newer one arrives, the older one shrinks to
  its one-line label, which reopens it on tap.
- Cards older than 5 minutes shrink to their label (today's `stale`
  rule).
- Terms never count toward the limit.

The drawer (`drawer.js`) was removed on 2026-09-29; its contents moved
into the in-place detail in `callouts.js`.

## 6. Presence

- Source: `discord.state.members` (already has `user_id`, name, and
  `speaking`). Show up to 4 avatars ordered by most recent speech, then
  "+N listening" for the rest. The avatar is the first letter in the
  speaker color on its tint. The person speaking gets a 1.5 px accent
  ring.
- Without Discord (loopback, no RPC), derive presence from speakers heard
  in the last 10 minutes. The "listening" count is hidden.
- The same speaking signal names the pending live turn (§3.4).

## 7. Contract change (backend)

`collab.topic` gains an optional field:

```json
"open_question": "Is the lighting on Pablo real, or generated?"
```

A question someone asked in the buffer that nobody has answered yet,
written with pseudonyms like `gist`, 90 characters or fewer, or `null`.
The fast lane's topic prompt asks for it alongside `gist`. The UI resolves
pseudonyms the same way. Absent or null means the row is hidden, so older
backends keep working. Update `docs/sidekick-contract.md` in the same
commit.

## 8. Visual system (`main.css`)

Anthropic brand palette, warm grays only. Fonts are local so the app
works offline, with no Google Fonts request:

- Serif (topic, callout lines, wordmark): `Georgia, 'Times New Roman', serif`
- Sans (everything else): `'Segoe UI Variable Text', 'Segoe UI', system-ui, sans-serif`
- No mono in the UI outside the dev console.

Tokens (`:root`, then `[data-theme="dark"]` and
`@media (prefers-color-scheme: dark)` under `:root:not([data-theme="light"])`):

| Token | Light | Dark |
|---|---|---|
| `--bg` | `#FAF9F5` | `#1F1E1D` |
| `--surface` | `#FFFFFF` | `#30302E` |
| `--sunk` | `#F0EEE6` | `#262624` |
| `--text` | `#141413` | `#F0EEE6` |
| `--text-2` | `#3D3D3A` | `#D1CFC5` |
| `--text-3` | `#73726C` | `#9C9A92` |
| `--line` | `rgba(31,30,29,.15)` | `rgba(250,249,245,.10)` |
| `--line-strong` | `rgba(31,30,29,.30)` | `rgba(250,249,245,.20)` |
| `--accent` | `#D97757` | `#D97757` |
| `--accent-text` | `#A64D33` | `#E08A6D` |
| `--inverse` / `--inverse-text` | `#141413` / `#FAF9F5` | `#F0EEE6` / `#141413` |

Speaker colors, 6 slots (name text; the avatar tint is in brackets):

| Slot | Light | Dark |
|---|---|---|
| 0 blue | `#3A6A9C` (`#DDE7F1`) | `#8DB4DB` (`#2C3A48`) |
| 1 rose | `#A34E6D` (`#F1DDE4`) | `#D98FA9` (`#48303A`) |
| 2 olive | `#5E7045` (`#E2E8D8`) | `#A9BC8C` (`#343B2B`) |
| 3 aqua | `#2E7676` (`#D6EBEA`) | `#7CC4C4` (`#233B3B`) |
| 4 violet | `#6B4D9E` (`#E6DFF2`) | `#B3A0D6` (`#352C45`) |
| 5 ochre | `#80651C` (`#EFE6CC`) | `#D4B45E` (`#403621`) |

Rules: hairline (0.5 px) borders, no left-accent borders, no uppercase or
tracked labels, no emoji. Radii are 8 px for controls, 10 px for inline
surfaces, 12 px for cards, and 16 px for the composer. Touch targets are
at least 40 px (44 px on phones). Mode colors (`--mode-*`) are deleted;
mode is shown in words.

Theme: follows the OS by default. Settings gets "Appearance: System /
Light / Dark", stored in localStorage and applied as `data-theme` on
`<html>`.

## 9. Keyboard

`/` focuses the composer, `c` is Catch me up, `r` is Help me chime in, and
`Esc` unwinds (unchanged). `j` / `k` now move focus between callouts in
the transcript, and `Enter` opens the focused one. `t` is removed.

## 10. What gets deleted

`#stream`, `#stream-list`, `#stream-empty` and the ghost cards,
`renderStream` and `streamViews` in `plays.js`, the Cards/Transcript
switch, `TRANSCRIPT_KEY`, the ticker (`#ticker`, ticker CSS and
keyframes), the mode emoji tile, `.live-lines`, IBM Plex, and the
Google Fonts links. `web/static/stack.html` is untouched.

## 11. PRs

Stacked like pr1..pr7. Each is mergeable alone and checked in
`?demo=1`, plus a replay of a recorded session. No GPU or live-call
testing while the user is on a call.

1. **pr8 · Tokens and type.** New palette, fonts, light/dark with the
   settings toggle, restyle of every existing component in place. No
   layout change. Check: both themes in demo, contrast spot-check with
   devtools.
2. **pr9 · Transcript first.** Delete the Cards view (§10), script grid,
   backchannels, "You joined", dividers restyled, composer. Check: demo
   "Join mid-call" shows the separator; nothing references
   `show-transcript`.
3. **pr10 · Snappy live line.** §3.4 and §4: column-reverse scroller,
   breathing room, settled-only content-visibility, the rAF batcher,
   partials in the beat. Check: the §4.2 budget at demo 4×. Add a
   `demo.js` knob for partial bursts so the check repeats.
4. **pr11 · Recap.** `recap.js`, gist bullets, collapse, and the
   `open_question` contract field (backend prompt, `routes_api`,
   contract doc, a fast-lane test that the field is optional and capped at
   90 characters).
5. **pr12 · Callouts.** The five looks in §5, the one-card rule, term
   underline matching the quote inside the beat text, the away detector.
   Check: demo script covers each kind. Unit-test the kind-to-look mapping
   and quote matching if we add a JS test runner; otherwise add it to
   `docs/manual-testing.md`.
6. **pr13 · Presence.** Avatars from `discord.state`, fallback from recent
   speakers, and naming the pending live turn.

Order: pr8 → pr9 → pr10 → (pr11, pr12, pr13 in any order).

## 12. Out of scope

A phone-specific layout beyond the 600 px padding rule, cleanup of
transcript text (removing "uh"/"um" is display-only and not in v1: we
show what was said), topic-path navigation (mockup frame C), and the
fixed "live stage" layout (frame E). E is the fallback if pr10 doesn't
meet the §4.2 budget.

# Line tags: funny, sarcastic, and how people feel

Date: 2026-10-02
Status: approved for build (sketch reviewed in chat the same day)

## What it is

An optional, quiet label at the end of a transcript line when the line is
clearly a joke, clearly sarcastic, or (at the higher level) clearly carries
a feeling. Most lines stay bare. Each tag can show the words that earned it.

```
Maya   So we're shipping the migration at 4:55 on a Friday.  (sarcastic)
Dev    It's fine, I tested it on my machine.  (joking)
Dev    I've answered that three times already. It replays.  (frustrated)
```

This is not the original Sophist's per-utterance analysis. There is no
score, no judgment of the argument, no card. It is a margin note on the
transcript, off by default.

## Two switches

1. **The user's choice** (Settings, Conversation, "Line tags"):
   `off` (default) / `fun` ("Funny and sarcasm") / `all` ("Emotions").
   Saved to `config/settings.yaml` as `collab.line_tags.level` and kept
   after a restart. Changes apply at once.
2. **The feature switch** (`collab.line_tags.enabled` in config.yaml, also
   in Settings, Advanced, All settings; needs a restart). Default `true`.
   When false, Sophist does not build the tagger at all: no model calls,
   no events, the API reports `enabled: false` and refuses changes, and the
   UI hides the Line tags choice.

`off` and `enabled: false` both cost nothing. The difference: `off` is a
user preference; `enabled: false` removes the feature from the app.

## Vocabulary

Fixed and small, so the model picks rather than invents:

| Level | Tags |
| --- | --- |
| `fun` | `joking`, `sarcastic` |
| `all` | `joking`, `sarcastic`, `excited`, `worried`, `frustrated`, `unsure` |

## Brain: its own small call

Tags come from a separate module, `collab/line_tags.py` (`LineTagger`),
not from the fast-lane round. Reasons:

- The Jev gate skips the fast lane's text call on most rounds, so a field
  in that reply would leave most lines untagged.
- `off` must cost nothing, and the fast-lane prompt (shared with other
  work in flight) stays untouched.
- A failure in tagging can never take topics or plays down with it.

The tagger uses the fast lane's provider and model (same cloud-consent
rules), and every call is recorded in the ledger as lane `fast`, action
`tags`, so its cost shows up with the rest.

**Cadence.** A round runs when at least `min_new_lines` (3) new lines have
arrived, or `max_interval_seconds` (10) have passed with at least one new
line. One round in flight at a time; lines arriving meanwhile go to the
next round. At `off`, nothing runs.

**Input.** The last `context_lines` (10) brain lines (pseudonymised, as
every prompt is) with the new ones marked. Only new lines can be tagged.
Turning tags on mid-call treats the last `lookback_lines` (6) lines as new,
so the user sees the effect within one round.

**Output and checks.** `{"tags": [{"id", "tag", "quote", "confidence"}]}`.
A tag is kept only if:

- `id` is one of the new lines, and not the user's own line
  (`tag_user: false` by default: being graded on your own jokes is not the
  point);
- `tag` is allowed at the current level;
- `quote` is words copied from that line (quote, don't paraphrase);
- `confidence` is at least `min_confidence` (0.75);
- the line has no tag yet; at most `max_per_round` (3) per round.

## Contract

Event `collab.line_tags`:

```json
{"level": "fun", "tags": [{"utterance_id": "u12", "tag": "sarcastic", "quote": "on a Friday"}]}
```

`tags` holds only the new ones. A level change publishes the new level
with `tags: []`, so every open window updates.

`GET /api/collab/line_tags` returns
`{"enabled": true, "level": "fun", "levels": ["off", "fun", "all"], "tags": [...]}`
with every tag of the current session (for reconnects).

`PUT /api/collab/line_tags` with `{"level": "all"}` returns the same
shape. 400 on an unknown level; 409 when the feature is disabled.

Tags are cleared when a new capture session starts, like the rest of the
brain state. They are not written to session recordings.

## UI

- **Setting:** a three-way segmented control under Chattiness, with a hint
  that changes with the choice. Hidden when `enabled` is false.
- **Tag:** a small rounded word after the line's text, inline, fading in a
  beat after the line. `joking` and `sarcastic` get the warm accent tint;
  the feelings get a plain outline. Hover (or long-press) shows the quote
  that earned it.
- **Level filtering happens in the UI too:** stepping down from `all` to
  `fun` hides feeling tags at once, without waiting for the server.
- Code lives in `web/static/js/logic/linetags.js` (pure, tested with
  `node --test`) and `web/static/js/linetags.js` (DOM). The transcript code
  (`beats.js`) is not changed: the tag module finds lines by
  `.utt[data-uid]` and keeps each tag right after its line, repainting
  after renders.
- `?demo=1` fakes tags with a keyword rule so the look can be checked
  without a model.

## Not in this version

- Dismissing or correcting a tag (likely next: a click hides it, and the
  correction could feed the prompt).
- Emoji instead of words.
- Emotion from the audio itself (prosody). Text alone misses a lot of
  sarcasm; a speech-emotion model would be a separate, bigger piece.
- Per-speaker tallies or anything that grades people.

## Tests

- `tests/test_line_tags.py`: parser checks (unknown tag, level filter,
  bad quote, old line, user line, low confidence, caps), cadence, `off`
  makes no calls, the feature switch builds nothing and the route says so,
  level changes persist and publish, lookback on turn-on, reset on a new
  session.
- `web/tests/linetags.test.js`: level filtering, merging events, hint text.

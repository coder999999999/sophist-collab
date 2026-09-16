# `sophist bench`: pick the fastest, cheapest, best model setup

`sophist bench` answers one question: **which fast-lane / deep-lane
model setup is fastest, cheapest and best for my conversations?** It
replays a conversation through a real brain (`CollabPipeline`, the same
code `sophist start` runs) once per model combo, then prints latency,
dollars and LLM-judged quality side by side with a one-line
recommendation.

No microphone, no capture, no UI. It replays text.

## Quick start

Cloud fast lanes through OpenRouter are the likely default, so start
there. Set your key once in PowerShell and open a new terminal:

```powershell
setx OPENROUTER_API_KEY "<your key>"
```

1. **See what it would cost first.** `--dry-run` calls no model. It
   runs the cadence rules over the conversation, measures the real
   prompts and prices them from `brain.prices`:

   ```powershell
   uv run sophist bench --dry-run --fast openrouter:google/gemini-3.5-flash-lite --fast openrouter:deepseek/deepseek-v4-flash
   ```

2. **Run it.** Cloud lanes receive transcript text, so the bench asks
   for consent (`--yes-send-transcript`, or
   `brain.cloud_transcript_consent: true` in `config/config.yaml`):

   ```powershell
   uv run sophist bench --fast openrouter:google/gemini-3.5-flash-lite --fast openrouter:deepseek/deepseek-v4-flash --taps 3 --yes-send-transcript
   ```

3. **Compare with local models.** With no `--fast`/`--deep` the bench
   tries every installed Ollama model as the fast lane against your
   configured deep lane (plus any cloud lanes you configured, and the
   OpenRouter/OpenAI suggestions when a key and consent exist):

   ```powershell
   uv run sophist bench --taps 3
   uv run sophist bench --fast ollama:qwen2.5:3b-instruct --fast ollama:llama3.1:8b-instruct-q4_K_M --deep ollama:qwen2.5:14b-instruct-q4_K_M
   ```

4. **Mix and match.** `--fast` and `--deep` are repeatable; the bench
   runs the cross product (capped at 12, raise with `--max-combos`):

   ```powershell
   uv run sophist bench --fast openrouter:google/gemini-3.5-flash-lite --fast ollama:llama3.1:8b-instruct-q4_K_M `
       --deep ollama:qwen2.5:14b-instruct-q4_K_M --deep openrouter:anthropic/claude-haiku-4.5 `
       --judge openrouter:anthropic/claude-haiku-4.5 --taps 3 --yes-send-transcript
   ```

Lane strings: `ollama:<model>`, `openai:<model>`,
`openrouter:<vendor/model>`. Anthropic models go through OpenRouter
(`openrouter:anthropic/claude-haiku-4.5`).

## What gets replayed

| Input | How |
|---|---|
| Newest recorded session | default: the newest `sessions/<ts>/` with speech in `transcript.jsonl` |
| A specific session | `--session sessions\2026-09-16T20-11-03` (or its `transcript.jsonl`) |
| A script you wrote | `--session my_call.txt`: one `Name: what they said` per line |
| The bundled fixture | `--fixture` (also the fallback when there are no sessions) |

The fixture (`src/sophist/bench/fixtures/atlas_meeting.txt`) is a
5-minute, 3-speaker engineering sync: Postgres 12 → 16 migration,
PgBouncer, Debezium ticket ATL-482, a disagreement about shipping
Friday vs. a canary, a checkable claim ("Kubernetes was open sourced by
Google back in 2014"), and a topic shift to the on-call rotation.

Script format:

```text
# goal: Decide whether we ship the migration this sprint
Priya: The main thing today is the Atlas migration.
- **Marcus:** My take is we ship it this Friday.
[01:05] You: How long did the cutover take on staging?
```

`You` (or your `capture.mic_display_name`) is the user. Lines without
a `Name:` continue the previous line. `[mm:ss]` sets a timestamp;
without timestamps the bench assumes ~170 words per minute. A recorded
session's goal comes from its `meta.json`; override with `--goal`.

## How the replay works

- **Fresh brain per combo.** Each combo gets a new `EventBus` and
  `CollabPipeline`; every `collab.topic`, `collab.play`, `brain.call`
  and `brain.act_state` is collected with a timestamp.
- **Virtual clock, no sleeping.** The fast-lane cadence (25 new words,
  turn close, 8 s interval), play cooldowns and the lookup budget read
  an injected clock. When the brain is idle the clock jumps over
  silence, checking the cadence on the same 0.25 s tick as live. While a
  call is in flight the clock runs at `--speed` × real time, so lines
  that arrive during a slow call are merged into the next round, as in
  a live call. A 5-minute conversation takes as long as its model calls.
  - `--speed 1` (default): model latency counts as it would live.
  - `--speed 0`: latency is ignored, so every model sees exactly the same
    round boundaries. Use this for a pure quality comparison.
- **Warm-up.** Local models are loaded with a tiny call before timing,
  so model load time doesn't count as latency (`--no-warmup` to skip).
- **Taps.** `--taps N` fires N tap actions per combo, cycling respond →
  fact-check → explain. Each goes on the most salient line from someone
  other than you. The plan is fixed, so every combo gets the same taps.
- **Retrieval is shared.** Lookups use `collab.sources` (or
  `--sources wikipedia,web` / `--sources none`). Results are cached across
  combos, so every combo sees the same passages and the internet is asked
  once per query.
- **Ctrl+C** stops the run, prints the table for whatever finished
  (marked "partial") and still writes the report.

## Reading the table

| Column | Meaning | Good |
|---|---|---|
| Fast lane / Deep lane | the combo (`ollama:` prefix dropped) | |
| Topic lock | conversation seconds from the first line to the first `collab.topic` | < 20 s |
| Fast p50/p95 | wall time per fast-lane call | p50 ≤ 2 s |
| Deep p50/p95 | wall time per deep-lane call (triggers + taps) | p50 ≤ 8 s |
| Plays (tap) | plays emitted; in brackets tap plays / taps fired | quiet is fine |
| Grounded | judge 1–5: the quote really supports the play, no invented facts | ≥ 4 |
| Useful | judge 1–5: worth seeing now, given the goal and mode | ≥ 3.5 |
| Topic acc | judge 1–5: topic line matches the lines before it | ≥ 4 |
| Fail | failed LLM calls / all calls (bad JSON, timeouts, HTTP errors) | 0 |
| $ total | ledger cost of this replay (prices from `brain.prices`) | |
| $ / hour | $ total extrapolated to one hour of this conversation | |
| Agree | judge usefulness vs. your up/down votes on matching recorded plays (same line + kind) | high = trust the judge |

**Recommendation line.**

- *Fastest acceptable*: lowest fast p50 among combos with quality ≥ 3.5
  and ≤ 20 % failed fast calls. Quality is the mean of topic accuracy,
  grounded and useful.
- *Best quality*: highest quality.
- *Best value*: lowest $/hour among acceptable combos. Ties go to quality,
  then speed.

`bench/<timestamp>/report.md` repeats the table and lists, per combo,
every topic change and every play with its quote and scores.
`results.json` has everything: stats, plays, topics, raw `brain.call`
rows and tap states. `bench/` is gitignored.

## The judge

- The default judge is your configured deep lane; pick another with
  `--judge PROVIDER:MODEL`, or skip scoring with `--no-judge`.
- Items are batched (6 plays or 10 topic lines per call) with a strict
  JSON schema at temperature 0. Bad or missing scores are dropped, not
  guessed. A failed batch is retried once, and anything still unscored
  shows as `—`.
- Topic lines are collapsed to changes and sampled to 12 per combo.
- A model judging its own output is biased toward it. If the judge is
  also one of the deep lanes being compared, read "best quality" with
  that in mind, or judge with a third model.
- When the session has `feedback.jsonl` votes, the judge also scores
  those original plays and prints how often it agrees with you. Low
  agreement means the quality columns are not a good guide for you.

## Privacy

Audio never leaves the machine. A cloud lane (or a cloud judge)
receives transcript **text**. Before a run with cloud lanes the bench
prints what would be sent, for example:

```text
! Cloud lanes openrouter:google/gemini-3.5-flash-lite would receive transcript TEXT (never audio):
  46 lines, ~1,255 tokens of conversation. Each fast round resends up to 40 recent lines:
  up to 45 rounds, ~56,561 input tokens per combo.
```

Without `--yes-send-transcript` or `brain.cloud_transcript_consent:
true` it refuses to run. `--dry-run` never sends anything.

## Results

### Dry run on the bundled fixture (estimates, 2026-09-16)

`sophist bench --dry-run --fixture --taps 3`. Prices come from the
default `brain.prices` table (Sept 2026 estimates; check vendor pages).
45 rounds is the upper bound (every call instant); slower models run
fewer, merged rounds. Deep = 3 taps × 2 calls + ~10 auto calls/hour.

| Fast lane | Deep lane | Rounds | Fast tok in/out | Deep calls | Est. $ (5 min) | Est. $ / hour |
|---|---|---|---|---|---|---|
| openrouter:deepseek/deepseek-v4-flash | qwen2.5:14b-instruct-q4_K_M | 45 | 56.6k / 6.8k | 7 | $0.0098 | $0.12 |
| openrouter:google/gemini-3.5-flash-lite | qwen2.5:14b-instruct-q4_K_M | 45 | 56.6k / 6.8k | 7 | $0.03 | $0.40 |
| openrouter:anthropic/claude-haiku-4.5 | qwen2.5:14b-instruct-q4_K_M | 45 | 56.6k / 6.8k | 7 | $0.09 | $1.08 |
| llama3.1:8b-instruct-q4_K_M | openrouter:anthropic/claude-haiku-4.5 | 45 | 56.6k / 6.8k | 7 | $0.03 | $0.33 |
| openrouter:google/gemini-3.5-flash-lite | openrouter:anthropic/claude-haiku-4.5 | 45 | 56.6k / 6.8k | 7 | $0.06 | $0.74 |
| llama3.1:8b-instruct-q4_K_M | qwen2.5:14b-instruct-q4_K_M | 45 | 56.6k / 6.8k | 7 | $0 | $0 |

### Live local run: pending

**Pending: run later with `sophist bench`.** The live local run on the
reference 4090 (qwen2.5:3b-instruct, llama3.1:8b-instruct-q4_K_M and
qwen2.5:14b-instruct-q4_K_M as the fast lane × qwen2.5:14b deep, `--taps
3`, default judge) was postponed. The GPU was shared with other agents,
and bench load was breaking up audio on a live Discord call. To fill this
in when the GPU is free:

```powershell
uv run sophist bench --fixture --taps 3
```

Then paste the table here, and note anything else that was using the
GPU during the run.

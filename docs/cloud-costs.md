# Cloud brain: cost and setup

Run the two LLM lanes on OpenRouter and your GPU only does speech-to-text
(Parakeet, ~90 ms per chunk) and diarization (pyannote, ~20 ms per chunk).
That is the fix when local Ollama models make Discord audio stutter.

Audio never leaves the PC. The recent transcript **text** is sent to the
model provider on each call.

## Privacy

Two things are true of every cloud call, not configurable, not opt-out:

- **Zero data retention only.** Every OpenRouter request carries
  `provider.data_collection: "deny"`, which restricts routing to hosts that
  don't log or retain prompts/completions. (This is separate from — and
  doesn't require — OpenRouter's own account-level "prompt logging" toggle,
  which should stay off; enabling it hands OpenRouter a broad commercial-use
  right over your inputs and outputs.)
- **No real names.** The brain never sees who's speaking. Before a line is
  buffered for the fast or deep lane, its speaker is relabelled `You` (the
  local user) or `Speaker A` / `Speaker B` / ... (stable for the length of
  one capture session, reset on the next). This holds for local Ollama too,
  not just cloud — a Discord display name, an RPC-resolved name, or a name
  you typed into the speaker-rename UI never reaches any prompt. The
  transcript pane in the web UI still shows real names; only what's sent to
  the LLM is anonymized.

What this does **not** do: if someone says their own name out loud
("Hi, I'm Priya"), that word is still in the transcript text and still goes
to the model — quotes are verbatim by design (see CLAUDE.md), so there is no
content-level redaction. The anonymization is about the speaker-attribution
label the app adds, not about scrubbing what was said.

**Optional extra pin.** Beyond zero-data-retention, you can restrict
OpenRouter routing to specific upstream hosts (Anthropic direct, Google AI
Studio, etc.) with `brain.providers.openrouter.only_providers` in
`config.yaml`:

```yaml
brain:
  providers:
    openrouter:
      only_providers: ["anthropic"]
```

Check `openrouter.ai/models/<model>/providers` for the actual host slug(s)
of every model your lanes use first — this isn't required for privacy (ZDR
already covers that), and a model with no host in the list fails outright
instead of falling back to another host. It's for when you want to pin to a
specific company regardless of ZDR status, not a prerequisite for cloud use.

## Setup (once)

1. Create a key at https://openrouter.ai/keys and add a little credit.
2. `uv run sophist start` → gear → **Keys** → paste it under OpenRouter →
   Save. Sophist checks it with OpenRouter and stores it in Windows
   Credential Manager. (Or, before starting: `setx OPENROUTER_API_KEY
   "sk-or-..."` in PowerShell and open a new terminal. A key saved in the
   app wins over the variable.)
3. Gear → Models → pick **Cloud · fast & cheap**,
   tick **Send transcript text to cloud models**. It saves right away and
   stays picked after a restart.

`sophist doctor` shows whether the key is visible. OpenRouter reports the
real billed cost per call; see it live with Settings → Display → Show costs and speed.

## Presets

| Preset | Fast lane (every few seconds) | Deep lane (lookups, taps) | Cost per hour of talk |
|---|---|---|---|
| Local | ollama `llama3.1:8b-instruct-q4_K_M` | ollama `qwen2.5:14b-instruct-q4_K_M` | $0, uses the GPU |
| Cloud · fast & cheap | `openai/gpt-oss-120b` | `google/gemini-3.5-flash` | about $0.30 (measured $0.18–0.33; about $1 in a call with lots of lookups) |
| Cloud · best | `anthropic/claude-haiku-4.5` | `anthropic/claude-sonnet-5` | about $2 (estimate) |

OpenRouter requests are routed to the lowest-latency host that supports
structured output (`brain.providers.openrouter.route: latency`).

To watch the real billed cost live, turn on **Settings → Display →
Show costs and speed**. It is off by default; when on, the top bar shows
the session total (tap it for the per-call ledger) and each callout shows
its model, time and cost.

## How the numbers are made

Measured from 7.0 hours of recorded calls on
`openai/gpt-oss-120b` + `google/gemini-3.5-flash` (`sessions/*/events.jsonl`,
`brain.call` rows, costs as billed by OpenRouter, 2026-09-16 to 2026-09-29):

- **Fast lane:** about 430 rounds per hour of talk (360–490 across
  sessions). A round sends about 2,600 tokens (system prompt + up to 40
  transcript lines). `gpt-oss-120b` writes about 420 tokens back, because
  its reasoning tokens are billed even at `effort: low`; models that don't
  reason write about 200. Silence skips rounds.
- **Deep lane:** about 40 calls per hour, but it swings with the call: 5 in
  a quiet one, 220 in a call full of names and claims. A call is about
  1,000 tokens in and 200 out.

What each call actually cost, from those sessions:

| Model | Lane | Calls | Cost per call | Median / p95 time |
|---|---|---|---|---|
| openai/gpt-oss-120b | fast | 3,502 | $0.00041 | 2.4 s / 4.9 s |
| anthropic/claude-haiku-4.5 | fast | 187 | $0.0045 | 3.5 s / 5.2 s |
| google/gemini-3.5-flash | deep | 354 | $0.0033 | 1.8 s / 8.8 s |
| anthropic/claude-sonnet-5 | deep | 40 | $0.0042 | 2.6 s / 4.6 s |

Per-hour cost by model: measured rows use the per-call costs above; the
rest are estimates from list prices and the call shapes above (Claude
models count about 30% more input tokens for the same text). OpenRouter
list prices on 2026-09-16, USD per 1M tokens in / out:

| Model | In | Out | Fast lane, per hour | Deep lane, per hour |
|---|---|---|---|---|
| openai/gpt-oss-120b | 0.037 | 0.17 | $0.18 (measured) | |
| deepseek/deepseek-v4-flash | 0.084 | 0.168 | $0.11 | $0.01 |
| google/gemini-2.5-flash-lite | 0.10 | 0.40 | $0.15 | |
| google/gemini-3.1-flash-lite | 0.25 | 1.50 | $0.41 | |
| openai/gpt-5.4-mini | 0.75 | 4.50 | $1.23 | $0.07 |
| anthropic/claude-haiku-4.5 | 1.00 | 5.00 | $1.94 (measured) | |
| google/gemini-3.5-flash | 1.50 | 9.00 | | $0.13 (measured) |
| anthropic/claude-sonnet-5 | 2.00 | 10.00 | $3.80 | $0.17 (measured) |
| anthropic/claude-opus-5 | 5.00 | 25.00 | | $0.43 |

The fast lane is most of the bill on a normal call, because it runs about
ten times as often as the deep lane. A call full of lookups flips that.

Earlier versions of this page assumed 240 fast rounds per hour at 200
tokens out, which undercounted the fast lane about 5×.

Measure your own conversations with
`sophist bench --session sessions/<ts> --fast openrouter:<model>` (see
docs/bench.md); quality matters as much as price, and the cheapest models
may miss topics or ground quotes less reliably.

## Staying local without the stutter

If you want to keep everything on the GPU:

- Use one model for both lanes (e.g. `llama3.1:8b-instruct-q4_K_M`) so only
  one is loaded.
- Close other GPU-heavy apps; VRAM spill to system RAM makes Ollama fall
  back to the CPU, which is what starves Discord's audio thread.
- Set `OLLAMA_MAX_LOADED_MODELS=1` and `OLLAMA_NUM_PARALLEL=1` for Ollama.

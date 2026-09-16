# Cloud brain: cost and setup

Run the two LLM lanes on OpenRouter and your GPU only does speech-to-text
(Parakeet, ~90 ms per chunk) and diarization (pyannote, ~20 ms per chunk).
That is the fix when local Ollama models make Discord audio stutter.

Audio never leaves the PC. The recent transcript **text** is sent to the
model provider on each call.

## Setup (once)

1. Create a key at https://openrouter.ai/keys and add a little credit.
2. In PowerShell: `setx OPENROUTER_API_KEY "sk-or-..."`, then close and
   reopen the terminal you start Sophist from.
3. `uv run sophist start` → gear → Models → pick **Cloud · fast & cheap**,
   tick **Send transcript text to cloud models**, Apply.

`sophist doctor` shows whether the key is visible. The meter in the top bar
shows the real billed cost per session (OpenRouter reports it per call).

## Presets

| Preset | Fast lane (every few seconds) | Deep lane (lookups, taps) | Estimated cost |
|---|---|---|---|
| Local | ollama `llama3.1:8b-instruct-q4_K_M` | ollama `qwen2.5:14b-instruct-q4_K_M` | $0, uses the GPU |
| Cloud · fast & cheap | `openai/gpt-oss-120b` | `google/gemini-3.5-flash` | about $0.20 per hour |
| Cloud · best | `anthropic/claude-haiku-4.5` | `anthropic/claude-sonnet-5` | about $0.90–1.50 per hour |

OpenRouter requests are routed to the lowest-latency host that supports
structured output (`brain.providers.openrouter.route: latency`).

## How the estimate is made

Assumptions, from the brain's defaults:

- Fast lane: one call per round, ~1,600 input tokens (system prompt + up to
  40 transcript lines) and ~200 output tokens. Rounds fire after ≥25 new
  words, on a turn change (≥4 s apart), or every 8 s with new text; silence
  skips rounds. That is ~240 rounds in a typical hour of talk and ~480 in a
  busy one.
- Deep lane: ~30 calls an hour (auto lookups within the per-minute budget
  plus taps), ~2,500 tokens in and ~300 out.

OpenRouter list prices on 2026-09-16, USD per 1M tokens in / out:

| Model | In | Out | Fast lane, typical hour | Fast lane, busy hour | Deep lane, per hour |
|---|---|---|---|---|---|
| openai/gpt-oss-120b | 0.037 | 0.17 | $0.02 | $0.04 | |
| deepseek/deepseek-v4-flash | 0.084 | 0.168 | $0.04 | $0.08 | $0.01 |
| google/gemini-2.5-flash-lite | 0.10 | 0.40 | $0.06 | $0.12 | |
| google/gemini-3.1-flash-lite | 0.25 | 1.50 | $0.17 | $0.34 | |
| openai/gpt-5.4-mini | 0.75 | 4.50 | $0.50 | $1.01 | $0.10 |
| anthropic/claude-haiku-4.5 | 1.00 | 5.00 | $0.62 | $1.25 | |
| google/gemini-3.5-flash | 1.50 | 9.00 | | | $0.19 |
| anthropic/claude-sonnet-5 | 2.00 | 10.00 | $1.25 | $2.50 | $0.24 |
| anthropic/claude-opus-5 | 5.00 | 25.00 | | | $0.60 |

These are estimates. Measure your own conversations with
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

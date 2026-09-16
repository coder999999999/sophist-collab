# Sophist Collab

A local Windows app that listens to a conversation you're in — a
Discord call, Meet, Zoom, whatever's playing through your speakers
— and helps you participate: rolling summary, on-the-fly lookups,
and quiet suggestions for what you might say or ask.

Think Cluely / Final Round, but for collaborating with humans
instead of being interrogated by them. The AI is a co-pilot, not a
coach.

Runs entirely on your machine. No API keys, no cloud LLM.

> ⚠️ **Read this first:** Recording voice conversations is regulated.
> In two-party-consent jurisdictions (CA, FL, IL, MD, MA, MT, NV, NH,
> PA, WA in the US; most of the EU) every participant must consent.
> Sophist Collab captures audio silently — there is no bot to
> announce itself. Telling the other participants is on you. Tell them.

## Status

**Alpha — runs end to end on a Windows + RTX box.** Capture → STT →
diarization → rolling summary → inline lookup cards → soft
suggestions all work against a live Discord call (`uv run sophist
start`, browser on `localhost:8765`).

The next version, the "sidekick", is specified in
[docs/sidekick-plan.md](docs/sidekick-plan.md): a faster two-lane
brain, opt-in cloud models with cost and latency metering, a
conversation-first UI with tap-to-work, and NVIDIA Parakeet /
Nemotron / Sortformer in the speech stack. See
[PRODUCT.md](PRODUCT.md) for the product vision and
[CLAUDE.md](CLAUDE.md) for agent rules.

## Relationship to the original Sophist

This is the **second product** in the Sophist family. The original
Sophist (logical-fallacy detector for debates) is a separate project
that lives in a separate repo. The two share infrastructure but have
completely different brains. Don't mix them up.

## Requirements

This is a **Windows + NVIDIA** app. There's no Mac or Linux build.

- Windows 10 or 11
- NVIDIA GPU with CUDA support, 8GB+ VRAM (RTX 4090 is the reference)
- Python 3.11+
- [Ollama](https://ollama.com/download) installed and running
- A [Hugging Face token](https://huggingface.co/settings/tokens) (free)
  — required to download pyannote diarization + embedding models

## Setup

Inherited from v1 — same install script, same dependencies. Once the
collab brain is built out, the CLI entrypoint will be:

```powershell
uv run sophist collab start
```

For now, see CLAUDE.md for the build order.

## Benchmarking model setups (`sophist bench`)

`sophist bench` replays a conversation through one or more fast-lane /
deep-lane model combos and prints speed, dollars and judged quality
side by side, with a one-line recommendation. It replays your newest
recorded session (`sessions/`) or a bundled 5-minute meeting fixture,
and never needs a microphone.

```powershell
# What would a cloud fast lane cost? No model is called.
uv run sophist bench --dry-run --fast openrouter:google/gemini-3.5-flash-lite

# Run it (sends transcript text to OpenRouter; needs OPENROUTER_API_KEY)
uv run sophist bench --fast openrouter:google/gemini-3.5-flash-lite --taps 3 --yes-send-transcript

# Local only: every installed Ollama model as the fast lane
uv run sophist bench --taps 3
```

Reports land in `bench/<timestamp>/report.md` and `results.json`. See
[docs/bench.md](docs/bench.md) for how to read the table.

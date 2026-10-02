# Sophist Collab

A local Windows app that listens to a conversation you're in — a
Discord call, Meet, Zoom, whatever's playing through your speakers
— and helps you participate: rolling summary, on-the-fly lookups,
and quiet suggestions for what you might say or ask.

Think Cluely / Final Round, but for collaborating with humans
instead of being interrogated by them. The AI is a co-pilot, not a
coach.

Audio is transcribed on your own GPU and never saved or sent to a model.
Where the thinking happens is up to you: run it **100% local** — no API
keys, and with online lookups off, nothing leaves your PC — or hand it
to **cloud models** that only ever see the transcript text. More in
[Local or cloud](#local-or-cloud) and [PRIVACY.md](PRIVACY.md).

> ⚠️ **Read this first:** Transcribing a call is recording it, and
> recording is regulated. In all-party-consent states (CA, FL, IL, MD,
> MA, MT, NV, NH, PA, WA) and much of the EU, everyone on the call must
> agree, and on Discord you rarely know where people are. With loopback
> capture there's no bot in the call to announce anything, so telling
> people is on you: the first-run card has a **Copy a heads-up message**
> button. More in [Recording and consent](docs/recording-and-consent.md)
> (not legal advice) and [Privacy](PRIVACY.md).

## Status

**Alpha — runs end to end on a Windows + RTX box.** Capture → STT →
diarization → rolling summary → inline lookup cards → soft
suggestions all work against a live Discord call (`uv run sophist
start`, browser on `sophist.localhost:8765`).

The next version, the "sidekick", is specified in
[docs/sidekick-plan.md](docs/sidekick-plan.md): a faster two-lane
brain, opt-in cloud models with cost and latency metering, a
conversation-first UI with tap-to-work, and NVIDIA Parakeet /
Nemotron / Sortformer in the speech stack. See
[PRODUCT.md](PRODUCT.md) for the product vision and
[CLAUDE.md](CLAUDE.md) for agent rules.

## Hearing just the call

Sophist can listen to one app instead of everything your PC plays, so a
YouTube tab doesn't end up in the transcript. Pick the app under
**Call audio** (first screen, or Settings → Audio). When Discord is open
it's picked for you. This needs Windows 11 (or Windows 10 build 20348 or
later); on older Windows Sophist says so and listens to everything.

A small helper, `sophist-capture.exe`, does the per-app capture. It ships
built in `src/sophist/capture/bin/`; rebuild it from
`native/app_capture/` with `scripts/build_app_capture.ps1` (needs Visual
Studio's C++ tools).

## Relationship to the original Sophist

This is the **second product** in the Sophist family. The original
Sophist (logical-fallacy detector for debates) is a separate project
that lives in a separate repo. The two share infrastructure but have
completely different brains. Don't mix them up.

## Local or cloud

Listening, transcribing and figuring out who's speaking always happen
on your own GPU. The one thing you get to choose is where the LLM — the
"brain" that writes the summary, looks things up and suggests what to
say — runs.

| | 100% local | Cloud models |
|---|---|---|
| Runs on | Ollama, on your GPU | OpenRouter or OpenAI |
| What leaves your PC | Nothing (with online lookups off) | Recent transcript text — never audio |
| API key | Not needed | `OPENROUTER_API_KEY` or `OPENAI_API_KEY` |
| Cost | Free | Pay per call; the UI shows a running total |
| GPU | Shared between speech and the LLM | Free for speech, so busy calls stay smooth |

### 100% local (the default)

Out of the box, both brain lanes run on Ollama and nothing is sent to
an LLM provider. The one exception is lookups: by default the brain can
search Wikipedia. To go fully offline, limit lookups to your own notes:

```yaml
collab:
  sources: ["notes"]
```

You'll still need an internet connection once, during setup, to
download the models.

### Cloud models (opt-in)

If your GPU is busy or you want a sharper brain, you can run either
lane — or both — on a cloud model. Nothing is sent until you've done
both of these:

1. Turned on **Send transcript text to cloud models** in the gear menu
   (or set `brain.cloud_transcript_consent: true`), and
2. Set the provider's API key as an environment variable. Keys are never
   read from `config.yaml`.

Once it's on, here's what the cloud sees and doesn't:

- **Text only.** The recent transcript goes out; audio stays on your PC.
- **No names.** Speakers show up as `You`, `Speaker A`, `Speaker B` —
  never Discord names or names you've typed in. Anything said out loud,
  names included, is still part of the text.
- **No storing or training, by policy.** OpenRouter calls are only
  routed to hosts whose policy is not to store or train on prompts
  (`data_collection: deny`). OpenAI doesn't train on API data but keeps
  it up to 30 days for abuse monitoring. Details in [PRIVACY.md](PRIVACY.md).

You can switch each lane live from the gear menu, so mixing works too —
say, a quick local model for the running summary and a cloud model for
deeper lookups.

Setup steps, presets and costs are in
[docs/cloud-costs.md](docs/cloud-costs.md). To compare setups on your
own recordings, see [`sophist bench`](#benchmarking-model-setups-sophist-bench).

## Your data

Audio is never saved. Transcripts are saved to `sessions/` so you can
look back and benchmark, and are deleted after 30 days
(`recording.retention_days`; `0` keeps them). To delete them all now,
stop Sophist and run:

```
uv run sophist forget
```

Summaries, lookups and suggestions are AI-generated and can be wrong.
Everything the app keeps and sends is listed in [PRIVACY.md](PRIVACY.md).

## Requirements

This is a **Windows + NVIDIA** app. There's no Mac or Linux build.

- Windows 10 or 11
- NVIDIA GPU with CUDA support, 8GB+ VRAM (RTX 4090 is the reference)
- Python 3.11+
- [Ollama](https://ollama.com/download), installed and running — not
  needed if both lanes run in the cloud
- For cloud models: an [OpenRouter](https://openrouter.ai/keys) or
  OpenAI API key
- A [Hugging Face token](https://huggingface.co/settings/tokens) (free)
  — required to download pyannote diarization + embedding models

## Setup

```powershell
.\scripts\install.ps1                      # checks your GPU, installs everything, pulls the fast-lane model
ollama pull qwen2.5:14b-instruct-q4_K_M    # the deep-lane model (skip if you're going cloud)
uv run sophist doctor                      # makes sure everything's in place
uv run sophist start                       # opens the app at sophist.localhost:8765
```

Before your first start, save your Hugging Face token with
`uv run sophist keys set HF_TOKEN` (it's kept in Windows Credential
Manager, and you can change it later under Settings → Keys). You'll start on the
100% local brain; to try cloud models, see
[Local or cloud](#local-or-cloud).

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

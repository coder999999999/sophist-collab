# STT evaluation: faster-whisper vs Parakeet (onnx-asr)

Measured 2026-09-16 on the reference machine (Windows 11, RTX 4090, driver
591.74, torch 2.6.0+cu124, onnxruntime-gpu 1.24.4, onnx-asr 0.12.0,
faster-whisper 1.2.1 / CTranslate2 4.7.1). Work package: sidekick-plan WP5.

**Update 2026-09-29:** the default is now `nemo-parakeet-tdt-0.6b-v3`. The
synthetic set below is all native-speaker TTS; on real accented speech
(EdAcc, [below](#accented-english-edacc-2026-09-29)) v3 made the fewest
errors of every backend. The rest of this section is the original v2
decision.

**Result:** default is now `transcription.backend: parakeet` with
`parakeet_model: nemo-parakeet-tdt-0.6b-v2` (fp32). It matches whisper
large-v3 on WER and is ~5x faster per chunk. faster-whisper stays available
and unchanged via `backend: faster_whisper`.

## Test set

No recorded sessions existed yet, so the audio is synthetic
(`scripts/stt_eval/`):

- `conversation.txt`: a 26-turn, ~680-word engineering/budget meeting
  between three people, dense with names (Kowalski, Tomasz, Olusegun),
  numbers ($418,000, 12%, 2:15, 1.30), and jargon (Kubernetes, Helm, SOC 2,
  r6g.2xlarge, BigQuery).
- `build_eval_set.py` speaks it with the Windows SAPI voices (Zira; David;
  David at rate +3, the only two desktop voices installed) at 16 kHz mono,
  then cuts VAD-style segments the way `orchestrator.py` receives them:
  one speaker turn at a time, at most 12 s, split at sentence boundaries,
  0.3 s intra-turn pauses. **29 segments, 219 s of speech, 4.6 to 10.8 s each.**
- Two conditions: `clean` (raw TTS) and `degraded` (300 to 3400 Hz band-limit
  plus brown noise at 12 dB SNR, a rough proxy for a bad call leg).

Reproduce: `uv run python scripts/stt_eval/build_eval_set.py` then
`uv run python scripts/stt_eval/bench_stt.py`. Generated WAVs and results go
to `scripts/stt_eval/out/` (gitignored).

## Method

`bench_stt.py` runs each backend in a fresh subprocess, one at a time (only
one model on the GPU), through the app's own `build_transcriber()` classes.
That means whisper runs exactly as the app does (`vad_filter=True`,
`language="en"`), and Parakeet includes our token-to-sentence grouping.

- **WER** is corpus-level (total word edits / reference words). `basic`
  lowercases and strips punctuation. `whisper norm` is the Open ASR
  Leaderboard's `EnglishTextNormalizer` (also canonicalizes numbers,
  currency, "percent", contractions), the fairer of the two because both
  models write numbers their own way ("Twelve percent" vs "12%").
- **Wall** is the median of 3 timed passes over all 29 segments; p50/p95
  pool all per-segment latencies. The first call after load is excluded
  and reported separately.
- **Load** is `load()` in a fresh process with weights already in the HF
  cache (imports, CUDA init, session creation; Parakeet's includes a 1 s
  warm-up inference).
- **VRAM delta** is total GPU memory used (nvidia-smi) after load + first
  call minus before. The GPU was shared with other work, so treat it as
  ±300 MiB.

## Results

Quiet-GPU run (`--repeats 3`). parakeet-v3-int8 timing is from a second run
(its bottleneck is the CPU, see below) and its VRAM from a third.

| Backend | Condition | WER basic | WER whisper norm | Word edits (norm) | Wall (s) | RTFx | p50 (ms) | p95 (ms) | Load (s) | First call (s) | VRAM delta (MiB) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| whisper-large-v3 (fp16) | clean | **2.50%** | 2.59% | 18 | 13.96 | 16 | 448 | 830 | 5.5 | 0.55 | ~3,500 |
| whisper-large-v3 (fp16) | degraded | **2.36%** | **2.30%** | 16 | 12.67 | 17 | 412 | 658 | | | |
| **parakeet-v2-fp32** | clean | 2.65% | **2.16%** | 15 | 2.81 | 78 | 95 | 125 | 7.3 | 0.17 | ~3,900 |
| **parakeet-v2-fp32** | degraded | 2.95% | **2.30%** | 16 | 2.91 | 75 | 99 | 121 | | | |
| parakeet-v3-fp32 | clean | 3.98% | 3.16% | 22 | **2.37** | **93** | **82** | **100** | 6.5 | 0.17 | ~3,900 |
| parakeet-v3-fp32 | degraded | 3.39% | 2.59% | 18 | **2.43** | **90** | **84** | 112 | | | |
| parakeet-v3-int8 | clean | 3.24% | 2.73% | 19 | 24.31 | 9 | 831 | 1,075 | 7.3 | 1.06 | ~1,200 |
| parakeet-v3-int8 | degraded | 5.01% | 4.31% | 30 | 24.66 | 9 | 868 | 1,067 | | | |

WER was identical in all three runs (deterministic decoding). Timings were
not: in two runs where other agents and Ollama were on the GPU, whisper p50
went to 550 to 1,000 ms and Parakeet fp32 to ~200 ms. The ranking never
changed.

### Reading it

- **Accuracy is a tie between whisper large-v3 and Parakeet v2.** One word
  is ~0.15% here. v2 is 3 words better than whisper on clean (normalized),
  equal on degraded, and 1 to 4 words worse with the basic normalizer, where
  the gap is formatting ("Kovalski", "the date set"). Most errors are the
  same for every model because SAPI mispronounces the word: "Kubernetes"
  → "cabernet's", "Tomasz" → "Tom has", "SLA" → "slaw", "r6g.2xlarge".
- **Parakeet v3 is a bit worse on English** than v2 and whisper (+4 to 7
  words), which matches the model cards' Open ASR Leaderboard averages (v2
  ~6.05%, v3 ~6.34%). v3 buys 24 more European languages, and Sophist is
  English-only, so v2 is the better default.
- **Parakeet is ~5x faster per chunk** (~90 ms vs ~450 ms p50 for an 8 s
  chunk) with a much tighter tail (p95 ~120 ms vs 660 to 830 ms). That's the
  point of the swap: transcription stops being the pipeline bottleneck.
- **int8 is not worth it on CUDA.** Its `MatMulInteger` / `DynamicQuantizeLinear`
  ops have no CUDA kernels in ONNX Runtime, so they run on the CPU: ~10x
  slower than fp32 and less accurate on degraded audio. It does save ~2.7 GB
  VRAM, which doesn't matter on a 24 GB card. Kept as an option, documented
  as not recommended.
- Load times are equal (~6 to 7 s warm cache). Parakeet's first real call is
  already warm because `load()` runs a warm-up inference.

### Default decision

Rule: default to Parakeet if it wins on WER, or is within 1 point absolute
while faster.

- parakeet-v2-fp32: within 0.6 points on every normalizer and condition
  (wins on normalized clean) and ~5x faster → **default**.
- parakeet-v3-fp32: within 1 point with the leaderboard normalizer but 1.5
  points behind with the basic one; available with `parakeet_model:
  nemo-parakeet-tdt-0.6b-v3`.

## Accented English (EdAcc, 2026-09-29)

Why: on Discord, European and other non-native speakers came out badly
garbled, and every voice in the synthetic set is a native speaker.

**Set:** `scripts/stt_eval/build_accent_set.py` samples the test split of
[EdAcc](https://huggingface.co/datasets/edinburghcstr/edacc) (Edinburgh
International Accents of English Corpus, CC BY-SA 4.0): real conversations
over video call, human transcripts. 375 utterances, 44 min, 23 accents,
up to 20 per accent from up to 3 speakers each. Groups: `native` (US,
southern British), `european` (Spanish, Lithuanian, Romanian, Italian,
French, Catalan, Bulgarian, "European", "Eastern European") and `other`
(Nigerian, Kenyan, Indian, Vietnamese, Jamaican, ...). Two conditions:
`clean`, and `discord` (round-tripped through Opus 64 kbps / 48 kHz, like
Discord voice). No user audio is involved.

**Scoring:** EdAcc references are verbatim ("the the", "uh"), while Whisper
and Canary tidy disfluencies. So besides the leaderboard-normalized WER,
the table reports *fluent WER*: fillers (uh, um, er, ...) and immediate
word repeats dropped from both sides. Fluent WER is the fairer comparison
for a note-taking tool. Timings were taken with the app running on the same
GPU, so treat them as relative.

| Backend | Cond | WER | Fluent WER | Native | European | Other | p50 (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| parakeet-v2-fp32 | clean | 14.3% | 13.6% | 15.7% | 12.6% | 14.0% | 68 |
| parakeet-v2-fp32 | discord | 14.2% | 13.5% | 15.9% | 12.7% | 13.7% | 66 |
| **parakeet-v3-fp32** | clean | **12.6%** | **12.4%** | **14.0%** | **11.9%** | **12.6%** | 73 |
| **parakeet-v3-fp32** | discord | **12.7%** | **12.5%** | 15.2% | **11.8%** | **12.7%** | 67 |
| canary-1b-v2 | clean | 23.7% | 16.2% | 16.7% | 15.3% | 16.8% | 171 |
| canary-1b-v2 | discord | 23.8% | 16.3% | 18.4% | 15.5% | 16.7% | 168 |
| whisper-large-v3-turbo | clean | 17.2% | 16.1% | 16.5% | 16.6% | 15.6% | 126 |
| whisper-large-v3-turbo | discord | 16.5% | 15.7% | 18.8% | 15.4% | 15.5% | 126 |
| whisper-large-v3 | clean | 17.9% | 16.7% | 15.9% | 16.3% | 17.1% | 268 |
| whisper-large-v3 | discord | 16.5% | 15.6% | 16.9% | 14.9% | 16.0% | 259 |

Group columns are fluent WER. Native/European/Other have 34/143/198
utterances, so single-group differences under ~1 point are noise.

### Reading it

- **Parakeet v3 wins every column**: ~9% fewer errors than v2 overall and
  ~6% fewer on European speakers, at the same speed. Its training data
  covers the European languages these speakers learned English on.
- **Whisper is not the accent fix it was expected to be**: 3 to 4 points
  worse than v3 and 2 to 4x slower. Canary tidies nicely but sometimes gets
  stuck repeating a word ("one, one, one, one..."), which costs it.
- **Discord's Opus changes little** (±1 point).
- **Accent is not the main error source.** Native speakers score no better
  than European ones: overlapping talk, trailing off and mumbling in casual
  conversation dominate. Switching to v3 helps; it won't make garbled
  crosstalk clean.

Reproduce (the builder needs pyarrow, which isn't a Sophist dependency):

```
uv run --no-project --with pyarrow --with huggingface_hub --with fsspec --with soundfile --with numpy python scripts/stt_eval/build_accent_set.py
uv run --no-sync python scripts/stt_eval/bench_stt.py --set accents --repeats 1
```

## Runtime choice: onnx-asr, not sherpa-onnx

onnx-asr worked on CUDA on the first try once the DLLs were sorted out, has
typed Python APIs, downloads the export straight from Hugging Face
(`istupakov/parakeet-tdt-0.6b-v{2,3}-onnx`), and returns token timestamps
and log-probs. It uses the stock `onnxruntime-gpu` wheel, so it shares
torch's CUDA 12 / cuDNN 9 DLLs. sherpa-onnx (the fallback plan) ships its own
native onnxruntime, and CUDA builds on Windows come as separate wheels. That's
another CUDA runtime to line up with torch's. onnx-asr met every requirement,
so sherpa-onnx wasn't benchmarked.

## Windows CUDA DLL fix (what went wrong and what fixed it)

1. Without a fix, `onnxruntime-gpu` logged
   `onnxruntime_providers_cuda.dll ... depends on "cudnn64_9.dll" which is missing`
   and **silently ran on `CPUExecutionProvider`**. The machine has the CUDA
   12.4 toolkit on PATH but no system cuDNN.
2. faster-whisper depends on the CPU `onnxruntime` wheel, which installs
   into the same `onnxruntime/` package as `onnxruntime-gpu`. `pyproject.toml`
   now removes it with a uv `override-dependencies` entry; `onnxruntime-gpu`
   also provides the CPU EP that faster-whisper's Silero VAD uses.
3. `onnxruntime-gpu` is pinned `>=1.24.4,<1.25`. 1.24.4 is the last PyPI
   build for CUDA 12 / cuDNN 9; 1.27+ target CUDA 13. torch cu124 already
   ships the matching cuBLAS/cuDNN/cuFFT/cuRAND DLLs in `torch/lib`.
4. `parakeet_onnx.py` imports torch before onnxruntime, which loads those
   DLLs into the process, then calls `onnxruntime.preload_dlls(directory=torch/lib)`
   to cover the case where torch didn't. After session creation it checks
   every ONNX session's providers and raises an actionable `RuntimeError`
   if any isn't on CUDA. There is no CPU fallback.

## Caveats and follow-ups

- **Synthetic audio only.** WP5's acceptance asks for ≥ 10 min of real call
  audio. Re-run `bench_stt.py` once WP0 session recording (`recording.audio`)
  produces real chunks; with ~680 words, differences under ~1 point are noise.
- No fp16 Parakeet export exists on the hub. Converting the encoder with
  `onnxconverter-common` would roughly halve VRAM; not needed on a 4090.
- Per-chunk latency is likely dominated by onnx-asr's Python TDT greedy loop
  (one small decoder call per emitted token). If it ever matters, look at
  batching or the TensorRT EP before anything else.
- `web/static/stack.html` still needs a Parakeet attribution line
  (CC-BY-4.0). Out of scope for this branch (no `web/` edits).

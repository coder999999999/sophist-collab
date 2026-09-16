# Spike: NVIDIA Streaming Sortformer on Windows + CUDA (WP10)

Date: 2026-09-16. Machine: Windows 11 Pro for Workstations 26200, RTX 4090
(driver 591.74, "CUDA 13.1"), i9-13900KF. The GPU was shared with other agents
while this ran, so per-step times wander by about 2-3x between runs. The
fastest runs are quoted, with the spread noted.

## TL;DR

- **It runs natively on Windows with CUDA, two ways, no WSL.**
  1. **NeMo toolkit 3.0.0**: `uv pip install "nemo_toolkit[asr]"` installed
     from prebuilt wheels with no compiler. The old texterrors and kaldialign
     build failures are gone.
  2. **NeMo-Speech.cpp v0.1.0**: NVIDIA publishes a prebuilt
     `windows-x86_64-cuda.zip`. It needs only the driver, and its C ABI can be
     called from Python with ctypes.
- **sherpa-onnx does not support Sortformer.** There is no official ONNX
  export either. See runtime 2.
- **On clean 3-speaker audio, Sortformer is much better than today's pipeline.**
  Today's pipeline is pyannote 3.1 + wespeaker + `SpeakerRegistry`.
  - Backchannels attributed correctly: **9/9 vs 1/9**.
  - Confusion: **0-2.5 % vs 14.5 %**.
  - No phantom speakers: 3 labels, where today's pipeline creates 4.
  - Labels arrive **0.2-1.1 s** after the audio, against a median of 1.65 s
    and a maximum of 8.3 s today.
- **On degraded audio, it merged two similar male voices.** The test used
  telephone band-limiting or 15 dB noise, and both runtimes and both model
  versions merged them. Today's pipeline was about as bad on the same clip,
  but in a different way: it split speakers into 5 labels. The voices are
  synthetic, so this needs real-audio confirmation.
- **Recommendation: adopt behind an opt-in backend, not as the default.**
  - Use `diarization.backend: sortformer` on the **NeMo-Speech.cpp (ctypes)**
    runtime, with `latency_mode: low` (1.04 s).
  - Keep pyannote as the default until it has been checked on real
    Teams/Meet loopback audio against pyannote community-1 (WP6).
  - The prototype is `src/sophist/diarization/sortformer_stream.py`. It is
    not wired in.

## What was tried

### Runtime 1: NeMo toolkit, native pip, throwaway venv (WORKS)

```bash
# scratch dir, outside the repo
uv venv --python 3.11 .venv
uv pip install --python .venv/Scripts/python.exe torch torchaudio --index-url https://download.pytorch.org/whl/cu126
uv pip install --python .venv/Scripts/python.exe "nemo_toolkit[asr]"
```

- **Torch:** `torch==2.14.0+cu126` downloaded in 60 s.
- **NeMo install:** `nemo_toolkit[asr]` resolved 137 packages. It prepared
  97 packages in 29 s and installed 129 in 14 s.
- **No compiler needed:**
  - `nemo-toolkit==3.0.0` does not depend on `texterrors` any more.
  - `kaldialign==0.12.0` and `lhotse==1.33.0` ship Windows wheels.
  - `cl.exe`, cmake and ninja were not on PATH, so a source build would have
    failed. None happened.
- **Errors:** none. The only warnings were OneLogger telemetry noise and
  `triton not found; flop counting will not work`, which is harmless.
- **Import and load:** `from nemo.collections.asr.models import SortformerEncLabelModel`
  imports in 6.6-8 s warm, or about 21 s on the first import.
  `SortformerEncLabelModel.from_pretrained("nvidia/diar_streaming_sortformer_4spk-v2")`
  downloads a 471 MB `.nemo`, then loads in 1.4-1.8 s from cache.
- **Venv size:** 4.9 GB, including 2.4 GB of torch.

`SortformerEncLabelModel.diarize()` only takes whole files. For live use I
wrote an incremental driver:

- It keeps a rolling audio buffer and computes log-mel features for
  `[chunk - left_ctx - 16, chunk + right_ctx + 16]` mel frames.
  `normalize: NA`, so features are frame-local.
- It calls `forward_streaming_step()` with the model-card geometry.
- The driver is in `scripts/sortformer_spike/bench_nemo.py` and in the
  prototype's `_NemoBackend`.

**Dependency cost for the project**, from `uv pip compile` dry runs of the
project's dependencies plus `nemo_toolkit[asr]`:

- The combination resolves, with 189 pinned packages instead of 127.
- NeMo pins `lightning<=2.4.0,>2.2.1`. Without NeMo, `pyannote.audio` 4.x
  would get lightning 2.6.6, so NeMo forces a downgrade. It still resolves:
  pyannote.audio 4.0.7 + lightning 2.4.0.
- NeMo requires `torch>=2.6.0`. The project lock has `2.6.0+cu124`, which is
  OK.
- It pulls in hydra, datasets, wandb, tensorboard, lhotse, sentencepiece,
  transformers and more.

### Runtime 2: ONNX / sherpa-onnx (BLOCKED: no Sortformer)

- **sherpa-onnx:** the latest release is v1.13.8 (2026-09-10).
  - A GitHub code search of `k2-fsa/sherpa-onnx` for `sortformer` returns
    **0** hits.
  - The only related item is an open feature request, #3497
    "[FEATURE] Sortformer support", opened 2026-04-10.
  - sherpa-onnx diarization is still offline pyannote-segmentation +
    embedding clustering.
  - The earlier "sherpa-onnx streaming Sortformer" hit is from a
    third-party React Native wrapper PR (`XDcobra/react-native-sherpa-onnx#124`),
    not upstream.
- **Official ONNX export:** NeMo issue NVIDIA-NeMo/NeMo#15077,
  "ONNX Export Fails for Streaming Sortformer Model". It was filed against
  NeMo 2.5.3, with the error `Rank must be 0 or 1, not None` from dynamic
  slicing in `sortformer_modules.py`. The issue is closed and no official ONNX
  model was published.
- **Community ONNX exports** exist, none from NVIDIA or k2-fsa:
  - Hugging Face: `cgus/diar_streaming_sortformer_4spk-v2-onnx`,
    `laniakita/...-v2.1-ONNX`, `Recogment/sortformer-4spk-v2-onnx`, and a few
    others.
  - GitHub: `DakeQQ/Voice-Activity-Detection-VAD-ONNX`,
    `altunenes/parakeet-rs` (export script).
  - I did not try them. They are unofficial, most have 0 downloads, and
    runtimes 1 and 3 already worked.
  - onnxruntime-gpu would only become interesting if k2-fsa or NVIDIA
    publishes a maintained export.

### Runtime 3: NeMo-Speech.cpp (WORKS, prebuilt, no build needed)

The NVIDIA/NeMo-Speech.cpp v0.1.0 release (2026-08-19) has
`nemo-speech-0.1.0-windows-x86_64-cuda.zip` (106,044,768 bytes).

- **Verification:** the zip matched the published SHA-256
  `ba024204e76ca2fa4eefa8787506c3c49e418147f627f60cf9206a582b60089c`.
- **Signing:** the binaries are **not Authenticode-signed**
  (`Get-AuthenticodeSignature` → `NotSigned`). I ran them because they are
  NVIDIA's own GitHub release and the checksum matched.
- **Contents:** `nemo-speech.exe`, `nemo_speech_asr.dll`,
  `nemo_speech_asr_c.dll` (C ABI), `ggml-cuda.dll` (113 MB), a 1.2 MB
  `cublas64_13.dll` **shim**, and the MSVC runtime.
- **No CUDA Toolkit needed:**
  - `dumpbin /dependents` shows `ggml-cuda.dll` needs only the bundled shim
    and the MSVC runtime. The driver provides the rest.
  - The CLI still diarized with `PATH=C:\Windows\System32;C:\Windows` and
    `CUDA_PATH` cleared.
- **Model:** the Q8_0 GGUF comes from the official repo:
  `nvidia/diar_streaming_sortformer_4spk-v2@5240a640`,
  `diar_streaming_sortformer_4spk-v2.q8_0.gguf`, 147 MB. Its SHA-256 matched
  the release's `model-index.json`.
- **Model support:** the index only lists v2. v2.1 has no official GGUF.
- **Streaming C ABI:** `include/nemo_speech/diar.h`, exported by
  `nemo_speech_asr_c.dll`:
  - `nemo_speech_diar_create`, which takes per-geometry overrides in 80 ms
    frames.
  - `nemo_speech_diar_stream_open`, `nemo_speech_diar_stream_push_f32`,
    `nemo_speech_diar_frame_count`, `nemo_speech_diar_frame_probs`,
    `nemo_speech_diar_segments`.
- **Local CMake+CUDA build:** not attempted, because the prebuilt archive
  exists. VS 2022 Professional (MSVC 14.39) and CUDA 12.4 are installed, but
  cmake and ninja are not on PATH.

```powershell
nemo-speech.exe --version   # nemo-speech 0.1.0 ... Features: asr backend_cuda diarization ...
nemo-speech.exe doctor      # [0] gpu NVIDIA GeForce RTX 4090 (24.0 GiB)
nemo-speech.exe diarize clip.wav --model <gguf> --device cuda --format rttm
```

**Bug found in v0.1.0.** Destroying an `ultra_low` model (chunk 3, rc 1)
breaks later models in the same process:

- A new model with a different geometry returns **all-zero probabilities
  with status OK**.
- `high → low` and `low → low` in one process were fine.
- Reproduce with `bench_nscpp.py --modes ultra_low,low`.
- Workaround, used by the prototype: one model per process, and new streams
  on the same model for new sessions.

## Test clip and method

- **Generator:** `scripts/sortformer_spike/make_clip.py` + `tts.ps1`.
- **Voices:** 3 speakers from Windows OneCore voices through WinRT: David (A),
  Zira (B) and Mark (C). `System.Speech` only exposes David and Zira on this
  install, so all three go through WinRT for a consistent channel.
- **Content:** 126.3 s, 16 kHz mono. 31 turns: 22 full turns and 9
  backchannels ("Nice.", "Right.", "Mm-hmm.", ...). 3 of the backchannels
  overlap the previous speaker by 0.2-0.3 s. Ground truth is in
  `clip.truth.json` and `clip.rttm`.
- **`clip_hard.wav`:** the same turns with per-speaker gains of
  1.0 / 0.5 / 1.4, a 300-3400 Hz band-limit, and white noise at 15 dB SNR.
- **Feeding:** 80 ms pushes, the way live capture would deliver audio, plus
  12 s of trailing silence to flush the model.
- **Scoring:** `metrics.py`, on 80 ms frames:
  - DER as miss + FA + confusion, with no collar.
  - "Arrival mapping" fixes output 0/1/2 = A/B/C.
  - Turn attribution is the strongest output over each ground-truth turn.
  - "Windows consistent" checks the best mapping in each 20 s window against
    arrival order.
- **Miss rate caveat:** most of the ~11 % miss comes from ground truth
  counting TTS-internal pauses (commas, sentence breaks) as speech. It is
  roughly constant across systems.
- **Baseline:** `bench_current.py` replays the clip through today's loopback
  path:
  - silero `VadSegmenter`, 20 ms frames, `config.yaml` values.
  - `PyannoteDiarizer` (3.1) per chunk.
  - `SpeakerEmbedder` per segment, dropping segments under 0.6 s like the
    orchestrator.
  - `SpeakerRegistry.resolve_segment` with a stream-time clock.
  - It ran with the main checkout's venv, read-only, `HF_HUB_OFFLINE=1`.

**Caveat:** synthetic TTS voices are not people. David and Mark come from the
same engine and differ mostly in upper-band timbre. That is probably why
band-limiting alone merged them. Treat the hard clip as a stress test, not a
DER estimate.

## Measurements

Clean clip, `nvidia/diar_streaming_sortformer_4spk-v2`, 80 ms pushes.

| Runtime / mode | DER | confusion | turns | backchannels | labels stable (20 s windows) | step median / p95 | RTF | label lag (last → first frame of chunk) |
|---|---|---|---|---|---|---|---|---|
| NeMo, ultra_low (0.32 s) | 12.5 % | 0.0 % | 22/22 | 9/9 | 7/7 | 23 / 26 ms | 0.10 | 0.18 → ~0.34 s |
| NeMo, low (1.04 s) | 11.8 % | 0.0 % | 22/22 | 9/9 | 7/7 | 23 / 25 ms | 0.049 | 0.66 → ~1.06 s |
| NeMo, high (10 s) | 12.3 % | 0.0 % | 22/22 | 9/9 | 7/7 | 24 / 25 ms | 0.003 | 0.19 → ~10 s |
| NeMo-Speech.cpp Q8_0, ultra_low | 14.0 % | 2.5 % | 22/22 | 9/9 | 7/7 | 25 / 38 ms | 0.105 | 0.19 → ~0.35 s |
| NeMo-Speech.cpp Q8_0, low | 13.2 % | 1.5 % | 22/22 | 9/9 | 7/7 | 24 / 35 ms | 0.051 | 0.67 → ~1.07 s |
| NeMo-Speech.cpp Q8_0, high | 12.3 % | 0.0 % | 22/22 | 9/9 | 7/7 | 40 / 45 ms | 0.004 | 0.20 → ~10 s |
| **Today: pyannote 3.1 + wespeaker + registry** | **27.6 %** | **14.5 %** | **21/22** | **1/9** | 7/7 but **4 labels** (phantom Speaker_D) | 59-73 ms median, 196-274 ms p95 per VAD chunk | n/a | **1.65 s median, 8.33 s max** after segment end |

Notes on the table:

- **Steps:** a step runs once per `chunk_len` frames of audio: every 240 ms
  for ultra_low, 480 ms for low and 9.9 s for high. A step always costs about
  25 ms on a 4090, so ultra_low spends the most compute per second of audio. The model card's RTF 0.18 / 0.09 / 0.005
  on an RTX 6000 Ada matches.
- **Spread under GPU contention:** later runs saw the NeMo step median at
  28-66 ms. It never exceeded the chunk period.
- **Label lag:** "label lag" is stream time from the audio of the newest
  labelled frame to its label. The oldest frame in a chunk waits an extra
  `(chunk_len - 1) × 80 ms`.
- **nvidia/diar_streaming_sortformer_4spk-v2.1**, NeMo only: DER 10.8 % /
  9.7 % / 10.4 %, confusion 0.4 / 1.1 / 0.0 %, 22/22 turns and 9/9
  backchannels in all modes. Fewer misses, a few more false alarms.

Hard clip (gain spread + telephone band + 15 dB SNR):

| System | DER | confusion | turns | backchannels | failure mode |
|---|---|---|---|---|---|
| NeMo v2, any mode | 44 % | 29 % | 14/22 | 6/9 | Mark (C) merged into David (A); only 2 outputs used |
| NeMo v2.1, any mode | 43 % | 30 % | 14/22 | 6/9 | same |
| NeMo-Speech.cpp, ultra_low / low | 47 % / 48 % | 30 % / 29 % | 14/22 | 6/9, 5/9 | same |
| Today: pyannote + registry | 46 % | 24 % | 15/22 | 2/9 | fragmentation: 5 labels (A..E), David's later turns became Speaker_E |

Ablation (NeMo v2, low, one degradation at a time):

| Degradation | DER | confusion | turns |
|---|---|---|---|
| Gain spread only | 12.5 % | 0.4 % | 22/22 |
| 300-3400 Hz band only | 41.8 % | 30.7 % | 14/22 |
| 15 dB white noise only | 59.1 % | 48.3 % | 9/22 |

Resources and cold start:

| | NeMo toolkit | NeMo-Speech.cpp |
|---|---|---|
| Cold start (prototype `load()`, model cached, includes warm-up) | 8.3 s (≈7 s of that is `import nemo`) | **0.42 s** |
| First streaming step | 250-350 ms (ultra_low), 25-100 ms otherwise | 40-55 ms |
| VRAM | 918 MB weights; peak 966-993 MB allocated / 984-1050 MB reserved (torch counters) | ~600-900 MB by `nvidia-smi` delta (noisy, shared GPU) |
| On-disk | ~4.9 GB venv (≈2.5 GB beyond the project's torch) + 471 MB `.nemo` | 106 MB zip + 147 MB GGUF |

The prototype passes both paths on the clean clip (`smoke_prototype.py`,
mode low):

| Path | Backend | DER | confusion | turns | backchannels | labels |
|---|---|---|---|---|---|---|
| `push()` | nemo_cpp | 12.5 % | 1.9 % | 22/22 | 9/9 | A,B,C |
| `push()` | nemo | 10.6 % | 0.0 % | 22/22 | 9/9 | A,B,C |
| `diarize()`, 29 VAD-like chunks | nemo_cpp | 13.2 % | 1.1 % | 22/22 | 9/9 | A,B,C |
| `diarize()`, 29 VAD-like chunks | nemo | 12.7 % | 0.0 % | 22/22 | 9/9 | A,B,C |

Other `push()` numbers:

- A segment closes about 1.1 s after its speech ends: 0.56 s of right context
  plus a 0.32 s gap to close the segment, plus chunk alignment.
- Each `diarize()` call takes about 260-290 ms, mostly spent flushing about
  1.2 s of padding silence through the model.

Not tested:

- More than 4 speakers.
- Streams over about 2.5 minutes. The speaker cache (188 frames, 15 s) did
  cycle several times. The C ABI compacts old probabilities after about
  20 min.
- Real human speech and real codecs.
- pyannote community-1, which is WP6's job.

## End-user setup cost

| | Steps for a user on a fresh Windows + 4090 install | Risk |
|---|---|---|
| **NeMo-Speech.cpp (recommended runtime)** | Download one 106 MB zip from NVIDIA's GitHub release (SHA-256 pinned), unzip to `%LOCALAPPDATA%\Programs\NeMoSpeech`. The 147 MB GGUF downloads on first run (pinned revision + SHA-256). No pip packages, no CUDA Toolkit, no compiler; driver must support CUDA 13 (R580+). This can be automated as a `sophist doctor --install-sortformer` step. | v0.1.0 (a month old), unsigned DLLs, not on PyPI; the geometry-switch bug above; the index has v2 but not v2.1. |
| NeMo toolkit | `uv pip install "nemo_toolkit[asr]"` (≈45 s on a fast link, about 60 new packages) + 471 MB model download. | Heavy transitive tree in the app env; pins lightning ≤ 2.4.0 against pyannote 4; +7 s startup import; future NeMo releases may reintroduce Windows-hostile deps. |
| sherpa-onnx / ONNX | Not possible today. | n/a |

## Recommendation

**Adopt behind an opt-in backend (`diarization.backend: sortformer`), not as
the default.**

- **Runtime:** NeMo-Speech.cpp through ctypes.
- **Default mode:** `latency_mode: low` (1.04 s). ultra_low buys about 0.7 s
  of lag at twice the GPU steps and slightly more confusion.
- **Prefer v2.1** once a GGUF exists.
- **Keep pyannote as the default** for now.
- **Where it fits:** Teams/Meet/web calls with 2-4 people, interviews and
  1:1s.
- **Where it doesn't:** Discord calls with more than 4 people.
  - The Discord bot path already has perfect per-user attribution.
  - The RPC path should keep using Discord speaker IDs.

What wiring needs, separate from this spike:

- The orchestrator must skip `SpeakerEmbedder` + `SpeakerRegistry` when the
  diarizer returns stable labels. The prototype returns empty `embeddings`.
- Bypass chunks should go through `diarize()` too.
- Better: feed continuous audio to `push()`, and use VAD only to cut STT
  chunks.

**What would flip it to "adopt now" (default for loopback):**

1. It holds up on real 3-4 person Teams/Meet loopback recordings. No
   male/male merging, and it beats pyannote community-1 on the same audio.
2. NeMo-Speech.cpp ships a fix for the geometry-switch bug and publishes
   signed binaries or a pip wheel.
3. An official v2.1 GGUF.

**What would flip it to "wait":** real recordings show the same same-gender
merge seen on the band-limited or noisy clip, at a rate higher than
community-1's fragmentation.

## Files

- `scripts/sortformer_spike/tts.ps1`, `make_clip.py`: synthetic clip
  generator. WAVs go to `out/` and are gitignored.
- `scripts/sortformer_spike/metrics.py`: frame DER, turn attribution and
  stability scoring.
- `scripts/sortformer_spike/bench_nemo.py`: NeMo toolkit incremental
  streaming bench (`--model`, `--clip`, `--modes`, `--push-ms`).
- `scripts/sortformer_spike/bench_nscpp.py`: NeMo-Speech.cpp ctypes bench.
- `scripts/sortformer_spike/bench_current.py`: today's
  pyannote + registry path replayed on the same clip.
- `scripts/sortformer_spike/smoke_prototype.py`: exercises the prototype's
  `push()` and `diarize()`.
- `src/sophist/diarization/sortformer_stream.py`: `SortformerStreamDiarizer`
  prototype. Implements `Diarizer` plus `push()`, `reset()` and
  `latency_seconds`, with backends `nemo_cpp` | `nemo`. Not wired, not in
  pyproject. Install steps are in its docstring. It passes `ruff` and
  `mypy --strict`.

Sources:

- https://huggingface.co/nvidia/diar_streaming_sortformer_4spk-v2
- https://github.com/NVIDIA/NeMo-Speech.cpp (docs/install.md,
  docs/development/cublas-shim.md, include/nemo_speech/diar.h)
- https://github.com/NVIDIA/NeMo-Speech.cpp/releases/tag/v0.1.0
- https://github.com/NVIDIA-NeMo/NeMo/issues/15077
- https://github.com/k2-fsa/sherpa-onnx/issues/3497

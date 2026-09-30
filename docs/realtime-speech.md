# Realtime speech: streaming partials (WP7) + Sortformer opt-in (WP10 follow-up)

Date: 2026-09-16. Machine: Windows 11, RTX 4090, torch 2.8.0+cu128,
onnxruntime-gpu 1.24.4, onnx-asr 0.12.0.

**Measurement status: PENDING.** GPU runs were stopped partway through the
spike: the user was on a live Discord call and our GPU load was breaking up
their audio. Every number marked *pending* below still has to be measured, on
a quiet GPU, with the scripts listed. Nothing here is a benchmark result
unless it says where it came from.

## TL;DR

- **Partials approach chosen: re-run Parakeet on the VAD's in-progress speech**
  every `transcription.partial_interval_ms` (default 600 ms). No new
  dependencies, no second model, no extra VRAM.
- **Shipped off by default** (`transcription.partials: false`). The cost has
  not been measured on a live call yet, and partials must never hurt call
  audio or final utterances.
- **Nemotron Speech Streaming was not adopted.**
  - It needs a dependency bump plus librosa and its tree (see below).
  - It would add a second ~1.2 GB ASR model that runs continuously on every
    stream.
  - Its latency and quality numbers could not be measured before the GPU stop.
- **The brain does not use partials.** No measurement shows that partials
  speed up the first topic lock, so the brain is unchanged. It only reads
  `transcript.utterance`. A test pins that a quote taken from a partial is
  rejected as fabricated.
- **Sortformer is wired as an opt-in** (`diarization.backend: sortformer`).
  - `sophist doctor` checks the runtime and prints the setup steps.
  - The live run was skipped: the NeMo-Speech.cpp release is not on this
    disk, and the GPU stop applies.

## Partials: how they work

`transcription/partials.py` (`PartialStreamer`, one per stream):

1. Every `partial_interval_ms` the streamer reads a snapshot of the current
   speech run from the VAD. `VadSegmenter.in_progress()` returns the audio
   from speech onset minus 0.25 s up to now, plus a `generation` id.
2. The streamer skips the tick in either case:
   - The snapshot is shorter than 0.5 s.
   - The GPU is busy (`PartialGate`). "Busy" means any of these:
     - A final chunk is queued or running on any stream.
     - A fast-lane or deep-lane round is in flight on a local (Ollama) model.
     - Another stream's partial is being transcribed.

   A skipped tick is dropped, never queued. The streamer counts skips in
   `skipped_busy`.
3. Otherwise it calls the already-loaded transcriber. When the call returns,
   the streamer checks whether the speech run closed in the meantime. If it
   did, it drops the result, so a stale partial can never appear after the
   final utterance.
4. It publishes `transcript.partial {stream, text, is_user, ts}`, the payload
   from `docs/sidekick-contract.md`, only when the text changed.
5. The streamer publishes the empty partial that clears the live line in one
   of two cases:
   - **The VAD cut a chunk.** The orchestrator publishes that chunk's final
     utterances, then the streamer clears the line. Newer speech may already
     own the live line; in that case the streamer skips the clear.
   - **The VAD dropped the run as noise.** The streamer clears on its next
     tick.

Streams:

- **Loopback:** `is_user: false`.
- **Mic:** `is_user: true`.
- **Discord bot path:** not wired yet (follow-up). It creates one
  `VadSegmenter` per user inside `integrations/discord_bot/orchestrator.py`,
  so each user would need a streamer, and all of them would share one
  `PartialGate`.

How the UI shows a partial (`web/static/js/logic/typing.js`, wired in
`beats.js`): the live line is typed out word by word rather than replaced
per tick.

- **Local agreement.** Each partial re-decodes the whole buffer, so early
  words flip-flop between ticks ("so it's fine" / "so it's not literally",
  seen live 2026-09-29). A word is shown only once two consecutive partials
  agree on it. That costs one tick of latency and removes nearly all the
  re-typing. The final utterance skips agreement.
- **Typing pace.** Agreed words keep the leading words already shown (case
  and punctuation aside), drop the ones that changed, and queue the rest,
  spread over the observed interval between partials at 250-450 ms per
  word, so the line moves at speaking speed rather than terminal speed.
  A new partial never shows a word sooner than that spacing allows (it
  used to reveal one at once, which read as a burst every tick). Each word
  fades in over about 200 ms.
- **Live strip (Settings → Appearance, on by default).** A partial carries
  no speaker, and one loopback buffer can hold two people, so any guess
  about whose turn it continues is sometimes wrong and gets rewritten when
  the finals land split across two speakers (seen live 2026-09-29). With
  the strip on, live words type into a row under the last turn marked
  "live", with the Discord speaking member's name as a hint only. When the
  final arrives the strip empties and the attributed line fades in above
  it. The empty strip lingers 1.5 s so back-to-back lines don't blink.
- **Strip off: settling.** When the final utterance arrives the words
  already on screen stay, the remainder types in (about 600 ms), and if
  that would take longer than 1.2 s the final just lands.
- **Strip off: whose line is it.** With a Discord roster the live line
  continues the last turn only when exactly one member is flagged speaking
  and it is that person; otherwise it opens a pending turn under the
  speaking member's name (or "…"). Without a roster the old recency rule
  applies (`partialPlacement` in `logic/transcript.js`).
- `prefers-reduced-motion` turns the typing and fades off. Only `transcript.partial`
  and `transcript.utterance` are involved; the brain still never sees a
  partial.

Diagnostics: the streamer logs `partials.first` once per speech run with
`speech_s` (how long the talker had been going), `call_ms` and the ticks
skipped for busier GPU work since the previous run. On the 2026-09-29 call
(Parakeet v2, 400 ms interval): first partial at 0.7-1.0 s of speech,
47-94 ms per call, no skips.

What a partial costs:

- One Parakeet call on at most 10 s of audio, because the VAD force-yields at
  10 s.
- That is about 90-125 ms p50/p95 on a quiet 4090 for 5-11 s segments, from
  `docs/stt-eval.md`. Under contention it is about 200 ms.
- A final chunk can still share the GPU with at most one partial call that
  had already started. It never waits on the orchestrator's semaphore behind
  one.

## Nemotron Speech Streaming EN 0.6B: what the spike found

Model: `nvidia/nemotron-speech-streaming-en-0.6b` @ `ebe59e5a`, NVIDIA Open
Model License. It is a cache-aware FastConformer RNN-T with 80 ms frames.
Its lookahead settings are 0 / 1 / 6 / 13 frames, which give 80 / 160 / 560 /
1120 ms of latency.

Integration with the project stack:

| Check | Result |
|---|---|
| Transformers support | Needs `transformers>=5.13` (`AutoModelForRNNT`, `NemotronAsrStreamingProcessor`). The lock has **5.12.1**. |
| Coexists with sentence-transformers 5.6.0 | Yes on paper: it requires `transformers>=5,<6`. 5.17.0 + tokenizers 0.23.2 imported fine in a `uv run --with` overlay. |
| Extra dependency | The feature extractor **requires `librosa`**. That pulls in numba, llvmlite, soxr, audioread, pooch, lazy_loader, msgpack and scikit-learn/joblib. None of them are in the lock today. |
| torch 2.8 / onnxruntime-gpu 1.24 / pyannote 4 | Not affected by the overlay (no torch/ORT change). The full project resolve with the bump was not run. |
| Weights | 2.47 GB safetensors (fp32). Download took 28 s. A 700 MB Q8_0 GGUF exists for NeMo-Speech.cpp. |
| Load | 2.4 s (fp16, weights cached). Torch peak allocation after load: 1,190 MB. |
| Streaming API | `model.generate(input_features=<generator of mel chunks>, num_lookahead_tokens=N)` in a thread. The decode loop is Python per RNN-T step, at least 12.5 steps for every second of audio. A live integration needs one blocking generate thread per stream. |
| Streaming run | **Pending.** The first attempt failed with a duplicate `num_lookahead_tokens` kwarg. The processor output already carries it. The script is fixed but has not been re-run. |

Unrelated but found on the way: `import sentence_transformers` fails in the
project env today. sentence-transformers 5.6 imports torchcodec, and
torchcodec cannot find FFmpeg DLLs on this machine, so the notes retrieval
source (`collab/retrieval/notes.py`) cannot load its embedder. The
transformers bump is not the cause: it fails the same way without it.

## Measurements

Clip: `scripts/sortformer_spike/make_clip.py`
- 126 s, 3 synthetic speakers.
- 31 turns, 9 of them backchannels.
- Ground-truth text and times.
- Pacing: real time, 20 ms frames.

| Approach | Time to first partial (first 3 words of a turn, p50 / p95) | Update period | Partial WER vs final | Call cost | VRAM | Effect on final latency | Status |
|---|---|---|---|---|---|---|---|
| Parakeet re-run, 600 ms, pyannote | pending | 600 ms nominal, minus skipped ticks | pending | ≈90-125 ms per call (stt-eval) | +0 (same model) | pending (`--no-partials` run) | `run_pipeline.py` written, not run |
| Nemotron, lookahead 6 (560 ms) | pending | 80 ms steps, text as decoded | n/a (monotonic); WER vs script pending | pending | +1,190 MB (load only) | pending | `bench_nemotron.py` fixed, not re-run |
| Nemotron, lookahead 13 (1120 ms) | pending | same | pending | pending | +1,190 MB | pending | not run |

To finish, on a quiet GPU (nobody on a call, Ollama idle):

```powershell
uv run python scripts/sortformer_spike/make_clip.py
uv run python scripts/realtime_eval/run_pipeline.py --no-partials
uv run python scripts/realtime_eval/run_pipeline.py
uv run --with "transformers==5.17.0" --with librosa python scripts/realtime_eval/bench_nemotron.py --lookahead 6,13
```

- **Turn partials on by default only if all three hold:**
  - First-words p50 is at or under 1 s.
  - Final first-words p50 moves by less than 100 ms against `--no-partials`.
  - Nobody hears audio trouble on a live call with partials on.
- **Brain follow-up:** measure time-to-first-`collab.topic` on the same clip
  with the fast lane fed partials as a provisional, unquotable last line. Do
  this only if partials ship on.

## Sortformer opt-in (WP10 follow-up)

Config (`diarization`):

```yaml
backend: sortformer          # default pyannote
sortformer:
  runtime_dir: null          # null = %LOCALAPPDATA%\Programs\NeMoSpeech
  latency_mode: low          # low (1.04 s, default) | ultra_low (0.32 s)
  gguf_path: null            # null = pinned HF download on first start, SHA-256 checked
```

What changes when it is on:

- **Diarizer:** `SortformerStreamDiarizer` runs on NeMo-Speech.cpp through
  ctypes. It is built by `diarization/factory.py`. pyannote and the speaker
  embedder are not loaded, and `hf_token` is not needed.
- **Loopback chunks:** they take Sortformer's arrival-order labels
  (`Speaker_A..D`) directly, with no embeddings and no cosine matching.
  - The labels go through `SpeakerRegistry.observe_external()`, so the dev
    console Speakers tab, rename and merge keep working.
  - A merged label is aliased, so future segments carrying the old label land
    on the surviving speaker.
- **Bypass chunks (short):** they go through Sortformer too. The speaker with
  the most frames wins; if there are no frames, the most recent speaker wins.
- **Paths that do not change:**
  - The mic stays `Speaker_USER` / "You".
  - The Discord RPC path still wins when it knows the speaker.
  - The bot path does not use a diarizer.
- **Speaker cap:** when the 4th distinct label appears, the orchestrator logs
  `sortformer.speaker_cap_reached` and publishes one `error` event per
  session. Sortformer cannot emit a 5th label, so this at-capacity warning is
  the only honest signal that a fifth voice may be folded into one of the
  four.
- **Session start:** a new capture session calls `diarizer.reset()`, so labels
  restart at `Speaker_A`.

What the user does by hand (Sophist never downloads or runs these executables
on its own; `sophist doctor` prints the same steps):

1. Download `nemo-speech-0.1.0-windows-x86_64-cuda.zip` (106 MB) from
   https://github.com/NVIDIA/NeMo-Speech.cpp/releases/tag/v0.1.0.
2. Check it:
   `(Get-FileHash .\nemo-speech-0.1.0-windows-x86_64-cuda.zip).Hash` must be
   `BA024204E76CA2FA4EEFA8787506C3C49E418147F627F60CF9206A582B60089C`.
   The DLLs are not Authenticode-signed.
3. Unzip it so that `%LOCALAPPDATA%\Programs\NeMoSpeech\bin\nemo_speech_asr_c.dll`
   exists, or point `diarization.sortformer.runtime_dir` at the folder.
4. Use an NVIDIA driver R580 or newer (CUDA 13 support). No CUDA Toolkit is
   needed.
5. Set `diarization.backend: sortformer` and run `uv run sophist doctor`. It
   checks three things:
   - The DLL exists.
   - Windows can load it. Doctor only calls the version getter: no model, no
     CUDA context.
   - The model file is present.
6. The first `sophist start` fetches the 147 MB GGUF from
   `nvidia/diar_streaming_sortformer_4spk-v2` at a pinned revision.

Not verified live: this session had no runtime on disk and a GPU stop in
effect. Tests use a fake runtime.

## Mic path note (headset speech not detected)

Checked while working in the VAD:

- **Silero VAD level:** silero as `VadSegmenter` calls it (threshold 0.5) found
  the same speech in a 20 s clip at speech RMS -20, -30, -40, -50 and
  -60 dBFS, with and without -65 dBFS noise. This was a CPU-only check. The
  VAD threshold is not what drops quiet headset speech.
- **Suspect 1, device selection:**
  - With `mic_device_index: null`, `WasapiCapture.start(None)` for input asks
    PortAudio for the default input. That is usually the MME entry, whose
    `hostApi` is not WASAPI.
  - So `default_idx` stays -1, and the code falls back to the **first**
    enumerated WASAPI input. That can be a webcam or "Stereo Mix", not the
    headset.
  - It is also the Windows default *console* device, while Discord typically
    uses the default *communications* device.
  - `get_host_api_info_by_type(paWASAPI)["defaultInputDevice"]` would give the
    real WASAPI default.
- **Suspect 2, channel averaging:** multichannel inputs are averaged. A
  headset that exposes 2 channels with only one live channel loses 6 dB.
  That is not fatal on its own.
- **Suspect 3, short replies dropped:**
  - Mic chunks under `min_bypass_seconds` (0.8 s) are dropped.
  - Transcripts under 10 characters are dropped, e.g. "Yes, sure" or
    "Okay.".
  - Short headset replies disappear for these reasons, not because of level.
- **Suspect 4, resampling artifacts:** `resample_poly` runs per 20 ms callback
  block without carrying filter state. That adds block-edge artifacts on
  48 kHz headsets. It is probably harmless for VAD, but not ideal for STT.

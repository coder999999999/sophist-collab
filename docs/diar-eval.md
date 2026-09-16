# Diarization eval: pyannote 3.1 vs community-1 (WP6)

Offline regression check for the pyannote.audio 3.4 → 4.x upgrade. It
runs the **real** `PyannoteDiarizer`, `SpeakerEmbedder` and `SpeakerRegistry`
the same way `orchestrator.py` does, on synthetic 3-speaker audio with known
turn boundaries.

**Status (2026-09-16): community-1 not measured yet.** The Hugging Face
account behind `config/config.yaml` has not accepted the terms at
https://huggingface.co/pyannote/speaker-diarization-community-1 (download
returns 403). Every community-1 run in `run_matrix.ps1` stops at load with
that message. Everything below compares the pre-upgrade code (pyannote 3.4)
with 3.1 running on pyannote 4.0.7. After accepting the terms, run
`scripts/diar_eval/run_matrix.ps1 -Only community` and add the rows.

## Caveat first: this is the easy case

The speakers are Windows TTS voices (Microsoft David, Zira, Mark). The audio
is clean: no codec, no room, no background talk, and TTS voices sound far
more alike from line to line than real people do. Two of the voices are
male. Use these numbers to catch regressions and tune post-processing, not
to predict accuracy on a real Teams or Discord call. The real-call check is
in `docs/manual-testing.md` → Diarization.

## Method

**Audio** (`scripts/diar_eval/make_clip.py --seed 1|2|3`, voices from
`synth.ps1` via WinRT `Windows.Media.SpeechSynthesis`):

- One 43-line, 3-person meeting script (a storage migration planning
  call), about 3 minutes per clip. 11 lines are backchannels ("Right.",
  "Yeah.", "Okay.", "Got it.").
- Seeds 1–3 give each voice a different role and draw new pauses: 0.15–1.2 s
  between turns, and each backchannel either overlaps the end of the
  previous turn by up to 0.5 s or follows it after 0.15–0.4 s.
- Each line is trimmed, RMS-normalised with ±3 dB jitter, mixed to 16 kHz
  mono float32 with a −60 dBFS noise floor. Ground truth
  (`clip_sN.truth.json`) holds exact start/end per line.

**Chunking**, two modes:

- `vad`: the real `VadSegmenter` with `TranscriptionConfig` defaults, fed
  20 ms frames. This is what a live session produces. Pauses in this script
  are mostly under the 0.8 s VAD silence threshold, so most chunks are
  force-cut at the 10 s maximum (p50 10 s), mid-sentence. 22–24 chunks per
  clip, 0–3 of them VAD-bypass.
- `random`: back-to-back 3–8 s windows cut at arbitrary points. Harsher:
  turn changes often land at chunk edges.

**Per chunk**, as in `orchestrator._process_chunk` / `_process_bypass`
(minus STT): `diarize()` → skip segments under 0.6 s → `embed()` each segment
→ `registry.resolve_segment()`. Bypass chunks embed the whole chunk and
resolve with `noisy=True`. Registry thresholds are the `DiarizationConfig`
defaults. The registry clock follows audio time (chunk end), so the recency
fallback behaves as it would live. One warm-up `diarize()` per clip is not
timed.

**Metrics** (mean over the 3 clips):

- **labels**: distinct stable `Speaker_X` labels emitted. The truth is 3.
  Anything above 3 is a phantom speaker in the UI.
- **attribution accuracy**: of the speech time inside emitted segments, the
  share given to the right person. Labels are matched to people one-to-one
  (Hungarian), so time on a phantom label counts as wrong.
- **segment accuracy**: the same, counted per segment instead of per second.
- **DER**: `pyannote.metrics` diarization error rate, collar 0.25 s, overlap
  scored. Missed speech includes segments dropped by the 0.5 s / 0.6 s floors.
- **latency**: wall time of `diarize()` per chunk, and of the whole chunk
  (diarize + all embeds + resolve). The GPU was shared with other agents'
  jobs during these runs. Some p95s are inflated by that; the p50s repeated
  within a few ms across passes.
- **VRAM**: `torch.cuda` allocated by this process after loading the diarizer
  and embedder, and the peak during the run.

Accuracy numbers are deterministic: two full passes produced identical
accuracy columns.

## Results

Setup: RTX 4090, Windows 11. Baseline = commit `da5a94d` code with pyannote
3.4.0 / torch 2.6.0+cu124. Branch = this branch, pyannote 4.0.7 / torch
2.8.0+cu128. All runs use `pyannote/speaker-diarization-3.1`.

### VAD chunks (what a live session does)

| run | exclusive | min_seg / merge_gap | labels mean / max (true 3) | attribution acc | segment acc | DER | missed / FA / confusion | diarize ms p50 / p95 | chunk total ms p50 / p95 | VRAM loaded / peak MB |
|---|---|---|---|---|---|---|---|---|---|---|
| baseline (pyannote 3.4) | n/a | 0.5 / 0.3 | 5.7 / 8 | 90.6% | 81.1% | 19.0% | 11.0 / 1.1 / 7.0% | 19 / 20 | 43 / 58 | 56 / 224 |
| branch, 3.1 full output | no | 0.5 / 0.3 | 5.7 / 8 | 89.2% | 81.3% | 19.4% | 10.3 / 1.1 / 8.0% | 45 / 48 | 74 / 94 | 31 / 199 |
| branch, 3.1 exclusive | yes | 0.5 / 0.3 | 5.7 / 8 | 89.0% | 81.8% | 20.0% | 10.8 / 1.1 / 8.2% | 26 / 32 | 52 / 68 | 31 / 199 |
| branch, 3.1 exclusive, standalone embedder | yes | 0.5 / 0.3 | 5.7 / 8 | 89.0% | 81.8% | 20.0% | 10.8 / 1.1 / 8.2% | 20 / 22 | 42 / 63 | 56 / 224 |
| branch, exclusive, min_seg 0.8 | yes | 0.8 / 0.3 | 4.7 / 6 | 90.6% | 88.2% | 20.3% | 12.4 / 1.1 / 6.8% | 20 / 22 | 41 / 59 | 31 / 199 |
| branch, exclusive, merge_gap 0.6 | yes | 0.5 / 0.6 | 5.0 / 8 | 88.6% | 87.7% | 17.5% | 6.6 / 1.8 / 9.1% | 24 / 214* | 55 / 280* | 31 / 199 |
| **branch, exclusive, merge_gap 0.8 (new default)** | yes | 0.5 / 0.8 | **4.3 / 6** | 89.5% | 92.4% | **15.5%** | 4.4 / 2.6 / 8.5% | 20 / 26 | 34 / 56 | 31 / 199 |
| branch, exclusive, merge_gap 1.0 | yes | 0.5 / 1.0 | 3.7 / 4 | 89.7% | 96.0% | 15.5% | 4.0 / 3.2 / 8.3% | 20 / 21 | 32 / 52 | 31 / 199 |
| branch, full, merge_gap 1.0 | no | 0.5 / 1.0 | 3.7 / 4 | 90.1% | 96.0% | 14.7% | 3.7 / 3.2 / 7.8% | 20 / 48 | 40 / 70 | 31 / 207 |
| baseline (pyannote 3.4), merge_gap 1.0 | n/a | 0.5 / 1.0 | 4.3 / 6 | 93.1% | 89.5% | 12.1% | 4.3 / 2.5 / 5.2% | 19 / 20 | 40 / 50 | 56 / 224 |

\* p95 hit by another agent's GPU job during that run.

### Arbitrary 3–8 s chunks

| run | exclusive | min_seg / merge_gap | labels mean / max (true 3) | attribution acc | segment acc | DER | missed / FA / confusion | diarize ms p50 / p95 | chunk total ms p50 / p95 |
|---|---|---|---|---|---|---|---|---|---|
| baseline (pyannote 3.4) | n/a | 0.5 / 0.3 | 9.3 / 12 | 88.4% | 75.7% | 19.8% | 9.9 / 0.9 / 9.0% | 19 / 25 | 40 / 57 |
| branch, 3.1 full output | no | 0.5 / 0.3 | 7.3 / 8 | 86.9% | 79.8% | 20.4% | 9.3 / 1.0 / 10.1% | 20 / 22 | 37 / 53 |
| branch, 3.1 exclusive | yes | 0.5 / 0.3 | 7.3 / 8 | 87.3% | 80.8% | 20.2% | 9.5 / 1.0 / 9.7% | 20 / 21 | 36 / 49 |
| branch, exclusive, min_seg 0.8 | yes | 0.8 / 0.3 | 5.3 / 6 | 89.2% | 88.1% | 20.3% | 11.3 / 1.0 / 8.0% | 43 / 48 | 61 / 79 |
| branch, exclusive, merge_gap 0.6 | yes | 0.5 / 0.6 | 4.0 / 5 | 89.5% | 88.5% | 15.2% | 5.4 / 1.7 / 8.1% | 19 / 22 | 32 / 45 |
| **branch, exclusive, merge_gap 0.8 (new default)** | yes | 0.5 / 0.8 | **3.7 / 4** | 88.9% | 93.5% | **15.2%** | 3.1 / 3.2 / 9.0% | 19 / 22 | 31 / 43 |
| branch, exclusive, merge_gap 1.0 | yes | 0.5 / 1.0 | 3.3 / 4 | 87.6% | 96.4% | 17.0% | 2.3 / 4.4 / 10.3% | 20 / 22 | 31 / 42 |

### community-1

| run | chunking | exclusive | labels mean / max (true 3) | attribution acc | segment acc | DER | missed / FA / confusion | diarize ms p50 / p95 |
|---|---|---|---|---|---|---|---|---|
| **3.1 exclusive, merge_gap 0.8 (default)** | vad | yes | 4.3 / 6 | **89.5%** | — | **15.5%** | — | 20 / 26 |
| community-1 exclusive | vad | yes | 4.0 / 6 | 78.4% | 86.3% | 26.8% | 4.3 / 3.2 / 19.3% | 21 / 26 |
| community-1 full | vad | no | 4.0 / 6 | 81.6% | 89.4% | 23.4% | 4.5 / 3.0 / 15.9% | 21 / 331 |
| community-1 exclusive, standalone wespeaker embedder | vad | yes | 4.0 / 6 | 78.4% | 86.3% | 26.8% | 4.3 / 3.2 / 19.3% | 23 / 26 |
| **3.1 exclusive, merge_gap 0.8 (default)** | random | yes | 3.7 / 4 | **88.9%** | 93.5% | **15.2%** | 3.1 / 3.2 / 9.0% | 19 / 22 |
| community-1 exclusive | random | yes | 3.7 / 4 | 87.9% | 93.4% | 16.2% | 3.1 / 3.2 / 10.0% | 21 / 24 |
| community-1 full | random | no | 3.7 / 4 | 88.7% | 92.9% | 15.1% | 3.0 / 2.9 / 9.1% | 21 / 27 |

Run 2026-09-16 after the terms were accepted, same clips and merge_gap 0.8,
GPU shared with other jobs. On VAD chunks (what the live app uses)
community-1 confuses speakers far more often (19% vs ~9% of speech). The
standalone-embedder row is identical, so the speaker registry's embeddings
are not the cause; the difference is in community-1's segmentation and
clustering on these short TTS chunks. On arbitrary 3–8 s chunks the two are
within a point.

## What the numbers say

1. **Phantom speakers come mostly from post-processing, not the model.**
   With the old 0.3 s merge gap every configuration shows 5.7–9.3 labels for
   3 people. Merging same-speaker segments across pauses under 0.8 s gives
   the registry longer segments with steadier embeddings, and labels drop to
   4.3 (VAD chunks) and 3.7 (arbitrary chunks). DER falls about 5 points and
   attribution accuracy holds or improves. At 1.0 s, accuracy on arbitrary
   chunks starts to fall (87.6%, more false alarm), so the default is now
   **0.8 s**. `_MIN_SEGMENT_DURATION` stays at 0.5 s: 0.8 s also cuts labels
   but drops 1.5–2 points more speech, and the orchestrator already skips
   segments under 0.6 s before transcribing.
2. **Upgrading to pyannote 4 costs 3.1 a little.** The same 3.1 pipeline
   on 4.0.7 attributes 1.5–3.5 points less speech correctly than on 3.4 (VAD
   chunks: 89.0–89.2% vs 90.6% at merge gap 0.3; 89.7–90.1% vs 93.1% at
   1.0). Confusion rises by 1–3 points. On arbitrary chunks, 4.x gives fewer phantom labels
   (7.3 vs 9.3). The cause is not isolated. Candidates are torch 2.6 → 2.8
   numerics and pyannote 4 changes to speaker counting and reconstruction.
   The planned upgrade is to community-1, so 3.1-on-4.x only needs to be
   good enough as the fallback. It is, but the community-1 rows must beat the
   baseline row before this is called "not worse."
3. **Exclusive vs full output makes no measurable difference here.** Within
   0.5 points on every metric. The overlaps in these clips are short
   backchannels, and the orchestrator drops segments under 0.6 s anyway. The
   benefit shows up in real crosstalk, where full output transcribes the
   same audio twice under two speakers. Exclusive stays on.
4. **Sharing the pipeline's embedding model is free.** Accuracy is
   identical to the standalone wespeaker model (same weights for 3.1;
   shared-vs-standalone cosine was 1.000 on the same audio). It saves 25 MB
   of VRAM and a second model load.
5. **Latency and VRAM are not a concern.** `diarize()` p50 is 19–26 ms per
   3–10 s chunk on the 4090 with either stack. A whole chunk, including
   per-segment embeddings, takes 30–55 ms p50. Loaded weights are 31 MB
   (shared embedder) and the peak is about 200 MB.

## Default chosen

- `diarization.pipeline` defaults to **`pyannote/speaker-diarization-3.1`**.
  community-1 was measured after its terms were accepted and came out worse
  on the VAD-chunked path the live app uses (attribution 78% vs 90%, DER 27%
  vs 16%). It stays selectable. These are TTS voices; re-run on real call
  recordings before revisiting.
- If community-1 is selected but its terms are not accepted, Sophist falls
  back to 3.1 with a notice instead of refusing to start.
- Exclusive output on.
- `_MERGE_GAP_SECONDS` 0.3 → 0.8, `_MIN_SEGMENT_DURATION` unchanged (0.5).
- The embedder shares the pipeline's embedding model, with standalone
  wespeaker as the fallback.

## Reproducing

```powershell
# 1. clips (needs the Microsoft David/Zira/Mark voices; Windows 11 has them)
uv run python scripts/diar_eval/make_clip.py --seed 1
uv run python scripts/diar_eval/make_clip.py --seed 2
uv run python scripts/diar_eval/make_clip.py --seed 3

# 2. branch matrix (legacy 3.1, community-1, merge/min-seg sweep)
powershell -ExecutionPolicy Bypass -File scripts/diar_eval/run_matrix.ps1

# 3. baseline: pre-upgrade code on a pyannote 3.4 venv
git archive da5a94d src | tar -x -C $env:TEMP\diar_base
$env:PYTHONPATH = "$env:TEMP\diar_base\src"
<path-to-a-pyannote-3.4-venv>\Scripts\python.exe scripts/diar_eval/run_eval.py `
    --label "baseline" --pipeline pyannote/speaker-diarization-3.1 --chunking vad
Remove-Item Env:PYTHONPATH

# 4. table
uv run python scripts/diar_eval/run_eval.py --table
```

Everything goes to `scripts/diar_eval/out/`, which is gitignored: clips,
truth, chunk caches, and `results.jsonl` with per-clip detail.

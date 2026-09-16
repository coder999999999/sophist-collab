"""Streaming Sortformer via the NeMo toolkit, fed in real-time-sized pushes.

Run in a throwaway venv (NOT the project env):
  uv venv --python 3.11 .venv
  uv pip install --python .venv/Scripts/python.exe torch torchaudio --index-url https://download.pytorch.org/whl/cu126
  uv pip install --python .venv/Scripts/python.exe "nemo_toolkit[asr]"
  .venv/Scripts/python.exe scripts/sortformer_spike/bench_nemo.py [--push-ms 80]
"""

from __future__ import annotations

import argparse
import json
import time
import wave
from pathlib import Path

T_IMPORT0 = time.perf_counter()
import numpy as np  # noqa: E402
import torch  # noqa: E402
from nemo.collections.asr.models import SortformerEncLabelModel  # noqa: E402

T_IMPORT = time.perf_counter() - T_IMPORT0

from metrics import load_truth, score  # noqa: E402

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"

# Model-card latency presets, in 80 ms diar frames.
MODES = {
    "ultra_low": dict(chunk_len=3, right_context=1, fifo_len=188, update_period=144, spkcache_len=188),   # 0.32 s
    "low": dict(chunk_len=6, right_context=7, fifo_len=188, update_period=144, spkcache_len=188),         # 1.04 s
    "high": dict(chunk_len=124, right_context=1, fifo_len=124, update_period=124, spkcache_len=188),      # 10 s
}

HOP = 160       # mel hop (10 ms)
SUB = 8         # encoder subsampling -> 80 ms diar frames
MARGIN = 16     # extra mel frames of audio on each side so edge effects never touch used frames


class NemoSortformerStream:
    """Incremental driver around SortformerEncLabelModel.forward_streaming_step."""

    def __init__(self, model: SortformerEncLabelModel, *, chunk_len: int, right_context: int,
                 fifo_len: int, update_period: int, spkcache_len: int, left_context: int = 1) -> None:
        self.m = model
        sm = model.sortformer_modules
        sm.chunk_len = chunk_len
        sm.chunk_right_context = right_context
        sm.chunk_left_context = left_context
        sm.fifo_len = fifo_len
        sm.spkcache_update_period = update_period
        sm.spkcache_len = spkcache_len
        sm._check_streaming_parameters()
        self.sm = sm
        self.state = sm.init_streaming_state(batch_size=1, async_streaming=model.async_streaming, device=model.device)
        self.preds = torch.zeros((1, 0, sm.n_spk), device=model.device)
        self.audio = np.zeros(0, dtype=np.float32)
        self.base_sample = 0      # absolute sample index of self.audio[0]
        self.stt_feat = 0         # next mel frame to diarize
        self.step_times: list[float] = []

    def _available_samples(self) -> int:
        return self.base_sample + len(self.audio)

    @torch.inference_mode()
    def push(self, samples: np.ndarray) -> int:
        """Append audio; run as many streaming steps as it allows. Returns new diar frames."""
        self.audio = np.concatenate([self.audio, samples.astype(np.float32)])
        before = self.preds.shape[1]
        sm = self.sm
        while True:
            end = self.stt_feat + sm.chunk_len * SUB
            rc = sm.chunk_right_context * SUB
            if self._available_samples() < (end + rc + 4) * HOP:
                break
            lc = min(sm.chunk_left_context * SUB, self.stt_feat)
            f0 = max(0, self.stt_feat - lc - MARGIN)
            s0 = f0 * HOP
            s1 = (end + rc + MARGIN) * HOP
            seg = self.audio[s0 - self.base_sample: s1 - self.base_sample]
            t0 = time.perf_counter()
            x = torch.from_numpy(seg).to(self.m.device)[None, :]
            feats, _ = self.m.preprocessor(input_signal=x, length=torch.tensor([x.shape[1]], device=self.m.device))
            a = self.stt_feat - lc - f0
            chunk = feats[:, :, a: a + lc + (end - self.stt_feat) + rc].transpose(1, 2)
            lengths = torch.tensor([chunk.shape[1]], device=self.m.device)
            self.state, self.preds = self.m.forward_streaming_step(
                processed_signal=chunk, processed_signal_length=lengths, streaming_state=self.state,
                total_preds=self.preds, left_offset=lc, right_offset=rc)
            torch.cuda.synchronize()
            self.step_times.append(time.perf_counter() - t0)
            self.stt_feat = end
            # drop audio we will never need again (keep left context + margin)
            keep_from = max(0, (self.stt_feat - sm.chunk_left_context * SUB - MARGIN) * HOP)
            if keep_from > self.base_sample:
                self.audio = self.audio[keep_from - self.base_sample:]
                self.base_sample = keep_from
        return self.preds.shape[1] - before


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--push-ms", type=int, default=80)
    ap.add_argument("--clip", default="clip", help="clip or clip_hard")
    ap.add_argument("--model", default="nvidia/diar_streaming_sortformer_4spk-v2")
    ap.add_argument("--modes", default="ultra_low,low,high")
    args = ap.parse_args()

    audio = read_wav(OUT / f"{args.clip}.wav")
    audio = np.concatenate([audio, np.zeros(16000 * 12, dtype=np.float32)])  # flush tail
    truth = load_truth(OUT / "clip.truth.json")
    n_clip_frames = int(len(read_wav(OUT / f"{args.clip}.wav")) / 16000 / 0.08)

    torch.cuda.reset_peak_memory_stats()
    t0 = time.perf_counter()
    model = SortformerEncLabelModel.from_pretrained(args.model, map_location="cuda")
    model.eval()
    t_load = time.perf_counter() - t0
    weights_mb = torch.cuda.memory_allocated() / 2**20

    results = {"import_s": round(T_IMPORT, 2), "load_s": round(t_load, 2), "weights_vram_mb": round(weights_mb),
               "push_ms": args.push_ms, "modes": {}}
    push = int(16000 * args.push_ms / 1000)
    tag = args.model.split("/")[-1]
    for mode in args.modes.split(","):
        torch.cuda.reset_peak_memory_stats()
        s = NemoSortformerStream(model, **MODES[mode])
        emit_lag = []  # stream-time lag between a frame's audio ending and its label being emitted
        for i in range(0, len(audio), push):
            new = s.push(audio[i:i + push])
            if new:
                audio_t = (i + push) / 16000
                last_frame_end = s.preds.shape[1] * 0.08
                emit_lag.append(audio_t - last_frame_end + s.step_times[-1])
        probs = s.preds[0, :n_clip_frames].float().cpu().numpy()
        st = np.array(s.step_times)
        r = score(probs, truth)
        r.update({
            "algorithmic_latency_s": round((MODES[mode]["chunk_len"] + MODES[mode]["right_context"]) * 0.08, 2),
            "first_step_ms": round(st[0] * 1000, 1),
            "step_ms_median": round(float(np.median(st[1:])) * 1000, 1),
            "step_ms_p95": round(float(np.percentile(st[1:], 95)) * 1000, 1),
            "steps": len(st),
            "rtf": round(float(st.sum()) / (len(audio) / 16000), 4),
            "emit_lag_s_median": round(float(np.median(emit_lag)), 3),
            "emit_lag_s_max": round(float(np.max(emit_lag)), 3),
            "peak_vram_alloc_mb": round(torch.cuda.max_memory_allocated() / 2**20),
            "peak_vram_reserved_mb": round(torch.cuda.max_memory_reserved() / 2**20),
        })
        np.save(OUT / f"nemo_{tag}_{args.clip}_{mode}_probs.npy", probs)
        results["modes"][mode] = r
        print(mode, json.dumps({k: v for k, v in r.items() if k != "misattributed"}), r["misattributed"])
    (OUT / f"nemo_{tag}_{args.clip}_push{args.push_ms}.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in results.items() if k != "modes"}))


if __name__ == "__main__":
    main()

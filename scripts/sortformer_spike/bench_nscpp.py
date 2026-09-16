"""Streaming Sortformer via NeMo-Speech.cpp's C ABI (ctypes), fed in real-time-sized pushes.

No torch, no NeMo. Needs:
  * the official Windows CUDA release unzipped somewhere:
    https://github.com/NVIDIA/NeMo-Speech.cpp/releases/download/v0.1.0/nemo-speech-0.1.0-windows-x86_64-cuda.zip
    (check against the adjacent .sha256)
  * the GGUF: nvidia/diar_streaming_sortformer_4spk-v2 / diar_streaming_sortformer_4spk-v2.q8_0.gguf
  * numpy

  python scripts/sortformer_spike/bench_nscpp.py --bin <unzipped>/bin --gguf <path.gguf>
"""

from __future__ import annotations

import argparse
import ctypes as C
import json
import os
import subprocess
import time
import wave
from pathlib import Path

import numpy as np
from metrics import load_truth, score

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"

# (chunk, right_context, fifo, update_period, spkcache) in 80 ms frames, from the model card.
MODES = {
    "ultra_low": (3, 1, 188, 144, 188),
    "low": (6, 7, 188, 144, 188),
    "high": (124, 1, 124, 124, 188),
}


class ModelConfig(C.Structure):
    _fields_ = [
        ("size", C.c_size_t), ("model_path", C.c_char_p), ("gpu", C.c_int32), ("preset", C.c_char_p),
        ("chunk_frames", C.c_int32), ("right_context_frames", C.c_int32), ("left_context_frames", C.c_int32),
        ("fifo_frames", C.c_int32), ("spkcache_frames", C.c_int32), ("update_period_frames", C.c_int32),
    ]


def load_lib(bin_dir: Path) -> C.CDLL:
    os.add_dll_directory(str(bin_dir))
    lib = C.CDLL(str(bin_dir / "nemo_speech_asr_c.dll"))
    vp = C.c_void_p
    lib.nemo_speech_asr_last_error.restype = C.c_char_p
    lib.nemo_speech_asr_version.restype = C.c_char_p
    lib.nemo_speech_diar_create.argtypes = [C.POINTER(ModelConfig), C.POINTER(vp)]
    lib.nemo_speech_diar_destroy.argtypes = [vp]
    lib.nemo_speech_diar_num_speakers.argtypes = [vp]
    lib.nemo_speech_diar_stream_open.argtypes = [vp, C.POINTER(vp)]
    lib.nemo_speech_diar_stream_push_f32.argtypes = [vp, C.POINTER(C.c_float), C.c_size_t, C.c_int32]
    lib.nemo_speech_diar_stream_finish.argtypes = [vp]
    lib.nemo_speech_diar_stream_close.argtypes = [vp]
    lib.nemo_speech_diar_frame_count.argtypes = [vp]
    lib.nemo_speech_diar_frame_count.restype = C.c_int64
    lib.nemo_speech_diar_frame_probs_start.argtypes = [vp]
    lib.nemo_speech_diar_frame_probs_start.restype = C.c_int64
    lib.nemo_speech_diar_frame_probs.argtypes = [vp, C.POINTER(C.c_float), C.c_size_t]
    return lib


def check(lib: C.CDLL, status: int) -> None:
    if status != 0:
        raise RuntimeError(f"nemo-speech status {status}: {lib.nemo_speech_asr_last_error().decode()}")


def gpu_used_mb() -> int:
    out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                         capture_output=True, text=True, check=True).stdout
    return int(out.strip().splitlines()[0])


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", required=True, type=Path)
    ap.add_argument("--gguf", required=True, type=Path)
    ap.add_argument("--push-ms", type=int, default=80)
    ap.add_argument("--clip", default="clip", help="clip or clip_hard")
    ap.add_argument("--modes", default="ultra_low,low,high")
    args = ap.parse_args()

    clip = read_wav(OUT / f"{args.clip}.wav")
    n_clip_frames = int(len(clip) / 16000 / 0.08)
    audio = np.concatenate([clip, np.zeros(16000 * 12, dtype=np.float32)])
    truth = load_truth(OUT / "clip.truth.json")
    push = int(16000 * args.push_ms / 1000)

    vram0 = gpu_used_mb()
    t0 = time.perf_counter()
    lib = load_lib(args.bin)
    t_dll = time.perf_counter() - t0
    results: dict = {"version": lib.nemo_speech_asr_version().decode(), "dll_load_s": round(t_dll, 2),
                     "push_ms": args.push_ms, "modes": {}}

    for mode in args.modes.split(","):
        chunk, rc, fifo, upd, cache = MODES[mode]
        cfg = ModelConfig(C.sizeof(ModelConfig), str(args.gguf).encode(), 0, b"streaming",
                          chunk, rc, -1, fifo, cache, upd)
        model = C.c_void_p()
        t0 = time.perf_counter()
        check(lib, lib.nemo_speech_diar_create(C.byref(cfg), C.byref(model)))
        t_create = time.perf_counter() - t0
        n_spk = lib.nemo_speech_diar_num_speakers(model)
        stream = C.c_void_p()
        check(lib, lib.nemo_speech_diar_stream_open(model, C.byref(stream)))

        step_times, emit_lag, vram_peak = [], [], 0
        prev_frames = 0
        for i in range(0, len(audio), push):
            buf = np.ascontiguousarray(audio[i:i + push])
            t = time.perf_counter()
            check(lib, lib.nemo_speech_diar_stream_push_f32(
                stream, buf.ctypes.data_as(C.POINTER(C.c_float)), len(buf), 16000))
            dt = time.perf_counter() - t
            frames = lib.nemo_speech_diar_frame_count(stream)
            if frames > prev_frames:
                step_times.append(dt)
                emit_lag.append((i + push) / 16000 - frames * 0.08 + dt)
                prev_frames = frames
            if i % (push * 250) == 0:
                vram_peak = max(vram_peak, gpu_used_mb())
        start = lib.nemo_speech_diar_frame_probs_start(stream)
        n = prev_frames - start
        probs = np.zeros(n * n_spk, dtype=np.float32)
        check(lib, lib.nemo_speech_diar_frame_probs(stream, probs.ctypes.data_as(C.POINTER(C.c_float)), probs.size))
        probs = probs.reshape(n, n_spk)[:n_clip_frames]
        lib.nemo_speech_diar_stream_close(stream)
        lib.nemo_speech_diar_destroy(model)

        st = np.array(step_times)
        r = score(probs, truth)
        r.update({
            "create_s": round(t_create, 2),
            "algorithmic_latency_s": round((chunk + rc) * 0.08, 2),
            "first_step_ms": round(st[0] * 1000, 1),
            "step_ms_median": round(float(np.median(st[1:])) * 1000, 1),
            "step_ms_p95": round(float(np.percentile(st[1:], 95)) * 1000, 1),
            "steps": len(st),
            "rtf": round(float(st.sum()) / (len(audio) / 16000), 4),
            "emit_lag_s_median": round(float(np.median(emit_lag)), 3),
            "emit_lag_s_max": round(float(np.max(emit_lag)), 3),
            "vram_delta_mb_nvidia_smi": vram_peak - vram0,
        })
        np.save(OUT / f"nscpp_{args.clip}_{mode}_probs.npy", probs)
        results["modes"][mode] = r
        print(mode, json.dumps({k: v for k, v in r.items() if k != "misattributed"}), r["misattributed"])
    (OUT / f"nscpp_{args.clip}_push{args.push_ms}.json").write_text(json.dumps(results, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()

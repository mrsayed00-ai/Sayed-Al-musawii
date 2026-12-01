#!/usr/bin/env python3
"""Find where a second camera's recording sits inside a reference recording, by audio.

Prints JSON: offset_s (reference time at which `other` starts), drift (seconds of
reference per second of other - 1), and a confidence score.

    python sync_audio.py --ref a023.wav --other c0386.mp4 > sync.json
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys

import numpy as np
from scipy import signal

SR = 8000
ENV_HZ = 100


def load(path: str, start: float | None = None, dur: float | None = None) -> np.ndarray:
    cmd = ["ffmpeg", "-v", "error", "-nostdin"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", path]
    if dur is not None:
        cmd += ["-t", f"{dur:.3f}"]
    cmd += ["-map", "0:a:0", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]
    raw = subprocess.run(cmd, check=True, capture_output=True).stdout
    return np.frombuffer(raw, dtype=np.float32).astype(np.float64)


def bandpass(x: np.ndarray) -> np.ndarray:
    sos = signal.butter(4, [250, 3400], btype="band", fs=SR, output="sos")
    return signal.sosfiltfilt(sos, x)


def envelope(x: np.ndarray) -> np.ndarray:
    hop = SR // ENV_HZ
    n = len(x) // hop
    frames = x[: n * hop].reshape(n, hop)
    e = np.log(1e-6 + np.sqrt((frames ** 2).mean(axis=1)))
    # remove slow loudness changes so onsets/syllables dominate
    e = e - signal.savgol_filter(e, 101, 1) if n > 101 else e - e.mean()
    return (e - e.mean()) / (e.std() + 1e-9)


def xcorr_lag(ref: np.ndarray, sub: np.ndarray) -> tuple[int, float, float]:
    """Lag (in samples) of `sub` inside `ref`, normalised peak, peak/second-peak ratio."""
    c = signal.fftconvolve(ref, sub[::-1], mode="valid")
    # normalise by local energy of ref windows
    win = np.ones(len(sub))
    local = np.sqrt(np.maximum(signal.fftconvolve(ref ** 2, win, mode="valid"), 1e-9))
    c = c / (local * np.linalg.norm(sub) + 1e-9)
    i = int(np.argmax(c))
    peak = float(c[i])
    guard = max(50, len(sub) // 20)
    masked = c.copy()
    masked[max(0, i - guard): i + guard] = -np.inf
    second = float(np.max(masked)) if np.isfinite(masked).any() else 0.0
    return i, peak, peak / max(second, 1e-9)


def refine(ref_path: str, other_path: str, other_t: float, coarse_offset: float, span: float = 20.0,
           search: float = 0.25) -> tuple[float, float]:
    """Sample-accurate offset using a `span`-second slice of other starting at other_t."""
    sub = bandpass(load(other_path, other_t, span))
    ref_start = coarse_offset + other_t - search
    ref = bandpass(load(ref_path, max(0.0, ref_start), span + 2 * search))
    lag, peak, _ = xcorr_lag(ref, sub)
    return max(0.0, ref_start) + lag / SR - other_t, peak


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ref", required=True)
    ap.add_argument("--other", required=True)
    a = ap.parse_args()

    print("loading audio...", file=sys.stderr)
    ref = load(a.ref)
    oth = load(a.other)
    er, eo = envelope(bandpass(ref)), envelope(bandpass(oth))
    lag, peak, ratio = xcorr_lag(er, eo)
    coarse = lag / ENV_HZ
    print(f"coarse offset {coarse:.2f}s peak={peak:.3f} ratio={ratio:.2f}", file=sys.stderr)

    dur_o = len(oth) / SR
    points = []
    for frac in (0.1, 0.5, 0.9):
        t = frac * (dur_o - 25)
        off, pk = refine(a.ref, a.other, t, coarse)
        points.append((t, off, pk))
        print(f"  at other t={t:7.1f}s offset={off:.4f}s peak={pk:.3f}", file=sys.stderr)
    ts = np.array([p[0] for p in points])
    offs = np.array([p[1] for p in points])
    drift = float(np.polyfit(ts, offs, 1)[0]) if len(ts) > 1 else 0.0
    result = {
        "offset_s": float(offs[0] - drift * ts[0]),
        "drift": drift,
        "coarse_offset_s": coarse,
        "coarse_peak": peak,
        "coarse_peak_ratio": ratio,
        "refine_points": [{"other_t": float(t), "offset_s": float(o), "peak": float(p)} for t, o, p in points],
        "ref_duration_s": len(ref) / SR,
        "other_duration_s": dur_o,
    }
    json.dump(result, sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()

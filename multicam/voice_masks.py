#!/usr/bin/env python3
"""Split a recording's speech into low-pitched and high-pitched voice time masks.

Useful when the people on stage and the people asking from the floor have
clearly different voice pitch (e.g. a panel of women, questions from men): the
masks tell the audience-camera planner when the floor is talking (--speech-mask)
and when the stage is talking (--baseline-mask).

Writes <prefix>_low.npz and <prefix>_high.npz, each with arrays t (s) and v (0/1).

    python voice_masks.py c0386.mp4 -o c0386_voice --split-hz 160
"""
from __future__ import annotations

import argparse
import subprocess

import numpy as np

SR = 8000


def f0_track(path):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-map", "0:a:0", "-ac", "1", "-ar",
                          str(SR), "-f", "f32le", "-"], capture_output=True, check=True).stdout
    x = np.frombuffer(raw, np.float32).astype(np.float64)
    fr, hop = int(0.04 * SR), int(0.02 * SR)
    n = (len(x) - fr) // hop
    f0 = np.full(n, np.nan)
    lo, hi = int(SR / 400), int(SR / 70)
    for i in range(n):
        s = x[i * hop: i * hop + fr]
        s = s - s.mean()
        e = np.dot(s, s)
        if e < 1e-6 * fr:
            continue
        ac = np.correlate(s, s, "full")[fr - 1:]
        k = lo + int(np.argmax(ac[lo:hi]))
        if ac[k] / ac[0] > 0.45:
            f0[i] = SR / k
    return f0, 0.02


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("audio")
    ap.add_argument("-o", "--prefix", required=True)
    ap.add_argument("--split-hz", type=float, default=160.0)
    ap.add_argument("--window", type=float, default=2.0, help="seconds per decision window")
    ap.add_argument("--min-voiced", type=float, default=0.12, help="voiced fraction to count as speech")
    ap.add_argument("--share", type=float, default=0.6, help="share of one pitch group to label the window")
    a = ap.parse_args()

    f0, dt = f0_track(a.audio)
    w = int(a.window / dt)
    hop = int(0.5 / dt)
    ts, low, high = [], [], []
    for i in range(0, len(f0) - w, hop):
        seg = f0[i:i + w]
        v = seg[~np.isnan(seg)]
        ts.append((i + w / 2) * dt)
        if len(v) < a.min_voiced * w:
            low.append(0)
            high.append(0)
            continue
        share_low = np.mean(v < a.split_hz)
        low.append(int(share_low >= a.share))
        high.append(int(1 - share_low >= a.share))
    t = np.array(ts)
    for name, v in (("low", low), ("high", high)):
        v = np.array(v)
        # close gaps up to 2 s so a question or answer stays one stretch
        idx = np.flatnonzero(v)
        for p, q in zip(idx[:-1], idx[1:]):
            if 1 < q - p <= 4:
                v[p:q] = 1
        np.savez(f"{a.prefix}_{name}.npz", t=t, v=v)
        print(f"{name}: {v.mean() * 100:.0f}% of the time")


if __name__ == "__main__":
    main()

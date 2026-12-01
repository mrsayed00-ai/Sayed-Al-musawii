#!/usr/bin/env python3
"""Derive "the floor is talking" / "the stage is talking" masks for the audience
camera from the stage camera's plan.

When there is speech but nobody on stage shows a talking cue (handheld mic up,
mouth moving), the voice is coming from the floor. That works whoever asks the
question, unlike splitting by voice pitch. Output masks are in the audience
camera's time base (master time - offset) and feed plan_camera.py:

    --speech-mask <prefix>_floor.npz   (audience may be talking)
    --baseline-mask <prefix>_stage.npz (audience should be quiet: per-seat baseline)

and <prefix>_stage_own.npz, the stage-talk mask in the stage camera's time (its --speech-mask).

    python floor_masks.py cam_stage.npz --offset 10.073 -o floor
"""
from __future__ import annotations

import argparse

import numpy as np


def smooth_runs(v, close, drop):
    """Close gaps up to `close` samples, then drop runs shorter than `drop` samples."""
    v = v.copy()
    idx = np.flatnonzero(v)
    for p, q in zip(idx[:-1], idx[1:]):
        if 1 < q - p <= close:
            v[p:q] = True
    i, n = 0, len(v)
    while i < n:
        if not v[i]:
            i += 1
            continue
        j = i
        while j < n and v[j]:
            j += 1
        if j - i < drop:
            v[i:j] = False
        i = j
    return v


def runs_of(v):
    i = np.flatnonzero(np.diff(np.r_[0, v.astype(np.int8), 0]))
    return list(zip(i[::2], i[1::2]))


def drop_isolated(v, long_len, near):
    """Drop runs shorter than `long_len` samples that are more than `near` samples away from
    any run at least that long: a lone blip at a hand-off on stage, not a question."""
    v = v.copy()
    runs = runs_of(v)
    anchors = [(p, q) for p, q in runs if q - p >= long_len]
    for p, q in runs:
        if q - p >= long_len:
            continue
        if not any(p - near <= aq and q + near >= ap for ap, aq in anchors):
            v[p:q] = False
    return v


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage_plan", help=".npz from plan_camera.py for the stage camera")
    ap.add_argument("--offset", type=float, required=True, help="stage time at which the audience camera starts")
    ap.add_argument("--quiet", type=float, default=0.45, help="stage talk score below which the stage is quiet")
    ap.add_argument("--talk", type=float, default=0.6, help="stage talk score above which the stage is talking")
    ap.add_argument("--close", type=float, default=2.0, help="seconds of gap to close inside a run")
    ap.add_argument("--min-run", type=float, default=2.0, help="shortest floor run kept (s)")
    ap.add_argument("--isolated", type=float, default=5.0,
                    help="floor runs shorter than this (s) are kept only near a longer one")
    ap.add_argument("--near", type=float, default=4.0, help="how near (s), for --isolated")
    ap.add_argument("-o", "--prefix", required=True)
    a = ap.parse_args()

    A = np.load(a.stage_plan)
    t, score, speech = A["sample_t"], A["best_score"], A["speech"].astype(bool)
    dt = float(t[1] - t[0])
    quiet = (score < a.quiet) | (A["subject"] < 0) & (score < a.talk)
    floor = smooth_runs(speech & quiet, int(a.close / dt), int(a.min_run / dt))
    floor = drop_isolated(floor, int(a.isolated / dt), int(a.near / dt))
    stage = speech & (score >= a.talk) & ~floor
    tb = t - a.offset
    for name, v in (("floor", floor), ("stage", stage)):
        np.savez(f"{a.prefix}_{name}.npz", t=tb, v=v.astype(np.uint8))
        print(f"{name}: {v.mean() * 100:.0f}% of the stage plan's time")
    # the same stage-talk mask in the stage camera's own time: re-plan the stage with
    # --speech-mask so it holds the wide/two-shot while the floor talks
    np.savez(f"{a.prefix}_stage_own.npz", t=t, v=stage.astype(np.uint8))


if __name__ == "__main__":
    main()

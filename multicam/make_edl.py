#!/usr/bin/env python3
"""Decide, moment by moment, which camera to show in a two-camera event edit.

Camera A is the stage (speakers), camera B the audience. Rules:
  * B when someone in the audience is talking into a mic (B planner has a single
    subject) while nobody on stage is clearly talking: the B virtual camera then
    follows that audience member;
  * B also whenever --floor-mask (floor_masks.py) says the floor is talking, even if
    the B planner could not single out the talker (B then holds its wide);
  * short B audience cutaways during long A stretches, placed at pauses, and short
    A reaction shots (the stage listening) during long B stretches;
  * no shot shorter than --min-shot; cuts land on the frame grid.

Times in the EDL are master (camera A) seconds. B time = master - offset.

    python make_edl.py --a-plan cam_a023.npz --b-plan cam_c0386.npz --offset 2710.4 -o edl.json
"""
from __future__ import annotations

import argparse
import json

import numpy as np

STEP = 0.25


def runs(mask):
    out, start = [], None
    for i, v in enumerate(mask):
        if v and start is None:
            start = i
        elif not v and start is not None:
            out.append((start, i))
            start = None
    if start is not None:
        out.append((start, len(mask)))
    return out


def close_gaps(mask, n):
    m = mask.copy()
    r = runs(m)
    for (a0, a1), (b0, b1) in zip(r[:-1], r[1:]):
        if b0 - a1 <= n:
            m[a1:b0] = True
    return m


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--a-plan", required=True)
    ap.add_argument("--b-plan", required=True)
    ap.add_argument("--offset", type=float, required=True, help="camera A time at which camera B starts")
    ap.add_argument("--start", type=float, help="master start (default: start of B overlap)")
    ap.add_argument("--end", type=float, help="master end (default: end of B overlap)")
    ap.add_argument("--fps", type=float, default=25.0)
    ap.add_argument("--stage-quiet", type=float, default=0.45, help="stage talk score below which stage is 'quiet'")
    ap.add_argument("--audience-min", type=float, default=2.0, help="min audience-speaker run to cut to B")
    ap.add_argument("--lead-in", type=float, default=0.4)
    ap.add_argument("--tail", type=float, default=0.6)
    ap.add_argument("--cutaway-every", type=float, default=55.0, help="0 disables audience cutaways")
    ap.add_argument("--cutaway-len", type=float, default=3.5)
    ap.add_argument("--min-shot", type=float, default=2.5)
    ap.add_argument("--floor-mask", help=".npz (t in camera B time, v) from floor_masks.py: the floor is talking")
    ap.add_argument("--reaction-every", type=float, default=0.0,
                    help="stage reaction shot every N s of a long audience shot (0 disables)")
    ap.add_argument("--reaction-len", type=float, default=3.5)
    ap.add_argument("-o", "--output", required=True)
    a = ap.parse_args()

    A, B = np.load(a.a_plan), np.load(a.b_plan)
    b_t0, b_t1 = float(B["sample_t"][0]), float(B["sample_t"][-1])
    start = a.start if a.start is not None else max(float(A["sample_t"][0]), a.offset + b_t0)
    end = a.end if a.end is not None else min(float(A["sample_t"][-1]), a.offset + b_t1)
    grid = np.arange(start, end, STEP)
    n = len(grid)

    def at(plan, key, times):
        idx = np.clip(np.searchsorted(plan["sample_t"], times), 0, len(plan["sample_t"]) - 1)
        return plan[key][idx]

    a_subj = at(A, "subject", grid)
    a_talk = at(A, "best_score", grid)
    a_speech = at(A, "speech", grid).astype(bool)
    b_time = grid - a.offset
    b_ok = (b_time >= b_t0) & (b_time <= b_t1)
    b_subj = np.where(b_ok, at(B, "subject", np.clip(b_time, b_t0, b_t1)), -2)

    stage_quiet = (a_talk < a.stage_quiet) | (a_subj < 0)
    want_b = (b_subj >= 0) & stage_quiet & b_ok
    if a.floor_mask:
        fm = np.load(a.floor_mask)
        want_b |= (np.interp(b_time, fm["t"], fm["v"].astype(float), left=0, right=0) > 0.5) & b_ok
    want_b = close_gaps(want_b, int(1.5 / STEP))
    for r0, r1 in runs(want_b):
        if (r1 - r0) * STEP < a.audience_min:
            want_b[r0:r1] = False
    src = np.where(want_b, "B", "A").astype(object)
    reason = np.where(want_b, "audience speaker", "stage").astype(object)
    # lead-in / tail around audience-speaker shots
    for r0, r1 in runs(want_b):
        lo = max(0, r0 - int(a.lead_in / STEP))
        hi = min(n, r1 + int(a.tail / STEP))
        src[lo:hi] = "B"
        reason[lo:hi] = "audience speaker"

    # audience cutaways inside long stage stretches, at pauses
    if a.cutaway_every > 0:
        for r0, r1 in runs(src == "A"):
            length = (r1 - r0) * STEP
            k = 1
            while (k * a.cutaway_every) < length - a.cutaway_every * 0.4:
                target = r0 + int(k * a.cutaway_every / STEP)
                win = int(6 / STEP)
                lo, hi = max(r0 + int(8 / STEP), target - win), min(r1 - int(8 / STEP), target + win)
                k += 1
                if hi <= lo:
                    continue
                pauses = [i for i in range(lo, hi) if not a_speech[i] and b_ok[i]]
                if not pauses:
                    continue
                p = min(pauses, key=lambda i: abs(i - target))
                q = min(r1, p + int(a.cutaway_len / STEP))
                if b_ok[p:q].all():
                    src[p:q] = "B"
                    reason[p:q] = "audience cutaway"

    # stage reaction shots (the panel listening) inside long audience shots: one covering the audience
    # camera's move from one talker to the next, others spread evenly within each talker's stretch
    if a.reaction_every > 0:
        for r0, r1 in runs(src == "B"):
            # talker-to-talker changes (a push-in from the wide needs no cover)
            cuts = [r0] + [i for i in range(r0 + 1, r1)
                           if b_subj[i] != b_subj[i - 1] and b_subj[i] >= 0 and b_subj[i - 1] >= 0] + [r1]
            points = []
            for c0, c1 in zip(cuts[:-1], cuts[1:]):
                if c0 > r0:
                    points.append(c0 - int(0.5 / STEP))
                m = int((c1 - c0) * STEP // a.reaction_every)
                points += [c0 + int(j * (c1 - c0) / (m + 1)) for j in range(1, m + 1)]
            for p in points:
                lo = max(p, r0 + int(6.0 / STEP))
                hi = min(r1 - int(6.0 / STEP), lo + int(a.reaction_len / STEP))
                if hi - lo >= int(a.min_shot / STEP):
                    src[lo:hi] = "A"
                    reason[lo:hi] = "stage reaction"

    # merge too-short shots into their neighbours
    changed = True
    while changed:
        changed = False
        shots = []
        i = 0
        while i < n:
            j = i
            while j < n and src[j] == src[i]:
                j += 1
            shots.append([i, j])
            i = j
        for k, (i, j) in enumerate(shots):
            if (j - i) * STEP < a.min_shot and len(shots) > 1:
                fill = src[shots[k - 1][0]] if k > 0 else src[shots[k + 1][0]]
                src[i:j] = fill
                reason[i:j] = reason[shots[k - 1][0]] if k > 0 else reason[shots[k + 1][0]]
                changed = True
                break

    edl = []
    i = 0
    while i < n:
        j = i
        while j < n and src[j] == src[i]:
            j += 1
        s0 = round(grid[i] * a.fps) / a.fps
        s1 = round((grid[j - 1] + STEP) * a.fps) / a.fps if j < n else round(end * a.fps) / a.fps
        edl.append(dict(src=str(src[i]), start=s0, end=s1, reason=str(reason[i])))
        i = j
    with open(a.output, "w") as f:
        json.dump(dict(offset=a.offset, fps=a.fps, start=edl[0]["start"], end=edl[-1]["end"], shots=edl), f,
                  indent=1)
    nb = sum(1 for e in edl if e["src"] == "B")
    tb = sum(e["end"] - e["start"] for e in edl if e["src"] == "B")
    print(f"{len(edl)} shots, {nb} on camera B ({tb:.0f}s of {end - start:.0f}s)")


if __name__ == "__main__":
    main()

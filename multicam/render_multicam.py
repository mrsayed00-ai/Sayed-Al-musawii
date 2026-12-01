#!/usr/bin/env python3
"""Render a two-camera edit from an EDL (make_edl.py), each camera graded and
virtually operated along its own camera path (plan_camera.py).

Master time is camera A's; camera B source time = master - offset (from the EDL).
The master audio (camera A's) runs continuously under all shots.

    python render_multicam.py --edl edl.json \
        --a-video a023_log.mkv --a-grade grade_a023.cube --a-camera cam_a023.npz \
        --b-video c0386.mp4 --b-grade "$(cat grade_c0386.txt)" --b-camera cam_c0386.npz \
        --audio a023.wav -o talk_multicam.mp4
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile

from render_follow import add_render_args, job_template, run_jobs


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--edl", required=True)
    for cam in ("a", "b"):
        ap.add_argument(f"--{cam}-video", required=True)
        ap.add_argument(f"--{cam}-grade")
        ap.add_argument(f"--{cam}-camera", required=True)
    ap.add_argument("--audio", required=True, help="master audio (camera A time base)")
    ap.add_argument("--start", type=float, help="render only from this master time")
    ap.add_argument("--end", type=float, help="render only up to this master time")
    ap.add_argument("-o", "--output", required=True)
    add_render_args(ap)
    a = ap.parse_args()

    edl = json.load(open(a.edl))
    offset, fps = edl["offset"], a.fps
    lo = a.start if a.start is not None else edl["start"]
    hi = a.end if a.end is not None else edl["end"]
    tmp = tempfile.mkdtemp(prefix="multicam_", dir=os.path.dirname(os.path.abspath(a.output)))
    per = int(a.chunk * fps)
    jobs = []
    f_lo, f_hi = int(round(lo * fps)), int(round(hi * fps))
    for shot in edl["shots"]:
        s0 = max(int(round(shot["start"] * fps)), f_lo)
        s1 = min(int(round(shot["end"] * fps)), f_hi)
        if s1 <= s0:
            continue
        cam = shot["src"].lower()
        shift = 0.0 if cam == "a" else offset
        for f0 in range(s0, s1, per):
            jobs.append(dict(job_template(a), video=getattr(a, f"{cam}_video"), grade=getattr(a, f"{cam}_grade"),
                             camera=getattr(a, f"{cam}_camera"), start=f0 / fps - shift,
                             frames=min(per, s1 - f0), out=os.path.join(tmp, f"c{len(jobs):05d}.mp4")))
    print(f"{len(jobs)} render jobs for {(f_hi - f_lo) / fps:.0f}s", file=sys.stderr)
    run_jobs(jobs, a.jobs, a.output, a.audio, f_lo / fps, (f_hi - f_lo) / fps)
    print(f"wrote {a.output}", file=sys.stderr)


if __name__ == "__main__":
    main()

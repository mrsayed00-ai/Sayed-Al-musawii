#!/usr/bin/env python3
"""Render a graded, virtually-operated 16:9 shot from a crop path.

ffmpeg decodes the source (through a 3D LUT or any ffmpeg grading filter) and
pipes RGB frames here; each frame is cropped with a sub-pixel affine warp (so
slow pans don't judder), upscaled, and piped to an x264 encoder. Long renders
are split into chunks rendered in parallel and joined without re-encoding.

    python render_follow.py --video a023_log.mkv --lut grade.cube --camera cam.npz \
        --start 230 --duration 190 --audio a023.wav -o preview.mp4
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor

import cv2
import numpy as np

OUT_W, OUT_H = 1920, 1080
INTERP = {"lanczos": cv2.INTER_LANCZOS4, "cubic": cv2.INTER_CUBIC, "linear": cv2.INTER_LINEAR}


def grade_filter(grade: str | None, lut_interp: str = "tetrahedral") -> str:
    vf = "scale=in_color_matrix=bt709:in_range=tv"
    if grade and grade.endswith(".cube"):
        vf += f",lut3d='{grade}':interp={lut_interp}"
    elif grade:  # any ffmpeg grading filter chain
        vf += "," + grade
    return vf + ",format=rgb24"


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height", "-of", "csv=p=0", path], capture_output=True, text=True,
                         check=True).stdout.strip().split(",")
    return int(out[0]), int(out[1])


def render_chunk(job: dict):
    """job keys: video, grade, camera, start (source s), frames, out, fps, crf, preset, sharpen,
    interp, lut_interp, threads."""
    cam = np.load(job["camera"])
    ct, rects = cam["t"], cam["rects"]
    src_w, src_h = probe(job["video"])
    fps, nframes = job["fps"], job["frames"]
    dec = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-threads", str(job["threads"]),
                            "-ss", f"{job['start']:.3f}", "-i", job["video"], "-map", "0:v:0",
                            "-vf", grade_filter(job["grade"], job["lut_interp"]), "-r", str(fps),
                            "-frames:v", str(nframes), "-f", "rawvideo", "-"], stdout=subprocess.PIPE)
    post = "scale=out_color_matrix=bt709:out_range=tv"
    if job["sharpen"] > 0:
        post = f"unsharp=5:5:{job['sharpen']}:5:5:0," + post
    enc = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
                            "-s", f"{OUT_W}x{OUT_H}", "-r", str(fps), "-i", "-", "-vf", post + ",format=yuv420p",
                            "-c:v", "libx264", "-preset", job["preset"], "-crf", str(job["crf"]),
                            "-threads", str(job["threads"]), "-colorspace", "bt709", "-color_primaries", "bt709",
                            "-color_trc", "bt709", "-color_range", "tv", job["out"]], stdin=subprocess.PIPE)
    n = src_w * src_h * 3
    k = 0
    last = None
    while k < nframes:
        buf = dec.stdout.read(n)
        if len(buf) < n:
            if last is None:
                break
            buf = last  # pad with the last frame if the source ran short
        last = buf
        frame = np.frombuffer(buf, np.uint8).reshape(src_h, src_w, 3)
        tt = job["start"] + k / fps
        i = int(np.clip(np.searchsorted(ct, tt), 0, len(ct) - 1))
        x, y, w, h = rects[i]
        s = OUT_W / w
        M = np.array([[s, 0, -x * s], [0, s, -y * s]], dtype=np.float64)
        img = cv2.warpAffine(frame, M, (OUT_W, OUT_H), flags=INTERP[job["interp"]],
                             borderMode=cv2.BORDER_REPLICATE)
        enc.stdin.write(img.tobytes())
        k += 1
    enc.stdin.close()
    enc.wait()
    dec.kill()
    dec.wait()
    return job["out"], k


def run_jobs(jobs, workers, out_path, audio=None, audio_start=0.0, audio_dur=None):
    with ProcessPoolExecutor(workers) as ex:
        for out, k in ex.map(render_chunk, jobs):
            print(f"rendered {os.path.basename(out)}: {k} frames", file=sys.stderr, flush=True)
    lst = os.path.join(os.path.dirname(jobs[0]["out"]), "list.txt")
    with open(lst, "w") as f:
        for j in jobs:
            f.write(f"file '{j['out']}'\n")
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "concat", "-safe", "0", "-i", lst]
    if audio:
        cmd += ["-ss", f"{audio_start:.3f}", "-t", f"{audio_dur:.3f}", "-i", audio, "-map", "0:v", "-map", "1:a",
                "-c:a", "aac", "-b:a", "192k", "-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]
    cmd += ["-c:v", "copy", "-movflags", "+faststart", out_path]
    subprocess.run(cmd, check=True)
    for j in jobs:
        os.remove(j["out"])
    os.remove(lst)
    os.rmdir(os.path.dirname(jobs[0]["out"]))


def add_render_args(ap):
    ap.add_argument("--fps", type=int, default=25)
    ap.add_argument("--crf", type=int, default=19)
    ap.add_argument("--preset", default="faster")
    ap.add_argument("--sharpen", type=float, default=0.35)
    ap.add_argument("--interp", choices=list(INTERP), default="cubic")
    ap.add_argument("--lut-interp", choices=["tetrahedral", "trilinear", "nearest"], default="tetrahedral")
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--chunk", type=float, default=90.0, help="max seconds per parallel chunk")


def job_template(a):
    return dict(fps=a.fps, crf=a.crf, preset=a.preset, sharpen=a.sharpen, interp=a.interp,
                lut_interp=a.lut_interp, threads=2)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--video", required=True)
    ap.add_argument("--camera", required=True, help=".npz from plan_camera.py")
    ap.add_argument("--lut", help="3D LUT (.cube) or an ffmpeg filter chain used as the grade")
    ap.add_argument("--audio", help="audio source (file); same time base as --video")
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--duration", type=float, required=True)
    ap.add_argument("-o", "--output", required=True)
    add_render_args(ap)
    a = ap.parse_args()

    tmp = tempfile.mkdtemp(prefix="render_", dir=os.path.dirname(os.path.abspath(a.output)))
    total = int(round(a.duration * a.fps))
    per = int(a.chunk * a.fps)
    jobs = []
    for f0 in range(0, total, per):
        jobs.append(dict(job_template(a), video=a.video, grade=a.lut, camera=a.camera,
                         start=a.start + f0 / a.fps, frames=min(per, total - f0),
                         out=os.path.join(tmp, f"c{len(jobs):04d}.mp4")))
    run_jobs(jobs, a.jobs, a.output, a.audio, a.start, total / a.fps)
    print(f"wrote {a.output}", file=sys.stderr)


if __name__ == "__main__":
    main()

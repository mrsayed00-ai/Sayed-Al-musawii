#!/usr/bin/env python3
"""Render a graded, virtually-operated 16:9 shot from a crop path.

ffmpeg decodes the source (optionally through a 3D LUT) and pipes RGB frames
here; each frame is cropped with a sub-pixel affine warp (so slow pans don't
judder), upscaled with Lanczos, and piped to an x264 encoder. Long renders are
split into chunks rendered in parallel and joined without re-encoding.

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


def render_chunk(job):
    (video, lut, cam_path, start, dur, out, fps, crf, preset, sharpen, src_w, src_h, threads) = job
    cam = np.load(cam_path)
    ct, rects = cam["t"], cam["rects"]
    vf = "scale=in_color_matrix=bt709:in_range=tv"
    if lut:
        vf += f",lut3d='{lut}':interp=tetrahedral"
    vf += ",format=rgb24"
    dec = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-threads", str(threads), "-ss", f"{start:.3f}",
                            "-i", video, "-t", f"{dur:.3f}", "-map", "0:v:0", "-vf", vf, "-r", str(fps),
                            "-f", "rawvideo", "-"], stdout=subprocess.PIPE)
    post = "scale=out_color_matrix=bt709:out_range=tv"
    if sharpen > 0:
        post = f"unsharp=5:5:{sharpen}:5:5:0," + post
    enc = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
                            "-s", f"{OUT_W}x{OUT_H}", "-r", str(fps), "-i", "-", "-vf", post + ",format=yuv420p",
                            "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-threads", str(threads),
                            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
                            "-color_range", "tv", "-movflags", "+faststart", out], stdin=subprocess.PIPE)
    n = src_w * src_h * 3
    k = 0
    while True:
        buf = dec.stdout.read(n)
        if len(buf) < n:
            break
        frame = np.frombuffer(buf, np.uint8).reshape(src_h, src_w, 3)
        tt = start + k / fps
        i = int(np.clip(np.searchsorted(ct, tt), 0, len(ct) - 1))
        x, y, w, h = rects[i]
        s = OUT_W / w
        M = np.array([[s, 0, -x * s], [0, s, -y * s]], dtype=np.float64)
        img = cv2.warpAffine(frame, M, (OUT_W, OUT_H), flags=cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REPLICATE)
        enc.stdin.write(img.tobytes())
        k += 1
    enc.stdin.close()
    enc.wait()
    dec.wait()
    return out, k


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height", "-of", "csv=p=0", path], capture_output=True, text=True,
                         check=True).stdout.strip().split(",")
    return int(out[0]), int(out[1])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--video", required=True)
    ap.add_argument("--camera", required=True, help=".npz from plan_camera.py")
    ap.add_argument("--lut")
    ap.add_argument("--audio", help="audio source (file); same time base as --video")
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--duration", type=float, required=True)
    ap.add_argument("--fps", type=int, default=25)
    ap.add_argument("--crf", type=int, default=18)
    ap.add_argument("--preset", default="medium")
    ap.add_argument("--sharpen", type=float, default=0.35)
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--chunk", type=float, default=120.0, help="seconds per parallel chunk")
    ap.add_argument("-o", "--output", required=True)
    a = ap.parse_args()

    src_w, src_h = probe(a.video)
    tmp = tempfile.mkdtemp(prefix="render_", dir=os.path.dirname(os.path.abspath(a.output)))
    jobs = []
    t = a.start
    while t < a.start + a.duration - 1e-6:
        d = min(a.chunk, a.start + a.duration - t)
        jobs.append((a.video, a.lut, a.camera, t, d, os.path.join(tmp, f"c{len(jobs):04d}.mp4"), a.fps, a.crf,
                     a.preset, a.sharpen, src_w, src_h, 2))
        t += d
    with ProcessPoolExecutor(a.jobs) as ex:
        for out, k in ex.map(render_chunk, jobs):
            print(f"rendered {os.path.basename(out)}: {k} frames", file=sys.stderr, flush=True)
    lst = os.path.join(tmp, "list.txt")
    with open(lst, "w") as f:
        for j in jobs:
            f.write(f"file '{j[5]}'\n")
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "concat", "-safe", "0", "-i", lst]
    if a.audio:
        cmd += ["-ss", f"{a.start:.3f}", "-t", f"{a.duration:.3f}", "-i", a.audio, "-map", "0:v", "-map", "1:a",
                "-c:a", "aac", "-b:a", "192k", "-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]
    cmd += ["-c:v", "copy", "-movflags", "+faststart", a.output]
    subprocess.run(cmd, check=True)
    for j in jobs:
        os.remove(j[5])
    os.remove(lst)
    os.rmdir(tmp)
    print(f"wrote {a.output}", file=sys.stderr)


if __name__ == "__main__":
    main()

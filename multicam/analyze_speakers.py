#!/usr/bin/env python3
"""Find the people in a shot and measure who is talking, frame by frame.

For each sampled frame (default 4 fps):
  * persons are detected (MediaPipe EfficientDet, every `--det-every` samples)
    and tracked by position, so each seat keeps a stable id;
  * each person gets MediaPipe pose landmarks (head, hands: a raised handheld mic
    is the strongest "talking" cue on a panel) and, from a head crop of the
    full-resolution frame, FaceLandmarker mouth openness (inner-lip gap / face
    height, plus the `jawOpen` blendshape).

Output is an .npz with per-sample arrays, consumed by plan_camera.py.

    python analyze_speakers.py a023_log.mkv --lut grade.cube --models models/ -o a023_speakers.npz
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

import mediapipe as mp
import numpy as np
from mediapipe.tasks.python import BaseOptions, vision



def frame_reader(path, fps, w, h, lut, start, dur):
    vf = f"fps={fps}"
    if lut:
        vf += f",lut3d='{lut}':interp=trilinear"
    vf += ",format=rgb24"
    cmd = ["ffmpeg", "-v", "error", "-nostdin"]
    if start:
        cmd += ["-ss", str(start)]
    cmd += ["-i", path]
    if dur:
        cmd += ["-t", str(dur)]
    cmd += ["-map", "0:v:0", "-vf", vf, "-f", "rawvideo", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=w * h * 3 * 4)
    n = w * h * 3
    i = 0
    while True:
        buf = p.stdout.read(n)
        if len(buf) < n:
            break
        yield (start or 0) + i / fps, np.frombuffer(buf, np.uint8).reshape(h, w, 3)
        i += 1
    p.wait()


def probe_size(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height", "-of", "csv=p=0", path],
                         capture_output=True, text=True, check=True).stdout.strip()
    w, h = out.split(",")[:2]
    return int(w), int(h)


class Tracker:
    """Keeps stable ids for (mostly seated) people by nearest centre."""

    def __init__(self, max_jump):
        self.tracks = {}  # id -> [cx, cy, w, h, last_seen_t]
        self.next_id = 0
        self.max_jump = max_jump

    def update(self, t, boxes):
        assigned = {}
        free = dict(self.tracks)
        # greedy by distance
        pairs = []
        for bi, (x0, y0, x1, y1) in enumerate(boxes):
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            for tid, (tx, ty, tw, th, ts) in free.items():
                pairs.append((np.hypot(cx - tx, cy - ty), bi, tid))
        pairs.sort()
        used_b, used_t = set(), set()
        for d, bi, tid in pairs:
            if bi in used_b or tid in used_t or d > self.max_jump:
                continue
            used_b.add(bi)
            used_t.add(tid)
            assigned[bi] = tid
        for bi, (x0, y0, x1, y1) in enumerate(boxes):
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            if bi not in assigned:
                assigned[bi] = self.next_id
                self.next_id += 1
            tid = assigned[bi]
            prev = self.tracks.get(tid)
            if prev is None:
                self.tracks[tid] = [cx, cy, x1 - x0, y1 - y0, t]
            else:  # light smoothing of the box
                a = 0.5
                self.tracks[tid] = [prev[0] * (1 - a) + cx * a, prev[1] * (1 - a) + cy * a,
                                    prev[2] * (1 - a) + (x1 - x0) * a, prev[3] * (1 - a) + (y1 - y0) * a, t]
        # forget tracks unseen for a long time
        for tid in [k for k, v in self.tracks.items() if t - v[4] > 20]:
            del self.tracks[tid]
        return {tid: boxes[bi] for bi, tid in assigned.items()}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("video")
    ap.add_argument("-o", "--output", required=True)
    ap.add_argument("--models", required=True, help="folder with efficientdet_lite2.tflite and face_landmarker.task")
    ap.add_argument("--lut", help="3D LUT to view the footage through (for log footage)")
    ap.add_argument("--fps", type=float, default=4.0)
    ap.add_argument("--det-every", type=int, default=2, help="run person detection every N samples")
    ap.add_argument("--det-width", type=int, default=960)
    ap.add_argument("--min-person-h", type=float, default=0.22, help="ignore persons shorter than this (frame fraction)")
    ap.add_argument("--max-persons", type=int, default=6)
    ap.add_argument("--tiles", default="1x1", help="detect on COLSxROWS overlapping tiles (small, seated "
                                                  "audience members), e.g. 3x2")
    ap.add_argument("--no-face", action="store_true", help="skip FaceLandmarker (faces too small, e.g. audience)")
    ap.add_argument("--start", type=float, default=0)
    ap.add_argument("--duration", type=float, default=0)
    a = ap.parse_args()

    W, H = probe_size(a.video)
    MAX_PERSONS = a.max_persons
    det = vision.ObjectDetector.create_from_options(vision.ObjectDetectorOptions(
        base_options=BaseOptions(model_asset_path=os.path.join(a.models, "efficientdet_lite2.tflite")),
        running_mode=vision.RunningMode.IMAGE, score_threshold=0.35, category_allowlist=["person"],
        max_results=25))
    cols, rows = (int(v) for v in a.tiles.lower().split("x"))
    face = vision.FaceLandmarker.create_from_options(vision.FaceLandmarkerOptions(
        base_options=BaseOptions(model_asset_path=os.path.join(a.models, "face_landmarker.task")),
        running_mode=vision.RunningMode.IMAGE, num_faces=1, output_face_blendshapes=True,
        min_face_detection_confidence=0.3, min_face_presence_confidence=0.3))

    import cv2  # noqa: E402  (after mediapipe to avoid duplicate-lib warnings)

    pose = vision.PoseLandmarker.create_from_options(vision.PoseLandmarkerOptions(
        base_options=BaseOptions(model_asset_path=os.path.join(a.models, "pose_landmarker_full.task")),
        running_mode=vision.RunningMode.IMAGE, num_poses=1,
        min_pose_detection_confidence=0.3, min_pose_presence_confidence=0.3))

    def run_face(frame, cx, cy, side):
        """FaceLandmarker on a square crop; returns (cx, cy, face_h, mouth_ratio, jaw) or None."""
        x0, y0 = int(max(0, cx - side / 2)), int(max(0, cy - side / 2))
        x1, y1 = int(min(W, cx + side / 2)), int(min(H, cy + side / 2))
        if x1 - x0 < 24 or y1 - y0 < 24:
            return None
        crop = frame[y0:y1, x0:x1]
        sc = 256 / max(crop.shape[:2])
        crop = cv2.resize(crop, None, fx=sc, fy=sc, interpolation=cv2.INTER_CUBIC if sc > 1 else cv2.INTER_AREA)
        r = face.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=np.ascontiguousarray(crop)))
        if not r.face_landmarks:
            return None
        ch, cw = crop.shape[:2]
        pts = np.array([(p.x * cw / sc + x0, p.y * ch / sc + y0) for p in r.face_landmarks[0]])
        fh = float(np.hypot(*(pts[152] - pts[10])))
        if fh < 12:
            return None
        gap = float(np.hypot(*(pts[14] - pts[13])))
        jaw = np.nan
        if r.face_blendshapes:
            jaw = next((b.score for b in r.face_blendshapes[0] if b.category_name == "jawOpen"), np.nan)
        return float(pts[:, 0].mean()), float(pts[:, 1].mean()), fh, gap / fh, float(jaw)

    def run_pose(frame, box):
        """Pose landmarks (33 x [x, y, visibility], frame pixels) for the person in `box`."""
        x0, y0, x1, y1 = box
        pad = 0.12 * (x1 - x0)
        X0, Y0 = int(max(0, x0 - pad)), int(max(0, y0 - pad))
        X1, Y1 = int(min(W, x1 + pad)), int(min(H, y1 + pad))
        crop = frame[Y0:Y1, X0:X1]
        if crop.shape[0] < 32 or crop.shape[1] < 32:
            return None
        r = pose.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=np.ascontiguousarray(crop)))
        if not r.pose_landmarks:
            return None
        ch, cw = crop.shape[:2]
        return np.array([(p.x * cw + X0, p.y * ch + Y0, p.visibility) for p in r.pose_landmarks[0]])

    def detect_tiled(frame, cols, rows, overlap=0.2):
        """Person boxes (frame pixels) with scores, detecting on overlapping tiles and merging (NMS)."""
        tw, th = W / (cols - (cols - 1) * overlap), H / (rows - (rows - 1) * overlap)
        out = []
        for r in range(rows):
            for c in range(cols):
                X0 = int(c * (W - tw) / max(1, cols - 1)) if cols > 1 else 0
                Y0 = int(r * (H - th) / max(1, rows - 1)) if rows > 1 else 0
                tile = frame[Y0:Y0 + int(th), X0:X0 + int(tw)]
                dw = min(a.det_width, tile.shape[1])
                small = cv2.resize(tile, (dw, int(tile.shape[0] * dw / tile.shape[1])), interpolation=cv2.INTER_AREA)
                res = det.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=np.ascontiguousarray(small)))
                s = tile.shape[1] / dw
                for d in res.detections:
                    bb = d.bounding_box
                    x0, y0 = X0 + bb.origin_x * s, Y0 + bb.origin_y * s
                    out.append(((x0, y0, x0 + bb.width * s, y0 + bb.height * s), d.categories[0].score))
        out.sort(key=lambda bs: -bs[1])
        keep = []
        for b, sc in out:
            ok = True
            for kb, _ in keep:
                ix = max(0.0, min(b[2], kb[2]) - max(b[0], kb[0]))
                iy = max(0.0, min(b[3], kb[3]) - max(b[1], kb[1]))
                inter = ix * iy
                small_area = min((b[2] - b[0]) * (b[3] - b[1]), (kb[2] - kb[0]) * (kb[3] - kb[1]))
                if inter > 0.6 * small_area:  # same person seen in two tiles (or a part of one)
                    ok = False
                    break
            if ok:
                keep.append((b, sc))
        return keep

    tracker = Tracker(max_jump=0.12 * W)
    heads = {}  # track id -> (cx, cy, face_h, t_seen)
    times, boxes_out, pose_out, face_out, mouth_out, jaw_out = [], [], [], [], [], []
    persons = {}
    t0 = time.time()

    def save():
        np.savez_compressed(a.output, t=np.array(times), boxes=np.array(boxes_out),
                            pose=np.array(pose_out, dtype=np.float32), face=np.array(face_out),
                            mouth=np.array(mouth_out), jaw=np.array(jaw_out), W=W, H=H, fps=a.fps)

    for k, (t, frame) in enumerate(frame_reader(a.video, a.fps, W, H, a.lut, a.start, a.duration)):
        if k % a.det_every == 0:
            raw = [b for b, _ in detect_tiled(frame, cols, rows) if (b[3] - b[1]) / H >= a.min_person_h]
            persons = tracker.update(t, raw)

        bx = np.full((MAX_PERSONS, 5), np.nan)       # track id, x0, y0, x1, y1
        ps = np.full((MAX_PERSONS, 33, 3), np.nan)   # pose landmarks
        fc = np.full((MAX_PERSONS, 3), np.nan)       # face cx, cy, face height (pixels)
        mo = np.full(MAX_PERSONS, np.nan)
        jw = np.full(MAX_PERSONS, np.nan)
        # biggest (closest) people first when there are more than MAX_PERSONS
        ranked = sorted(persons.items(), key=lambda kv: -(kv[1][3] - kv[1][1]))[:MAX_PERSONS]
        for slot, (tid, box) in enumerate(sorted(ranked)):
            bx[slot] = (tid, *box)
            lm = run_pose(frame, box)
            res = None
            if lm is not None:
                ps[slot] = lm
                head = lm[[0, 2, 5, 7, 8], :2].mean(axis=0)
                shoulders = np.hypot(*(lm[11, :2] - lm[12, :2]))
                side = max(shoulders * 1.1, (box[3] - box[1]) * 0.18)
                res = None if a.no_face else run_face(frame, head[0], head[1], side)
                if res is None and a.no_face:
                    fc[slot] = (head[0], head[1], 0.55 * shoulders)
            prev = heads.get(tid)
            if res is None and not a.no_face and prev is not None and t - prev[3] < 1.0:
                res = run_face(frame, prev[0], prev[1] - 0.05 * prev[2], prev[2] * 2.6)
            if res is None:
                continue
            heads[tid] = (res[0], res[1], res[2], t)
            fc[slot] = res[:3]
            mo[slot] = res[3]
            jw[slot] = res[4]
        times.append(t)
        boxes_out.append(bx)
        pose_out.append(ps)
        face_out.append(fc)
        mouth_out.append(mo)
        jaw_out.append(jw)
        if k % 400 == 0:
            el = time.time() - t0
            print(f"t={t:8.1f}s samples={k} ({k / max(el, 1e-6):.1f}/s) persons={len(persons)}",
                  file=sys.stderr, flush=True)
        if k % 2000 == 0 and k:
            save()

    save()
    print(f"done: {len(times)} samples in {time.time() - t0:.0f}s", file=sys.stderr)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Plan an operator-style virtual camera that follows whoever is talking.

Reads the per-sample analysis from analyze_speakers.py and the shot's audio, then:
  1. links people across samples into tracks (by head position);
  2. scores each track for "talking" (handheld mic near the mouth, open/moving mouth);
  3. picks the active speaker with hysteresis; quick back-and-forth becomes a
     two-shot ("group");
  4. turns that into framings (medium shot with looking room, or a two-shot) and
     a camera path: hold still inside a dead zone, then make an eased move
     (pan + slight zoom-out bump), the way a camera operator would. It does not
     lock onto the head.

Writes an .npz with one crop rectangle (x, y, w, h in source pixels) per output
frame plus a JSON list of segments for review.

    python plan_camera.py a023_speakers.npz --audio a023.wav --fps 25 -o a023_camera.npz
"""
from __future__ import annotations

import argparse
import json
import subprocess

import numpy as np

HEAD = [0, 2, 5, 7, 8]
HANDS = [15, 16, 17, 18, 19, 20, 21, 22]
GROUP = -1
WIDE = -2


# --------------------------------------------------------------------------- features
def per_person(d):
    """List (per sample) of person dicts with head position/size, facing and talk cues."""
    W, H = int(d["W"]), int(d["H"])
    boxes, pose, face, mouth = d["boxes"], d["pose"], d["face"], d["mouth"]
    out = []
    for i in range(len(d["t"])):
        people = []
        for s in range(boxes.shape[1]):
            if np.isnan(boxes[i, s, 1]):
                continue
            x0, y0, x1, y1 = boxes[i, s, 1:]
            lm = pose[i, s]
            has_pose = not np.isnan(lm[0, 0])
            sh = np.hypot(*(lm[11, :2] - lm[12, :2])) if has_pose else 0.3 * (x1 - x0)
            sh = max(sh, 0.05 * (y1 - y0))
            if not np.isnan(face[i, s, 0]):
                hx, hy, hs = face[i, s]
            elif has_pose:
                vis = lm[HEAD, 2] > 0.3
                pts = lm[HEAD][vis] if vis.any() else lm[HEAD]
                hx, hy = pts[:, 0].mean(), pts[:, 1].mean()
                hs = 0.55 * sh
            else:
                hx, hy, hs = (x0 + x1) / 2, y0 + 0.08 * (y1 - y0), 0.13 * (y1 - y0)
            hm = np.nan
            facing = 0.0
            if has_pose:
                m = lm[[9, 10], :2].mean(axis=0)
                hm = np.min(np.hypot(*(lm[HANDS, :2] - m).T)) / sh
                facing = (lm[0, 0] - (lm[7, 0] + lm[8, 0]) / 2) / sh
            people.append(dict(hx=hx, hy=hy, hs=hs, box=(x0, y0, x1, y1), mouth=mouth[i, s], hm=hm,
                               facing=facing))
        out.append(people)
    return out, W, H


def fill_gaps(people, t, max_gap):
    """Carry the last seen people through short detection dropouts."""
    last = None
    for i in range(len(people)):
        if people[i]:
            last = i
        elif last is not None and t[i] - t[last] <= max_gap:
            people[i] = [dict(p) for p in people[last]]


def link_tracks(people, max_jump, memory):
    """Assign a track id to each person by nearest head position."""
    tracks = {}  # id -> (hx, hy, last_i)
    nxt = 0
    for i, ps in enumerate(people):
        pairs = sorted((np.hypot(p["hx"] - tx, p["hy"] - ty), j, tid)
                       for j, p in enumerate(ps) for tid, (tx, ty, li) in tracks.items())
        used_p, used_t = set(), set()
        for dist, j, tid in pairs:
            if j in used_p or tid in used_t or dist > max_jump:
                continue
            ps[j]["tid"] = tid
            used_p.add(j)
            used_t.add(tid)
        for j, p in enumerate(ps):
            if "tid" not in p:
                p["tid"] = nxt
                nxt += 1
            tracks[p["tid"]] = (p["hx"], p["hy"], i)
        for tid in [k for k, v in tracks.items() if i - v[2] > memory]:
            del tracks[tid]
    return nxt


def mouth_motion(people, ntracks, n, win):
    """Per track and sample: spread (std) of mouth openness over a `win`-sample window. Talking makes
    the mouth open and close all the time; a smile, a laugh held, or a hand at the chin does not."""
    m = np.full((ntracks, n), np.nan)
    for i, ps in enumerate(people):
        for p in ps:
            m[p["tid"], i] = p["mouth"]
    out = np.full((ntracks, n), np.nan)
    h = max(1, win // 2)
    for tid in range(ntracks):
        row = m[tid]
        if np.all(np.isnan(row)):
            continue
        for i in range(n):
            seg = row[max(0, i - h): i + h]
            seg = seg[~np.isnan(seg)]
            if len(seg) >= 3:
                out[tid, i] = seg.std()
    return out


def talk_scores(people, ntracks, n, win, spatial_baseline=False, cell=80, baseline_mask=None, cue="both",
                motion_win=8):
    """cue: "both" = open mouth or raised mic; "mic" = raised handheld mic only; "motion" = mouth
    moving (where the face is seen), raised mic only where it is not; "mic+motion" = a raised mic
    and a moving mouth (a panel where every answer goes through a handheld mic)."""
    motion = mouth_motion(people, ntracks, n, motion_win) if cue in ("motion", "mic+motion") else None
    for i, ps in enumerate(people):
        for p in ps:
            mic = 0.9 * np.clip((0.85 - p["hm"]) / 0.4, 0, 1) if not np.isnan(p["hm"]) else np.nan
            if motion is not None:
                sd = motion[p["tid"], i]
                mo = float(np.clip((sd - 0.003) / 0.006, 0, 1)) if not np.isnan(sd) else np.nan
                if cue == "motion":
                    p["cue"] = mo if not np.isnan(mo) else mic
                else:  # a raised mic and a moving mouth (the mic often hides the mouth: then the mic alone)
                    p["cue"] = mic if np.isnan(mo) else (min(mo, mic) if not np.isnan(mic) else np.nan)
                continue
            cues = []
            if cue == "both" and not np.isnan(p["mouth"]):
                cues.append(np.clip((p["mouth"] - 0.015) / 0.035, 0, 1))
            if not np.isnan(mic):
                cues.append(mic)
            p["cue"] = max(cues) if cues else np.nan
    if spatial_baseline:
        # a seat's usual cue level (e.g. someone resting a hand on the chin all along) is not talking
        from collections import defaultdict
        acc = defaultdict(list)
        for i, ps in enumerate(people):
            if baseline_mask is not None and not baseline_mask[i]:
                continue
            for p in ps:
                if not np.isnan(p["cue"]):
                    acc[(int(p["hx"] // cell), int(p["hy"] // cell))].append(p["cue"])
        # with a mask (times when this group should NOT be talking) use a high percentile:
        # anything a seat does while others talk is its baseline
        q = 90 if baseline_mask is not None else 50
        base = {k: float(np.percentile(v, q)) if len(v) >= 20 else 0.0 for k, v in acc.items()}
        for ps in people:
            for p in ps:
                if not np.isnan(p["cue"]):
                    b = base.get((int(p["hx"] // cell), int(p["hy"] // cell)), 0.0)
                    p["cue"] = max(0.0, p["cue"] - b) / max(1e-6, 1.0 - b)
    raw = np.full((ntracks, n), np.nan)
    for i, ps in enumerate(people):
        for p in ps:
            if not np.isnan(p["cue"]):
                raw[p["tid"], i] = p["cue"]
    # centred moving average that ignores gaps
    k = np.ones(win)
    val = np.nan_to_num(raw)
    cnt = (~np.isnan(raw)).astype(float)
    num = np.array([np.convolve(v, k, mode="same") for v in val])
    den = np.array([np.convolve(c, k, mode="same") for c in cnt])
    sm = np.where(den > 0, num / np.maximum(den, 1e-9), np.nan)
    sm[np.isnan(raw) & (den < win / 3)] = np.nan
    return sm


def speech_activity(audio, t, hop=0.25):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", audio, "-ac", "1", "-ar", "8000",
                          "-f", "f32le", "-"], capture_output=True, check=True).stdout
    x = np.frombuffer(raw, np.float32)
    n = int(len(x) / 8000 / hop)
    h = int(8000 * hop)
    db = 20 * np.log10(np.sqrt((x[: n * h].reshape(n, h) ** 2).mean(axis=1)) + 1e-7)
    floor = np.percentile(db, 10)
    active = db > floor + 12
    # close short gaps (pauses between words)
    gap = int(1.0 / hop)
    idx = np.flatnonzero(active)
    for a, b in zip(idx[:-1], idx[1:]):
        if 1 < b - a <= gap:
            active[a:b] = True
    times = np.arange(n) * hop
    return np.interp(t, times, active.astype(float), left=0, right=0) > 0.5


# --------------------------------------------------------------------------- who to show
def choose_subjects(people, scores, speech, t, confirm, group_after, min_single, require_cue=False,
                    hold_in_speech=None):
    n = len(t)
    subj = np.full(n, WIDE)
    cur, cand, streak, quiet = WIDE, None, 0, 0
    for i in range(n):
        present = [p["tid"] for p in people[i]]
        if not present:
            subj[i] = cur = WIDE
            continue
        if len(present) == 1 and not require_cue:
            best, best_s = present[0], 1.0
        else:
            sc = {tid: scores[tid, i] for tid in present if not np.isnan(scores[tid, i])}
            best, best_s = (max(sc.items(), key=lambda kv: kv[1]) if sc else (None, 0.0))
            if not speech[i] or best_s < 0.3:
                best = None
        if best is None:
            quiet += 1
            limit = group_after if (hold_in_speech is None or not speech[i]) else hold_in_speech
            if quiet >= limit and (len(present) > 1 or require_cue):
                cur = GROUP
        else:
            quiet = 0
            if best == cur:
                cand, streak = None, 0
            else:
                cur_s = scores[cur, i] if cur >= 0 and cur in present and not np.isnan(scores[cur, i]) else 0.0
                if cur < 0 or cur not in present or best_s > cur_s + 0.12:
                    streak = streak + 1 if cand == best else 1
                    cand = best
                    if streak >= confirm or cur not in present and cur >= 0:
                        # look-ahead: switch from where the new speaker started
                        subj[max(0, i - streak + 1): i] = best
                        cur, streak = best, 0
                else:
                    streak = 0
        subj[i] = cur
    # very short single-speaker stretches between others -> two-shot
    segs = segments(subj, t)
    for k, (a, b, s) in enumerate(segs):
        if s >= 0 and t[min(b, n - 1)] - t[a] < min_single and 0 < k < len(segs) - 1:
            subj[a:b] = GROUP
    return subj


def run_evidence(people, scores, r0, r1, dt, cell):
    """Talking evidence (score x seconds) per seat cell over one run, shared with neighbouring cells
    (one talker's detections straddle cells), and the head positions seen in each cell."""
    from collections import defaultdict
    acc, pos = defaultdict(float), defaultdict(list)
    for k in range(r0, r1):
        for p in people[k]:
            sc = scores[p["tid"], k]
            if np.isnan(sc):
                continue
            key = (int(p["hx"] // cell), int(p["hy"] // cell))
            acc[key] += sc * dt
            pos[key].append((p["hx"], p["hy"]))
    acc = {k: v + 0.5 * sum(acc.get((k[0] + dx, k[1] + dy), 0.0)
                            for dx in (-1, 0, 1) for dy in (-1, 0, 1) if dx or dy)
           for k, v in acc.items()}
    return r0, r1, acc, pos


def split_by_voice(r0, r1, lab, dt, min_len=6.0):
    """Split one speech run where the voice changes (lab: 0 unknown, 1 low, 2 high pitch), so two
    questions asked back to back by different people become two runs."""
    segs, cur, s0, last = [], None, None, None
    for k in range(r0, r1):
        if lab[k] == 0:
            continue
        if cur is None:
            cur, s0 = lab[k], k
        elif lab[k] != cur:
            segs.append((s0, last + 1, cur))
            cur, s0 = lab[k], k
        last = k
    if cur is not None:
        segs.append((s0, last + 1, cur))
    merged = []
    for a, b, v in segs:
        if (b - a) * dt < min_len:
            continue
        if merged and merged[-1][2] == v:
            merged[-1] = (merged[-1][0], b, v)
        else:
            merged.append((a, b, v))
    cuts = [(x[1] + y[0]) // 2 for x, y in zip(merged[:-1], merged[1:])]
    bounds = [r0] + cuts + [r1]
    return list(zip(bounds[:-1], bounds[1:]))


def subjects_per_run(people, scores, speech, t, min_evidence, next_id, cell=120, reach=160, run_gap=6.0,
                     override_rate=0.1, voice=None, prior_mode="override", hints=None):
    """One subject per continuous speech run: the seat with the most talking evidence over
    the whole run (e.g. one audience question = one person), followed for all of it."""
    from collections import defaultdict
    n = len(t)
    dt = float(t[1] - t[0]) if n > 1 else 0.25
    subj = np.full(n, GROUP)
    # pauses inside one question don't end it
    speech = speech.copy()
    on = np.flatnonzero(speech)
    for p_, q_ in zip(on[:-1], on[1:]):
        if 1 < q_ - p_ <= int(run_gap / dt):
            speech[p_:q_] = True
    run_list = []
    i = 0
    while i < n:
        if not speech[i]:
            i += 1
            continue
        r0 = i
        while i < n and speech[i]:
            i += 1
        parts = split_by_voice(r0, i, voice, dt) if voice is not None else [(r0, i)]
        for r0, r1 in parts:
            run_list.append(run_evidence(people, scores, r0, r1, dt, cell))
    # prior: where talking evidence piles up over all runs (questions tend to come from the same seats)
    total, allpos = defaultdict(float), defaultdict(list)
    for _, _, acc, pos in run_list:
        for k, v in acc.items():
            total[k] += v
            allpos[k] += pos[k]
    prior = max(total, key=total.get) if total else None
    for r0, r1, acc, pos in run_list:
        ta, tb = float(t[r0]), float(t[r1 - 1]) + dt
        hint = next((h for h in hints or [] if min(h["end"], tb) - max(h["start"], ta) > 0.5 * (tb - ta)), None)
        if hint is not None:
            # an operator's note says who talks here
            if hint.get("x") is None:
                continue  # nobody to single out: stay wide
            cx, cy = float(hint["x"]), float(hint["y"])
        else:
            cx = cy = None
        if cx is None and not acc:
            continue
        key = max(acc, key=acc.get) if acc else None
        run_s = (r1 - r0) * dt
        if cx is not None:
            pass
        elif prior_mode == "tiebreak":
            # the usual seat only wins a near tie; too little evidence -> stay wide
            if prior is not None and key != prior and 0 < acc[key] <= 2.0 * acc.get(prior, 0.0):
                key = prior
            if acc[key] < min_evidence or acc[key] / max(run_s, 1e-6) < override_rate:
                continue
        elif prior is not None and key != prior:
            strong = acc[key] >= max(3.0, 3.0 * acc.get(prior, 0.0)) and acc[key] / max(run_s, 1e-6) >= override_rate
            if not strong and total[prior] >= min_evidence:
                key = prior
        elif acc[key] < min_evidence and (prior is None or total[prior] < 3 * min_evidence):
            continue
        if cx is None:
            cx, cy = np.median(np.array(pos[key] or allpos[key]), axis=0)
        sid = next_id
        next_id += 1
        for k in range(r0, r1):
            near = [p for p in people[k] if np.hypot(p["hx"] - cx, p["hy"] - cy) < (90 if hint else reach)]
            if near:
                best = min(near, key=lambda p: np.hypot(p["hx"] - cx, p["hy"] - cy))
                best["tid"] = sid
                subj[k] = sid
            elif k > r0 and subj[k - 1] == sid:
                # keep framing the seat through detection gaps
                people[k].append(dict(hx=cx, hy=cy, hs=np.median([p["hs"] for p in people[k]] or [30.0]),
                                      box=(cx - 60, cy - 40, cx + 60, cy + 200), mouth=np.nan, hm=np.nan,
                                      facing=0.0, tid=sid, cue=np.nan))
                subj[k] = sid
    return subj


def segments(subj, t):
    out, a = [], 0
    for i in range(1, len(subj) + 1):
        if i == len(subj) or subj[i] != subj[a]:
            out.append((a, i, int(subj[a])))
            a = i
    return out


# --------------------------------------------------------------------------- framing
def framing_single(p, W, H, k_single, zmax):
    hc = np.clip(p["hs"] * k_single, H / zmax, H)
    wc = hc * W / H
    lead = 0.09 * wc * np.clip(p["facing"] / 0.15, -1, 1)
    return np.array([p["hx"] + lead, p["hy"] + 0.20 * hc, hc])


def framing_group(ps, W, H, zmax_group):
    if not ps:
        return np.array([W / 2, H / 2, H])
    hs = max(p["hs"] for p in ps)
    left = min(p["box"][0] for p in ps) - 0.03 * W
    right = max(p["box"][2] for p in ps) + 0.03 * W
    top = min(p["hy"] for p in ps) - 1.3 * hs
    bottom = max(p["box"][1] + 0.7 * (p["box"][3] - p["box"][1]) for p in ps)
    hc = np.clip(max(bottom - top, (right - left) * H / W), H / zmax_group, H)
    return np.array([(left + right) / 2, (top + bottom) / 2, hc])


def clamp(f, W, H):
    cx, cy, hc = f
    hc = min(hc, H)
    wc = hc * W / H
    cx = np.clip(cx, wc / 2, W - wc / 2)
    cy = np.clip(cy, hc / 2, H - hc / 2)
    return np.array([cx, cy, hc])


def smootherstep(u):
    u = np.clip(u, 0, 1)
    return u * u * u * (u * (6 * u - 15) + 10)


def build_path(people, subj, t, fps_out, duration, W, H, a):
    full = np.array([W / 2, H / 2, H])
    """Holds + eased moves, sampled at fps_out."""
    n = len(t)
    targets = np.zeros((n, 3))
    for i in range(n):
        s = subj[i]
        ps = people[i]
        if s >= 0:
            p = next((p for p in ps if p["tid"] == s), None)
            targets[i] = framing_single(p, W, H, a.k_single, a.zmax) if p else framing_group(ps, W, H, a.zmax_group)
        elif a.idle == "full":
            targets[i] = full
        elif s == GROUP:
            targets[i] = framing_group(ps, W, H, a.zmax_group)
        else:
            targets[i] = framing_group(ps, W, H, a.zmax_group) if ps else full
        targets[i] = clamp(targets[i], W, H)

    # moves: (start_time, duration, from, to)
    moves = []
    hold = None
    hold_since = 0.0
    sample_dt = t[1] - t[0] if n > 1 else 0.25
    win = max(1, int(round(a.settle / sample_dt)))
    for a_i, b_i, s in segments(subj, t):
        seg_t = t[a_i]
        first = np.median(targets[a_i: min(b_i, a_i + win)], axis=0)
        if hold is None:
            hold = first
            moves.append((t[0], 0.0, first, first))
        elif s != subj[a_i - 1]:
            dist = np.hypot(first[0] - hold[0], first[1] - hold[1]) / W + abs(first[2] - hold[2]) / H
            dur = float(np.clip(a.move_min + a.move_per_frame * dist, a.move_min, a.move_max))
            start = max(seg_t + a.reaction, hold_since)  # never start before the last move ends
            moves.append((start, dur, hold, first))
            hold, hold_since = first, start + dur
        # re-frame inside the segment when the subject drifts out of the dead zone
        i = a_i + win
        while i < b_i:
            cur = np.median(targets[max(a_i, i - win): i + 1], axis=0)
            wc = hold[2] * W / H
            off = (abs(cur[0] - hold[0]) > a.dead_x * wc or abs(cur[1] - hold[1]) > a.dead_y * hold[2]
                   or abs(cur[2] - hold[2]) > a.dead_z * hold[2])
            if off and t[i] > hold_since + 1.0:
                dur = a.reframe_dur
                moves.append((t[i], dur, hold, cur))
                hold, hold_since = cur, t[i] + dur
            i += max(1, win // 2)

    nf = int(duration * fps_out)
    ft = np.arange(nf) / fps_out + t[0]
    path = np.zeros((nf, 3))
    mi = 0
    for f in range(nf):
        tt = ft[f]
        while mi + 1 < len(moves) and moves[mi + 1][0] <= tt:
            mi += 1
        st, dur, frm, to = moves[mi]
        if dur <= 0 or tt >= st + dur:
            path[f] = to
        elif tt < st:
            path[f] = frm
        else:
            u = (tt - st) / dur
            e = smootherstep(u)
            p = frm + (to - frm) * e
            pan = abs(to[0] - frm[0]) / W
            p[2] *= 1.0 + min(a.bump, 0.3 * pan) * np.sin(np.pi * u)
            path[f] = clamp(p, W, H)
    rects = np.column_stack([path[:, 0] - path[:, 2] * W / H / 2, path[:, 1] - path[:, 2] / 2,
                             path[:, 2] * W / H, path[:, 2]])
    return ft, rects, moves


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("analysis")
    ap.add_argument("--audio", required=True)
    ap.add_argument("-o", "--output", required=True)
    ap.add_argument("--fps", type=float, default=25.0, help="output frame rate")
    ap.add_argument("--k-single", type=float, default=6.2, help="crop height in face-heights for a single")
    ap.add_argument("--zmax", type=float, default=1.6, help="max punch-in for a single (quality limit)")
    ap.add_argument("--zmax-group", type=float, default=1.3)
    ap.add_argument("--confirm", type=float, default=1.0, help="seconds a new speaker must lead to switch")
    ap.add_argument("--group-after", type=float, default=4.0, help="seconds of no clear speaker -> two-shot")
    ap.add_argument("--min-single", type=float, default=3.5, help="shorter single stretches become two-shot")
    ap.add_argument("--per-run", action="store_true",
                    help="one subject per continuous speech run (audience questions)")
    ap.add_argument("--run-gap", type=float, default=6.0, help="per-run mode: pauses shorter than this join runs")
    ap.add_argument("--min-evidence", type=float, default=1.0,
                    help="per-run mode: talking evidence (score x seconds) needed to follow someone")
    ap.add_argument("--hold-in-speech", type=float,
                    help="while speech continues, keep the current speaker this long without a fresh cue")
    ap.add_argument("--override-rate", type=float, default=0.1,
                    help="per-run mode: evidence per second a run needs to pick a seat other than the usual one")
    ap.add_argument("--prior-mode", choices=["override", "tiebreak"], default="override",
                    help="per-run mode: the seat that talks most overall either overrides weak runs, or only "
                         "breaks near ties (weak runs then stay wide)")
    ap.add_argument("--seat-hints", help="per-run mode: JSON list of {start, end, x, y} (this camera's time, "
                                         "source pixels): who talks when, checked by eye; x null = stay wide")
    ap.add_argument("--voice-split", metavar="PREFIX",
                    help="per-run mode: voice_masks.py output; split runs where the voice pitch changes")
    ap.add_argument("--cue", choices=["both", "mic", "motion", "mic+motion"], default="both",
                    help="talking cue: open mouth or raised mic (both); raised handheld mic only (mic); mouth "
                         "moving, mic only where no face is seen (motion: ignores smiles and a hand at the chin); "
                         "raised mic and moving mouth (mic+motion: a panel answering into handheld mics)")
    ap.add_argument("--reaction", type=float, default=0.3, help="operator reaction delay (s)")
    ap.add_argument("--move-min", type=float, default=1.0)
    ap.add_argument("--move-max", type=float, default=2.2)
    ap.add_argument("--move-per-frame", type=float, default=2.0, help="extra seconds per frame-width moved")
    ap.add_argument("--bump", type=float, default=0.08, help="max zoom-out during a pan")
    ap.add_argument("--settle", type=float, default=2.0, help="seconds used to judge a framing")
    ap.add_argument("--dead-x", type=float, default=0.08)
    ap.add_argument("--dead-y", type=float, default=0.08)
    ap.add_argument("--dead-z", type=float, default=0.15)
    ap.add_argument("--reframe-dur", type=float, default=1.8)
    ap.add_argument("--idle", choices=["group", "full"], default="group",
                    help="framing when nobody is singled out: two-shot of everyone, or the full frame")
    ap.add_argument("--require-cue", action="store_true",
                    help="never follow someone just because they are alone in frame (audience shots)")
    ap.add_argument("--spatial-baseline", action="store_true",
                    help="subtract each seat's usual cue level (audience: hands resting on chins)")
    ap.add_argument("--baseline-mask", help=".npz (t, v): times when this camera's people should NOT be "
                                            "talking; the per-seat baseline is measured there")
    ap.add_argument("--speech-mask", help=".npz (t, v): when this camera's people may be talking "
                                          "(replaces the audio level detector)")
    a = ap.parse_args()

    d = np.load(a.analysis)
    t = d["t"]
    people, W, H = per_person(d)
    sample_dt = float(t[1] - t[0])
    fill_gaps(people, t, max_gap=2.0)
    ntr = link_tracks(people, max_jump=0.10 * W, memory=int(3.0 / sample_dt))
    def voice_labels(prefix, tt):
        if not prefix:
            return None
        lo, hi = (np.load(f"{prefix}_{k}.npz") for k in ("low", "high"))
        l = np.interp(tt, lo["t"], lo["v"].astype(float), left=0, right=0) > 0.5
        h = np.interp(tt, hi["t"], hi["v"].astype(float), left=0, right=0) > 0.5
        return np.where(l & ~h, 1, np.where(h & ~l, 2, 0))

    def mask(path):
        m = np.load(path)
        return np.interp(t, m["t"], m["v"].astype(float), left=0, right=0) > 0.5

    scores = talk_scores(people, ntr, len(t), win=max(1, int(1.5 / sample_dt)),
                         spatial_baseline=a.spatial_baseline,
                         baseline_mask=mask(a.baseline_mask) if a.baseline_mask else None,
                         cue=a.cue)
    speech = mask(a.speech_mask) if a.speech_mask else speech_activity(a.audio, t)
    if a.per_run:
        subj = subjects_per_run(people, scores, speech, t, a.min_evidence, next_id=ntr, run_gap=a.run_gap,
                                override_rate=a.override_rate, voice=voice_labels(a.voice_split, t),
                                prior_mode=a.prior_mode,
                                hints=json.load(open(a.seat_hints)) if a.seat_hints else None)
    else:
        subj = choose_subjects(people, scores, speech, t, confirm=max(1, int(a.confirm / sample_dt)),
                               group_after=int(a.group_after / sample_dt), min_single=a.min_single,
                               require_cue=a.require_cue,
                               hold_in_speech=int(a.hold_in_speech / sample_dt) if a.hold_in_speech else None)
    duration = float(t[-1] - t[0] + sample_dt)
    ft, rects, moves = build_path(people, subj, t, a.fps, duration, W, H, a)
    segs = [dict(start=float(t[s]), end=float(t[min(e, len(t) - 1)]),
                 subject=("group" if k == GROUP else "wide" if k == WIDE else f"person {k}"))
            for s, e, k in segments(subj, t)]
    present = np.array([len(ps) for ps in people])
    best = np.nan_to_num(np.nanmax(np.where(np.isnan(scores), -1, scores), axis=0), nan=0.0) if ntr else np.zeros(len(t))
    np.savez_compressed(a.output, t=ft, rects=rects, W=W, H=H, sample_t=t, subject=subj,
                        best_score=np.maximum(best, 0), present=present, speech=speech)
    with open(a.output.rsplit(".", 1)[0] + "_segments.json", "w") as f:
        json.dump(dict(segments=segs, moves=len(moves)), f, indent=1)
    zoom = H / rects[:, 3]
    print(f"{len(segs)} segments, {len(moves)} camera moves, zoom median {np.median(zoom):.2f} "
          f"max {zoom.max():.2f}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Pull only the PCM audio track out of a (huge) remote QuickTime .mov.

Reads the file's index (moov) with small range requests, finds the sound
track's chunks (stsc/stsz/stco|co64), downloads just those byte ranges and
writes a WAV. For a 106 GB ProRes recording the audio is ~1.3 GB, so this is
the cheap way to sync cameras before deciding which part of the video to fetch.

    python extract_mov_audio.py --source https://... -o a023.wav [--start 780 --end 4590]
    python extract_mov_audio.py --source local.mov -o test.wav      # local file works too
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import os
import random
import struct
import subprocess
import sys
import time
import urllib.request

DRIVE_URL = "https://drive.usercontent.google.com/download?id={id}&export=download&confirm=t"
CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf", b"udta"}


class Source:
    def __init__(self, ref: str, max_range: int):
        self.max_range = max_range
        if os.path.exists(ref):
            self.path, self.url = ref, None
            self.size = os.path.getsize(ref)
        else:
            self.path = None
            self.url = ref if ref.startswith("http") else DRIVE_URL.format(id=ref)
            self.size = None

    def _get(self, start: int, end: int) -> bytes:
        if self.path:
            with open(self.path, "rb") as f:
                f.seek(start)
                return f.read(end - start + 1)
        i = 0
        while True:
            i += 1
            try:
                req = urllib.request.Request(self.url, headers={"Range": f"bytes={start}-{end}"})
                with urllib.request.urlopen(req, timeout=120) as r:
                    data = r.read()
                    if r.status != 206 or "text/html" in r.headers.get("Content-Type", ""):
                        raise IOError(f"status {r.status} {r.headers.get('Content-Type')}")
                    if self.size is None:
                        self.size = int(r.headers["Content-Range"].rsplit("/", 1)[1])
                if len(data) != end - start + 1:
                    raise IOError("short read")
                return data
            except Exception as e:  # noqa: BLE001
                wait = min(120.0, 2.0 * 2 ** min(i - 1, 6)) * random.uniform(0.7, 1.3)
                if i >= 3:
                    print(f"range {start}-{end}: {e}; retry {i} in {wait:.0f}s", file=sys.stderr, flush=True)
                time.sleep(wait)

    def read(self, start: int, length: int) -> bytes:
        out = bytearray()
        pos = start
        while pos < start + length:
            n = min(self.max_range, start + length - pos)
            out += self._get(pos, pos + n - 1)
            pos += n
        return bytes(out)


def atoms(buf: bytes, start: int = 0, end: int | None = None):
    end = len(buf) if end is None else end
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack(">I4s", buf[pos:pos + 8])
        hdr = 8
        if size == 1:
            size = struct.unpack(">Q", buf[pos + 8:pos + 16])[0]
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr:
            break
        yield kind, pos + hdr, pos + size
        pos += size


def find(buf, path, start=0, end=None):
    """Yield (body_start, body_end) for every atom matching the nested path."""
    for kind, b0, b1 in atoms(buf, start, end):
        if kind == path[0]:
            if len(path) == 1:
                yield b0, b1
            else:
                yield from find(buf, path[1:], b0, b1)


def locate_moov(src: Source) -> bytes:
    pos = 0
    head = src.read(0, 16)
    while True:
        size, kind = struct.unpack(">I4s", head[:8])
        if size == 1:
            size = struct.unpack(">Q", head[8:16])[0]
        if kind == b"moov":
            return src.read(pos, size)
        pos += size
        if src.size is not None and pos >= src.size:
            raise IOError("no moov atom found")
        head = src.read(pos, 16)


def sound_track(moov: bytes):
    for t0, t1 in find(moov, [b"trak"], 8, len(moov)):
        hd = next(find(moov, [b"mdia", b"hdlr"], t0, t1), None)
        if hd and moov[hd[0] + 8:hd[0] + 12] == b"soun":
            return t0, t1
    raise IOError("no sound track")


def parse_audio(moov: bytes):
    t0, t1 = sound_track(moov)
    md0, _ = next(find(moov, [b"mdia", b"mdhd"], t0, t1))
    ver = moov[md0]
    timescale = struct.unpack(">I", moov[md0 + (20 if ver == 1 else 12): md0 + (24 if ver == 1 else 16)])[0]
    stbl = next(find(moov, [b"mdia", b"minf", b"stbl"], t0, t1))
    s0, _ = next(find(moov, [b"stsd"], *stbl))
    entry = s0 + 8
    fmt = moov[entry + 4:entry + 8]
    sd_ver = struct.unpack(">H", moov[entry + 16:entry + 18])[0]
    channels, bits = struct.unpack(">HH", moov[entry + 24:entry + 28])
    rate = struct.unpack(">I", moov[entry + 32:entry + 36])[0] / 65536
    if sd_ver == 2:
        rate = struct.unpack(">d", moov[entry + 40:entry + 48])[0]
        channels = struct.unpack(">I", moov[entry + 48:entry + 52])[0]
        bits = struct.unpack(">I", moov[entry + 56:entry + 60])[0]
    if fmt == b"in24":
        bits = 24
    elif fmt in (b"in32", b"fl32"):
        bits = 32
    elif fmt in (b"sowt", b"twos"):
        bits = 16
    little = fmt == b"sowt" or b"enda" in moov[entry:entry + 120] and moov[
        moov.find(b"enda", entry) + 5] == 1
    a0, a1 = next(find(moov, [b"stsc"], *stbl))
    n = struct.unpack(">I", moov[a0 + 4:a0 + 8])[0]
    stsc = [struct.unpack(">III", moov[a0 + 8 + 12 * i:a0 + 20 + 12 * i]) for i in range(n)]
    co = next(find(moov, [b"co64"], *stbl), None)
    if co:
        n = struct.unpack(">I", moov[co[0] + 4:co[0] + 8])[0]
        offsets = struct.unpack(f">{n}Q", moov[co[0] + 8:co[0] + 8 + 8 * n])
    else:
        co = next(find(moov, [b"stco"], *stbl))
        n = struct.unpack(">I", moov[co[0] + 4:co[0] + 8])[0]
        offsets = struct.unpack(f">{n}I", moov[co[0] + 8:co[0] + 8 + 4 * n])
    frame_bytes = channels * bits // 8
    per_chunk = []
    for k in range(len(offsets)):
        spc = next(s[1] for s in reversed(stsc) if s[0] <= k + 1)
        per_chunk.append(spc)
    return dict(fmt=fmt.decode(errors="replace"), rate=rate or timescale, channels=channels, bits=bits,
                little=bool(little), offsets=list(offsets), samples=per_chunk, frame_bytes=frame_bytes)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", required=True, help="local path, https URL, or Google Drive file id")
    ap.add_argument("-o", "--output", required=True)
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--end", type=float, default=0.0, help="0 = to the end")
    ap.add_argument("--max-range", type=int, default=1 << 20, help="largest single range request (bytes)")
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()

    src = Source(a.source, a.max_range)
    moov = locate_moov(src)
    info = parse_audio(moov)
    rate, fb = info["rate"], info["frame_bytes"]
    print(f"audio {info['fmt']} {info['channels']}ch {info['bits']}bit {rate:.0f}Hz "
          f"{'LE' if info['little'] else 'BE'}, {len(info['offsets'])} chunks", file=sys.stderr)
    jobs, t = [], 0.0
    for off, n in zip(info["offsets"], info["samples"]):
        dur = n / rate
        if t + dur > a.start and (a.end <= 0 or t < a.end):
            jobs.append((off, n * fb))
        t += dur
    total = sum(j[1] for j in jobs)
    print(f"fetching {len(jobs)} chunks, {total / 2**20:.0f} MiB", file=sys.stderr, flush=True)
    raw = a.output + ".raw"
    t0 = time.time()
    with open(raw, "wb") as f, cf.ThreadPoolExecutor(a.workers) as ex:
        for k, data in enumerate(ex.map(lambda j: src.read(*j), jobs)):
            f.write(data)
            if k % 2000 == 0 and k:
                print(f"  {k}/{len(jobs)} chunks ({time.time() - t0:.0f}s)", file=sys.stderr, flush=True)
    pcm = {(24, True): "s24le", (24, False): "s24be", (16, True): "s16le", (16, False): "s16be",
           (32, True): "s32le", (32, False): "s32be"}[(info["bits"], info["little"])]
    if info["fmt"] == "fl32":
        pcm = "f32le" if info["little"] else "f32be"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", pcm, "-ar", str(int(rate)), "-ac", str(info["channels"]),
                    "-i", raw, "-c:a", "pcm_s24le", a.output], check=True)
    os.remove(raw)
    first = sum(n for n in info["samples"][: info["offsets"].index(jobs[0][0])]) / rate if jobs else 0
    print(f"wrote {a.output} (starts at {first:.3f}s of the source)", file=sys.stderr)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Serve large remote video files (e.g. link-shared Google Drive files) to ffmpeg
as seekable local HTTP.

Why: Google Drive answers a plain or open-ended download of a very large shared
file with a "Quota exceeded" HTML page, but it still answers bounded byte-range
requests. This proxy turns whatever ffmpeg asks for (usually `Range: bytes=N-`)
into fixed-size bounded range requests, fetched in parallel with read-ahead,
retried on failure, and kept in a small in-memory LRU cache.

Usage:
    python drive_range_proxy.py --port 8765 \
        --source a023=<drive_file_id> --source c0386=<drive_file_id>
    ffprobe http://127.0.0.1:8765/a023

Only the Python standard library is used. HTTPS_PROXY / SSL_CERT_FILE from the
environment are honoured by urllib.
"""
from __future__ import annotations

import argparse
import collections
import random
import concurrent.futures as cf
import http.server
import re
import sys
import threading
import time
import urllib.request

DRIVE_URL = "https://drive.usercontent.google.com/download?id={id}&export=download&confirm=t"


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


class RemoteFile:
    def __init__(self, name: str, url: str, block: int, workers: int, cache_blocks: int, readahead: int,
                 retry_base: float = 1.0):
        self.name, self.url, self.block = name, url, block
        self.retry_base = retry_base
        self.readahead = readahead
        self.cache_blocks = max(cache_blocks, readahead * 2 + 2)
        self.pool = cf.ThreadPoolExecutor(workers, thread_name_prefix=f"fetch-{name}")
        self.lock = threading.Lock()
        self.cache: "collections.OrderedDict[int, bytes]" = collections.OrderedDict()
        self.inflight: dict[int, cf.Future] = {}
        self.bytes_fetched = 0
        self.size = self._probe_size()
        self.nblocks = (self.size + block - 1) // block
        log(f"[{name}] size={self.size:,} bytes, {self.nblocks} blocks of {block // 1024} KiB")

    # -- remote ------------------------------------------------------------
    def _range(self, start: int, end: int, attempts: int = 0) -> bytes:
        """Fetch [start, end]. attempts=0 retries forever: Drive's "Quota exceeded"
        throttle on big shared files lifts again after a few minutes."""
        last = None
        i = 0
        while attempts == 0 or i < attempts:
            i += 1
            try:
                req = urllib.request.Request(self.url, headers={"Range": f"bytes={start}-{end}"})
                with urllib.request.urlopen(req, timeout=180) as r:
                    ctype = r.headers.get("Content-Type", "")
                    if r.status != 206 or "text/html" in ctype:
                        raise IOError(f"unexpected response {r.status} {ctype}")
                    data = r.read()
                if len(data) != end - start + 1:
                    raise IOError(f"short read {len(data)} != {end - start + 1}")
                return data
            except Exception as e:  # noqa: BLE001 - retry anything network-ish
                last = e
                wait = min(120.0, self.retry_base * 2 ** min(i - 1, 8)) * random.uniform(0.7, 1.3)
                if i >= 3:
                    log(f"[{self.name}] range {start}-{end} failed ({e}); retry {i} in {wait:.1f}s")
                time.sleep(wait)
        raise IOError(f"[{self.name}] giving up on range {start}-{end}: {last}")

    def _probe_size(self) -> int:
        req = urllib.request.Request(self.url, headers={"Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            cr = r.headers.get("Content-Range", "") if r.status == 206 else ""
        m = re.search(r"/(\d+)$", cr)
        if not m:
            raise IOError(f"[{self.name}] no Content-Range in probe (is the file link-shared?)")
        return int(m.group(1))

    # -- cache -------------------------------------------------------------
    def _fetch_block(self, idx: int) -> bytes:
        start = idx * self.block
        end = min(start + self.block, self.size) - 1
        data = self._range(start, end)
        with self.lock:
            self.bytes_fetched += len(data)
        return data

    def _done(self, idx: int, fut: cf.Future):
        with self.lock:
            self.inflight.pop(idx, None)
            if fut.exception() is None:
                self.cache[idx] = fut.result()
                self.cache.move_to_end(idx)
                while len(self.cache) > self.cache_blocks:
                    self.cache.popitem(last=False)

    def _submit(self, idx: int) -> cf.Future:
        # caller holds self.lock
        fut = self.inflight.get(idx)
        if fut is None:
            fut = self.pool.submit(self._fetch_block, idx)
            self.inflight[idx] = fut
            fut.add_done_callback(lambda f, i=idx: self._done(i, f))
        return fut

    def get_block(self, idx: int) -> bytes:
        with self.lock:
            data = self.cache.get(idx)
            if data is not None:
                self.cache.move_to_end(idx)
            else:
                fut = self._submit(idx)
            for j in range(idx + 1, min(idx + 1 + self.readahead, self.nblocks)):
                if j not in self.cache:
                    self._submit(j)
        if data is None:
            data = fut.result()
        return data


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    files: dict[str, RemoteFile] = {}

    def log_message(self, fmt, *args):  # keep stderr for our own stats
        pass

    def _resolve(self):
        name = self.path.strip("/").split("?")[0]
        rf = self.files.get(name)
        if rf is None:
            self.send_error(404)
            return None, 0, 0
        start, end = 0, rf.size - 1
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if not m:
                self.send_error(416)
                return None, 0, 0
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), rf.size - 1)
            else:  # suffix range
                start = max(0, rf.size - int(m.group(2)))
        if start >= rf.size:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{rf.size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None, 0, 0
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{rf.size}")
        self.end_headers()
        return rf, start, end

    def do_HEAD(self):
        self._resolve()

    def do_GET(self):
        rf, pos, end = self._resolve()
        if rf is None:
            return
        try:
            while pos <= end:
                idx = pos // rf.block
                data = rf.get_block(idx)
                off = pos - idx * rf.block
                stop = min(len(data), end - idx * rf.block + 1)
                self.wfile.write(memoryview(data)[off:stop])
                pos += stop - off
        except (BrokenPipeError, ConnectionResetError):
            pass  # client seeked or closed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--source", action="append", required=True,
                    help="name=<drive file id> or name=<https url> (repeatable)")
    ap.add_argument("--block-kib", type=int, default=1024,
                    help="range size per request; Drive throttles big ranges on large shared files, 1 MiB passes")
    ap.add_argument("--workers", type=int, default=32, help="parallel range requests per file")
    ap.add_argument("--readahead", type=int, default=64, help="blocks fetched ahead of the reader")
    ap.add_argument("--cache-blocks", type=int, default=256)
    ap.add_argument("--retry-base", type=float, default=1.0, help="first retry delay in seconds (doubles)")
    args = ap.parse_args()

    for spec in args.source:
        name, _, ref = spec.partition("=")
        url = ref if ref.startswith("http") else DRIVE_URL.format(id=ref)
        Handler.files[name] = RemoteFile(name, url, args.block_kib * 1024, args.workers,
                                         args.cache_blocks, args.readahead, args.retry_base)

    def stats():
        last = {n: 0 for n in Handler.files}
        while True:
            time.sleep(30)
            for n, rf in Handler.files.items():
                d = rf.bytes_fetched - last[n]
                last[n] = rf.bytes_fetched
                if d:
                    log(f"[{n}] {d / 30 / 2**20:.1f} MiB/s, total {rf.bytes_fetched / 2**30:.1f} GiB")

    threading.Thread(target=stats, daemon=True).start()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    srv.daemon_threads = True
    log(f"serving {', '.join(Handler.files)} on http://127.0.0.1:{args.port}/<name>")
    srv.serve_forever()


if __name__ == "__main__":
    main()

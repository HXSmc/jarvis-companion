#!/usr/bin/env python3
"""Screen mirroring latency probe for the Mac target. Never prints the token.

    screen_latency.py --base URL [--base URL ...] [--seconds 15] [--w 786] [--q 55] [--no-etag]
    screen_latency.py --base URL --tap X,Y [--w 786] [--q 55]

Frame mode: pulls /screen/mac/frame back to back for --seconds per base (with
If-None-Match unless --no-etag) and prints n, fps, round trip p50/p90 ms,
median bytes of changed frames, and status counts.
Tap mode: POSTs one tap at normalized X,Y to /screen/mac/input, then pulls
frames until the first changed one; prints the ack time and that frame's time.
The ios_token is read from the vault in-process (common.config); bases come
from the command line only.
"""
from __future__ import annotations

import argparse
import statistics
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common import config  # noqa: E402

TAP_TIMEOUT_S = 10
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def base_ok(base: str) -> bool:
    """https anywhere, plain http only to loopback: the token never travels in clear."""
    url = urllib.parse.urlsplit(base)
    return url.scheme == "https" or (url.scheme == "http" and url.hostname in LOOPBACK)


def frames(client: httpx.Client, base: str, args) -> str:
    rts, sizes, codes = [], [], {}
    etag = None
    client.get(f"{base}/screen/mac/status")  # warm the connection
    start = time.monotonic()
    while time.monotonic() - start < args.seconds:
        headers = {"If-None-Match": etag} if etag and not args.no_etag else {}
        t = time.monotonic()
        r = client.get(f"{base}/screen/mac/frame", params={"w": args.w, "q": args.q}, headers=headers)
        rts.append((time.monotonic() - t) * 1000)
        codes[r.status_code] = codes.get(r.status_code, 0) + 1
        if r.status_code == 200:
            sizes.append(len(r.content))
            etag = r.headers.get("etag", etag)
    elapsed = time.monotonic() - start
    rts.sort()
    p90 = rts[max(0, int(len(rts) * 0.9) - 1)] if rts else 0.0
    return (f"{base} w={args.w} q={args.q} n={len(rts)} fps={len(rts) / elapsed:.2f} "
            f"rt p50={statistics.median(rts) if rts else 0:.1f}ms p90={p90:.1f}ms "
            f"bytes_med={int(statistics.median(sizes)) if sizes else 0} codes={codes}")


def tap(client: httpx.Client, base: str, args, token: str) -> str:
    x, y = (float(v) for v in args.tap.split(","))
    params = {"w": args.w, "q": args.q}
    etag0 = client.get(f"{base}/screen/mac/frame", params=params).headers.get("etag")
    ack: dict = {}

    def post() -> None:  # its own client: the frame pulls must not queue behind it
        with httpx.Client(timeout=20, headers={"Authorization": f"Bearer {token}"}) as c2:
            sent = time.monotonic()
            ack["sent"] = sent
            r = c2.post(f"{base}/screen/mac/input", json={"events": [{"type": "tap", "x": x, "y": y}]})
            ack["code"], ack["ms"] = r.status_code, (time.monotonic() - sent) * 1000

    worker = threading.Thread(target=post)
    worker.start()
    while "sent" not in ack and worker.is_alive():
        time.sleep(0.001)
    if "sent" not in ack:
        worker.join()
        return f"{base} tap {x},{y} -> POST worker died before sending"
    pulls, changed_ms = 0, None
    while time.monotonic() - ack["sent"] < TAP_TIMEOUT_S:
        headers = {"If-None-Match": etag0} if etag0 else {}
        r = client.get(f"{base}/screen/mac/frame", params=params, headers=headers)
        pulls += 1
        if r.status_code == 200 and r.headers.get("etag") != etag0:
            changed_ms = (time.monotonic() - ack["sent"]) * 1000
            break
    worker.join()
    frame = f"{changed_ms:.0f}ms" if changed_ms is not None else f"none within {TAP_TIMEOUT_S}s"
    acked = f"HTTP {ack['code']} ack {ack['ms']:.0f}ms" if "code" in ack else "POST failed"
    return f"{base} tap {x},{y} -> {acked}, first changed frame {frame} ({pulls} pulls)"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", action="append", required=True, help="gateway base URL (repeatable)")
    ap.add_argument("--seconds", type=float, default=15.0)
    ap.add_argument("--w", type=int, default=786)
    ap.add_argument("--q", type=int, default=55)
    ap.add_argument("--no-etag", action="store_true")
    ap.add_argument("--tap", metavar="X,Y", help="normalized point: time one tap to its first changed frame")
    args = ap.parse_args(argv)
    bad = [b for b in args.base if not base_ok(b)]
    if bad:
        print(f"refusing non-https --base (http is allowed only for loopback): {', '.join(bad)}",
              file=sys.stderr)
        return 2
    token = config.get_token(name="ios_token")
    if not token:
        print("no ios_token in the vault", file=sys.stderr)
        return 3
    with httpx.Client(timeout=20, headers={"Authorization": f"Bearer {token}"}) as client:
        for base in args.base:
            base = base.rstrip("/")
            print(tap(client, base, args, token) if args.tap else frames(client, base, args))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Fake capture helper for tests/test_screen_stream.py: the real stdin/stdout wire, no capture.

Sends one keyframe at start and one per {"keyframe": true} line, a heartbeat
every 100 ms, and exits on stdin EOF. Every keyframe carries the command lines
received so far, so a test can see what reached the helper. Modes:
  --hang         send nothing
  --one-frame    one keyframe, then only silence
  --oversized    claim a 4 MiB + 1 access unit and send no body
  --flood        1 MiB units as fast as they are read
  --ignore-eof   keep running after stdin closes
"""

import struct
import sys
import threading
import time

HEADER = struct.Struct("<IBd")
out = sys.stdout.buffer
lock = threading.Lock()
seen = []


def send(flags: int, au: bytes) -> None:
    with lock:
        out.write(HEADER.pack(len(au), flags, time.time() * 1000) + au)
        out.flush()


def key() -> None:
    send(1, b"\x00\x00\x00\x01\x67KEY" + "".join(seen).encode())


def heartbeat() -> None:
    while True:
        time.sleep(0.1)
        send(0, b"")


print("fake helper up", file=sys.stderr, flush=True)
if "--flood" in sys.argv:
    while True:
        send(1, bytes(1024 * 1024))
if "--oversized" in sys.argv:
    out.write(HEADER.pack(4 * 1024 * 1024 + 1, 1, 0.0))
    out.flush()
elif "--hang" not in sys.argv:
    key()
    if "--one-frame" not in sys.argv:
        threading.Thread(target=heartbeat, daemon=True).start()
for line in sys.stdin:
    seen.append(line)
    if "keyframe" in line:
        key()
if "--ignore-eof" in sys.argv:
    time.sleep(60)

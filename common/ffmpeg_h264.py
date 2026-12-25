"""ffmpeg's FLV output -> H.264 access units in Annex-B, for the live screen stream.

FLV carries each frame's length up front, so a frame is complete as soon as its
bytes arrive; raw H.264 would have to wait for the next frame to find the end.

`python common/ffmpeg_h264.py -- <ffmpeg argv>` runs ffmpeg and speaks the capture
helper wire of gateway/stream.py: <I len><B flags(bit0=key)><d unix ms> + access
unit on stdout, exit on stdin EOF. It cannot steer ffmpeg, so commands on stdin
are ignored. The timestamp is when ffmpeg emitted the frame. No heartbeat: these
captures run at a constant rate, so silence means ffmpeg hangs.
"""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import threading
import time
from typing import BinaryIO, Iterator

MAX_TAG_BYTES = 4 * 1024 * 1024
START_CODE = b"\0\0\0\1"
HEADER = struct.Struct("<IBd")

_VIDEO_TAG = 9
_AVC = 7
_KEYFRAME = 1


class _Malformed(Exception):
    pass


def _take(data: bytes, offset: int, size_bytes: int) -> tuple[bytes, int]:
    """One length-prefixed block and the offset after it."""
    start = offset + size_bytes
    end = start + int.from_bytes(data[offset:start], "big")
    if start > len(data) or end > len(data):
        raise _Malformed
    return data[start:end], end


def _parameter_sets(avcc: bytes) -> bytes:
    """SPS and PPS of an AVCDecoderConfigurationRecord, as Annex-B."""
    if len(avcc) < 7 or avcc[4] & 3 != 3:  # only 4-byte NAL lengths, which is what ffmpeg writes
        raise _Malformed
    out, offset = b"", 6
    for _ in range(avcc[5] & 31):
        sps, offset = _take(avcc, offset, 2)
        out += START_CODE + sps
    if offset >= len(avcc):
        raise _Malformed
    count, offset = avcc[offset], offset + 1
    for _ in range(count):
        pps, offset = _take(avcc, offset, 2)
        out += START_CODE + pps
    return out


def _annex_b(nals: bytes) -> bytes:
    out, offset = [], 0
    while offset < len(nals):
        nal, offset = _take(nals, offset, 4)
        out += (START_CODE, nal)
    return b"".join(out)


def frames(stream: BinaryIO) -> Iterator[tuple[int, bytes]]:
    """(flags, Annex-B access unit) per video frame; bit 0 = keyframe, which then
    starts with SPS and PPS. Ends at EOF and at the first truncated, oversized or
    malformed tag. `stream.read(n)` must block until n bytes or EOF."""
    if stream.read(13)[:3] != b"FLV":
        return
    parameter_sets = b""
    while True:
        header = stream.read(11)
        if len(header) < 11:
            return
        size = int.from_bytes(header[1:4], "big")
        if size > MAX_TAG_BYTES:
            return
        body = stream.read(size)
        if len(body) < size:
            return
        if header[0] & 31 == _VIDEO_TAG and size > 5 and body[0] & 15 == _AVC:
            try:
                if body[1] == 0:
                    parameter_sets = _parameter_sets(body[5:])
                elif body[1] == 1:
                    key = body[0] >> 4 == _KEYFRAME
                    yield int(key), (parameter_sets if key else b"") + _annex_b(body[5:])
            except _Malformed:
                return
        if len(stream.read(4)) < 4:  # previous tag size
            return


def main(argv: list[str]) -> int:
    if argv[:1] != ["--"] or len(argv) < 2:
        print("usage: ffmpeg_h264.py -- <ffmpeg argv>", file=sys.stderr)
        return 2
    proc = subprocess.Popen(argv[1:], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)

    def stop_on_eof() -> None:
        while os.read(0, 4096):  # not sys.stdin: its lock, held here, aborts the interpreter at exit
            pass
        proc.kill()
        proc.wait()
        os._exit(0)

    threading.Thread(target=stop_on_eof, daemon=True).start()
    out = sys.stdout.buffer
    try:
        for flags, au in frames(proc.stdout):
            out.write(HEADER.pack(len(au), flags, time.time() * 1000) + au)
            out.flush()
    finally:
        proc.kill()
        proc.wait()
    return 1  # a capture only ends by itself when it failed


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

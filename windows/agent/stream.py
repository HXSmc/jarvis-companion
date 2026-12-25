"""H.264 capture of this PC for the gateway's live /screen stream.

The gateway sends `stream_start` with a one-time id. A daemon thread then opens
its own WebSocket to /screen/windows/stream/host (shared bearer + X-Stream-Id)
and sends <B flags><d gateway ms> + Annex-B per frame until that socket closes.
ffmpeg does the capture and the NVENC encode with a constant argv; there is no
software encoder. Capture loss (UAC, lock, mode change) ends ffmpeg, so it is
restarted a limited number of times. The id is never logged.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import re
import socket
import struct
import subprocess
import threading
import time

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from common.ffmpeg_h264 import frames

logger = logging.getLogger(__name__)

ID_RE = re.compile(r"[A-Za-z0-9_-]{43}")
FRAME_HEADER = struct.Struct("<Bd")
ENCODER = "h264_nvenc"

RESTART_DELAY_S = 0.5
MAX_RESTARTS = 5
RESTART_WINDOW_S = 30.0
CLOCK_INTERVAL_S = 1.0
SEND_STUCK_S = 10.0  # the gateway stopped reading: capture must not go on behind a blocked send
FFMPEG_SILENT_S = 4.0  # ddagrab repeats frames on a still screen, so silence = hung
CANNOT_STREAM = 4005  # gateway/stream.py: the page then stops asking this PC

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def ffmpeg_path() -> str:
    """JARVIS_FFMPEG (absolute), else WinGet's per-user link. Never a PATH, current
    directory or package folder search: those can pick up another build."""
    configured = os.environ.get("JARVIS_FFMPEG")
    path = configured or os.path.join(
        os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links", "ffmpeg.exe")
    if not os.path.isabs(path) or not os.path.isfile(path):
        raise RuntimeError("JARVIS_FFMPEG is not an absolute path to a file" if configured else "ffmpeg not installed")
    return path


def ffmpeg_argv(ffmpeg: str) -> list[str]:
    """Native size: scale_d3d11 cannot create its texture on the PC's driver."""
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-filter_complex", "ddagrab=framerate=30:draw_mouse=1",
        "-c:v", ENCODER, "-preset", "p4", "-tune", "ull", "-zerolatency", "1", "-delay", "0",
        # The small bufsize caps keyframes: a 117 KB one makes the gateway drop to the next keyframe on a phone link.
        "-rc", "vbr", "-b:v", "6M", "-maxrate", "6M", "-bufsize", "400k", "-bf", "0", "-g", "30",
        "-f", "flv", "-flush_packets", "1", "pipe:1",
    ]


def start(args) -> str:
    """The `stream_start` command: validate, start the stream thread, return at once."""
    stream_id = args.get("id") if isinstance(args, dict) else None
    if not isinstance(stream_id, str) or not ID_RE.fullmatch(stream_id):
        raise ValueError("invalid stream id")
    ffmpeg = ffmpeg_path()
    threading.Thread(target=_stream, args=(ffmpeg, stream_id), name="screen-stream", daemon=True).start()
    return "stream starting"


def _host_endpoint() -> tuple[str, str]:
    from windows.agent import main  # lazy: main imports commands, which imports this module

    base, token = main.load_gateway_url(), main.load_token()
    if not base or not token:
        raise RuntimeError("no gateway URL or token")
    return main._ws_url(base).partition("/ws?")[0] + "/screen/windows/stream/host", token


def _has_encoder(ffmpeg: str) -> bool:
    listing = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], stdin=subprocess.DEVNULL,
                             capture_output=True, timeout=10, creationflags=NO_WINDOW).stdout
    return ENCODER.encode() in listing


def _stream(ffmpeg: str, stream_id: str) -> None:
    try:
        url, token = _host_endpoint()
        headers = {"Authorization": f"Bearer {token}", "X-Stream-Id": stream_id}
        encoder = _has_encoder(ffmpeg)  # before connecting: a cold first run is slow, and the gateway then expects a frame
        with connect(url, additional_headers=headers, compression=None, max_size=4096) as ws:
            if encoder:
                _Capture(ws, ffmpeg).run()
            else:
                logger.error("screen stream: this ffmpeg has no %s", ENCODER)
                ws.close(CANNOT_STREAM)
    except (OSError, RuntimeError, subprocess.SubprocessError, WebSocketException) as exc:
        logger.warning("screen stream ended: %s", type(exc).__name__)


class _Capture:
    """Runs ffmpeg into one open host socket until the socket closes or ffmpeg keeps failing."""

    def __init__(self, ws, ffmpeg: str) -> None:
        self._ws, self._ffmpeg = ws, ffmpeg
        self._closed = threading.Event()
        self._send_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._last_frame = time.monotonic()
        self._rtt_ms, self._offset_ms = float("inf"), 0.0

    def run(self) -> None:
        self._clock_exchange(5.0)  # before the first frame, so its timestamp is already right
        threading.Thread(target=self._watch_socket, name="screen-stream-socket", daemon=True).start()
        starts: collections.deque[float] = collections.deque()
        while not self._closed.is_set():
            now = time.monotonic()
            while starts and now - starts[0] > RESTART_WINDOW_S:
                starts.popleft()
            if len(starts) > MAX_RESTARTS:
                logger.error("screen stream: ffmpeg keeps stopping, giving up")
                return
            starts.append(now)
            self._run_ffmpeg()
            self._closed.wait(RESTART_DELAY_S)

    def _run_ffmpeg(self) -> None:
        self._last_frame = time.monotonic()
        proc = subprocess.Popen(ffmpeg_argv(self._ffmpeg), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        self._proc = proc
        try:
            if self._closed.is_set():  # the socket closed while ffmpeg was starting
                return
            for flags, au in frames(proc.stdout):
                self._last_frame = time.monotonic()
                self._send(FRAME_HEADER.pack(flags, time.time() * 1000 + self._offset_ms) + au)
        finally:
            proc.kill()
            code = proc.wait()
            proc.stdout.close()
        if not self._closed.is_set():
            logger.warning("screen stream: ffmpeg stopped (exit %s)", code)

    def _watch_socket(self) -> None:
        """Clock sync once a second (it is also the heartbeat); kills ffmpeg when the socket
        drops, because a hung or blocked ffmpeg would never notice."""
        try:
            while True:
                self._clock_exchange(CLOCK_INTERVAL_S * 5)
                if time.monotonic() - self._last_frame > FFMPEG_SILENT_S and self._proc:
                    self._proc.kill()  # run() restarts it
                time.sleep(CLOCK_INTERVAL_S)
        except (OSError, ValueError, KeyError, TypeError, WebSocketException):  # TimeoutError is an OSError
            pass
        finally:
            self._cut()

    def _cut(self) -> None:
        """End capture now and wake a thread that is blocked sending to a peer that stopped reading."""
        self._closed.set()
        if self._proc:
            self._proc.kill()
        try:
            self._ws.socket.shutdown(socket.SHUT_RDWR)
        except OSError:  # already closed
            pass

    def _send(self, message: bytes | str) -> None:
        """Two threads send. If one is stuck in it, the other gives up here and cuts the socket."""
        if not self._send_lock.acquire(timeout=SEND_STUCK_S):
            self._cut()
            raise TimeoutError("send blocked")
        try:
            self._ws.send(message)
        finally:
            self._send_lock.release()

    def _clock_exchange(self, timeout: float) -> None:
        """Gateway clock minus ours, from the fastest round trip so far."""
        sent = time.time() * 1000
        self._send(json.dumps({"t": sent}))
        reply = json.loads(self._ws.recv(timeout))
        rtt = time.time() * 1000 - sent
        if rtt < self._rtt_ms:
            self._rtt_ms, self._offset_ms = rtt, reply["s"] - (sent + rtt / 2)

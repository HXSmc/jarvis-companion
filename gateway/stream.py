"""H.264 screen stream: one WebSocket per viewer, encoded video down, small JSON up.

WS /screen/{target}/stream uses the same rule as every /screen socket
(screen.ws_authorized: screen_session cookie + Origin, or the ios bearer). The
JPEG and noVNC routes stay as the page's automatic fallback.

Mac video goes phone -> Mac directly, because relaying it through the box costs
two slow hops. The page's cookie belongs to the box, so it fetches a one-time
ticket (POST /screen/mac/stream/ticket) and exchanges it on the Mac's own origin
(POST /screen/mac/stream/session) for a normal screen_session cookie. A ticket
never opens a socket.

The PC's agent runs its own ffmpeg: `stream_start` hands it a one-time id, and it
answers on WS /ws/windows/stream (shared bearer + that id) with the same frames a
viewer gets. That socket sits next to the agent's /ws because every /screen path but
POST /screen/launch refuses the shared token.

Helper stdout: <I len><B flags><d capture unix ms> little-endian + Annex-B
access unit; len 0 = heartbeat. Helper stdin: JSON lines {"keyframe": true},
{"pause": bool}, {"bitrate": bps}; EOF = exit. Viewer binary messages carry the
same header without len. SCREEN_STREAM_TARGETS (empty by default) is the off switch.

Close codes: 1008 auth, 1009 too big, 4004 viewer cap, 4005 target cannot
stream here, 4006 host died or went silent, 4007 viewer silent.
Nothing here logs a frame, ticket, cookie, Origin or URL.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import re
import secrets
import struct
import sys
import time
from pathlib import Path
from typing import get_args

from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from starlette.requests import ClientDisconnect
from starlette.websockets import WebSocketState

from gateway import screen
from gateway.agents import agent_roundtrip
from mac.voice import router as voice_router

logger = logging.getLogger(__name__)
# uvicorn only configures its own loggers: without a handler the session line never reaches the service log.
if not logger.handlers:
    logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.INFO)

router = APIRouter()  # no prefix: the PC's socket is not under /screen

HELPER_HEADER = struct.Struct("<IBd")
VIEWER_HEADER = struct.Struct("<Bd")
FLAG_KEY = 1

MAX_VIEWERS = 2  # per target; extra -> 4004
MAX_AU_BYTES = 4 * 1024 * 1024
MAX_TEXT_CHARS = 1024
MAX_QUEUED_BYTES = 2 * MAX_AU_BYTES  # frames waiting for one viewer
FIRST_KEY_S = 5.0
HOST_SILENT_S = 5.0
VIEWER_SILENT_S = 10.0
STOP_S = 2.0
HOST_CONNECT_S = 10.0  # stream_start sent -> the PC's socket is here
GATE_INTERVAL_S = 0.015
KEYFRAME_INTERVAL_S = 0.5

START_BITRATE = 1_500_000
MIN_BITRATE = 300_000
MAX_BITRATE = 4_000_000

MAC_HELPER = Path.home() / ".jarvis" / "bin" / "jarvis-screen-stream"
FFMPEG_HELPER = Path(__file__).resolve().parent.parent / "common" / "ffmpeg_h264.py"
FFMPEG = "/usr/bin/ffmpeg"
RENDER_NODE = "/dev/dri/renderD128"

STREAM_OFF_DETAIL = "stream not enabled"
TICKET_REFUSED_DETAIL = "ticket refused"


def enabled(target: str) -> bool:
    """Whether SCREEN_STREAM_TARGETS (read per call) lists this target."""
    names = {name.strip() for name in os.environ.get("SCREEN_STREAM_TARGETS", "").split(",")}
    return target in names


def helper_cmd(target: str) -> list[str] | None:
    """Capture helper argv for a target, or None when this gateway cannot stream it."""
    if target == "mac" and sys.platform == "darwin" and MAC_HELPER.is_file():
        return [str(MAC_HELPER), "--bitrate", str(START_BITRATE)]
    # The gateway unit needs SupplementaryGroups=render to open the render node.
    if target == "minipc" and os.path.isfile(FFMPEG) and os.access(RENDER_NODE, os.R_OK | os.W_OK):
        return [sys.executable, str(FFMPEG_HELPER), "--", *_x11_argv(os.environ.get("SCREEN_STREAM_DISPLAY") or ":1")]
    return None


def _x11_argv(display: str) -> list[str]:
    """Hardware encode of an X display at its own size; noVNC draws the pointer itself."""
    return [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-vaapi_device", RENDER_NODE,
        "-f", "x11grab", "-draw_mouse", "0", "-framerate", "30", "-i", display,
        "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=nv12,hwupload",
        "-c:v", "h264_vaapi", "-async_depth", "1", "-bf", "0", "-g", "30",
        "-rc_mode", "CQP", "-qp", "24",  # the box's VAAPI driver has no bitrate mode
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
        "-f", "flv", "-flush_packets", "1", "pipe:1",
    ]


# --- one-time tickets and the Mac sign-in --------------------------------------

TICKET_TTL_S = 15.0
MAX_TICKETS = 16
TICKET_BODY_S = 5.0
VIEWER_MAC = "viewer:mac"
HOST_WINDOWS = "host:windows"

_TICKET_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_ORIGIN_RE = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?")
_clock = time.monotonic
# ticket -> (purpose, expiry), oldest first. Restart the gateway to reset.
_tickets: dict[str, tuple[str, float]] = {}


def mint_ticket(purpose: str) -> str:
    while len(_tickets) >= MAX_TICKETS:
        del _tickets[next(iter(_tickets))]
    ticket = secrets.token_urlsafe(32)
    _tickets[ticket] = (purpose, _clock() + TICKET_TTL_S)
    return ticket


def redeem_ticket(ticket: str, purpose: str) -> bool:
    """Consume a ticket, whatever the outcome; True if it was live and for this purpose."""
    found, expiry = _tickets.pop(ticket, ("", 0.0))
    return found == purpose and _clock() < expiry


_bad_origin_logged = False


def stream_origins() -> frozenset[str]:
    """Exact https origins from SCREEN_STREAM_ORIGINS; anything else is ignored."""
    entries = {e.strip() for e in os.environ.get("SCREEN_STREAM_ORIGINS", "").split(",")} - {""}
    good = frozenset(e for e in entries if _ORIGIN_RE.fullmatch(e))
    global _bad_origin_logged
    if len(good) != len(entries) and not _bad_origin_logged:
        _bad_origin_logged = True
        logger.error("screen stream: SCREEN_STREAM_ORIGINS has entries that are not https://host[:port]; ignored")
    return good


@router.post("/screen/mac/stream/ticket")
async def stream_ticket(request: Request) -> dict:
    screen._require(request)
    if not enabled("mac"):
        raise HTTPException(status_code=404, detail=STREAM_OFF_DETAIL)
    base = screen._mac_gateway()
    if base is None:
        return {"ticket": mint_ticket(VIEWER_MAC)}
    resp = await screen._mac_forward("POST", "stream/ticket")
    try:
        ticket = resp.json()["ticket"]
    except (ValueError, KeyError, TypeError):
        ticket = None
    if not isinstance(ticket, str) or not _TICKET_RE.fullmatch(ticket):
        raise HTTPException(status_code=503, detail=screen.MAC_OFFLINE_DETAIL)
    return {"ticket": ticket, "base": base}


@router.post("/screen/mac/stream/session")
async def stream_session(request: Request) -> Response:
    """Trade a viewer ticket for the normal screen_session cookie (Mac gateway only)."""
    if not enabled("mac") or screen._mac_gateway():
        raise HTTPException(status_code=404, detail=STREAM_OFF_DETAIL)
    body = b""
    try:  # unauthenticated route: never buffer more than a ticket, wait long for it, or log an aborted request
        async with asyncio.timeout(TICKET_BODY_S):
            async for chunk in request.stream():
                body += chunk
                if len(body) > 64:
                    break
    except (TimeoutError, ClientDisconnect):
        body = b""
    redeemed = redeem_ticket(body.decode("ascii", "replace"), VIEWER_MAC)
    if not redeemed or request.headers.get("origin") not in stream_origins():
        logger.info("screen stream: ticket exchange refused (bad ticket, or Origin not listed)")
        raise HTTPException(status_code=403, detail=TICKET_REFUSED_DETAIL)
    response = Response(status_code=204)
    if screen._authorized(request) != "cookie":  # reopening must not evict a live session
        screen.set_session_cookie(response)
    return response


# --- flow control ----------------------------------------------------------------

class Flow:
    """Ack-based flow control for one viewer. Pure: the caller passes the clock (seconds).

    adaptive hosts (the Mac helper) are paused before they encode and follow a
    bitrate; the others cannot be steered, so their frames are dropped here
    until the link is clear AND the next keyframe arrives.
    """

    # shortcut: fixed bitrate for ffmpeg hosts, restart ffmpeg at a lower rate if the live log shows fps under 10

    MIN_RTT_WINDOW_S = 30.0
    ASSUMED_RTT_MS = 1000.0  # before the first ack: a slow first keyframe must not pile frames behind it

    def __init__(self, now: float, adaptive: bool) -> None:
        self.adaptive = adaptive
        self.viewer_paused = False
        self.bitrate = START_BITRATE
        self._unacked: collections.deque[float] = collections.deque()
        self._rtts: collections.deque[tuple[float, float]] = collections.deque()  # rising rtt, so [0] is the minimum
        self._paused = False
        self._need_key = False
        self._raised = now
        self._cut = float("-inf")

    @property
    def min_rtt(self) -> float:
        return self._rtts[0][1] if self._rtts else self.ASSUMED_RTT_MS

    def oldest_age(self, now: float) -> float:
        return now - self._unacked[0] if self._unacked else 0.0

    def blocked(self, now: float) -> bool:
        return (self.viewer_paused
                or self.oldest_age(now) * 1000 > self.min_rtt + 60
                or len(self._unacked) > max(2, self.min_rtt / 33 + 2))

    def admit(self, now: float, key: bool) -> bool:
        """Whether to forward this frame; a forwarded frame counts as in flight."""
        if not self.adaptive:
            if self.blocked(now):
                self._need_key = True
                return False
            if self._need_key and not key:
                return False
            self._need_key = False
        self._unacked.append(now)
        return True

    def pause_change(self, now: float) -> dict | None:
        want = self.blocked(now)
        if not self.adaptive or want == self._paused:
            return None
        self._paused = want
        return {"pause": want}

    def ack(self, now: float) -> dict | None:
        """Record one ack; returns a bitrate change for the host, if any."""
        if not self._unacked:
            return None
        rtt = (now - self._unacked.popleft()) * 1000
        while self._rtts and self._rtts[-1][1] >= rtt:
            self._rtts.pop()
        self._rtts.append((now, rtt))
        while now - self._rtts[0][0] > self.MIN_RTT_WINDOW_S:
            self._rtts.popleft()
        if not self.adaptive:
            return None
        excess, bitrate = rtt - self.min_rtt, self.bitrate
        if excess > 120 and now - self._cut > max(0.3, self.min_rtt / 500):
            bitrate = max(MIN_BITRATE, int(bitrate * 0.7))
            self._cut = self._raised = now
        elif excess < 60 and now - self._raised > 1 and now - self._cut > 2:
            bitrate = min(MAX_BITRATE, int(bitrate * 1.1))
            self._raised = now
        if bitrate == self.bitrate:
            return None
        self.bitrate = bitrate
        return {"bitrate": bitrate}


# --- capture host -----------------------------------------------------------------

class _Close(Exception):
    """Ends the session with this WebSocket close code."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


class HelperHost:
    """A local capture helper process speaking the stdin/stdout wire above."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc
        self._stderr = b""
        self._stderr_task = asyncio.create_task(self._read_stderr())

    @classmethod
    async def start(cls, argv: list[str]) -> "HelperHost":
        pipe = asyncio.subprocess.PIPE
        return cls(await asyncio.create_subprocess_exec(*argv, stdin=pipe, stdout=pipe, stderr=pipe))

    async def _read_stderr(self) -> None:
        while chunk := await self._proc.stderr.read(4096):
            self._stderr = (self._stderr + chunk)[-4096:]

    async def read(self) -> tuple[int, float, bytes]:
        """One access unit; empty = heartbeat."""
        header = await self._proc.stdout.readexactly(HELPER_HEADER.size)
        length, flags, ts = HELPER_HEADER.unpack(header)
        if length > MAX_AU_BYTES:
            raise _Close(1009)
        return flags, ts, await self._proc.stdout.readexactly(length)

    def send(self, message: dict) -> None:
        self._proc.stdin.write(json.dumps(message).encode() + b"\n")

    async def _discard_stdout(self) -> None:
        while await self._proc.stdout.read(65536):
            pass

    async def stop(self) -> None:
        """stdin EOF asks the helper to exit; kill it after STOP_S; always reap it."""
        self._proc.stdin.close()
        drain = asyncio.create_task(self._discard_stdout())  # a full pipe would block its exit
        try:
            await asyncio.wait_for(self._proc.wait(), STOP_S)
        except asyncio.TimeoutError:
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass
            await self._proc.wait()
        await asyncio.wait([drain, self._stderr_task], timeout=1.0)
        drain.cancel()
        self._stderr_task.cancel()
        lines = self._stderr.decode("utf-8", "replace").strip().splitlines()
        if lines:
            text = "".join(c if c.isprintable() else "?" for c in lines[-1][:200])
            logger.warning("screen stream helper: %s", text)


class AgentHost:
    """The PC's ffmpeg, through the socket its agent opened back to us. It cannot be steered."""

    def __init__(self, ws: WebSocket) -> None:
        self._ws = ws
        self.released = asyncio.Event()

    @classmethod
    async def start(cls) -> "AgentHost":
        host_id = mint_ticket(HOST_WINDOWS)
        waiting = _waiting_hosts[host_id] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(HOST_CONNECT_S):
                reply = await agent_roundtrip(voice_router.request_envelope("stream_start", {"id": host_id}))
                if not reply.get("ok"):  # no ffmpeg, or an agent without this command
                    raise _Close(4005)
                return await waiting
        except BaseException as exc:
            if waiting.done() and not waiting.cancelled():  # it connected, but nobody will read it
                waiting.result().released.set()
            waiting.cancel()
            if isinstance(exc, (HTTPException, TimeoutError)):  # PC offline or no answer
                raise _Close(4006) from None
            raise
        finally:
            _waiting_hosts.pop(host_id, None)
            _tickets.pop(host_id, None)

    async def read(self) -> tuple[int, float, bytes]:
        message = await self._ws.receive()
        if message["type"] == "websocket.disconnect":
            raise _Close(4005 if message.get("code") == 4005 else 4006)  # 4005: ffmpeg has no hardware encoder
        frame = message.get("bytes")
        if frame is None:
            text = message.get("text") or ""
            if len(text) > MAX_TEXT_CHARS:
                raise _Close(1009)
            if reply := _clock_reply(_parse(text)):
                try:
                    await _send(self._ws, reply)
                except (_Close, WebSocketDisconnect):  # the PC went away, not the viewer
                    raise _Close(4006) from None
            return 0, 0.0, b""
        if len(frame) > MAX_AU_BYTES + VIEWER_HEADER.size:
            raise _Close(1009)
        if len(frame) < VIEWER_HEADER.size:
            return 0, 0.0, b""
        flags, ts = VIEWER_HEADER.unpack_from(frame)
        if not _number(ts, 1e15):
            raise _Close(4006)
        return flags & FLAG_KEY, ts, frame[VIEWER_HEADER.size:]

    def send(self, message: dict) -> None:
        """No commands: keyframes come every 30 frames and Flow drops here instead of pausing."""

    async def stop(self) -> None:
        self.released.set()


_waiting_hosts: dict[str, asyncio.Future[AgentHost]] = {}  # host id -> the viewer waiting for it


@router.websocket("/ws/windows/stream")
async def windows_host(ws: WebSocket) -> None:
    host_id = ws.headers.get("x-stream-id", "")
    redeemed = redeem_ticket(host_id, HOST_WINDOWS)
    waiting = _waiting_hosts.get(host_id)
    if screen._authorized(ws) != "shared" or not redeemed or waiting is None:
        await ws.close(code=1008)
        return
    await ws.accept()
    if not waiting.done():  # the viewer may have left during the accept
        host = AgentHost(ws)
        waiting.set_result(host)
        await host.released.wait()
    try:
        await ws.close()
    except (RuntimeError, WebSocketDisconnect):  # the PC already closed
        pass


# --- viewer session ---------------------------------------------------------------

def _number(value: object, limit: float) -> bool:
    return type(value) in (int, float) and 0 <= value <= limit  # NaN and Infinity fail this


def _parse(text: str) -> dict:
    """A JSON object from a peer; anything else is an empty one."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _clock_reply(data: dict) -> str | None:
    return json.dumps({"t": data["t"], "s": time.time() * 1000}) if _number(data.get("t"), 1e15) else None


async def _send(ws: WebSocket, message: bytes | str) -> None:
    try:
        send = ws.send_bytes(message) if isinstance(message, bytes) else ws.send_text(message)
        await asyncio.wait_for(send, VIEWER_SILENT_S)
    except RuntimeError:  # the socket closed under us
        raise _Close(1006) from None
    except asyncio.TimeoutError:  # it stopped reading: a blocked reply must not outlive the silence timer
        raise _Close(4007) from None


class Session:
    """One viewer and its capture host, from accept to cleanup."""

    def __init__(self, ws: WebSocket, target: str, host: HelperHost | AgentHost) -> None:
        self.ws, self.target, self.host = ws, target, host
        self.started = time.monotonic()
        self.flow = Flow(self.started, adaptive=target == "mac")
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.queued_bytes = 0
        self.frames = 0
        self.stats: dict[str, float] = {}
        self.code = 1012  # gateway shutdown, unless a task ends the session first
        self._last_keyframe = float("-inf")

    async def run(self) -> None:
        tasks = [asyncio.create_task(c()) for c in (self._from_viewer, self._from_host, self._to_viewer, self._gate)]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            self.code = self._close_code(next(t for t in tasks if t.done()))
        finally:
            # Shielded: a cancelled handler must still stop and reap the helper.
            await asyncio.shield(asyncio.create_task(self._cleanup(tasks)))

    @staticmethod
    def _close_code(task: asyncio.Task) -> int:
        exc = task.exception()
        if isinstance(exc, (_Close, WebSocketDisconnect)):
            return exc.code
        if isinstance(exc, (asyncio.IncompleteReadError, asyncio.TimeoutError)):
            return 4006
        logger.warning("screen stream: session ended by %s", type(exc).__name__)
        return 1011

    async def _cleanup(self, tasks: list[asyncio.Task]) -> None:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await self.host.stop()
        finally:
            s = self.stats
            logger.info(
                "screen stream: target=%s secs=%d frames=%d p50=%s p95=%s fps=%s hw=%s code=%d",
                self.target, time.monotonic() - self.started, self.frames,
                *(f"{s[k]:g}" if k in s else "-" for k in ("p50", "p95", "fps", "hw")), self.code,
            )

    async def _from_host(self) -> None:
        key_deadline = time.monotonic() + FIRST_KEY_S
        started = False
        while True:
            timeout = HOST_SILENT_S if started else key_deadline - time.monotonic()
            flags, ts, au = await asyncio.wait_for(self.host.read(), timeout)
            if not au:
                continue
            key = bool(flags & FLAG_KEY)
            started = started or key
            if self.flow.admit(time.monotonic(), key):
                message = VIEWER_HEADER.pack(flags, ts) + au
                self.queued_bytes += len(message)
                if self.queued_bytes > MAX_QUEUED_BYTES:
                    raise _Close(4007)
                self.queue.put_nowait(message)

    async def _to_viewer(self) -> None:
        while True:
            message = await self.queue.get()
            await _send(self.ws, message)
            self.queued_bytes -= len(message)
            self.frames += 1

    async def _gate(self) -> None:
        while True:
            now = time.monotonic()
            if self.flow.oldest_age(now) > VIEWER_SILENT_S:
                raise _Close(4007)
            self._command(self.flow.pause_change(now))
            await asyncio.sleep(GATE_INTERVAL_S)

    def _command(self, message: dict | None) -> None:
        if message is not None:
            self.host.send(message)

    async def _from_viewer(self) -> None:
        while True:
            try:
                message = await asyncio.wait_for(self.ws.receive(), VIEWER_SILENT_S)
            except asyncio.TimeoutError:
                raise _Close(4007) from None
            if message["type"] == "websocket.disconnect":
                raise _Close(message.get("code") or 1005)
            text = message.get("text")
            if len(text if text is not None else message.get("bytes") or b"") > MAX_TEXT_CHARS:
                raise _Close(1009)
            await self._handle(_parse(text or ""))

    async def _handle(self, data: dict) -> None:
        now = time.monotonic()
        if data.get("ack") == 1:
            self._command(self.flow.ack(now))
        if data.get("keyframe") is True and now - self._last_keyframe >= KEYFRAME_INTERVAL_S:
            self._last_keyframe = now
            self.host.send({"keyframe": True})
        if isinstance(data.get("pause"), bool):
            self.flow.viewer_paused = data["pause"]
        self._command(self.flow.pause_change(now))
        if isinstance(data.get("stats"), dict):
            self._record_stats(data["stats"])
        if reply := _clock_reply(data):
            await _send(self.ws, reply)

    def _record_stats(self, stats: dict) -> None:
        for name in ("p50", "p95", "fps"):
            if _number(stats.get(name), 100_000):
                self.stats[name] = stats[name]
        if isinstance(stats.get("hw"), bool):
            self.stats["hw"] = int(stats["hw"])


_live = dict.fromkeys(get_args(screen.Target), 0)  # current viewers per target


async def _start_host(target: str) -> HelperHost | AgentHost:
    if target == "windows":
        return await AgentHost.start()
    argv = helper_cmd(target)
    if argv is None:
        raise _Close(4005)
    try:
        return await HelperHost.start(argv)
    except OSError as exc:
        logger.warning("screen stream: helper did not start: %s", type(exc).__name__)
        raise _Close(4005) from None


def _not_started(target: str, code: int) -> int:
    logger.info("screen stream: target=%s code=%d", target, code)
    return code


async def _serve(ws: WebSocket, target: str) -> int:
    """Run one accepted viewer session; returns the close code."""
    # The box never relays Mac video: the phone connects to the Mac directly.
    if not enabled(target) or (target == "mac" and screen._mac_gateway()):
        return _not_started(target, 4005)
    if _live[target] >= MAX_VIEWERS:
        return _not_started(target, 4004)
    _live[target] += 1
    try:
        session = Session(ws, target, await _start_host(target))
        await session.run()
        return session.code
    except _Close as exc:
        return _not_started(target, exc.code)
    finally:
        _live[target] -= 1


@router.websocket("/screen/{target}/stream")
async def stream_ws(ws: WebSocket, target: screen.Target) -> None:
    if not await screen.ws_authorized(ws, stream_origins() if target == "mac" else ()):
        await ws.close(code=1008)
        return
    await ws.accept()
    code = await _serve(ws, target)
    if ws.client_state is WebSocketState.CONNECTED and code != 1006:  # 1006 = already gone
        try:
            await ws.close(code=code)
        except (RuntimeError, WebSocketDisconnect):  # it closed while the helper was stopping
            pass

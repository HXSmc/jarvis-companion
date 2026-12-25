"""H.264 screen stream: auth, ticket exchange, limits, helper lifetime, flow control, logging.

The capture host is tests/fake_stream_helper.py through a monkeypatched
stream.helper_cmd: no GPU, display or real screen."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import io
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fastapi.routing
import httpx
import pytest
import websockets
from fastapi import FastAPI, Request
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect, WebSocketState

from conftest import AUTH_HEADER, IOS_AUTH_HEADER, IOS_TOKEN, TOKEN, WS_HEADERS_KWARG
from common import ffmpeg_h264
from gateway import agents, screen, stream

# TestClient ends its event loop at once, so a finished helper's pipes can be collected after the loop closed.
pytestmark = pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")

HELPER = [sys.executable, str(Path(__file__).with_name("fake_stream_helper.py"))]
BOX_ORIGIN = "https://box.example.invalid:8790"
OWN_BASE = "https://own.example.invalid:8790"


class Helpers:
    """What the gateway spawned: argv to use, and every process it started."""

    def __init__(self) -> None:
        self.args: list[str] = []
        self.procs: list = []

    def alive(self) -> list[int]:
        return [p.pid for p in self.procs if _alive(p.pid)]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.fixture
def helpers(gateway_server, monkeypatch):
    seen = Helpers()
    spawn = asyncio.create_subprocess_exec

    async def recording_spawn(*argv, **kwargs):
        proc = await spawn(*argv, **kwargs)
        seen.procs.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recording_spawn)
    monkeypatch.setattr(stream, "helper_cmd", lambda target: HELPER + seen.args)
    monkeypatch.setenv("SCREEN_STREAM_TARGETS", "mac, windows,minipc")
    monkeypatch.delenv("SCREEN_STREAM_ORIGINS", raising=False)
    monkeypatch.delenv(screen.MAC_GATEWAY_ENV, raising=False)
    monkeypatch.setenv("SCREEN_PUBLIC_BASE", OWN_BASE)
    monkeypatch.setattr(stream, "_tickets", {})
    monkeypatch.setattr(stream, "_live", {t: 0 for t in stream._live})
    monkeypatch.setattr(screen, "_SESSIONS", {})
    return seen


def _client() -> TestClient:
    from gateway.app import app

    return TestClient(app, base_url="https://testserver")


def _cookie() -> dict[str, str]:
    return {"Cookie": f"{screen.SESSION_COOKIE}={screen._mint_session()}"}


def _open(target: str, headers: dict, **kwargs):
    return _client().websocket_connect(f"/screen/{target}/stream", headers=dict(headers), **kwargs)


def _close_code(target: str, headers: dict, **kwargs) -> int:
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with _open(target, headers, **kwargs) as ws:
            while True:
                ws.receive_bytes()
    return exc_info.value.code


def _run(gateway_server, scenario) -> None:
    """Run scenario(connect) against a real uvicorn server; it must leave no helper slot taken."""

    async def main():
        async with gateway_server() as base:
            def connect(target: str = "mac"):
                return websockets.connect(f"ws://{base}/screen/{target}/stream",
                                          **{WS_HEADERS_KWARG: dict(IOS_AUTH_HEADER)})

            await scenario(connect)
        assert not any(stream._live.values())

    asyncio.run(main())


async def _until(condition, seconds: float = 3.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.02)


async def _closed(ws) -> int:
    with contextlib.suppress(websockets.ConnectionClosed):
        while True:
            await asyncio.wait_for(ws.recv(), 8)
    return ws.close_code


# --- auth ------------------------------------------------------------------------

def test_auth_rejects_before_accept_and_spawns_nothing(helpers):
    for headers in ({}, AUTH_HEADER, _cookie(), {**_cookie(), "Origin": "https://evil.example.invalid"},
                    {"Cookie": f"{screen.SESSION_COOKIE}=forged", "Origin": OWN_BASE}):
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with _open("mac", headers):
                pytest.fail("the socket was accepted")
        assert exc_info.value.code in (1008, 403)
    assert helpers.procs == []


@pytest.mark.parametrize("origin", [OWN_BASE, "https://testserver", None])
def test_auth_cookie_with_origin_and_ios_bearer_stream(helpers, origin):
    headers = {**_cookie(), "Origin": origin} if origin else IOS_AUTH_HEADER
    with _open("mac", headers) as ws:
        flags, ts = stream.VIEWER_HEADER.unpack_from(message := ws.receive_bytes())
        assert flags == 1 and abs(time.time() * 1000 - ts) < 10_000
        assert message[stream.VIEWER_HEADER.size:].startswith(b"\0\0\0\1\x67KEY")


def _live_host_headers(monkeypatch) -> dict[str, str]:
    """The shared token with a live one-time id: all that the PC's socket asks for."""
    host_id = stream.mint_ticket(stream.HOST_WINDOWS)
    monkeypatch.setitem(stream._waiting_hosts, host_id, SimpleNamespace(done=lambda: True))
    return {**AUTH_HEADER, "X-Stream-Id": host_id}


def _screen_routes() -> list[tuple[str, str]]:
    """(method or "WS", path) of everything the app serves under /screen."""
    from gateway.app import app

    contexts = getattr(fastapi.routing, "iter_route_contexts", None)  # older FastAPI keeps app.routes flat
    found = set()
    for route in contexts(app.routes) if contexts else app.routes:
        path = getattr(route, "path", None) or ""
        if path == "/screen" or path.startswith("/screen/"):
            found |= {(method, path) for method in getattr(route, "methods", None) or {"WS"}}
    return sorted(found)


SCREEN_BODIES = {"/screen/{target}/input": {"events": [{"type": "text", "text": "x"}]},
                 "/screen/{target}/open": {"name": "Notes"}, "/screen/launch": {"target": "mac"}}


def test_auth_shared_token_is_refused_on_every_screen_route(helpers, monkeypatch):
    routes = _screen_routes()
    assert {"/screen", "/screen/{target}/input", "/screen/minipc/ws", "/screen/{target}/stream"} <= {p for _, p in routes}
    for method, template in routes:
        for target in ("mac", "windows", "minipc") if "{target}" in template else ("",):
            path = template.replace("{target}", target).replace("{path:path}", "core/rfb.js")
            assert "{" not in path, f"teach this test to fill in {template}"
            headers = _live_host_headers(monkeypatch)
            if method == "WS":
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    with _client().websocket_connect(path, headers=headers):
                        pytest.fail(f"{path} accepted the shared token")
                assert exc_info.value.code == 1008, path
                continue
            resp = _client().request(method, path, headers=headers, json=SCREEN_BODIES.get(template))
            if path == "/screen/launch":  # the one older exception: it may push to the phone, never get the boot URL
                assert resp.status_code == 200 and set(resp.json()) == {"pushed"}
                continue
            # the Mac sign-in ignores bearers: it takes only a one-time ticket, which the shared token cannot mint
            detail = stream.TICKET_REFUSED_DETAIL if path.endswith("/stream/session") else screen.SHARED_TOKEN_DETAIL
            assert (resp.status_code, resp.json()["detail"]) == (403, detail), (method, path)
    assert helpers.procs == []


# --- ticket ------------------------------------------------------------------------

def _exchange(ticket: str, origin: str | None = BOX_ORIGIN, headers: dict | None = None):
    headers = {"Content-Type": "text/plain", **(headers or {}), **({"Origin": origin} if origin else {})}
    return _client().post("/screen/mac/stream/session", content=ticket, headers=headers)


@pytest.fixture
def listed(helpers, monkeypatch):
    monkeypatch.setenv("SCREEN_STREAM_ORIGINS", BOX_ORIGIN)
    return helpers


def _mint() -> str:
    resp = _client().post("/screen/mac/stream/ticket", headers=IOS_AUTH_HEADER)
    assert resp.status_code == 200 and set(resp.json()) == {"ticket"}
    return resp.json()["ticket"]


def test_ticket_exchange_sets_the_normal_cookie_and_it_streams(listed):
    resp = _exchange(_mint())
    assert resp.status_code == 204 and resp.content == b""
    set_cookie = resp.headers["set-cookie"]
    for attribute in ("HttpOnly", "Secure", "SameSite=strict", "Path=/screen", "Max-Age=43200"):
        assert attribute in set_cookie
    cookie = {"Cookie": set_cookie.split(";")[0]}
    with _open("mac", {**cookie, "Origin": BOX_ORIGIN}) as ws:
        assert ws.receive_bytes()
    before = dict(screen._SESSIONS)
    again = _exchange(_mint(), headers=cookie)
    assert again.status_code == 204 and "set-cookie" not in again.headers
    assert screen._SESSIONS == before


def test_ticket_reused_forged_expired_or_wrong_purpose_sets_no_cookie(listed, monkeypatch):
    used = _mint()
    assert _exchange(used).status_code == 204
    host = stream.mint_ticket("host:windows")
    expired = _mint()
    refused = [used, "A" * 43, "", "x" * 5000, "\u00e9", host]
    for ticket in refused:
        resp = _exchange(ticket)
        assert resp.status_code == 403 and "set-cookie" not in resp.headers, ticket
        assert not ticket or ticket not in resp.text
    assert host not in stream._tickets
    now = time.monotonic()
    monkeypatch.setattr(stream, "_clock", lambda: now + 16)
    assert _exchange(expired).status_code == 403


@pytest.mark.parametrize("origin", [None, "null", "https://evil.example.invalid", BOX_ORIGIN + ".evil",
                                    BOX_ORIGIN.replace("https", "http"), BOX_ORIGIN + "/"])
def test_ticket_bad_origin_sets_no_cookie_and_consumes_it(listed, origin):
    ticket = _mint()
    resp = _exchange(ticket, origin)
    assert resp.status_code == 403 and "set-cookie" not in resp.headers
    assert _exchange(ticket).status_code == 403  # spent, even with the right Origin


@pytest.mark.parametrize("allow", ["", "*", "http://box.example.invalid:8790", BOX_ORIGIN + "/screen",
                                   "https://*.example.invalid:8790"])
def test_ticket_allow_list_ignores_anything_but_exact_https(listed, monkeypatch, caplog, allow):
    monkeypatch.setenv("SCREEN_STREAM_ORIGINS", allow)
    monkeypatch.setattr(stream, "_bad_origin_logged", False)
    for origin in (BOX_ORIGIN, "*", allow or None):
        assert _exchange(_mint(), origin).status_code == 403
    assert len([r for r in caplog.records if "SCREEN_STREAM_ORIGINS" in r.message]) == (1 if allow else 0)


def _session_request(receive) -> Request:
    return Request({"type": "http", "method": "POST", "path": "/screen/mac/stream/session", "query_string": b"",
                    "headers": [(b"origin", BOX_ORIGIN.encode())]}, receive)


def test_ticket_body_that_aborts_or_never_ends_is_a_quiet_403(listed, monkeypatch):
    monkeypatch.setattr(stream, "TICKET_BODY_S", 0.2)

    async def exchange(*parts):
        parts = list(parts)

        async def receive():
            return parts.pop(0) if parts else await asyncio.sleep(3600)

        with pytest.raises(stream.HTTPException) as exc_info:  # any other error is a traceback in the log
            await asyncio.wait_for(stream.stream_session(_session_request(receive)), 2)
        assert exc_info.value.status_code == 403

    ticket = {"type": "http.request", "body": _mint().encode(), "more_body": True}
    asyncio.run(exchange({**ticket, "body": b"x"}, {"type": "http.disconnect"}))
    asyncio.run(exchange(ticket))


@pytest.mark.parametrize("content_type", [None, "text/plain"])
def test_cookie_input_needs_a_json_content_type(helpers, monkeypatch, content_type):
    """Tailnet pages are same-site, so the Mac cookie rides their no-cors POSTs. Those cannot send
    a JSON Content-Type, and FastAPI's strict_content_type (default since 0.132.0) refuses the rest."""
    from mac.screen import driver

    typed = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(driver, "send_events", lambda events, **kwargs: typed.append(events))
    body = json.dumps({"events": [{"type": "text", "text": "x"}]})

    def post(content_type):
        headers = {**_cookie(), **({"Content-Type": content_type} if content_type else {})}
        return _client().post("/screen/mac/input", content=body, headers=headers).status_code

    assert post(content_type) == 422 and typed == []
    assert post("application/json") == 200 and len(typed) == 1


def test_ticket_never_opens_the_socket(listed):
    for shape in ({"headers": {"Origin": BOX_ORIGIN, "Authorization": f"Bearer {_mint()}"}},
                  {"headers": {"Origin": BOX_ORIGIN, "X-Stream-Id": _mint()}},
                  {"headers": {"Origin": BOX_ORIGIN, "Cookie": f"{screen.SESSION_COOKIE}={_mint()}"}},
                  {"headers": {"Origin": BOX_ORIGIN}, "subprotocols": [_mint()]}):
        assert _close_code("mac", **shape) in (1008, 403)
    with pytest.raises(WebSocketDisconnect):
        with _client().websocket_connect(f"/screen/mac/stream?ticket={_mint()}", headers={"Origin": BOX_ORIGIN}):
            pass
    assert listed.procs == []


def test_ticket_origin_opens_only_the_mac_stream(listed):
    headers = {**_cookie(), "Origin": BOX_ORIGIN}
    for path in ("/screen/minipc/ws", "/screen/windows/stream", "/screen/minipc/stream"):
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with _client().websocket_connect(path, headers=dict(headers)):
                pytest.fail(f"{path} accepted the listed Origin")
        assert exc_info.value.code in (1008, 403)


def test_ticket_mint_needs_screen_auth_and_is_capped(listed):
    assert _client().post("/screen/mac/stream/ticket").status_code == 401
    assert _client().post("/screen/mac/stream/ticket", headers=AUTH_HEADER).status_code == 403
    first = _mint()
    for _ in range(stream.MAX_TICKETS):
        _mint()
    assert len(stream._tickets) == stream.MAX_TICKETS
    assert _exchange(first).status_code == 403  # the oldest was evicted


@pytest.mark.parametrize("answer, status", [("T" * 43, 200), (None, 503), ("short", 503), (7, 503)])
def test_ticket_box_returns_the_macs_ticket_and_base(helpers, monkeypatch, answer, status):
    mac = FastAPI()
    seen = []

    if answer is not None:  # None = an older Mac gateway without the route
        @mac.post("/screen/mac/stream/ticket")
        async def ticket(request: Request):
            seen.append(request.headers.get("authorization"))
            return {"ticket": answer}

    monkeypatch.setenv(screen.MAC_GATEWAY_ENV, "https://mac.example.invalid:8790")
    monkeypatch.setattr(screen, "_mac_client", lambda: httpx.AsyncClient(transport=httpx.ASGITransport(app=mac)))
    resp = _client().post("/screen/mac/stream/ticket", headers=IOS_AUTH_HEADER)
    assert resp.status_code == status and IOS_TOKEN not in resp.text
    if status == 200:
        assert resp.json() == {"ticket": answer, "base": "https://mac.example.invalid:8790"}
        assert seen == [f"Bearer {IOS_TOKEN}"]


def test_ticket_box_mac_down_is_503_and_box_never_relays(helpers, monkeypatch):
    def down(request):
        raise httpx.ConnectError("down")

    monkeypatch.setenv(screen.MAC_GATEWAY_ENV, "https://mac.example.invalid:8790")
    monkeypatch.setenv("SCREEN_STREAM_ORIGINS", BOX_ORIGIN)
    monkeypatch.setattr(screen, "_mac_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(down)))
    assert _client().post("/screen/mac/stream/ticket", headers=IOS_AUTH_HEADER).status_code == 503
    assert _close_code("mac", IOS_AUTH_HEADER) == 4005
    assert _exchange(stream.mint_ticket(stream.VIEWER_MAC)).status_code == 404
    assert helpers.procs == []


# --- limits ------------------------------------------------------------------------

def test_oversized_access_unit_closes_1009_without_its_body(helpers):
    helpers.args = ["--oversized"]  # sends no body: reading it would end in 4006 instead
    assert _close_code("mac", IOS_AUTH_HEADER) == 1009


class StuckViewer:
    """A viewer that keeps sending but never reads: every send to it blocks."""

    def __init__(self, *messages: str) -> None:
        self.messages = list(messages)

    async def receive(self):
        if not self.messages:
            await asyncio.sleep(0.05)
        return {"type": "websocket.receive", "text": self.messages.pop(0) if self.messages else '{"ack":1}'}

    async def send_bytes(self, message):
        await asyncio.sleep(3600)

    async def send_text(self, message):
        await asyncio.sleep(3600)


def test_stuck_viewer_that_never_reads_a_reply_is_closed(helpers, monkeypatch):
    """The clock reply blocks the reader, so the reader's own silence timer cannot run."""
    monkeypatch.setattr(stream, "VIEWER_SILENT_S", 0.5)

    class AcksItsOnlyFrame(StuckViewer):
        def __init__(self):
            super().__init__('{"ack":1}', '{"t":1}')
            self.got_frame = asyncio.Event()

        async def receive(self):
            await self.got_frame.wait()  # nothing is left unacked, so only the reply can time out
            return await super().receive()

        async def send_bytes(self, message):
            self.got_frame.set()

    async def main():
        code = await asyncio.wait_for(stream._serve(AcksItsOnlyFrame(), "mac"), 4)
        assert code == 4007 and not helpers.alive() and stream._live["mac"] == 0

    asyncio.run(main())


def test_stuck_viewer_cannot_queue_unbounded_frames(helpers, monkeypatch):
    """Forged acks hide the unread frames from the flow control; the byte limit still holds."""
    sessions = []
    init = stream.Session.__init__
    monkeypatch.setattr(stream.Session, "__init__", lambda self, *a: (init(self, *a), sessions.append(self))[0])
    helpers.args = ["--flood"]

    async def main():
        started = time.monotonic()
        code = await asyncio.wait_for(stream._serve(StuckViewer(*['{"ack":1}'] * 1000), "mac"), 9)
        assert code == 4007 and time.monotonic() - started < 8  # well before the send timeout
        assert not helpers.alive()

    asyncio.run(main())
    assert sessions[0].queued_bytes <= stream.MAX_QUEUED_BYTES + 1024 * 1024 + stream.VIEWER_HEADER.size


def test_sent_frames_do_not_count_as_queued(helpers, gateway_server, monkeypatch):
    monkeypatch.setattr(stream, "MAX_QUEUED_BYTES", 400)
    monkeypatch.setattr(stream, "KEYFRAME_INTERVAL_S", 0)

    async def scenario(connect):
        async with connect() as ws:
            total = len(await ws.recv())
            for _ in range(8):
                await ws.send('{"ack":1}')
                await ws.send('{"keyframe":true}')
                total += len(await asyncio.wait_for(ws.recv(), 3))
            assert total > 400

    _run(gateway_server, scenario)


def test_text_limit(helpers, gateway_server):
    async def scenario(connect):
        async with connect() as ws:
            await ws.recv()
            for junk in ("[" * 1024, "not json", "7", '{"unknown": 1}', b"\x00"):
                await ws.send(junk)
            await ws.send('{"t": 5}')
            reply = json.loads(await asyncio.wait_for(ws.recv(), 3))
            assert reply["t"] == 5 and abs(reply["s"] - time.time() * 1000) < 10_000
            await ws.send("x" * 1025)
            assert await _closed(ws) == 1009

    _run(gateway_server, scenario)


def test_cap_third_viewer_4004_and_the_first_two_keep_streaming(helpers, gateway_server):
    async def scenario(connect):
        async with connect() as one, connect() as two:
            await one.recv(), await two.recv()
            async with connect() as three:
                assert await _closed(three) == 4004
            async with connect("minipc") as other:  # the cap is per target
                assert await other.recv()
            for ws in (one, two):
                await ws.send('{"ack":1}')
                await ws.send('{"keyframe":true}')
                assert (await asyncio.wait_for(ws.recv(), 3))[0] == 1

    _run(gateway_server, scenario)


# --- lifetime ------------------------------------------------------------------------

@pytest.mark.parametrize("args", [[], ["--ignore-eof"]])
def test_helper_stops_after_a_clean_close(helpers, gateway_server, args):
    helpers.args = args

    async def scenario(connect):
        async with connect() as ws:
            await ws.recv()
            assert helpers.alive()
        await _until(lambda: not helpers.alive())

    _run(gateway_server, scenario)


def test_helper_stops_when_the_viewer_vanishes(helpers, gateway_server, monkeypatch):
    monkeypatch.setattr(stream, "VIEWER_SILENT_S", 0.5)

    async def scenario(connect):
        ws = await connect()
        await ws.recv()
        ws.transport.pause_reading()  # TCP stays open, nothing more is sent
        await _until(lambda: not helpers.alive())
        ws.transport.abort()

    _run(gateway_server, scenario)


def test_helper_stops_when_the_handler_is_cancelled(helpers):
    class SilentViewer:
        async def receive(self):
            await asyncio.sleep(60)

        async def send_bytes(self, message):
            self.got = message

    async def main():
        task = asyncio.create_task(stream._serve(SilentViewer(), "mac"))
        await _until(helpers.alive)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not helpers.alive() and stream._live["mac"] == 0

    asyncio.run(main())


def test_orphan_helper_exits_when_its_parent_is_killed():
    code = ("import subprocess,sys,time;"
            "p=subprocess.Popen(sys.argv[1:],stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
            "print(p.pid,flush=True);time.sleep(60)")
    parent = subprocess.Popen([sys.executable, "-c", code, *HELPER], stdout=subprocess.PIPE)
    pid = int(parent.stdout.readline())
    assert _alive(pid)
    parent.send_signal(signal.SIGKILL)
    parent.wait()
    parent.stdout.close()
    deadline = time.monotonic() + 3
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(pid)


def test_silent_helper_closes_4006(helpers, monkeypatch):
    monkeypatch.setattr(stream, "FIRST_KEY_S", 0.4)
    monkeypatch.setattr(stream, "HOST_SILENT_S", 0.4)
    for args in (["--hang"], ["--one-frame"]):
        helpers.args = args
        assert _close_code("mac", IOS_AUTH_HEADER) == 4006


def test_silent_screen_with_heartbeats_stays_connected(helpers, gateway_server, monkeypatch):
    monkeypatch.setattr(stream, "FIRST_KEY_S", 5)
    monkeypatch.setattr(stream, "HOST_SILENT_S", 0.5)

    async def scenario(connect):
        async with connect() as ws:
            await ws.recv()
            await ws.send('{"ack":1}')
            with pytest.raises(asyncio.TimeoutError):  # heartbeats are not forwarded either
                await asyncio.wait_for(ws.recv(), 1.5)
            assert ws.close_code is None

    _run(gateway_server, scenario)


# --- flow control ------------------------------------------------------------------------

def test_flow_pauses_once_on_an_old_frame_and_resumes_on_ack():
    flow = stream.Flow(0.0, adaptive=True)
    flow.admit(0.0, True)
    assert flow.ack(0.1) is None and flow.min_rtt == pytest.approx(100)
    flow.admit(1.0, False)
    assert flow.pause_change(1.15) is None
    assert flow.pause_change(1.17) == {"pause": True}
    assert flow.pause_change(1.18) is None
    flow.ack(1.2)
    assert flow.pause_change(1.2) == {"pause": False}
    for _ in range(6):  # limit is max(2, 100/33 + 2) = 5.03 in flight
        flow.admit(2.0, False)
    assert flow.pause_change(2.0) == {"pause": True}


def test_flow_viewer_pause_uses_the_same_path():
    flow = stream.Flow(0.0, adaptive=True)
    flow.viewer_paused = True
    assert flow.pause_change(0.0) == {"pause": True}
    flow.viewer_paused = False
    assert flow.pause_change(0.1) == {"pause": False}


def test_flow_bitrate_falls_and_recovers_inside_its_limits():
    flow, now, seen = stream.Flow(0.0, adaptive=True), 0.0, []

    def frame(rtt_s: float) -> None:
        nonlocal now
        flow.admit(now, False)
        now += rtt_s
        if change := flow.ack(now):
            seen.append(change["bitrate"])

    frame(0.05)
    for _ in range(20):
        frame(0.5)
    assert seen[0] == 1_050_000 and seen[-1] == stream.MIN_BITRATE and seen == sorted(seen, reverse=True)
    low = len(seen)
    for _ in range(1200):
        frame(0.05)
    assert seen[-1] == stream.MAX_BITRATE and seen[low:] == sorted(seen[low:])
    assert all(stream.MIN_BITRATE <= b <= stream.MAX_BITRATE for b in seen)


def test_flow_min_rtt_forgets_samples_older_than_30_s():
    flow = stream.Flow(0.0, adaptive=True)
    for sent, rtt in ((0.0, 0.02), (20.0, 0.2), (30.5, 0.3)):
        flow.admit(sent, False)
        flow.ack(sent + rtt)
    assert flow.min_rtt == pytest.approx(200)


def test_flow_ffmpeg_host_drops_until_unblocked_and_a_keyframe():
    flow = stream.Flow(0.0, adaptive=False)
    assert flow.admit(0.0, True)
    flow.ack(0.05)
    assert flow.admit(1.0, False)
    assert not flow.admit(1.2, False)  # blocked: the last frame is 200 ms old
    assert not flow.admit(1.2, True)   # still blocked, even for a keyframe
    assert flow.ack(1.21) is None      # never a bitrate or pause command
    assert flow.pause_change(1.21) is None
    assert not flow.admit(1.3, False)  # unblocked, but the decoder missed frames
    assert flow.admit(1.4, True)
    assert flow.admit(1.41, False)


def test_flow_pauses_the_helper_when_acks_just_stop(helpers, gateway_server):
    """No viewer message triggers it: only the timer sees that a frame got old."""
    async def scenario(connect):
        async with connect() as ws:
            await ws.recv()
            await ws.send('{"ack":1}')  # a real, short round trip replaces the assumed 1 s
            await ws.send('{"keyframe":true}')
            await ws.recv()
            await asyncio.sleep(stream.KEYFRAME_INTERVAL_S + 0.2)
            await ws.send('{"keyframe":true}')
            assert b'"pause": true' in await asyncio.wait_for(ws.recv(), 3)

    _run(gateway_server, scenario)


def test_silent_acks_close_4007_although_the_viewer_still_talks(helpers, gateway_server, monkeypatch):
    monkeypatch.setattr(stream, "VIEWER_SILENT_S", 0.5)

    async def scenario(connect):
        async with connect() as ws:
            with contextlib.suppress(websockets.ConnectionClosed):
                for _ in range(30):
                    await ws.send('{"t":1}')
                    await asyncio.sleep(0.1)
            assert ws.close_code == 4007

    _run(gateway_server, scenario)


def test_flow_commands_reach_the_helper(helpers, gateway_server):
    async def scenario(connect):
        async with connect() as ws:
            await ws.recv()
            await ws.send('{"ack":1}')
            await ws.send('{"pause":true}')
            await ws.send('{"pause":false}')
            await ws.send('{"keyframe":true}')
            await ws.send('{"keyframe":true}')  # under 500 ms later: ignored
            message = await asyncio.wait_for(ws.recv(), 3)
            assert message.endswith(b'{"pause": true}\n{"pause": false}\n{"keyframe": true}\n')
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.4)

    _run(gateway_server, scenario)


# --- logging and the off switch ---------------------------------------------------------------

def test_log_one_summary_line_and_no_secrets(listed, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    ticket, host_id = _mint(), stream.mint_ticket("host:windows")
    cookie = _exchange(ticket).headers["set-cookie"].split(";")[0]
    _exchange(host_id)
    with _open("mac", {"Cookie": cookie, "Origin": BOX_ORIGIN}) as ws:
        ws.receive_bytes()
        ws.send_text('{"stats":{"p50":88,"p95":170,"fps":24.6,"hw":true}}')
        for bad in ('{"p50":NaN}', '{"p50":"88"}', '{"p95":1e9}', '{"fps":-1}', '{"hw":1}', '{"p50":true}',
                    '{"p95":Infinity}', '{"x":"INJECTED"}', '"INJECTED"', '{"p50":%s}' % ("9" * 900)):
            ws.send_text('{"stats":%s}' % bad)
        ws.send_text('{"t":1}')
        ws.receive_text()
        ws.close(1000)
        deadline = time.monotonic() + 3
        while listed.alive() and time.monotonic() < deadline:
            time.sleep(0.02)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("screen stream: target=")]
    assert len(lines) == 1
    assert re.fullmatch(r"screen stream: target=mac secs=\d+ frames=1 p50=88 p95=170 fps=24.6 hw=1 code=1000", lines[0])
    for secret in (ticket, host_id, cookie.split("=", 1)[1], BOX_ORIGIN, IOS_TOKEN, TOKEN, "INJECTED"):
        assert secret not in caplog.text


def test_log_a_session_that_never_starts(helpers, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("SCREEN_STREAM_TARGETS", "windows,minipc")
    assert _close_code("mac", IOS_AUTH_HEADER) == 4005
    monkeypatch.setattr(stream, "helper_cmd", lambda target: None)
    assert _close_code("minipc", IOS_AUTH_HEADER) == 4005
    monkeypatch.setitem(stream._live, "minipc", stream.MAX_VIEWERS)
    assert _close_code("minipc", IOS_AUTH_HEADER) == 4004
    assert _close_code("windows", IOS_AUTH_HEADER) == 4006  # no agent is connected
    assert [r.getMessage() for r in caplog.records if r.name == "gateway.stream"] == [
        "screen stream: target=mac code=4005", "screen stream: target=minipc code=4005",
        "screen stream: target=minipc code=4004", "screen stream: target=windows code=4006"]


def test_log_a_refused_ticket_exchange_without_the_ticket_or_origin(listed, caplog):
    caplog.set_level(logging.INFO)
    ticket = _mint()
    assert _exchange(ticket, "https://evil.example.invalid").status_code == 403
    lines = [r.getMessage() for r in caplog.records if r.name == "gateway.stream"]
    assert len(lines) == 1 and lines[0].startswith("screen stream: ticket exchange refused")
    assert ticket not in lines[0] and "evil" not in lines[0]


class GoneSocket:
    """A peer that left: Starlette's close() raises WebSocketDisconnect."""

    client_state = WebSocketState.CONNECTED

    async def accept(self):
        pass

    async def close(self, code=1000):
        raise WebSocketDisconnect(1006)


def test_close_to_a_viewer_that_is_gone_is_quiet(monkeypatch):
    async def answer(value, *args):
        return value

    monkeypatch.setattr(screen, "ws_authorized", lambda *args: answer(True))
    monkeypatch.setattr(stream, "_serve", lambda *args: answer(4006))
    asyncio.run(stream.stream_ws(GoneSocket(), "windows"))


def test_log_session_line_is_visible_under_plain_uvicorn():
    """uvicorn leaves other loggers at WARNING with no handler."""
    code = ("import uvicorn, gateway.stream as s; uvicorn.Config('x:y').configure_logging();"
            "s.logger.info('screen stream: target=mac')")
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parent.parent,
                          capture_output=True, text=True, timeout=30)
    assert done.stderr.splitlines()[-1] == "screen stream: target=mac", done.stderr


def test_log_helper_stderr_is_one_short_line(helpers, caplog):
    async def main():
        code = "import sys; sys.stderr.write('first\\n' + 'x' * 9000 + '\\n' + 'y\\x1b' * 300)"
        await (await stream.HelperHost.start([sys.executable, "-c", code])).stop()

    asyncio.run(main())
    assert [r.getMessage() for r in caplog.records if r.name == "gateway.stream"] == ["screen stream helper: " + "y?" * 100]


def test_off_switch_unset_targets_close_4005_and_jpeg_still_works(helpers, monkeypatch):
    from mac.screen import driver

    monkeypatch.delenv("SCREEN_STREAM_TARGETS")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(driver, "capture_jpeg", lambda w, q: (b"jpeg", w, q))
    for target in ("mac", "windows", "minipc"):
        assert _close_code(target, IOS_AUTH_HEADER) == 4005
    client = _client()
    assert client.post("/screen/mac/stream/ticket", headers=IOS_AUTH_HEADER).status_code == 404
    assert _exchange(stream.mint_ticket(stream.VIEWER_MAC)).status_code == 404
    assert client.get("/screen/mac/frame", headers=IOS_AUTH_HEADER).content == b"jpeg"
    assert helpers.procs == []


def test_off_switch_screen_control_removes_the_routes(helpers, monkeypatch):
    import gateway.app as app_module

    monkeypatch.setenv("SCREEN_CONTROL", "0")
    try:
        client = TestClient(importlib.reload(app_module).app)
        for path in ("/screen/mac/stream/ticket", "/screen/mac/stream/session"):
            assert client.post(path, headers=IOS_AUTH_HEADER).status_code == 404
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/screen/mac/stream", headers=dict(IOS_AUTH_HEADER)):
                pass
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/windows/stream", headers=_live_host_headers(monkeypatch)):
                pass
    finally:
        monkeypatch.delenv("SCREEN_CONTROL")
        importlib.reload(app_module)
    assert helpers.procs == []


def test_no_helper_for_a_target_closes_4005(helpers, monkeypatch):
    monkeypatch.setattr(stream, "helper_cmd", lambda target: None)
    assert _close_code("mac", IOS_AUTH_HEADER) == 4005
    monkeypatch.setattr(stream, "helper_cmd", lambda target: ["/nonexistent/helper"])
    assert _close_code("mac", IOS_AUTH_HEADER) == 4005


# --- Windows host ---------------------------------------------------------------------------

def _pc(gateway_server, scenario) -> None:
    """scenario(connect, next_command, host): a fake PC agent on the real gateway.

    next_command() answers and returns the next command; host(id, headers) opens the stream socket."""

    async def main():
        async with gateway_server() as base:
            def dial(path, headers):
                return websockets.connect(f"ws://{base}{path}", **{WS_HEADERS_KWARG: dict(headers)})

            async with dial("/ws?role=windows", AUTH_HEADER) as agent:
                async def next_command(ok=True, data="stream starting"):
                    message = json.loads(await asyncio.wait_for(agent.recv(), 3))
                    await agent.send(json.dumps({"id": message["id"], "ok": ok, "data": data}))
                    return message["payload"]

                def host(stream_id, headers=AUTH_HEADER):
                    extra = {} if stream_id is None else {"X-Stream-Id": stream_id}
                    return dial("/ws/windows/stream", {**headers, **extra})

                await scenario(lambda: dial("/screen/windows/stream", IOS_AUTH_HEADER), next_command, host)
        await _until(lambda: not any(stream._live.values()))
        assert stream._waiting_hosts == {} and stream._tickets == {}

    asyncio.run(main())


FRAME = stream.VIEWER_HEADER.pack(1, 1.7e12) + b"\0\0\0\1\x67KEY"


def test_windows_host_frames_reach_the_viewer_and_closing_it_closes_the_host(helpers, gateway_server):
    async def scenario(connect, next_command, host):
        async with connect() as viewer:
            command = await next_command()
            assert command["cmd"] == "stream_start" and set(command["args"]) == {"id"}
            async with host(command["args"]["id"]) as pc:
                await pc.send('{"t": 7}')
                assert json.loads(await pc.recv())["t"] == 7
                await pc.send(FRAME)
                assert await asyncio.wait_for(viewer.recv(), 3) == FRAME
                await viewer.close()
                started = time.monotonic()
                await _closed(pc)
                assert time.monotonic() - started < 1

    _pc(gateway_server, scenario)
    assert helpers.procs == []


def test_windows_host_rejects_bad_bearers_and_ids_before_accept(helpers, gateway_server):
    async def refused(connection):
        with pytest.raises(websockets.InvalidStatus) as exc_info:
            async with connection:
                pass
        assert exc_info.value.response.status_code == 403

    async def scenario(connect, next_command, host):
        for headers in ({}, {"Authorization": "Bearer wrong"}, IOS_AUTH_HEADER, _cookie()):
            async with connect() as viewer:
                await refused(host((await next_command())["args"]["id"], headers))
                await viewer.close()
            await _until(lambda: not stream._live["windows"])
        for stream_id in (None, "", "A" * 43, stream.mint_ticket(stream.VIEWER_MAC), stream.mint_ticket(stream.HOST_WINDOWS)):
            await refused(host(stream_id))  # the last one is live, but no viewer waits for it
        async with connect() as viewer:
            stream_id = (await next_command())["args"]["id"]
            async with host(stream_id) as pc:
                await pc.send(FRAME)
                await viewer.recv()
                await refused(host(stream_id))

    _pc_quick(gateway_server, scenario)


def _pc_quick(gateway_server, scenario) -> None:
    connect_s, stream.HOST_CONNECT_S = stream.HOST_CONNECT_S, 1.0
    try:
        _pc(gateway_server, scenario)
    finally:
        stream.HOST_CONNECT_S = connect_s


def test_windows_host_expired_id_is_rejected(helpers, gateway_server, monkeypatch):
    async def scenario(connect, next_command, host):
        async with connect():
            stream_id = (await next_command())["args"]["id"]
            now = time.monotonic()
            monkeypatch.setattr(stream, "_clock", lambda: now + 16)
            with pytest.raises(websockets.InvalidStatus):
                async with host(stream_id):
                    pass

    _pc_quick(gateway_server, scenario)


@pytest.mark.parametrize("host_code, viewer_code", [(1000, 4006), (1011, 4006), (4005, 4005)])
def test_windows_host_close_reaches_the_viewer(helpers, gateway_server, host_code, viewer_code):
    async def scenario(connect, next_command, host):
        async with connect() as viewer:
            async with host((await next_command())["args"]["id"]) as pc:
                await pc.send(FRAME)
                await pc.close(host_code)
            assert await _closed(viewer) == viewer_code

    _pc(gateway_server, scenario)


@pytest.mark.parametrize("message", [b"\1" + b"x" * (stream.MAX_AU_BYTES + 9), "x" * 1025])
def test_windows_host_oversized_message_ends_1009(helpers, gateway_server, message):
    async def scenario(connect, next_command, host):
        async with connect() as viewer:
            async with host((await next_command())["args"]["id"]) as pc:
                await pc.send(message)
                assert await _closed(viewer) == 1009

    _pc(gateway_server, scenario)


def test_windows_host_old_agent_4005_and_no_show_4006(helpers, gateway_server):
    async def scenario(connect, next_command, host):
        async with connect() as viewer:
            await next_command(ok=False, data="refused")
            assert await _closed(viewer) == 4005
        async with connect() as viewer:
            await next_command()  # agrees, then never connects
            assert await _closed(viewer) == 4006

    _pc_quick(gateway_server, scenario)


def test_windows_host_that_connects_for_a_refused_viewer_is_closed(helpers, gateway_server):
    async def main():
        async with gateway_server() as base:
            def dial(path, headers):
                return websockets.connect(f"ws://{base}{path}", **{WS_HEADERS_KWARG: dict(headers)})

            async with dial("/ws?role=windows", AUTH_HEADER) as agent, dial("/screen/windows/stream", IOS_AUTH_HEADER) as viewer:
                message = json.loads(await agent.recv())
                stream_id = message["payload"]["args"]["id"]
                async with dial("/ws/windows/stream", {**AUTH_HEADER, "X-Stream-Id": stream_id}) as pc:
                    await agent.send(json.dumps({"id": message["id"], "ok": False, "data": "error"}))
                    assert await _closed(viewer) == 4005
                    assert await asyncio.wait_for(_closed(pc), 1) == 1000

    asyncio.run(main())


def test_minipc_helper_needs_the_render_node_and_only_encodes_in_hardware(monkeypatch, tmp_path):
    monkeypatch.setattr(stream, "RENDER_NODE", str(tmp_path / "none"))
    assert stream.helper_cmd("minipc") is None
    for name in ("RENDER_NODE", "FFMPEG"):
        (tmp_path / name).write_text("")
        monkeypatch.setattr(stream, name, str(tmp_path / name))
    monkeypatch.setenv("SCREEN_STREAM_DISPLAY", ":7")
    argv = stream.helper_cmd("minipc")
    assert argv[:4] == [sys.executable, str(stream.FFMPEG_HELPER), "--", str(tmp_path / "FFMPEG")]
    assert stream.FFMPEG_HELPER.is_file()
    assert argv[argv.index("-i") + 1] == ":7" and argv[argv.index("-c:v") + 1] == "h264_vaapi"
    assert "-rc_mode CQP -qp 24" in " ".join(argv) and "-b:v" not in argv
    assert argv[argv.index("-draw_mouse") + 1] == "0"
    assert stream.helper_cmd("windows") is None


def test_windows_host_that_is_gone_at_close_is_quiet(monkeypatch):
    class GoneHost(GoneSocket):
        headers = {"x-stream-id": stream.mint_ticket(stream.HOST_WINDOWS)}

    async def main():
        waiting = asyncio.get_running_loop().create_future()
        waiting.cancel()  # the viewer left during the accept
        monkeypatch.setitem(stream._waiting_hosts, GoneHost.headers["x-stream-id"], waiting)
        await stream.windows_host(GoneHost())

    monkeypatch.setattr(screen, "_authorized", lambda ws: "shared")
    asyncio.run(main())


def test_windows_host_offline_pc_is_4006_and_the_shared_token_cannot_ask(helpers):
    assert _close_code("windows", IOS_AUTH_HEADER) == 4006
    assert "stream_start" not in agents.SHARED_CMD_ALLOWLIST


# --- FLV framer ---------------------------------------------------------------------------------

SPS, PPS, IDR, DELTA = b"\x67\x64\0\x28sps", b"\x68pps", b"\x65" + b"i" * 300, b"\x41d"


def _tag(body: bytes, kind: int = 9) -> bytes:
    return bytes([kind]) + len(body).to_bytes(3, "big") + bytes(7) + body + (11 + len(body)).to_bytes(4, "big")


def _nals(*nals: bytes) -> bytes:
    return b"".join(len(n).to_bytes(4, "big") + n for n in nals)


AVCC = (b"\1\x64\0\x28\xff\xe1" + len(SPS).to_bytes(2, "big") + SPS + b"\1" + len(PPS).to_bytes(2, "big") + PPS)
FLV_HEAD = b"FLV\1\1\0\0\0\x09" + bytes(4) + _tag(b"onMetaData", 18) + _tag(b"\x17\0\0\0\0" + AVCC)
KEY_TAG, DELTA_TAG = _tag(b"\x17\1\0\0\0" + _nals(b"\x06sei", IDR)), _tag(b"\x27\1\0\0\0" + _nals(DELTA))
SC = b"\0\0\0\1"
KEY_AU, DELTA_AU = SC + SPS + SC + PPS + SC + b"\x06sei" + SC + IDR, SC + DELTA


def test_flv_becomes_annex_b_with_parameter_sets_before_the_keyframe():
    got = list(ffmpeg_h264.frames(io.BytesIO(FLV_HEAD + KEY_TAG + DELTA_TAG + KEY_TAG)))
    assert got == [(1, KEY_AU), (0, DELTA_AU), (1, KEY_AU)]


def test_flv_frame_is_available_as_soon_as_its_bytes_arrive():
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb", 0) as writer:
        frames = ffmpeg_h264.frames(reader)
        writer.write(FLV_HEAD + KEY_TAG[:-4])  # not even its trailing size, let alone the next frame
        signal.alarm(5)
        try:
            assert next(frames) == (1, KEY_AU)
        finally:
            signal.alarm(0)


@pytest.mark.parametrize("tail", [
    KEY_TAG[:5], KEY_TAG[:40], b"",
    b"\x09" + (4 * 1024 * 1024 + 1).to_bytes(3, "big") + bytes(7) + b"x" * 99,
    _tag(b"\x27\1\0\0\0" + b"\xff\xff\xff\xff\x41"),
    _tag(b"\x27\1\0\0\0" + b"\0\0"),
    _tag(b"\x17\0\0\0\0" + AVCC[:9]),
    _tag(b"\x17\0\0\0\0" + AVCC[:-len(PPS) - 3]),
])
def test_flv_truncated_or_oversized_tag_stops_cleanly(tail):
    assert list(ffmpeg_h264.frames(io.BytesIO(FLV_HEAD + DELTA_TAG + tail))) == [(0, DELTA_AU)]


def test_flv_garbage_is_not_a_stream():
    for data in (b"", b"FL", b"not an flv stream at all"):
        assert list(ffmpeg_h264.frames(io.BytesIO(data))) == []


def test_flv_wrapper_speaks_the_helper_wire_and_dies_with_its_ffmpeg(tmp_path):
    fake = tmp_path / "ffmpeg.py"
    fake.write_text("import os,sys,time\n"
                    f"sys.stdout.buffer.write({FLV_HEAD + KEY_TAG!r}); sys.stdout.flush()\n"
                    "print(os.getpid(), file=sys.stderr, flush=True); time.sleep(float(sys.argv[1]))\n")

    async def main(sleep):
        host = await stream.HelperHost.start([sys.executable, ffmpeg_h264.__file__, "--", sys.executable, str(fake), sleep])
        flags, ts, au = await asyncio.wait_for(host.read(), 5)
        assert (flags, au) == (1, KEY_AU) and abs(time.time() * 1000 - ts) < 5000
        host.send({"pause": True})  # ignored
        await _until(lambda: host._stderr)
        pid = int(host._stderr.split()[0])
        if sleep == "0":
            with pytest.raises(asyncio.IncompleteReadError):  # ffmpeg ended, so the helper ends
                await asyncio.wait_for(host.read(), 5)
        else:
            assert _alive(pid)
        await host.stop()
        assert not _alive(pid) and host._proc.returncode == (1 if sleep == "0" else 0)

    asyncio.run(main("60"))
    asyncio.run(main("0"))

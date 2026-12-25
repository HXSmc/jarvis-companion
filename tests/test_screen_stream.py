"""H.264 screen stream: auth, ticket exchange, limits, helper lifetime, flow control, logging.

The capture host is tests/fake_stream_helper.py through a monkeypatched
stream.helper_cmd: no GPU, display or real screen."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import pytest
import websockets
from fastapi import FastAPI, Request
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from conftest import AUTH_HEADER, IOS_AUTH_HEADER, IOS_TOKEN, TOKEN, WS_HEADERS_KWARG
from gateway import screen, stream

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
            async with connect("windows") as other:  # the cap is per target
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
    finally:
        monkeypatch.delenv("SCREEN_CONTROL")
        importlib.reload(app_module)
    assert helpers.procs == []


def test_no_helper_for_a_target_closes_4005(helpers, monkeypatch):
    monkeypatch.setattr(stream, "helper_cmd", lambda target: None)
    assert _close_code("mac", IOS_AUTH_HEADER) == 4005
    monkeypatch.setattr(stream, "helper_cmd", lambda target: ["/nonexistent/helper"])
    assert _close_code("mac", IOS_AUTH_HEADER) == 4005

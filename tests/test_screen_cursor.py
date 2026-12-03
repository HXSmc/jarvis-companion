"""S1: cursor mode — inline serving, pure-logic math under node, payloads.

cursor.js is dual-use (plain script in the page, module.exports under node);
the page route splices it in at serve time. Same mac-driver sys.modules stub
pattern as test_screen_endpoints.py so these pass regardless of SC1 state.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import pytest

from conftest import IOS_AUTH_HEADER

try:
    from mac.screen import driver as mac_driver
except ModuleNotFoundError:
    mac_driver = types.ModuleType("mac.screen.driver")
    mac_driver.capture_jpeg = lambda w, q: (b"", w, q)
    mac_driver.send_events = lambda events: None
    mac_driver.tcc_ok = lambda: True
    mac_driver.display_asleep = lambda: False
    _pkg = types.ModuleType("mac.screen")
    _pkg.driver = mac_driver
    sys.modules["mac.screen"] = _pkg
    sys.modules["mac.screen.driver"] = mac_driver

CURSOR_JS = Path(__file__).resolve().parent.parent / "gateway" / "static" / "cursor.js"


@pytest.fixture
def fake_send_events(monkeypatch):
    calls: list[list[dict]] = []
    monkeypatch.setattr(mac_driver, "send_events", lambda events: calls.append(events))
    monkeypatch.setattr(sys, "platform", "darwin")  # in-process Mac path; off macOS it 503s
    return calls


def test_page_has_cursor_toggle_and_inlined_module(gateway_server):
    async def run():
        async with gateway_server() as base, httpx.AsyncClient(base_url=f"http://{base}") as http:
            resp = await http.get("/screen", headers=IOS_AUTH_HEADER)
            assert resp.status_code == 200, resp.text
            body = resp.text
            assert ">Cursor<" in body
            btn = re.search(r'<button[^>]*\bid="cursor-toggle"[^>]*>', body)
            assert btn is not None, "cursor-toggle button tag not found"
            assert 'aria-pressed="false"' in btn.group(0)  # on that same tag
            assert "function nextCursor" in body  # cursor.js was inlined
            assert "/*CURSOR_JS*/" not in body     # placeholder fully replaced

    asyncio.run(run())


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_cursor_math_and_gestures():
    """The shared module's math/gesture rules, exercised via node directly."""
    checks = [
        "c.nextCursor({x:398,y:0},100,-100,1.5,1,400,300)",      # clamps x
        "c.nextCursor({x:0,y:0},20,10,1.5,1,400,300)",           # gain applies
        "c.nextCursor({x:0,y:0},49,0,1.5,0.6,400,300)",          # scale divides
        "c.nextCursor({x:100,y:100},30,0,1.5,2,400,300).x",      # pinned scale vector
        "c.classifyGesture(300,8)",                               # edge: still a tap
        "c.classifyGesture(301,8)",                               # just too slow
        "c.classifyGesture(100,9)",                               # just too far
        "c.classifyGesture(300,8.0001) === 'drag'",               # pinned: dist just past 8
        "c.clickPayload('right',{x:200,y:300},400,600)",
        "c.initialCursor(401,301)",                               # rounds half up
        "c.GAIN===1.5&&c.TAP_MS===300&&c.TAP_DIST_CSS===8&&c.LONGPRESS_MS===500",
    ]
    script = (
        "const c = require(" + json.dumps(str(CURSOR_JS)) + ");\n"
        + "\n".join(f"console.log(JSON.stringify({expr}));" for expr in checks)
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    lines = out.stdout.strip().splitlines()
    assert len(lines) == len(checks), out.stderr
    (clamp, gain, scale, pinned_x, tap, slow, far, pin_far,
     right, init, consts) = (json.loads(x) for x in lines)
    assert clamp == {"x": 399, "y": 0, "frameW": 400, "frameH": 300}
    assert gain == {"x": 30, "y": 15, "frameW": 400, "frameH": 300}
    assert scale["x"] in (122, 123)  # 49*1.5/0.6 = 122.5 -> Math.round, accept 122 or 123
    assert pinned_x == 123           # 30*1.5/2 = 22.5; 100+22.5 = 122.5; Math.round is half-up
    assert tap == "tap" and slow == "drag" and far == "drag"
    assert pin_far is True
    assert right == {"type": "right", "x": 0.5, "y": 0.5}
    assert init == {"x": 201, "y": 151, "frameW": 401, "frameH": 301}
    assert consts is True


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_rescale_cursor_tracks_frame_resize():
    """Mini PC S5: a cursor restored with stale frame dims rescales to the
    live RFB framebuffer size (the remote can change it mid-session)."""
    checks = [
        "c.rescaleCursor(null, 390, 748)",                               # null -> initial
        "c.rescaleCursor({x:250,y:277,frameW:500,frameH:553}, 500, 553)", # same dims: unchanged
        "c.rescaleCursor({x:250,y:277,frameW:500,frameH:553}, 390, 748)", # live resize
        "c.rescaleCursor({x:499,y:552,frameW:500,frameH:553}, 200, 200)", # edge needs the clamp
    ]
    script = (
        "const c = require(" + json.dumps(str(CURSOR_JS)) + ");\n"
        + "\n".join(f"console.log(JSON.stringify({expr}));" for expr in checks)
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    lines = out.stdout.strip().splitlines()
    assert len(lines) == len(checks), out.stderr
    null_cur, same, rescaled, edge = (json.loads(x) for x in lines)
    assert null_cur == {"x": 195, "y": 374, "frameW": 390, "frameH": 748}
    assert same == {"x": 250, "y": 277, "frameW": 500, "frameH": 553}
    assert rescaled == {"x": 195, "y": 375, "frameW": 390, "frameH": 748}
    # 499/500*200 = 199.6 -> raw round is 200, the frameW-1/H-1 clamp pulls it to 199
    assert edge == {"x": 199, "y": 199, "frameW": 200, "frameH": 200}


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_sleep_tap_two_tap_confirm():
    """Sleep button state machine: first tap arms for 3 s, second tap inside
    the window fires, a tap past the deadline re-arms instead of firing."""
    checks = [
        "c.sleepTap(null, 1000)",
        "c.sleepTap({deadline: 2000}, 1999).fire",
        "c.sleepTap({deadline: 2000}, 2001)",
        "c.sleepLabel(true) + '|' + c.sleepLabel(false)",
        "c.SLEEP_CONFIRM_MS",
    ]
    script = (
        "const c = require(" + json.dumps(str(CURSOR_JS)) + ");\n"
        + "\n".join(f"console.log(JSON.stringify({expr}));" for expr in checks)
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    lines = out.stdout.strip().splitlines()
    assert len(lines) == len(checks), out.stderr
    arm, fires, rearm, label, window = (json.loads(x) for x in lines)
    assert arm == {"state": {"deadline": 4000}, "fire": False}  # 1000 + SLEEP_CONFIRM_MS
    assert fires is True                                       # inside the 3 s window
    assert rearm == {"state": {"deadline": 5001}, "fire": False}  # past deadline: re-arm
    assert label == "Confirm|Sleep"
    assert window == 3000


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_pinch_zoom_math():
    """Mini PC pinch zoom: scale follows the finger spread, clamped to
    fit .. max(ZOOM_MAX x fit, 2x real px); the focal scroll keeps the pinched frame point
    under the fingers."""
    checks = [
        "c.pinchScale(1, 100, 200, 1)",       # spread x2 -> 2x
        "c.pinchScale(2, 100, 50, 1)",        # pinch in from 2x -> 1x
        "c.pinchScale(1, 100, 50, 1)",        # below fit clamps to fit
        "c.pinchScale(0.5, 100, 1000, 0.5)",  # above max clamps to 4 x fit
        "c.pinchScale(1.5, 0, 200, 1)",       # zero start spread: unchanged
        "c.pinchScale(0.2, 100, 10000, 0.2)", # 1920 px desktop on a phone: cap is 2x real px, not 4 x fit
        # canvas edge at x=10 with scroll 0, frame px 100 at scale 2 sits at
        # 210; fingers now at 150 -> scroll 60 puts it back under them
        "c.focalScroll(0, 10, 100, 2, 150)",
        "c.ZOOM_MAX",
    ]
    script = (
        "const c = require(" + json.dumps(str(CURSOR_JS)) + ");\n"
        + "\n".join(f"console.log(JSON.stringify({expr}));" for expr in checks)
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    lines = out.stdout.strip().splitlines()
    assert len(lines) == len(checks), out.stderr
    assert [json.loads(x) for x in lines] == [2, 1, 1, 2, 1.5, 2, 60, 4]


def test_minipc_pinch_is_caught_before_novnc(gateway_server):
    """Direct mode on the Mini PC: the page takes noVNC's pinch gesture in the
    capture phase (zoom on the phone) instead of letting noVNC send Ctrl+wheel."""

    async def run():
        async with gateway_server() as base, httpx.AsyncClient(base_url=f"http://{base}") as http:
            resp = await http.get("/screen", headers=IOS_AUTH_HEADER)
            assert resp.status_code == 200, resp.text
            body = resp.text
            assert "vncEl.addEventListener(t, onVncGesture, true)" in body
            assert 'g.type !== "pinch"' in body
            assert "pinch = zoom" in body
            assert "rfb.resizeSession = false" in body  # whole desktop, pinch to zoom
            assert "function pinchScale" in body  # cursor.js inlined

    asyncio.run(run())


def test_cursor_payload_reaches_driver(gateway_server, fake_send_events):
    """The payloads cursor mode sends (tap/right/move at the cursor) pass the
    protocol unchanged: pydantic adds defaults (button, dx, ...), so compare
    per key rather than whole dicts."""
    payloads = [
        {"type": "tap", "x": 0.25, "y": 0.5},
        {"type": "right", "x": 0.5, "y": 0.5},
        {"type": "move", "x": 0.5, "y": 0.5},
    ]
    expected = [(e["type"], e["x"], e["y"]) for e in payloads]

    async def run():
        async with gateway_server() as base, httpx.AsyncClient(base_url=f"http://{base}") as http:
            for event in payloads:
                resp = await http.post(
                    "/screen/mac/input", headers=IOS_AUTH_HEADER, json={"events": [event]}
                )
                assert resp.status_code == 200, resp.text

    asyncio.run(run())
    assert len(fake_send_events) == 3, fake_send_events
    for got, (etype, x, y) in zip(fake_send_events, expected):
        assert got[0]["type"] == etype
        assert got[0]["x"] == x
        assert got[0]["y"] == y


def test_direct_mode_markup_unchanged(gateway_server):
    """Direct mode keeps its sticky modifier buttons and browser zoom handling."""

    async def run():
        async with gateway_server() as base, httpx.AsyncClient(base_url=f"http://{base}") as http:
            resp = await http.get("/screen", headers=IOS_AUTH_HEADER)
            assert resp.status_code == 200, resp.text
            body = resp.text
            for m in ("cmd", "ctrl", "alt", "shift"):
                assert f'data-m="{m}"' in body
            assert "touch-action: manipulation" in body

    asyncio.run(run())


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_zoom_view_math():
    """Mac/PC pinch zoom: the pinched point stays under the fingers, the view
    stays on the screen, pinching back out snaps to 1x, pan follows the finger."""
    script = f"""
    const c = require({json.dumps(str(CURSOR_JS))});
    const near = (a, b) => Math.abs(a - b) < 1e-9;
    // 2x pinch centred on the box: the box centre still shows the screen centre
    let v = c.pinchView({{z:1,x:0,y:0}}, {{x:0.5,y:0.5}}, {{x:0.5,y:0.5}}, 2);
    if (!(v.z === 2 && near(v.x, 0.25) && near(v.y, 0.25))) throw "centre " + JSON.stringify(v);
    const f = c.viewToScreen(v, 0.5, 0.5);
    if (!(near(f.x, 0.5) && near(f.y, 0.5))) throw "focal " + JSON.stringify(f);
    // pinch at the top-left corner can't pull the view off the screen
    v = c.pinchView({{z:1,x:0,y:0}}, {{x:0,y:0}}, {{x:0.9,y:0.9}}, 3);
    if (!(v.x === 0 && v.y === 0)) throw "clamp " + JSON.stringify(v);
    // capped at VIEW_ZOOM_MAX; a slight pinch back out ends the zoom
    if (c.pinchView({{z:1,x:0,y:0}}, {{x:0.5,y:0.5}}, {{x:0.5,y:0.5}}, 50).z !== c.VIEW_ZOOM_MAX) throw "max";
    v = c.clampView({{z:1.03,x:0.1,y:0.1}});
    if (!(v.z === 1 && v.x === 0 && v.y === 0)) throw "snap";
    // finger moves right by 10% of the box at 2x: the view moves left by 5% of the screen
    v = c.panView({{z:2,x:0.25,y:0.25}}, 0.1, 0);
    if (!(near(v.x, 0.2) && near(v.y, 0.25))) throw "pan " + JSON.stringify(v);
    // pan stops at the right edge
    if (!near(c.panView({{z:2,x:0.25,y:0}}, -5, 0).x, 0.5)) throw "edge";
    // transform: a frame drawn for the 1x view shown as 2x centred
    const t = c.viewTransform({{z:1,x:0,y:0}}, {{z:2,x:0.25,y:0.25}}, 400, 300);
    if (t !== "translate(-200px,-150px) scale(2)") throw "transform " + t;
    console.log("ok");
    """
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert out.returncode == 0 and out.stdout.strip() == "ok", out.stderr or out.stdout

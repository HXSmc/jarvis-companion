"""The /screen page with live video: the real page scripts run under node against a stub
DOM, a fake clock, and fake fetch/WebSocket/VideoDecoder. Each scenario is JS that asserts."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import pytest

from conftest import IOS_AUTH_HEADER

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "gateway" / "static"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")

HARNESS = r"""
const assert = require("node:assert/strict"), vm = require("node:vm"), fs = require("node:fs");
const flush = async () => { for (let i = 0; i < 5; i++) await new Promise(r => setImmediate(r)); };
const VIDEO_W = 1440, VIDEO_H = 900;

function boot(opts = {}) {
  const env = { hw: true, ticket: { ticket: "T" }, ticketStatus: 200, sessionFails: false, sockets: [], fetches: [],
    frames: [], decoders: [], drawn: null, online: true, breakDecoder: false, ...opts };
  let now = 1.7e12, timers = [], ids = 0;
  const listeners = {}, elements = {};
  const el = id => elements[id] ||= {
    id, style: {}, dataset: {}, on: {}, clientWidth: 390, clientHeight: 700, width: 320, height: 240,
    classList: { toggle() {}, add() {}, remove() {}, contains: () => false },
    addEventListener(t, f) { this.on[t] = f; }, setAttribute() {}, appendChild() {}, focus() {}, blur() {},
    querySelector: () => null, setPointerCapture() {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 390, height: 243 }),
    getContext: () => ({ drawImage(img) { env.drawn = img; } }),
  };
  const segs = ["mac", "windows", "minipc"].map(t => { const b = el("seg-" + t); b.dataset.t = t; return b; });
  const timer = every => (fn, ms) => { timers.push({ id: ++ids, fn, at: now + (ms || 0), every: every && ms }); return ids; };
  const clear = id => { timers = timers.filter(t => t.id !== id); };

  class FakeSocket {
    constructor(url) { this.url = url; this.readyState = 0; this.sent = []; this.answers = true; env.sockets.push(this); }
    send(text) {
      const m = JSON.parse(text);
      this.sent.push(m);
      if (m.t && this.answers) setImmediate(() => this.onmessage({ data: JSON.stringify({ t: m.t, s: m.t + 5000 }) }));
    }
    close() { this.readyState = 3; }
    // server side
    async open() { this.readyState = 1; this.onopen(); await flush(); }
    async drop(code) { this.readyState = 3; this.onclose({ code }); await flush(); }
    async video(key = true, w = VIDEO_W, h = VIDEO_H) {
      const buf = Buffer.alloc(9 + 12), view = new DataView(buf.buffer, buf.byteOffset, buf.length);
      view.setUint8(0, key ? 1 : 0);
      view.setFloat64(1, now + 5000 - 80, true); // captured 80 ms ago on a clock 5 s ahead
      buf.set(key ? [0, 0, 0, 1, 0x67, 0x64, 0x0c, 0x28, 0, 0, 1, 0x65] : [0, 0, 0, 1, 0x41], 9);
      env.size = [w, h];
      this.onmessage({ data: buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.length) });
      await flush();
    }
    got(name) { return this.sent.filter(m => name in m); }
  }
  class FakeDecoder {
    static async isConfigSupported(c) { env.asked = c; await env.hwGate; if (env.hw === "throws") throw new TypeError("bad"); return { supported: env.hw }; }
    constructor(cb) { this.cb = cb; this.state = "unconfigured"; this.decodeQueueSize = 0; env.decoders.push(this); }
    configure(c) { this.config = c; this.state = "configured"; }
    close() { this.state = "closed"; }
    fail() { this.state = "closed"; this.cb.error(new Error("decode")); }
    decode(chunk) {
      if (env.breakDecoder) return this.fail();
      const f = { video: true, timestamp: chunk.timestamp, displayWidth: env.size[0], displayHeight: env.size[1],
        closed: 0, close() { this.closed++; } };
      env.frames.push(f);
      this.cb.output(f);
    }
  }
  const store = () => { const m = {}; return { getItem: k => m[k] ?? null, setItem(k, v) { m[k] = v; } }; };
  // noVNC 1.3.0 as far as the page touches it; `log` = what would go to the VNC server
  class FakeRFB {
    constructor(host, url) {
      Object.assign(this, { url, on: {}, log: [], _fbWidth: VIDEO_W, _fbHeight: VIDEO_H,
        _supportsContinuousUpdates: !env.noContinuous, _enabledContinuousUpdates: !env.noContinuous });
      this._sock = this; env.rfb = this;
      this.canvas = { ...el("vnc-canvas"), width: VIDEO_W, height: VIDEO_H, parentElement: el("vnc-screen"),
        getContext: () => ({ drawImage: (img, x, y, w, h) => { env.vncDrawn = { img, w, h }; } }) };
      el("vnc").querySelector = s => s === "canvas" && env.rfb === this ? this.canvas : null;
    }
    addEventListener(t, f) { this.on[t] = f; }
    _updateContinuousUpdates() { this.log.push(["updates", "on"]); }
    sendKey(sym) { this.log.push(["key", sym]); }
    disconnect() { this.on.disconnect(); }
  }
  FakeRFB.messages = {
    enableContinuousUpdates: (sock, on, ...r) => sock.log.push(["updates", on ? "on" : "off", ...r]),
    fbUpdateRequest: (sock, incremental, ...r) => sock.log.push(["request", incremental, ...r]),
    pointerEvent: (sock, x, y, mask) => sock.log.push(["pointer", x, y, mask]),
  };
  const page = {
    fakeImport: async url => url.includes("rfb.js") ? { default: FakeRFB }
      : url.includes("keysymdef") ? { default: { lookup: c => c }, keysyms: { lookup: c => c } } : { default: { XK_Return: 13 } },
    console: { info() {}, error: console.error }, URLSearchParams, Promise, setImmediate, DataView, Uint8Array,
    setTimeout: timer(false), setInterval: timer(true), clearTimeout: clear, clearInterval: clear,
    WebSocket: FakeSocket, VideoDecoder: env.noWebCodecs ? undefined : FakeDecoder,
    EncodedVideoChunk: function (c) { Object.assign(this, c); },
    location: { search: "?target=" + (env.target || "mac"), origin: "https://box.test", protocol: "https:", host: "box.test" },
    screen: { width: 390, height: 844 }, devicePixelRatio: 3, sessionStorage: store(), localStorage: store(),
    addEventListener(t, f) { listeners[t] = f; },
    document: { hidden: false, body: el("body"), getElementById: el, addEventListener(t, f) { listeners[t] = f; },
      querySelectorAll: s => s === "#seg button" ? segs : [] },
    createImageBitmap: async blob => { await env.decodeGate; return { ...blob, close() {} }; },
    fetch: async (url, o = {}) => {
      const rec = { url, method: o.method || "GET", opts: o, at: now, liveSockets: env.live().length };
      env.fetches.push(rec);
      const json = (status, body) => ({ status, ok: status < 300, json: async () => body, headers: { get: () => null } });
      if (url.includes("/frame")) {
        const w = +/w=(\d+)/.exec(url)[1], crop = /z=([\d.]+)&x=([\d.]+)&y=([\d.]+)/.exec(url);
        return { status: env.expired ? 401 : 200, ok: !env.expired, blob: async () => ({ width: w, height: Math.round(w / 1.6) }),
          headers: { get: h => h === "X-Crop" && crop ? `${crop[2]},${crop[3]},${crop[1]}` : h === "ETag" ? "e" + env.fetches.length : null } };
      }
      if (url.endsWith("/stream/ticket")) return json(env.ticketStatus, env.ticket);
      if (url.endsWith("/stream/session")) { if (env.sessionFails) throw new TypeError("net"); return json(0, null); }
      if (url.endsWith("/status")) return json(200, { online: env.online, tcc_ok: true });
      return json(200, { ok: true });
    },
  };
  page.window = page;
  Object.defineProperty(env, "ws", { get: () => env.sockets[env.sockets.length - 1] });
  Object.assign(env, {
    page, el, listeners,
    live: () => env.sockets.filter(s => s.readyState < 2),
    pulls: () => env.fetches.filter(f => f.url.includes("/frame")).length,
    async advance(ms) {
      const end = now + ms;
      for (;;) {
        const due = timers.filter(t => t.at <= end).sort((a, b) => a.at - b.at || a.id - b.id)[0];
        if (!due) break;
        now = Math.max(now, due.at);
        if (due.every) due.at = now + due.every; else clear(due.id);
        due.fn();
        await flush();
      }
      now = end;
      await flush();
    },
    async hide(hidden) { page.document.hidden = hidden; listeners.visibilitychange(); await flush(); },
    async pick(t) { el("seg-" + t).on.click(); await flush(); },
    // connected, first video frame drawn
    async play() { await flush(); await env.ws.open(); await env.ws.video(); assert.ok(env.drawn.video, "no video drawn"); },
    // the Mini PC: noVNC up, its stream open
    async vnc() { await flush(); env.rfb.on.connect(); await flush(); if (env.ws) await env.ws.open(); },
    // 0 = the JPEG loop rests, a few per second = it runs
    async pullsIn(ms) { const n = env.pulls(); await env.advance(ms); return env.pulls() - n; },
  });
  vm.createContext(page);
  page.Date = vm.runInContext("Date", page);
  page.Date.now = () => now;
  for (const src of JSON.parse(fs.readFileSync(0, "utf8"))) vm.runInContext(src.replaceAll("import(", "fakeImport("), page);
  return env;
}
"""


def _page_scripts() -> str:
    html = (STATIC / "screen.html").read_text()
    for name in ("cursor", "stream"):
        html = html.replace(f"/*{name.upper()}_JS*/", (STATIC / f"{name}.js").read_text())
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(scripts) == 3
    return json.dumps(scripts)


def _js(scenario: str) -> None:
    code = HARNESS + "\n(async () => {\n" + scenario + "\n})().catch(e => { console.error(e); process.exit(1); });"
    done = subprocess.run(["node", "-e", code], input=_page_scripts(), capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr[-3000:]


def test_page_serves_the_stream_client_inlined(gateway_server):
    async def run():
        async with gateway_server() as base, httpx.AsyncClient(base_url=f"http://{base}") as http:
            body = (await http.get("/screen", headers=IOS_AUTH_HEADER)).text
            assert "function createStreamClient" in body and "/*STREAM_JS*/" not in body

    asyncio.run(run())


def test_video_replaces_jpeg_after_the_first_decoded_frame():
    _js("""
    const e = boot({ ticket: { ticket: "T", base: "https://mac.test:8790" } });
    await flush();
    const paths = e.fetches.filter(f => f.url.includes("/stream/"));
    assert.deepEqual(paths.map(f => [f.method, f.url]), [["POST", "/screen/mac/stream/ticket"],
      ["POST", "https://mac.test:8790/screen/mac/stream/session"]]);
    assert.equal(paths[1].opts.mode, "no-cors");
    assert.equal(paths[1].opts.credentials, "include");
    assert.equal(paths[1].opts.body, "T");
    assert.equal(e.ws.url, "wss://mac.test:8790/screen/mac/stream"); // no ticket in the URL
    await e.ws.open();
    assert.ok(await e.pullsIn(1500) >= 3, "JPEG must run until video is decoded");
    assert.ok(!e.drawn.video);
    await e.ws.video();
    assert.ok(e.drawn.video);
    assert.deepEqual([e.asked.codec, e.asked.hardwareAcceleration, e.asked.optimizeForLatency],
      ["avc1.640c28", "prefer-hardware", true]);
    assert.equal(await e.pullsIn(3000), 0);
    for (let i = 0; i < 5; i++) await e.ws.video(false);
    assert.equal(e.ws.got("ack").length, 6);
    assert.ok(e.frames.length === 6 && e.frames.every(f => f.closed === 1), "every VideoFrame closed once");
    await e.advance(8000);
    const s = e.ws.got("stats")[0].stats;
    assert.equal(s.p50, 80); assert.equal(s.p95, 80); assert.equal(s.hw, true);
    assert.ok(s.fps > 0 && s.fps < 30);
    await e.ws.video(false); await e.advance(1000);
    const ws = e.ws;
    await e.hide(true);
    assert.equal(ws.got("stats").length, 1, "one second of numbers must not replace ten");
    await e.hide(false); await e.ws.open(); await e.ws.video(); await e.ws.video(false);
    const short = e.ws;
    await e.hide(true);
    assert.equal(short.got("stats").length, 1, "a short session still reports");
    """)


def test_frames_behind_the_first_keyframe_wait_for_the_decoder_and_stay_in_order():
    _js("""
    let release;
    const e = boot({ hwGate: new Promise(r => { release = r; }) }); await flush(); await e.ws.open();
    for (let i = 0; i < 3; i++) { await e.ws.video(i === 0); await e.advance(100); }
    assert.equal(e.frames.length, 0);
    release(); await flush();
    const t = e.frames.map(f => f.timestamp);
    assert.equal(t.length, 3, "a delta was dropped or decoded too early");
    assert.ok(t[0] < t[1] && t[1] < t[2]);
    assert.equal(e.ws.got("keyframe").length, 0);
    """)


def test_late_jpeg_or_late_video_frame_never_replaces_the_current_picture():
    _js("""
    let release; const gate = new Promise(r => { release = r; });
    const e = boot({ decodeGate: gate }); await e.play(); // the first JPEG is still decoding
    release(); await flush();
    assert.ok(e.drawn.video, "a late JPEG replaced the video");
    assert.equal(e.el("view").width, 1440);
    const old = e.decoders[0];
    await e.hide(true); await e.advance(1500);
    assert.equal(old.state, "closed");
    assert.ok(!e.drawn.video);
    old.decode({ timestamp: 1 }); // a frame the closed decoder still had in hand
    assert.ok(!e.drawn.video); assert.equal(e.frames.pop().closed, 1);
    """)


def test_mac_page_without_a_base_and_the_pc_connect_to_their_own_origin():
    _js("""
    const e = boot(); await flush();
    assert.equal(e.ws.url, "wss://box.test/screen/mac/stream");
    await e.pick("windows");
    assert.equal(e.ws.url, "wss://box.test/screen/windows/stream");
    assert.equal(e.fetches.filter(f => f.url.endsWith("/ticket")).length, 1);
    const n = e.sockets.length;
    await e.pick("minipc");
    assert.equal(e.live().length, 0); assert.equal(e.sockets.length, n);
    """)


MAC_ELSEWHERE = "{ ticket: { ticket: 'T', base: 'https://mac.test' } }"  # the page came from the box
# name -> (boot options, JS that causes the fallback after `play`, does it retry)
FALLBACKS = {
    "no_webcodecs": ("{ noWebCodecs: true }", None, False),
    "no_hardware": ("{ hw: false }", "await e.ws.open(); await e.ws.video();", False),
    "hardware_check_throws": ("{ hw: 'throws' }", "await e.ws.open(); await e.ws.video();", False),
    "ticket_refused": ("{ ticketStatus: 503 }", None, True),
    "bad_base": ("{ ticket: { ticket: 'T', base: 'http://mac.test' } }", None, True),
    "exchange_failed": ("{ sessionFails: true, ticket: { ticket: 'T', base: 'https://mac.test' } }", None, True),
    "socket_refused": ("{}", "await e.ws.drop(1006);", True),
    "mac_cookie_not_stored": (MAC_ELSEWHERE, "await e.ws.drop(1006); await e.advance(30000); await e.ws.drop(1006);", False),
    "mac_socket_never_opens": (MAC_ELSEWHERE, "await e.advance(40000);", False),
    "mac_fails_to_open_once": (MAC_ELSEWHERE, "await e.ws.drop(1006);", True),
    "mac_drops_after_opening": (MAC_ELSEWHERE, "await e.ws.open(); await e.ws.drop(1006);", True),
    "socket_never_opens": ("{}", "await e.advance(5000);", True),
    "second_decoder_error": ("{}", "await e.play(); e.decoders[0].fail(); await e.ws.video(); e.decoders[1].fail(); await flush();", True),
    "decode_always_fails": ("{ breakDecoder: true }", "await e.ws.open(); await e.ws.video(); await e.ws.video();", True),
    "silence": ("{}", "await e.play(); e.ws.answers = false; await e.advance(6000);", True),
    "host_died": ("{}", "await e.play(); await e.ws.drop(4006);", True),
    "clean_close": ("{}", "await e.play(); await e.ws.drop(1000);", True),
    "auth_close": ("{}", "await e.play(); await e.ws.drop(1008);", False),
    "cannot_stream": ("{}", "await e.ws.open(); await e.ws.drop(4005);", False),
}


@pytest.mark.parametrize("name", FALLBACKS)
def test_fallback_ends_in_jpeg(name):
    options, trigger, retries = FALLBACKS[name]
    _js(f"""
    const e = boot({options}); await flush();
    {trigger or ""}
    assert.equal(e.live().length, 0, "the stream must be closed");
    assert.ok(await e.pullsIn(1500) >= 3, "JPEG pulls must be running");
    assert.ok(!e.drawn.video, "the canvas must be back on JPEG");
    const tries = () => e.sockets.length + e.fetches.filter(f => f.url.endsWith("/ticket")).length;
    const n = tries();
    await e.advance(70000); // past the second wait too, which is 60 s
    assert.equal(tries() > n, {str(retries).lower()});
    """)


def test_fallback_restarts_pulling_at_once_and_without_a_stale_etag():
    _js("""
    const e = boot(); await e.play(); await e.advance(2000);
    const n = e.pulls();
    await e.ws.drop(4006);
    assert.equal(e.pulls(), n + 1); // same tick, no timer
    const last = e.fetches.filter(f => f.url.includes("/frame")).pop();
    assert.ok(!("If-None-Match" in last.opts.headers), "a 304 would leave the last video frame up");
    """)


def test_fallback_first_decoder_error_only_asks_for_a_keyframe():
    _js("""
    const e = boot(); await e.play();
    e.decoders[0].fail(); await flush();
    assert.equal(e.ws.got("keyframe").length, 1);
    await e.ws.video(false);                      // a delta cannot be decoded now
    assert.equal(e.decoders.length, 1);
    await e.advance(1100); await e.ws.video(false); // still none: ask again
    assert.equal(e.ws.got("keyframe").length, 2);
    await e.ws.video();
    assert.equal(e.decoders.length, 2); assert.equal(e.live().length, 1);
    assert.equal(await e.pullsIn(2000), 0);
    """)


def test_fallback_retry_waits_30_s_doubling_to_5_min():
    _js("""
    const e = boot({ target: "windows" }); await flush();
    const gaps = [];
    for (let i = 0; i < 6; i++) {
      await e.ws.drop(1006);
      const n = e.sockets.length; let s = 0;
      while (e.sockets.length === n) { await e.advance(1000); s++; }
      gaps.push(s);
    }
    assert.deepEqual(gaps, [30, 60, 120, 240, 300, 300]);
    await e.ws.drop(1006);
    let n = e.sockets.length;
    await e.hide(true); await e.hide(false);      // back on the page: at once
    assert.equal(e.sockets.length, n + 1);
    await e.ws.drop(1006);
    await e.pick("mac"); await e.pick("windows"); // target switch: at once
    assert.equal(e.live().length, 1); assert.match(e.ws.url, /windows/);
    """)


def test_fallback_no_retry_even_after_a_switch_and_hw_false_is_reported():
    _js("""
    const e = boot({ hw: false }); await flush();
    await e.ws.open(); await e.ws.video();
    assert.deepEqual(e.ws.got("stats").pop(), { stats: { hw: false } });
    const n = e.sockets.length;
    await e.pick("windows"); await e.hide(true); await e.hide(false);
    assert.equal(e.sockets.length, n);
    """)
    # 4005 is remembered per target: the PC cannot stream, the Mac still can
    _js("""
    const e = boot({ target: "windows" }); await flush();
    await e.ws.open(); await e.ws.drop(4005);
    await e.pick("mac");
    assert.match(e.ws.url, /mac/);
    const n = e.sockets.length;
    await e.pick("windows");
    assert.equal(e.sockets.length, n);
    """)


def test_fallback_not_taken_on_an_idle_screen():
    _js("""
    const e = boot(); await e.play();
    assert.equal(await e.pullsIn(60000), 0);
    assert.equal(e.sockets.length, 1); assert.equal(e.live().length, 1);
    """)


def test_zoom_pauses_the_video_for_the_jpeg_crop_and_resumes():
    _js("""
    const e = boot(); await e.play();
    const zoom = async z => { e.page.setView({ z, x: 0.1, y: 0.1 }); await flush(); };
    // 390 css px * dpr 3 = 1170; the limit is 1.25 * 1440 = 1800, so z = 1.538
    await zoom(1.5);
    assert.equal(e.ws.got("pause").length, 0); assert.equal(await e.pullsIn(2000), 0);
    await zoom(1.6);
    assert.deepEqual(e.ws.got("pause"), [{ pause: true }]);
    assert.ok(await e.pullsIn(1000) >= 2);
    assert.ok(!e.drawn.video);
    await e.ws.video(false);                      // was already on its way
    assert.ok(!e.drawn.video, "a late video frame must not replace the crop");
    await zoom(1.2);
    assert.deepEqual(e.ws.got("pause").pop(), { pause: false });
    assert.equal(e.ws.got("keyframe").length, 1);
    assert.ok(await e.pullsIn(1000) >= 2, "JPEG covers the gap until video is back");
    await e.ws.video();
    assert.ok(e.drawn.video); assert.equal(await e.pullsIn(3000), 0);
    assert.ok(e.frames.every(f => f.closed === 1));
    """)


def test_zoom_threshold():
    code = (f"const s=require({str(STATIC / 'stream.js')!r});"
            "console.log([s.needsCrop(1,1170,1440),s.needsCrop(1.53,1170,1440),s.needsCrop(1.55,1170,1440),"
            "s.needsCrop(1,9999,1440),s.needsCrop(1.2,9999,1440)].join(),"
            "s.percentile([3,1,2],.5),s.avcCodec(new Uint8Array([0,0,1,0x41,1,2,3])))")
    done = subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "false,false,true,false,true 2 null"


def test_fallback_an_opened_mac_socket_resets_the_failure_count():
    _js(f"""
    const e = boot({MAC_ELSEWHERE}); await flush();
    await e.ws.drop(1006);
    await e.pick("windows"); await e.pick("mac");
    await e.ws.open(); await e.ws.drop(1006);
    await e.pick("windows"); await e.pick("mac");
    await e.ws.drop(1006);                        // first failure since it worked
    await e.pick("windows"); await e.pick("mac");
    assert.match(e.ws.url, /mac/); assert.equal(e.live().length, 1);
    await e.ws.drop(1006);                        // second in a row, across a target switch
    await e.pick("windows"); await e.pick("mac");
    assert.equal(e.live().length, 0);
    """)


def test_cursor_returns_to_its_place_after_a_visit_to_another_target():
    _js("""
    const e = boot(); await e.play();
    const near = (x, y) => { const c = e.page.cursor;
      assert.ok(Math.abs(c.x / c.frameW - x) < 0.01 && Math.abs(c.y / c.frameH - y) < 0.01, JSON.stringify(c)); };
    const put = (x, y) => { Object.assign(e.page.cursor, { x: x * e.page.cursor.frameW, y: y * e.page.cursor.frameH }); e.page.saveCursorPos(); };
    put(0.1, 0.8);
    await e.pick("windows"); await e.advance(500);
    near(0.5, 0.5);
    await e.ws.open(); await e.ws.video(true, 2560, 1440);
    put(0.9, 0.2);
    await e.pick("mac"); await e.advance(500);
    assert.equal(e.el("view").width, 1170, "a JPEG comes first"); near(0.1, 0.8);
    await e.ws.open(); await e.ws.video(); near(0.1, 0.8);
    await e.pick("windows"); await e.advance(500); near(0.9, 0.2);
    """)


def test_cursor_keeps_its_relative_place_when_the_picture_source_changes():
    _js("""
    const e = boot(); await flush(); await e.advance(500);
    assert.equal(e.el("view").width, 1170);
    e.page.cursor = { x: 117, y: 585, frameW: 1170, frameH: 731 }; // 10% across, 80% down
    await e.play();
    assert.deepEqual([e.el("view").width, e.el("view").height], [1440, 900]);
    const at = () => [e.page.cursor.x / e.page.cursor.frameW, e.page.cursor.y / e.page.cursor.frameH];
    const near = (a, b) => assert.ok(a.every((v, i) => Math.abs(v - b[i]) < 0.01), a + " vs " + b);
    near(at(), [0.1, 0.8]); assert.equal(e.page.cursor.frameW, 1440);
    await e.ws.drop(4006); await e.advance(500);
    assert.equal(e.el("view").width, 1170); near(at(), [0.1, 0.8]);
    """)


def test_sleep_closes_the_stream_before_the_request_and_keeps_it_closed():
    _js("""
    const e = boot({ target: "windows" }); await e.play();
    e.online = false;
    const tap = async () => { e.el("sleep-btn").on.click(); await flush(); };
    await tap(); await tap();
    const req = e.fetches.find(f => f.url === "/screen/windows/sleep");
    assert.equal(req.liveSockets, 0, "the stream was still open when the sleep request went out");
    const n = e.sockets.length;
    assert.equal(await e.pullsIn(60000), 0);
    await e.hide(true); await e.hide(false);
    assert.equal(e.sockets.length, n, "reopening would wake the PC");
    e.online = true; await e.advance(10000);
    assert.equal(e.live().length, 1);
    """)


def test_hidden_page_closes_the_stream_and_returning_reopens_it():
    _js("""
    const e = boot(); await e.play();
    await e.hide(true);
    assert.equal(e.live().length, 0);
    await e.advance(120000);
    assert.equal(e.live().length, 0);
    await e.hide(false);
    assert.equal(e.live().length, 1);
    e.listeners.pagehide(); await flush();
    assert.equal(e.live().length, 0);
    """)


def test_hidden_or_expired_session_closes_the_stream_for_good():
    _js("""
    const e = boot(); await e.play();
    e.expired = true;
    e.page.setView({ z: 2, x: 0, y: 0 }); // the next JPEG pull answers 401
    await flush();
    assert.equal(e.live().length, 0);
    const n = e.sockets.length;
    await e.advance(120000);
    assert.equal(e.sockets.length, n);
    """)


def test_vnc_pixels_stop_once_with_video_and_come_back_on_fallback():
    _js("""
    const e = boot({ target: "minipc" }); await flush();
    assert.equal(e.sockets.length, 0, "no stream before noVNC is up");
    await e.vnc();
    assert.equal(e.ws.url, "wss://box.test/screen/minipc/stream");
    assert.deepEqual(e.rfb.log, []);
    for (let i = 0; i < 4; i++) await e.ws.video(i === 0);
    assert.deepEqual(e.rfb.log, [["updates", "off", 0, 0, 0, 0]]);
    assert.ok(e.vncDrawn.img.video); assert.deepEqual([e.vncDrawn.w, e.vncDrawn.h], [1440, 900]);
    assert.ok(!e.drawn, "the JPEG canvas is not touched"); assert.equal(e.pulls(), 0);
    assert.ok(e.frames.every(f => f.closed === 1));
    e.rfb._enabledContinuousUpdates = false;      // what noVNC does when the server confirms
    e.rfb.log.length = 0;
    await e.ws.drop(4006);
    assert.deepEqual(e.rfb.log, [["updates", "on"], ["request", false, 0, 0, 1440, 900]]);
    assert.equal(e.rfb._enabledContinuousUpdates, true);
    await e.advance(30000);                       // the retry goes the same way again
    await e.ws.open(); await e.ws.video();
    assert.deepEqual(e.rfb.log.pop(), ["updates", "off", 0, 0, 0, 0]);
    """)


@pytest.mark.parametrize("options, size", [("noContinuous: true", ""), ("", ", 1440, 1080"), ("", ", 720, 450")])
def test_vnc_keeps_its_own_pixels_when_the_video_does_not_fit(options, size):
    _js(f"""
    const e = boot({{ target: "minipc", {options} }}); await e.vnc();
    await e.ws.video(true{size});
    assert.deepEqual(e.rfb.log, []); assert.ok(!e.vncDrawn);
    assert.equal(e.live().length, 0);
    const n = e.sockets.length;
    await e.advance(400000);
    assert.equal(e.sockets.length, n, "no retry in this noVNC session");
    assert.ok(e.frames.every(f => f.closed === 1));
    """)


def test_vnc_resolution_change_during_video_goes_back_to_vnc_pixels():
    _js("""
    const e = boot({ target: "minipc" }); await e.vnc(); await e.ws.video();
    e.rfb._fbWidth = 1280; e.rfb._fbHeight = 800; e.rfb.log.length = 0;
    await e.ws.video(false);
    assert.deepEqual(e.rfb.log, [["updates", "on"], ["request", false, 0, 0, 1280, 800]]);
    assert.equal(e.live().length, 0);
    """)


def test_vnc_input_still_uses_the_rfb_socket_during_video():
    _js("""
    const e = boot({ target: "minipc" }); await e.vnc(); await e.ws.video();
    e.rfb.log.length = 0;
    await e.page.sendEvents([{ type: "tap", x: 0.5, y: 0.5 }, { type: "text", text: "a" }]);
    assert.deepEqual(e.rfb.log, [["pointer", 720, 450, 1], ["pointer", 720, 450, 0], ["key", 97]]);
    assert.ok(!e.fetches.some(f => f.url.endsWith("/input")));
    assert.equal(e.live().length, 1);
    """)


def test_vnc_hidden_page_closes_the_stream_and_returning_reopens_it():
    _js("""
    const e = boot({ target: "minipc" }); await e.vnc(); await e.ws.video();
    await e.hide(true);
    assert.equal(e.live().length, 0);
    await e.hide(false); await e.vnc(); await e.ws.video();
    assert.equal(e.live().length, 1);
    e.listeners.pagehide(); await flush();
    assert.equal(e.live().length, 0);
    """)


def test_vnc_disconnect_and_target_switch_close_the_stream():
    _js("""
    const e = boot({ target: "minipc" }); await e.vnc(); await e.ws.video();
    e.rfb.on.disconnect(); await flush();
    assert.equal(e.live().length, 0);
    await e.advance(3000); await e.vnc(); await e.ws.video(); // auto-reconnect
    assert.equal(e.live().length, 1);
    await e.pick("mac");
    assert.ok(e.live().every(s => /mac/.test(s.url)));
    assert.ok(await e.pullsIn(2500) >= 3);
    await e.ws.open(); await e.ws.video();
    assert.ok(e.drawn.video);
    """)

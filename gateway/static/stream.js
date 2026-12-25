// H.264 stream client for the /screen page (server side: gateway/stream.py).
// Inlined into screen.html at serve time like cursor.js; tests/test_screen_stream_page.py
// loads it under node. It never touches the page: hooks.onFrame(frame) owns and closes
// each VideoFrame, hooks.onDown() means "go back to JPEG now".
"use strict";

var STREAM_SILENT_MS = 4000;      // the gateway answers {"t"} every second, so silence = dead
var STREAM_RETRY_MIN_MS = 30000;
var STREAM_RETRY_MAX_MS = 300000;
var STREAM_STATS_MS = 10000;
var STREAM_KEY_AGAIN_MS = 1000;   // the gateway drops keyframe requests under 500 ms apart

// WebCodecs codec string from the SPS of an Annex-B keyframe; null = no SPS.
function avcCodec(au) {
  for (var i = 0; i + 6 < au.length; i++)
    if (!au[i] && !au[i + 1] && au[i + 2] === 1 && (au[i + 3] & 31) === 7)
      return "avc1." + [au[i + 4], au[i + 5], au[i + 6]].map(function (b) {
        return b.toString(16).padStart(2, "0");
      }).join("");
  return null;
}

function percentile(values, q) {
  var sorted = values.slice().sort(function (a, b) { return a - b; });
  return sorted[Math.floor((sorted.length - 1) * q)];
}

// Pinched in so far that the video has too few pixels: the JPEG crop is sharper.
function needsCrop(zoom, boxPx, videoW) { return zoom * Math.min(1600, boxPx) > 1.25 * videoW; }

function createStreamClient(hooks) {
  var conn = null;                // the current connection; a late callback of an older one is ignored
  var target = null;              // what start() asked for, null = stopped
  var retryTimer = null, retryMs = STREAM_RETRY_MIN_MS;
  var noDecoder = false;          // for this page load
  var refused = {};               // targets not to ask again in this page load

  var unopened = 0;               // exchanges in a row whose socket never opened

  function send(c, message) {
    if (c.ws && c.ws.readyState === 1) c.ws.send(JSON.stringify(message));
  }

  function askKeyframe(c) {
    c.needKey = true;
    c.keyAsked = Date.now();
    send(c, { keyframe: true });
  }

  function sendStats(c) {
    if (!c.latency.length) return;
    send(c, { stats: {
      p50: Math.max(0, Math.round(percentile(c.latency, 0.5))),
      p95: Math.max(0, Math.round(percentile(c.latency, 0.95))),
      fps: Math.round(c.latency.length * 10000 / Math.max(1, Date.now() - c.statsAt)) / 10,
      hw: true
    } });
    c.latency = [];
    c.statsAt = Date.now();
    c.reported = true;
  }

  function dropDecoder(c) {
    var d = c.decoder;
    c.decoder = null;
    if (d && d.state !== "closed") d.close();
  }

  function close() {
    var c = conn;
    if (!c) return;
    conn = null;
    clearInterval(c.timer);
    // the log keeps the last report: a moment's worth must not replace a full one
    if (!c.reported || Date.now() - c.statsAt > STREAM_STATS_MS / 2) sendStats(c);
    dropDecoder(c);
    if (c.ws) c.ws.close();
    hooks.onDown();
  }

  function fail(c, final) {
    if (c !== conn) return;
    // The Mac took the ticket but its socket never opened. Once can be the network; twice in a
    // row means the browser did not keep the cookie, and every retry would mint another
    // session and push out the owner's older ones.
    if (c.exchanged && !c.opened && ++unopened > 1) final = refused[target] = true;
    if (Date.now() - c.openedAt > STREAM_RETRY_MIN_MS) retryMs = STREAM_RETRY_MIN_MS; // it did work for a while
    close();
    if (final) return;
    retryTimer = setTimeout(open, retryMs);
    retryMs = Math.min(retryMs * 2, STREAM_RETRY_MAX_MS);
  }

  function open() {
    if (noDecoder || refused[target]) return;
    if (typeof VideoDecoder === "undefined") { noDecoder = true; return; }
    var now = Date.now();
    var c = conn = { ws: null, decoder: null, codec: null, needKey: true, keyAsked: now, errors: 0,
      seen: now, openedAt: now, statsAt: now, latency: [], reported: false, exchanged: false, opened: false, rtt: Infinity, offset: 0, chain: Promise.resolve() };
    c.timer = setInterval(function () {
      if (Date.now() - c.seen > STREAM_SILENT_MS) return fail(c);
      send(c, { t: Date.now() });
      if (Date.now() - c.statsAt >= STREAM_STATS_MS) sendStats(c);
    }, 1000);
    socketBase(target).then(function (base) {
      if (c !== conn) return;
      c.exchanged = base !== location.origin;
      connect(c, base);
    }).catch(function () { fail(c); });
  }

  // The Mac streams to the phone directly, on its own origin. A one-time ticket
  // buys this page the Mac's normal session cookie; the ticket never goes in a URL.
  function socketBase(t) {
    if (t !== "mac") return Promise.resolve(location.origin);
    return fetch("/screen/mac/stream/ticket", { method: "POST" }).then(function (res) {
      if (!res.ok) throw new Error("no ticket");
      return res.json();
    }).then(function (got) {
      if (!got.base) return location.origin; // this page came from the Mac itself
      if (got.base.indexOf("https://") !== 0) throw new Error("bad base");
      // no-cors: the reply is opaque; whether the socket opens says if it worked
      return fetch(got.base + "/screen/mac/stream/session",
        { method: "POST", mode: "no-cors", credentials: "include", body: got.ticket })
        .then(function () { return got.base; });
    });
  }

  function connect(c, base) {
    c.seen = Date.now();
    var ws = c.ws = new WebSocket(base.replace(/^http/, "ws") + "/screen/" + target + "/stream");
    ws.binaryType = "arraybuffer";
    ws.onopen = function () { c.opened = true; unopened = 0; c.seen = Date.now(); send(c, { t: Date.now() }); };
    ws.onclose = function (e) {
      if (c !== conn) return;
      if (e.code === 1008 || e.code === 4005) refused[target] = true;
      fail(c, refused[target]);
    };
    ws.onmessage = function (e) {
      if (c !== conn) return;
      c.seen = Date.now();
      if (typeof e.data === "string") return onClock(c, JSON.parse(e.data));
      send(c, { ack: 1 });
      // chained: the first keyframe waits for isConfigSupported, frames must stay in order
      c.chain = c.chain.then(function () { return c === conn && onVideo(c, e.data); })
        .catch(function () { decoderError(c); });
    };
  }

  // Gateway clock minus ours, from the fastest round trip so far.
  function onClock(c, m) {
    var rtt = Date.now() - m.t;
    if (rtt < c.rtt) { c.rtt = rtt; c.offset = m.s - (m.t + rtt / 2); }
  }

  function onVideo(c, data) {
    var head = new DataView(data), key = head.getUint8(0) & 1, ts = head.getFloat64(1, true);
    var au = new Uint8Array(data, 9);
    if (key) {
      var codec = avcCodec(au);
      if (codec && (codec !== c.codec || !c.decoder))
        return makeDecoder(c, codec).then(function (ok) { if (ok) decode(c, key, ts, au); });
    }
    decode(c, key, ts, au);
  }

  function makeDecoder(c, codec) {
    var config = { codec: codec, hardwareAcceleration: "prefer-hardware", optimizeForLatency: true };
    return Promise.resolve().then(function () { return VideoDecoder.isConfigSupported(config); })
      .then(function (r) { return r.supported === true; }, function () { return false; })
      .then(function (hw) {
        if (c !== conn) return false;
        console.info("screen stream: hardware decode " + (hw ? "supported" : "not supported"));
        if (!hw) {
          noDecoder = true;
          c.latency = [];
          send(c, { stats: { hw: false } }); // the gateway log then says why the page left
          fail(c, true);
          return false;
        }
        dropDecoder(c);
        c.codec = codec;
        var d = c.decoder = new VideoDecoder({
          output: function (frame) {
            if (c !== conn || c.decoder !== d) return frame.close();
            if (c.rtt < Infinity) c.latency.push(Date.now() + c.offset - frame.timestamp / 1000);
            hooks.onFrame(frame);
          },
          error: function () { if (c.decoder === d) decoderError(c); }
        });
        d.configure(config);
        return true;
      });
  }

  function decode(c, key, ts, au) {
    if (key && c.decoder) c.needKey = false;
    if (!c.needKey && !key && c.decoder.decodeQueueSize > 3) askKeyframe(c); // fell behind: skip ahead
    if (c.needKey) {
      if (Date.now() - c.keyAsked >= STREAM_KEY_AGAIN_MS) askKeyframe(c);
      return;
    }
    try {
      c.decoder.decode(new EncodedVideoChunk({ type: key ? "key" : "delta", timestamp: Math.round(ts * 1000), data: au }));
    } catch (e) { decoderError(c); }
  }

  function decoderError(c) {
    if (c !== conn) return;
    c.errors++;
    if (c.errors > 1) return fail(c);
    dropDecoder(c);
    askKeyframe(c);
  }

  function stop() {
    target = null;
    clearTimeout(retryTimer);
    close();
  }

  return {
    // No-op while this target is already wanted; else connects at once with fresh retry timing.
    start: function (t) {
      if (t === target) return;
      stop();
      target = t;
      retryMs = STREAM_RETRY_MIN_MS;
      open();
    },
    stop: stop,
    // The keyframe on resume redraws the picture even if the screen did not change meanwhile.
    pause: function (on) {
      if (!conn) return;
      send(conn, { pause: on });
      if (!on) send(conn, { keyframe: true });
    }
  };
}

if (typeof module !== "undefined")
  module.exports = { avcCodec: avcCodec, percentile: percentile, needsCrop: needsCrop, createStreamClient: createStreamClient };

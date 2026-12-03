// Cursor-mode pure logic for the Remote Screen Control page. Inlined into
// screen.html at serve time (browser: plain functions, no module syntax) and
// loaded by tests/test_screen_cursor.py under node via module.exports.
// No DOM, no fetch — everything here is testable without a browser.
"use strict";

var GAIN = 1.5;          // finger CSS px -> cursor CSS px
var TAP_MS = 300;        // tap = hold at most this long...
var TAP_DIST_CSS = 8;    // ...and move at most this far (CSS px)
var LONGPRESS_MS = 500;  // held this long without moving -> right-click
var SLEEP_CONFIRM_MS = 3000;  // Sleep button: second tap must land within this
var ZOOM_MAX = 4;        // Mini PC pinch zoom: at most this many times the fit scale...
var ZOOM_MIN_CAP = 2;    // ...but always up to 2x real pixels (a 1920 px desktop fits a phone at ~0.2)

function initialCursor(frameW, frameH) {
  return { x: Math.round(frameW / 2), y: Math.round(frameH / 2), frameW: frameW, frameH: frameH };
}

function nextCursor(prev, dxCss, dyCss, gain, scale, frameW, frameH) {
  // scale = displayed CSS px per frame px; never mutates prev.
  var dxFrame = dxCss * gain / scale;
  var dyFrame = dyCss * gain / scale;
  return {
    x: Math.min(Math.max(Math.round(prev.x + dxFrame), 0), frameW - 1),
    y: Math.min(Math.max(Math.round(prev.y + dyFrame), 0), frameH - 1),
    frameW: frameW,
    frameH: frameH
  };
}

// Mini PC: the remote can change its resolution mid-session while a
// restored/moved cursor still carries the old dims — rescale the point
// proportionally so the overlay and the real click point agree.
function rescaleCursor(cursor, frameW, frameH) {
  if (!cursor || !cursor.frameW || !cursor.frameH)
    return initialCursor(frameW, frameH);
  if (cursor.frameW === frameW && cursor.frameH === frameH)
    return cursor;
  return {
    x: Math.min(Math.max(Math.round(cursor.x * frameW / cursor.frameW), 0), frameW - 1),
    y: Math.min(Math.max(Math.round(cursor.y * frameH / cursor.frameH), 0), frameH - 1),
    frameW: frameW,
    frameH: frameH
  };
}

function classifyGesture(dtMs, distCss) {
  return dtMs <= TAP_MS && distCss <= TAP_DIST_CSS ? "tap" : "drag";
}

function clickPayload(kind, cursor, frameW, frameH) {
  // frame px -> the protocol's normalized 0..1 space.
  return { type: kind, x: cursor.x / frameW, y: cursor.y / frameH };
}

// Two-tap confirm for the Sleep PC button: the first tap arms it for
// SLEEP_CONFIRM_MS, a second tap within that window fires. Pure — the page
// owns the timers and rendering. state is null (disarmed) or {deadline}.
function sleepTap(state, nowMs) {
  if (state && nowMs <= state.deadline)
    return { state: null, fire: true };
  return { state: { deadline: nowMs + SLEEP_CONFIRM_MS }, fire: false };
}

function sleepLabel(armed) {
  return armed ? "Confirm" : "Sleep";
}

// Mini PC pinch zoom. A pinch that began at display scale s0 with finger
// spread d0 is now at spread d: the new scale, clamped to
// fit .. max(ZOOM_MAX x fit, ZOOM_MIN_CAP).
function pinchScale(s0, d0, d, fit) {
  if (!(d0 > 0)) return s0;
  return Math.min(Math.max(s0 * d / d0, fit), Math.max(fit * ZOOM_MAX, ZOOM_MIN_CAP));
}

// Scroll offset that puts frame point f (frame px) under client coordinate c,
// given the canvas edge's client coordinate at the current scroll offset and
// the display scale s. The browser clamps it to the scrollable range.
function focalScroll(scroll, edge, f, s, c) {
  return scroll + edge + f * s - c;
}

// Mac/PC pinch zoom. A view is {z, x, y}: the visible box shows screen
// region x..x+1/z, y..y+1/z (normalized). The gateway is asked for exactly
// that region, so zooming in gets sharper instead of blurrier.
var VIEW_ZOOM_MAX = 6;

function clampView(v) {
  var z = Math.min(Math.max(v.z, 1), VIEW_ZOOM_MAX);
  if (z < 1.05) return { z: 1, x: 0, y: 0 }; // snap: pinching back out ends the zoom
  var side = 1 / z;
  return { z: z, x: Math.min(Math.max(v.x, 0), 1 - side), y: Math.min(Math.max(v.y, 0), 1 - side) };
}

// Screen point (normalized) under view-box point (nx, ny) (0..1 across the box).
function viewToScreen(v, nx, ny) {
  return { x: v.x + nx / v.z, y: v.y + ny / v.z };
}

// The screen point under the pinch's start centroid c0 (box space, view v0)
// stays under the live centroid c1 at finger-spread ratio `ratio`.
function pinchView(v0, c0, c1, ratio) {
  var f = viewToScreen(v0, c0.x, c0.y);
  var z = Math.min(Math.max(v0.z * ratio, 1), VIEW_ZOOM_MAX);
  return clampView({ z: z, x: f.x - c1.x / z, y: f.y - c1.y / z });
}

// One-finger pan by a box-space finger delta: the content follows the finger.
function panView(v, dx, dy) {
  return clampView({ z: v.z, x: v.x - dx / v.z, y: v.y - dy / v.z });
}

// CSS transform (origin 0 0) that shows a frame drawn for view `shown` as
// view `v` in a W x H box: instant pinch/pan feedback until the new crop lands.
function viewTransform(shown, v, W, H) {
  var s = v.z / shown.z;
  return "translate(" + (shown.x - v.x) * v.z * W + "px," + (shown.y - v.y) * v.z * H + "px) scale(" + s + ")";
}

if (typeof module !== "undefined")
  module.exports = {
    initialCursor: initialCursor, nextCursor: nextCursor,
    rescaleCursor: rescaleCursor,
    classifyGesture: classifyGesture, clickPayload: clickPayload,
    sleepTap: sleepTap, sleepLabel: sleepLabel,
    pinchScale: pinchScale, focalScroll: focalScroll, ZOOM_MAX: ZOOM_MAX, ZOOM_MIN_CAP: ZOOM_MIN_CAP,
    clampView: clampView, viewToScreen: viewToScreen, pinchView: pinchView, panView: panView,
    viewTransform: viewTransform, VIEW_ZOOM_MAX: VIEW_ZOOM_MAX,
    GAIN: GAIN, TAP_MS: TAP_MS, TAP_DIST_CSS: TAP_DIST_CSS,
    LONGPRESS_MS: LONGPRESS_MS, SLEEP_CONFIRM_MS: SLEEP_CONFIRM_MS
  };

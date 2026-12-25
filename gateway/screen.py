"""Remote screen control router: cookie handshake, JPEG frames, input, open-app.

Design: docs/superpowers/specs/2026-10-04-remote-screen-control-design.md
("gateway/screen.py" section). `/screen/*` accepts a `screen_session` cookie or
the Bearer `ios_token` — never the shared token (403, distinct from 401, so a
leaked windows-agent token cannot watch or drive either screen). Mac
frames/input run in-process via `mac.screen.driver` (imported lazily at call
time so the router mounts even before SC1 lands); windows frames/input ride
`gateway.agents.agent_roundtrip`. Sessions/nonces live in module dicts, swept
on access (max 5 live sessions, 12 h; nonces 60 s single-use). Nothing here
ever logs a token, cookie, nonce, or typed-text value.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import hashlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import sys
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Collection, Literal

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, Response, WebSocket
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, model_validator
from starlette.concurrency import run_in_threadpool

from common import config
from gateway.agents import WINDOWS_ROLE, agent_roundtrip
from gateway.registry import roles, send_to_role
from mac.voice import router as voice_router

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/screen")

Target = Literal["mac", "windows", "minipc"]

MINIPC_VNC_DETAIL = "minipc target uses the VNC websocket"

SCREEN_HTML = Path(__file__).resolve().parent / "static" / "screen.html"
CURSOR_JS = SCREEN_HTML.parent / "cursor.js"
STREAM_JS = SCREEN_HTML.parent / "stream.js"

NOT_AUTHENTICATED = "not authenticated"
SHARED_TOKEN_DETAIL = "shared token not valid for screen"
PC_OFFLINE_DETAIL = "pc offline"
MAC_OFFLINE_DETAIL = "mac offline"

# Split deploy (gateway on the mini PC): the Quartz driver only runs on the Mac,
# so target "mac" is forwarded to the Mac's own gateway at this URL with the
# ios_token. Unset = this process runs on the Mac and drives it in-process.
MAC_GATEWAY_ENV = "MAC_GATEWAY_URL"
MAC_PROXY_TIMEOUT = httpx.Timeout(15.0, connect=5.0)

SESSION_COOKIE = "screen_session"
SESSION_MAX = 5
SESSION_TTL_S = 43200  # 12 h — matches the cookie Max-Age.

BOOTSTRAP_TTL_S = 60.0

_INPUT_MAX_EVENTS = 60
_INPUT_WINDOW_S = 2.0

# token/nonce -> unix expiry; swept on access. Restart the gateway to reset.
_SESSIONS: dict[str, float] = {}
_BOOTSTRAPS: dict[str, float] = {}
# target -> monotonic timestamps of recent input events (rolling 60/2 s limit).
_input_times: dict[str, collections.deque[float]] = {}
# One lock per target so concurrent frame pulls don't interleave captures.
_frame_locks: dict[str, asyncio.Lock] = {"mac": asyncio.Lock(), "windows": asyncio.Lock()}


def _sweep(store: dict[str, float]) -> None:
    now = time.time()
    for key in [k for k, exp in store.items() if exp <= now]:
        del store[key]


def _mint_session() -> str:
    """Sweep expired sessions, evict the oldest past 5, mint a fresh token."""
    _sweep(_SESSIONS)
    while len(_SESSIONS) >= SESSION_MAX:
        oldest = min(_SESSIONS, key=_SESSIONS.get)
        del _SESSIONS[oldest]
    token = secrets.token_urlsafe(32)
    _SESSIONS[token] = time.time() + SESSION_TTL_S
    return token


def _authorized(request: Request) -> str | None:
    """How the request authenticated: "cookie", "bearer", "shared", or None.

    "shared" means the Bearer matches the shared token — callers 403 it, the
    one screen-route scope rule with no exception in this module.
    """
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie:
        _sweep(_SESSIONS)
        expiry = _SESSIONS.get(cookie)
        if expiry is not None and expiry > time.time():
            return "cookie"
    header = request.headers.get("authorization", "")
    if header.startswith("Bearer "):
        value = header[7:]
        shared = config.get_token() or ""
        if shared and hmac.compare_digest(value.encode(), shared.encode()):
            return "shared"
        ios = config.get_token(name="ios_token") or ""
        if ios and hmac.compare_digest(value.encode(), ios.encode()):
            return "bearer"
    return None


def _require(request: Request) -> str:
    kind = _authorized(request)
    if kind == "shared":
        raise HTTPException(status_code=403, detail=SHARED_TOKEN_DETAIL)
    if kind is None:
        raise HTTPException(status_code=401, detail=NOT_AUTHENTICATED)
    return kind


async def ws_authorized(ws: WebSocket, extra_origins: Collection[str] = ()) -> bool:
    """The rule for every /screen WebSocket, checked before accept().

    A WebSocket carries .cookies/.headers like a Request, so _authorized serves
    both. Cross-site WebSocket hijack guard: a cookie-authenticated connection
    must prove same-origin (Origin netloc == the Host we serve, or the
    tailscale serve base from _public_base) or come from an exact member of
    extra_origins. Bearer connections are the iOS app: no Origin, no check.
    """
    kind = _authorized(ws)
    if kind != "cookie":
        return kind == "bearer"
    origin = ws.headers.get("origin")
    if not origin:
        return False
    if origin in extra_origins:
        return True
    allowed = {ws.headers.get("host", ""), urllib.parse.urlsplit(await _public_base()).netloc}
    return urllib.parse.urlsplit(origin).netloc in allowed


def set_session_cookie(response: Response) -> None:
    response.set_cookie(
        SESSION_COOKIE, _mint_session(),
        max_age=SESSION_TTL_S, httponly=True, secure=True,
        samesite="strict", path="/screen",
    )


_insecure_mac_url_logged = False


def _mac_gateway() -> str | None:
    """The Mac gateway base URL, or None. Only an https:// URL counts: the
    proxy sends the ios_token, which must never cross the network in clear.
    Anything else is treated as unset, with one error log (never the URL)."""
    url = os.environ.get(MAC_GATEWAY_ENV, "").rstrip("/")
    if not url:
        return None
    if not url.startswith("https://"):
        global _insecure_mac_url_logged
        if not _insecure_mac_url_logged:
            _insecure_mac_url_logged = True
            logger.error("screen: %s must be https; ignoring it (treated as unset)", MAC_GATEWAY_ENV)
        return None
    return url


MAC_OFFLINE_STATUS = {"target": "mac", "online": False, "tcc_ok": None, "display_asleep": None, "focus_lock": None}
_offbox_logged = False


def _require_local_mac() -> None:
    """Gate the in-process Mac path (MAC_GATEWAY_URL unset) to macOS.

    Off the Mac (the mini PC box with its MAC_GATEWAY_URL lost) importing the
    Quartz driver raises OSError and `open -a` does not exist, so every such
    call would 500. Fail loudly instead: 503 "mac offline", one error log.
    """
    if sys.platform == "darwin":
        return
    global _offbox_logged
    if not _offbox_logged:
        _offbox_logged = True
        logger.error(
            "screen: %s unset on a non-macOS host (%s); /screen/mac/* reports offline "
            "until it points at the Mac gateway", MAC_GATEWAY_ENV, sys.platform,
        )
    raise HTTPException(status_code=503, detail=MAC_OFFLINE_DETAIL)


def _local_mac_driver():
    """The in-process Quartz driver, or 503 "mac offline" off macOS."""
    _require_local_mac()
    from mac.screen import driver
    return driver


_mac_http: httpx.AsyncClient | None = None


def _mac_client() -> httpx.AsyncClient:
    """Outbound client to the Mac gateway (tests swap in an ASGI transport here).

    One shared keep-alive client: a fresh client per frame paid a new TLS
    connection over the tailnet every pull (~260 ms/frame vs ~70 ms reused).
    """
    global _mac_http
    if _mac_http is None or _mac_http.is_closed:
        _mac_http = httpx.AsyncClient(timeout=MAC_PROXY_TIMEOUT)
    return _mac_http


async def _mac_forward(method: str, path: str, **kwargs) -> httpx.Response:
    """Forward one /screen/mac/<path> call to the Mac gateway.

    409/422/429 pass through with the Mac's detail; anything else that is not
    a 200/304 (Mac down, auth mismatch, driver error) is 503 "mac offline".
    The ios_token is never logged.
    """
    token = config.get_token(name="ios_token")
    if not token:
        raise HTTPException(status_code=503, detail=MAC_OFFLINE_DETAIL)
    headers = {"Authorization": f"Bearer {token}", **kwargs.pop("headers", {})}
    try:
        resp = await _mac_client().request(method, f"{_mac_gateway()}/screen/mac/{path}", headers=headers, **kwargs)
    except httpx.HTTPError as exc:
        logger.warning("mac gateway unreachable: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail=MAC_OFFLINE_DETAIL) from None
    if resp.status_code in (200, 304):
        return resp
    if resp.status_code in (409, 422, 429):
        try:
            detail = resp.json().get("detail")
        except ValueError:
            detail = None
        raise HTTPException(status_code=resp.status_code, detail=detail or MAC_OFFLINE_DETAIL)
    logger.warning("mac gateway answered %d for %s", resp.status_code, path)
    raise HTTPException(status_code=503, detail=MAC_OFFLINE_DETAIL)


def _windows_online() -> None:
    if WINDOWS_ROLE not in roles():
        raise HTTPException(status_code=503, detail=PC_OFFLINE_DETAIL)


def _input_slot_available(target: str, count: int) -> bool:
    """Consume `count` rolling-window slots; False = rate limited (60 events / 2 s)."""
    window = _input_times.setdefault(target, collections.deque())
    now = time.monotonic()
    while window and window[0] <= now - _INPUT_WINDOW_S:
        window.popleft()
    if len(window) >= _INPUT_MAX_EVENTS:
        return False
    for _ in range(count):
        window.append(now)
    return True


_Key = Literal[
    "return", "esc", "delete", "tab", "space", "up", "down", "left", "right",
    "home", "end", "pageup", "pagedown",
    "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12",
    "a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k", "l", "m",
    "n", "o", "p", "q", "r", "s", "t", "u", "v", "w", "x", "y", "z",
    "0", "1", "2", "3", "4", "5", "6", "7", "8", "9",
    "-", "=", "[", "]", ";", "'", ",", ".", "/", "\\", "`",
]


class ScreenEvent(BaseModel):
    """One normalized input event (coords 0..1, scroll steps -1..1)."""

    type: Literal["move", "tap", "dblclick", "right", "drag", "scroll", "text", "key"]
    x: float | None = Field(default=None, ge=0, le=1)
    y: float | None = Field(default=None, ge=0, le=1)
    dx: float | None = Field(default=None, ge=-1, le=1)
    dy: float | None = Field(default=None, ge=-1, le=1)
    button: Literal["left", "right"] = "left"
    text: str | None = Field(default=None, max_length=100)
    key: _Key | None = None
    mods: list[Literal["cmd", "ctrl", "alt", "shift"]] = []
    # Focus lock (mac only): refuse the event (409) unless this app/window has
    # focus and, for pointer events, owns the element under the point.
    require_app: str | None = Field(default=None, min_length=1, max_length=64)
    require_window: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _fields_for_type(self) -> "ScreenEvent":
        if self.require_window is not None and self.require_app is None:
            raise ValueError("require_window needs require_app")
        if self.type == "scroll" and self.require_app is not None and (self.x is None or self.y is None):
            raise ValueError("a scroll with require_app needs x and y")
        if self.type in ("move", "tap", "dblclick", "right", "drag"):
            if self.x is None or self.y is None:
                raise ValueError(f"{self.type} event requires x and y")
        elif self.type == "scroll":
            if self.dx is None and self.dy is None:
                raise ValueError("scroll event requires dx or dy")
        elif self.type == "text":
            if not self.text:
                raise ValueError("text event requires text")
        elif self.type == "key" and self.key is None:
            raise ValueError("key event requires key")
        return self


class InputBody(BaseModel):
    events: list[ScreenEvent] = Field(min_length=1, max_length=20)


class OpenBody(BaseModel):
    name: str = Field(pattern=r"^[\w .+-]{1,64}$")


@router.get("")
async def screen_page(request: Request, boot: str | None = Query(default=None)) -> Response:
    """Serve the control page; a Bearer/valid-nonce handshake mints the session cookie.

    `boot` is a single-use 60 s nonce (minted by SC7's launch route): valid +
    unexpired -> consumed here and exchanged for a session cookie; bogus,
    expired, or reused -> 401 unless the request already carries a valid
    session cookie (page reload of a once-used boot link stays 200). The boot
    value is never logged.
    """
    kind = None
    if boot is not None:
        _sweep(_BOOTSTRAPS)
        expiry = _BOOTSTRAPS.pop(boot, None)
        if expiry is not None and expiry > time.time():
            kind = "boot"
    if kind is None:
        kind = _require(request)
    # Serve-time inline: cursor.js and stream.js are spliced into the page's placeholder
    # script tags — one request, no extra route, no separate cacheable fetch.
    # frame-ancestors 'self': only the desktop page may frame it (ts.net is a
    # public suffix, so a tailnet sibling counts as same-site for cookies).
    page = SCREEN_HTML.read_text().replace("/*CURSOR_JS*/", CURSOR_JS.read_text())
    response = HTMLResponse(page.replace("/*STREAM_JS*/", STREAM_JS.read_text()),
                            headers={"Content-Security-Policy": "frame-ancestors 'self'"})
    if kind in ("bearer", "boot"):
        set_session_cookie(response)
    return response


class LaunchBody(BaseModel):
    target: Target


# Tailscale serve base URL, computed once on first use (SCREEN_PUBLIC_BASE wins
# per call) — restart the gateway to re-derive after a tailnet rename.
_public_base_cache: str | None = None


def _tailscale_dns_name() -> str:
    """Self.DNSName off `tailscale status --json` — the derivation serve.sh prints."""
    out = subprocess.run(
        ["tailscale", "status", "--json"], capture_output=True, check=True
    ).stdout
    return json.loads(out)["Self"]["DNSName"].rstrip(".")


async def _public_base() -> str:
    env_base = os.environ.get("SCREEN_PUBLIC_BASE")
    if env_base:
        return env_base.rstrip("/")
    global _public_base_cache
    if _public_base_cache is None:
        _public_base_cache = f"https://{await run_in_threadpool(_tailscale_dns_name)}:8790"
    return _public_base_cache


async def launch_screen(target: Target) -> dict:
    """Mint a single-use 60 s boot nonce and push a navigate to the ios app (SC7).

    Returns {"url": ..., "pushed": bool} — pushed is False when no ios WS is
    connected (caller opens the url itself). Never sets a session cookie and
    never logs the nonce.
    """
    _sweep(_BOOTSTRAPS)
    nonce = secrets.token_urlsafe(24)
    _BOOTSTRAPS[nonce] = time.time() + BOOTSTRAP_TTL_S
    url = f"{await _public_base()}/screen?boot={nonce}&target={target}"
    pushed = False
    if "ios" in roles():
        # Same navigate shape handle_handoff_open pushes (flight.py:155).
        pushed = await send_to_role(
            "ios", {"id": uuid.uuid4().hex, "type": "navigate", "payload": {"url": url}}
        )
    return {"url": url, "pushed": pushed}


@router.post("/launch")
async def screen_launch(request: Request, body: LaunchBody) -> dict:
    # Launch-only exception to the shared-token 403: any valid auth (cookie,
    # ios Bearer, or the shared Bearer) may mint a boot nonce — never a session.
    kind = _authorized(request)
    if kind is None:
        raise HTTPException(status_code=401, detail=NOT_AUTHENTICATED)
    result = await launch_screen(body.target)
    # The shared Bearer gets no boot URL in the body (a leaked shared token
    # must not trade a nonce for a session cookie); the phone receives it via
    # the WS push, so every other caller keeps the full shape.
    if kind == "shared":
        return {"pushed": result["pushed"]}
    return result


@router.get("/{target}/status")
async def screen_status(request: Request, target: Target) -> dict:
    _require(request)
    if target == "mac" and _mac_gateway():
        try:
            return (await _mac_forward("GET", "status")).json()
        except HTTPException:
            return dict(MAC_OFFLINE_STATUS)
    if target == "mac":
        try:
            driver = _local_mac_driver()
        except HTTPException:
            return dict(MAC_OFFLINE_STATUS)
        return {
            "target": "mac", "online": True,
            "tcc_ok": driver.tcc_ok(), "display_asleep": driver.display_asleep(),
            "focus_lock": getattr(driver, "FOCUS_LOCK", False) is True,  # the box proxy checks this
        }
    if target == "minipc":
        from gateway.vnc import online
        return {"target": "minipc", "online": await online(), "tcc_ok": None, "display_asleep": None, "focus_lock": None}
    return {"target": "windows", "online": WINDOWS_ROLE in roles(), "tcc_ok": None, "display_asleep": None, "focus_lock": None}


@router.get("/{target}/frame")
async def screen_frame(
    request: Request,
    target: Target,
    w: int = Query(default=1170, ge=320, le=1600),
    q: int = Query(default=55, ge=20, le=90),
    z: float = Query(default=1.0, ge=1.0, le=8.0),
    x: float = Query(default=0.0, ge=0.0, le=1.0),
    y: float = Query(default=0.0, ge=0.0, le=1.0),
) -> Response:
    """One JPEG of the screen, `w` px wide. z > 1 = pinch zoom: only the
    region (x, y, 1/z, 1/z) (normalized, clamped onto the screen) is captured,
    so a zoomed view gets real pixels instead of an upscaled thumbnail. The
    reply's X-Crop header names the region it actually holds; no header =
    the whole screen (an older Mac gateway or agent that ignores the crop)."""
    _require(request)
    if target == "minipc":
        raise HTTPException(status_code=404, detail=MINIPC_VNC_DETAIL)
    crop = _crop(z, x, y)
    if target == "mac" and _mac_gateway():
        # The Mac computes the ETag; pass If-None-Match through so 304s survive.
        inm = request.headers.get("if-none-match")
        params = {"w": w, "q": q}
        if crop:
            params.update(z=z, x=crop[0], y=crop[1])
        async with _frame_locks[target]:
            resp = await _mac_forward(
                "GET", "frame", params=params,
                headers={"If-None-Match": inm} if inm else {},
            )
        out_headers = {k: resp.headers[k.lower()] for k in ("ETag", "X-Crop") if k.lower() in resp.headers}
        if resp.status_code == 304:
            return Response(status_code=304, headers=out_headers)
        return Response(content=resp.content, media_type="image/jpeg", headers=out_headers)
    async with _frame_locks[target]:
        if target == "mac":
            driver = _local_mac_driver()
            if crop:
                jpeg, _, _ = await run_in_threadpool(driver.capture_jpeg, w, q, crop)
            else:
                jpeg, _, _ = await run_in_threadpool(driver.capture_jpeg, w, q)
            cropped = crop is not None
        else:
            _windows_online()
            args = {"w": w, "q": q}
            if crop:
                args["crop"] = list(crop)
            reply = await agent_roundtrip(voice_router.request_envelope("screen_frame", args))
            if not reply.get("ok"):
                raise HTTPException(status_code=503, detail=str(reply.get("data") or PC_OFFLINE_DETAIL))
            jpeg = base64.b64decode(reply["data"]["jpeg"])
            cropped = crop is not None and reply["data"].get("crop") is not None  # an older agent ignores it
    etag = hashlib.sha1(jpeg).hexdigest()
    headers = {"ETag": etag}
    if cropped:
        headers["X-Crop"] = "%.6f,%.6f,%.6f" % (crop[0], crop[1], z)
    if request.headers.get("if-none-match", "").strip().strip('"') == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=jpeg, media_type="image/jpeg", headers=headers)


def _crop(z: float, x: float, y: float) -> tuple[float, float, float, float] | None:
    """Zoom region (x, y, w, h), normalized and kept on the screen; None = whole screen."""
    if z <= 1.0:
        return None
    side = 1.0 / z
    return (min(x, 1.0 - side), min(y, 1.0 - side), side, side)


def _refusal_detail(exc) -> dict:
    """409 body for a refused batch (driver FocusMismatch / InputHalted / ShortcutDenied).

    Never echoes a window title (the caller's require_window or the real
    one): app names and a window_matched boolean only. events_run counts the
    events that posted anything, the refused one only when it was partial.
    """
    events_run = exc.index + (1 if exc.partial else 0)
    if hasattr(exc, "shortcut"):  # duck-typed like `reason`: a reloaded driver is another class
        return {"error": "system_shortcut_denied", "shortcut": exc.shortcut,
                "refused_index": exc.index, "events_run": events_run, "partial": exc.partial,
                "message": (f"Refused: {exc.shortcut} is a system-wide macOS shortcut and is blocked by "
                            f"the gateway. Nothing was sent for event {exc.index}; events before it "
                            "already ran.")}
    if not hasattr(exc, "reason"):
        return {"error": "input_halted", "refused_index": exc.index, "events_run": events_run}
    msg = (f"Refused ({exc.reason}): {exc.actual_app or 'unknown app'} is focused or under the point, "
           f"not the required app/window. Events before index {exc.index} already ran.")
    if exc.partial:
        msg += f" Event {exc.index} was partially sent."
    return {"error": "focus_mismatch", "reason": exc.reason, "expected_app": exc.expected_app,
            "actual_app": exc.actual_app, "window_matched": exc.window_matched,
            "refused_index": exc.index, "events_run": events_run, "partial": exc.partial,
            "message": msg}


FOCUS_LOCK_UNSUPPORTED = {
    "error": "focus_lock_unsupported",
    "message": "The Mac gateway does not support require_app yet; nothing was sent.",
}


@router.post("/{target}/input")
async def screen_input(request: Request, target: Target, body: InputBody) -> dict:
    _require(request)
    if target == "minipc":
        raise HTTPException(status_code=404, detail=MINIPC_VNC_DETAIL)
    locked = any(e.require_app for e in body.events)
    if target == "windows" and locked:
        raise HTTPException(status_code=422, detail="require_app/require_window are only supported on target mac")
    if not _input_slot_available(target, len(body.events)):
        raise HTTPException(status_code=429, detail="too many input events")
    events = [event.model_dump() for event in body.events]
    # Audit trail: target, count, event types only — never coordinates or text.
    logger.info("screen input: %s %d events %s", target, len(events), [e["type"] for e in events])
    if target == "mac" and _mac_gateway():
        # An older Mac gateway silently drops require_* (pydantic ignores
        # unknown fields) and would post unlocked: refuse unless it says it
        # enforces the lock.
        if locked:
            try:
                supported = (await _mac_forward("GET", "status")).json().get("focus_lock") is True
            except (ValueError, AttributeError):  # not a JSON object: fail closed
                raise HTTPException(status_code=503, detail=MAC_OFFLINE_DETAIL) from None
            if not supported:
                raise HTTPException(status_code=409, detail=FOCUS_LOCK_UNSUPPORTED)
        await _mac_forward("POST", "input", json={"events": events})
    elif target == "mac":
        driver = _local_mac_driver()
        if locked and getattr(driver, "FOCUS_LOCK", False) is not True:  # a driver that drops require_app
            raise HTTPException(status_code=409, detail=FOCUS_LOCK_UNSUPPORTED)
        try:
            await run_in_threadpool(driver.send_events, events)
        except (driver.FocusMismatch, driver.InputHalted, driver.ShortcutDenied) as exc:
            detail = _refusal_detail(exc)
            logger.info("screen input refused: %s at index %d", detail.get("reason", detail["error"]), exc.index)
            raise HTTPException(status_code=409, detail=detail) from None
    else:
        _windows_online()
        reply = await agent_roundtrip(voice_router.request_envelope("screen_input", {"events": events}))
        if not reply.get("ok"):
            raise HTTPException(status_code=503, detail=str(reply.get("data") or PC_OFFLINE_DETAIL))
    return {"ok": True}


@router.post("/{target}/open")
async def screen_open(request: Request, target: Target, body: OpenBody) -> dict:
    _require(request)
    if target == "minipc":
        raise HTTPException(status_code=404, detail=MINIPC_VNC_DETAIL)
    if target == "mac" and _mac_gateway():
        await _mac_forward("POST", "open", json=body.model_dump())
    elif target == "mac":
        _require_local_mac()
        proc = await run_in_threadpool(subprocess.run, ["open", "-a", body.name])
        if proc.returncode != 0:
            raise HTTPException(status_code=422, detail="app not found")
    else:
        _windows_online()
        reply = await agent_roundtrip(voice_router.request_envelope("open", {"name": body.name}))
        if not reply.get("ok"):
            raise HTTPException(status_code=422, detail=str(reply.get("data") or "app not found"))
    return {"ok": True}


@router.post("/windows/sleep")
async def screen_sleep(request: Request) -> dict:
    """Sleep the PC: the page's Sleep button rides the screen_session cookie
    (Path=/screen — it can never reach /pc/*), so this is the cookie-authed
    twin of wake.py's POST /pc/sleep, same agent roundtrip."""
    _require(request)
    _windows_online()
    reply = await agent_roundtrip(voice_router.request_envelope("sleep"))
    if not reply.get("ok"):
        raise HTTPException(status_code=503, detail=str(reply.get("data") or PC_OFFLINE_DETAIL))
    return {"ok": True}

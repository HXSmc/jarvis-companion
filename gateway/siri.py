"""Siri Shortcut endpoint: POST /siri/hey — transcript in, reply out.

Included by gateway/app.py (this module defines `router`).
The iPhone Shortcut POSTs {"text": "<transcript>"} and speaks the returned
{"reply": "..."} value (docs/DESIGN.md "Feature data flows" #5, iPhone row).
A Shortcut call must answer in seconds: status phrases are answered straight
from the agent registry, and everything that isn't a local intent (status,
quick-ask, screen, wake) goes to the mini PC router's POST /route (via
gateway/central.py), hard-bounded by ROUTER_TIMEOUT_SECONDS. The router's
action/session_id/title ride along so the phone can open the session.
Only the iPhone app's `ios_token` may reach the router: the Shortcut's shared
token can never start a router session (C1) — instead it gets a real answer
from the terse quick-ask pipeline (gateway/quick.py: vault -> web -> brain),
bounded by SHARED_TOKEN_TIMEOUT_SECONDS so Siri never hangs.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
from pathlib import Path
import re
import time
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from common import config
from gateway import central, notify, quick, screen, wake
from gateway.auth import _bearer_matches, ios_token_is_shared, require_bearer_any
from gateway.registry import roles
from mac.voice import router as voice_router

router = APIRouter()
_log = logging.getLogger("uvicorn.error")

# Hard cap on a router call; on expiry the endpoint returns the canned reply.
# Only the iPhone app (ios_token) reaches the router here, and it waits 30 s
# (App.swift ask()); the router's classify alone takes 8-25 s, so 15 s threw
# away direct answers that landed a few seconds later.
ROUTER_TIMEOUT_SECONDS = 27

# The router may still finish after our deadline, so never say "try again"
# (a retry with a new msg_id could start the task twice); _deliver_late
# sends the answer on when it lands.
_TIMEOUT_REPLY = "Still thinking. The answer will come to the app and WhatsApp."
# Same cap as central.ChatBody.text.
MAX_TEXT_CHARS = 4000
_ROUTER_DOWN_REPLY = "The mini PC router is unavailable, try again."
# The shared token can start nothing on the mini PC (C1): a general question
# instead goes through quick.ask (vault -> web -> brain, no router, no
# tools) — bounded tighter than quick.ask's own worst case (Jev 5 s + vault
# 20 s + web 40 s + brain 15 s) so a Shortcut run never hangs past Siri's
# own ~30 s ceiling.
SHARED_TOKEN_TIMEOUT_SECONDS = 25.0
_SHARED_TOKEN_TIMEOUT_REPLY = "That's taking a while, try asking again."
_SHARED_TOKEN_NO_ANSWER_REPLY = "I don't know that. Say research and your question, and I'll start a task."

# Owner, 2026-11-02: the Siri Shortcut must start tasks too. C1 still holds for
# the shared token in general (Windows agent, scripts); only a shared-token call
# from the owner's own iPhone, proven by Tailscale's device identity (whois on
# the peer IP: an untagged iOS node of the same tailnet user as this box), may
# reach the router, and only for task-shaped requests (quick.is_task). The phone
# is pinned by Tailscale's StableID (assigned by the control plane, not self-
# reported) listed in ~/.jarvis/owner_devices.json; no file = fail closed.
SHORTCUT_TASK_WAIT_SECONDS = 5.0
_NOTE_RE = re.compile(r"\b(?:new note|a note|in a note|make a note|take a note|note that|note)\b", re.IGNORECASE)
_NOTE_WRITE_RE = re.compile(r"\bwrite(?: down)?(?: in a note)?(?: that)?\s*[:,]?\s+(.+)$", re.IGNORECASE)
_NOTE_BODY_RE = re.compile(r"\bnote(?: that)?\s*[:,]?\s+(?!and\b)(.+)$", re.IGNORECASE)
_SHORTCUT_TASK_REPLY = "On it. I'll send updates to the Jarvis app and WhatsApp."
_WHOIS_TTL_SECONDS = 300.0
_whois_cache: dict[str, tuple[float, bool]] = {}
OWNER_DEVICES_FILE = Path.home() / ".jarvis" / "owner_devices.json"


def _owner_stable_ids() -> set[str]:
    try:
        return set(json.loads(OWNER_DEVICES_FILE.read_text()).get("iphone_stable_ids") or [])
    except (OSError, ValueError, AttributeError):
        return set()


async def _tailscale_json(*args: str) -> dict | None:
    try:
        proc = await asyncio.create_subprocess_exec(
            # --json must precede the positional IP: tailscale stops parsing flags there.
            "tailscale", args[0], "--json", *args[1:],
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=3)
        return json.loads(out) if proc.returncode == 0 else None
    except Exception:
        return None


async def _from_owner_iphone(request: Request) -> bool:
    """True only when the TCP peer is an untagged iOS node owned by this box's tailnet user."""
    ip = request.client.host if request.client else ""
    if not ip.startswith("100."):  # tailnet CGNAT range; tests/localhost never qualify
        return False
    hit = _whois_cache.get(ip)
    if hit and time.monotonic() - hit[0] < _WHOIS_TTL_SECONDS:
        return hit[1]
    who, me = await _tailscale_json("whois", ip), await _tailscale_json("status")
    ok = False
    try:
        node = who["Node"]
        ok = (node.get("StableID") in _owner_stable_ids() and not node.get("Tags")
              and node.get("Hostinfo", {}).get("OS") == "iOS"
              and who["UserProfile"]["ID"] == me["Self"]["UserID"])
    except (TypeError, KeyError):
        ok = False
    if who is not None and me is not None:  # a tailscale hiccup is not cached as "no"
        if len(_whois_cache) >= 64:
            _whois_cache.clear()
        _whois_cache[ip] = (time.monotonic(), ok)
    return ok

# A home-screen turn with no client thread_id is checked against the previous
# phone turn (owner, 2026-10-25): a follow-up reuses that turn's router thread
# (so it lands in the same session) and, when the router only answered directly
# (no session holds the history), carries the last Q/A in the text. Anything else
# opens a fresh thread with no history. Retries stay idempotent through msg_id,
# which the router dedupes before any thread lookup.
_THREAD_RE = re.compile(central.ID_PATTERN)

# shortcut: in-memory, so a gateway restart starts a fresh chat; persist if that bites.
_last_turn: dict | None = None
FOLLOWUP_WINDOW_SECONDS = 30 * 60
FOLLOWUP_CHECK_SECONDS = 8.0
_HISTORY_TURNS = 3
_HISTORY_ANSWER_CHARS = 1500
# Default NO: an earlier "any link counts" wording put unrelated questions in the old chat.
FOLLOWUP_INSTRUCTION = (
    'You label chat messages. Decide if the NEW message continues the previous exchange or starts a new topic.\n'
    'Answer NO (new topic) by default. A complete question or task that makes sense on its own is NO, even if it looks similar in form or is about a nearby subject.\n'
    'Answer YES only when the new message clearly depends on the previous exchange:\n'
    '- it points back with words like it, that, this, them, there, the same, also, and, too, then, why;\n'
    '- it replies to a question or offer from Jarvis (yes, no, do it, compare them, go ahead);\n'
    '- it changes or adds to what was just asked or built;\n'
    '- it names something from the previous exchange in order to act on it.\n'
    'Examples: after "capital of Australia? / Canberra": "and Sydney?" YES; "how many legs does a spider have?" NO.\n'
    'After "Did we fix X? / point me at the branch": "check the faef32 branch" YES; "send the email to Sam" NO.\n'
    'Reply with exactly one word: YES or NO.'
)


def _history_text(history: list[tuple[str, str]]) -> str:
    return "\n".join(f"Owner: {q}\nJarvis: {a[:_HISTORY_ANSWER_CHARS] or '(no answer yet)'}"
                     for q, a in history)


def _is_followup_blocking(history: list[tuple[str, str]], text: str) -> bool:
    prompt = f"Previous exchange:\n{_history_text(history)}\n\nNew message:\n{text}"
    out = central._run_claude_plain(prompt, FOLLOWUP_CHECK_SECONDS, system=FOLLOWUP_INSTRUCTION)
    return bool(out) and out.strip().upper().startswith("YES")


async def _followup_of_last(text: str) -> dict | None:
    """The previous phone turn when `text` continues it, else None (also on any failure)."""
    last = _last_turn
    if last is None or time.monotonic() - last["at"] > FOLLOWUP_WINDOW_SECONDS:
        return None
    try:
        loop = asyncio.get_running_loop()
        if await loop.run_in_executor(None, _is_followup_blocking, last["history"], text):
            return last
    except Exception:
        pass
    return None


def _forget_turn() -> None:
    global _last_turn
    _last_turn = None


def _remember_turn(thread_id: str, prior: dict | None, text: str, out: dict) -> None:
    global _last_turn
    reply = str(out.get("reply") or "")
    if reply == _ROUTER_DOWN_REPLY:
        return  # nothing reached the router: the next message is judged against the turn before
    history = (prior["history"] if prior else []) + [(text, "" if reply == _TIMEOUT_REPLY else reply)]
    sid = out.get("session_id") if isinstance(out.get("session_id"), str) else None
    _last_turn = {"thread_id": thread_id, "history": history[-_HISTORY_TURNS:],
                  "session_id": sid or (prior or {}).get("session_id"), "at": time.monotonic()}

# At most 2 concurrent router calls — a third gets an immediate busy reply
# (no queueing: a Shortcut can't out-wait a queue). Names kept from the brain era.
_brain_semaphore = asyncio.Semaphore(2)

# Crude per-process rate limit: max 20 router calls per rolling 60 s window.
_BRAIN_MAX_CALLS = 20
_BRAIN_WINDOW_SECONDS = 60.0
_brain_call_times: collections.deque[float] = collections.deque()


def _brain_slot_available() -> bool:
    """Consume a rolling-window slot; False = rate limited (20 calls / 60 s)."""
    now = time.monotonic()
    while _brain_call_times and _brain_call_times[0] <= now - _BRAIN_WINDOW_SECONDS:
        _brain_call_times.popleft()
    if len(_brain_call_times) >= _BRAIN_MAX_CALLS:
        return False
    _brain_call_times.append(now)
    return True


_BUSY_REPLY = "Jarvis is busy, try again in a moment."

# Transcripts answered locally from the registry — no brain call, no subprocess.
_STATUS_PHRASES = frozenset({"status", "health", "ping", "are you there"})


def _status_reply() -> str:
    """"Gateway online" answer built from the live agent registry."""
    connected = roles()
    if connected:
        return f"Jarvis gateway online. Connected: {', '.join(connected)}"
    return "Jarvis gateway online. Connected: none"


# Quick-ask prefixes (spec §18): "quick what…", "question who…", "q: how…",
# "? when…" → the terse gateway/quick.py pipeline. Matched case-insensitively
# on the stripped transcript; the prefix and its whitespace are stripped and
# the remainder goes to quick.ask. No brain slot is consumed — quick.py has
# its own budget.
_QUICK_PREFIX_RE = re.compile(r"^(?:(?:quick|question)\b|q:|\?)\s*", re.IGNORECASE)

_SCREEN_REPLIES = {
    "screen_mac": "Opening your Mac screen",
    "screen_windows": "Opening your PC screen",
    "screen_minipc": "Opening your Mini PC screen",
}

# The iPhone app's 3 screen chips (ios/.../App.swift ~1167) send one of these
# verbatim — phone callers only launch the screen on an exact match, never on
# voice_router.route()'s keyword/substring matching (which also fires on any
# text containing "screen" plus "mac"/"pc"/"windows"/"computer", e.g. "fix the
# screen bug on my mac"). Matched case-insensitively on the stripped text.
_PHONE_SCREEN_CMDS = {
    "show mac screen": "screen_mac",
    "show pc screen": "screen_windows",
    "show mini pc screen": "screen_minipc",
}

# Wake intents (spec §19), fullmatch on the stripped transcript: magic packet
# out, then the reply reports the online-wait result.
_WAKE_RE = re.compile(
    r"wake (up )?(my |the )?pc|turn on (my |the )?pc|start (my |the )?pc",
    re.IGNORECASE,
)


async def _router_reply(text: str, thread_id: str, msg_id: str,
                        timeout: float = ROUTER_TIMEOUT_SECONDS,
                        engine: str | None = None, new_session: bool = False) -> dict:
    """central.route (source "voice"), hard-bounded; failure → canned reply, never a 500.

    `reply` always holds something speakable: the router's reply, else its
    needs_input prompt, else the session title. action/session_id/title (and
    prompt/options on needs_input) are passed through for the phone.
    """
    task = asyncio.ensure_future(
        central.route(thread_id, msg_id, text, "voice", **central.route_opts(engine, new_session)))
    try:
        data = await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except asyncio.TimeoutError:
        # The router keeps going; hand its answer to the owner when it lands.
        late = asyncio.ensure_future(
            _deliver_late(task, text, thread_id, msg_id, engine, new_session))
        _late_tasks.add(late)
        late.add_done_callback(_late_tasks.discard)
        return {"reply": _TIMEOUT_REPLY}
    except Exception:
        return {"reply": _ROUTER_DOWN_REPLY}
    out = {k: data[k] for k in ("action", "session_id", "kind", "title", "prompt", "options") if k in data}
    out["reply"] = _speakable(data)
    return out


def _speakable(data: dict) -> str:
    return str(data.get("reply") or data.get("prompt") or data.get("title") or "On it.")


# Late answers: strong refs so the tasks aren't garbage-collected mid-flight.
_late_tasks: set[asyncio.Future] = set()
# Retries reuse msg_id, so the router returns the stored answer instead of
# routing twice; stay well under its 600 s pending-row takeover.
LATE_ANSWER_MAX_SECONDS = 300
LATE_RETRY_SECONDS = 5


async def _deliver_late(task: asyncio.Future, text: str, thread_id: str, msg_id: str,
                        engine: str | None = None, new_session: bool = False) -> None:
    """Wait out a router call that missed the request deadline, then send its answer to the app + WhatsApp."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LATE_ANSWER_MAX_SECONDS
    try:
        data = await task
    except Exception:  # the gateway's own read timeout fired; the router still finishes
        data = None
    while data is None and loop.time() < deadline:
        await asyncio.sleep(LATE_RETRY_SECONDS)
        try:
            data = await central.route(thread_id, msg_id, text, "voice",
                                       **central.route_opts(engine, new_session))
        except Exception:
            data = None
    if data is None:
        return
    question = " ".join(text.split())[:80]
    reply = _speakable(data)
    sid = data.get("session_id") if isinstance(data.get("session_id"), str) else None
    if data.get("action") == "answered":
        title, body = f"Answer: {question}", reply
    else:
        title, body = f"Started: {data.get('title') or question}", "Open the chat in the Jarvis app to follow it."
    await notify.push_app("answer", title, body, sid)
    await notify.whatsapp_owner(f"{title}\n\n{body}", f"[jarvis] {title}")


# The Shortcut sends the shared token; the iPhone app sends `ios_token`.
@router.post("/siri/hey", dependencies=[Depends(require_bearer_any("token", "ios_token"))])
async def siri_hey(request: Request, authorization: str | None = Header(default=None)) -> dict:
    """`{"text": "<transcript>", "thread_id"?: str, "msg_id"?: str}` → local intent or router → `{"reply": ...}`.

    A client `msg_id` (central.ID_PATTERN) is passed to the router so a retry is
    idempotent; without one each call gets a fresh id.

    The body is read off the Request (not a Pydantic param) so the Shortcut's
    POST works without a Content-Type header. Beyond 2 in-flight or 20/60 s
    router calls the answer is an immediate busy reply — never a queue.
    """
    try:
        body = await request.json()
        text = str(body.get("text") or "")
        client_thread = body.get("thread_id")
        thread_id = str(client_thread or f"voice-{uuid.uuid4().hex}")
        msg_id = str(body.get("msg_id") or uuid.uuid4().hex)
        engine = body.get("engine")
        new_session = body.get("new_session") is True
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail='expected JSON body {"text": "..."}')
    if len(text) > MAX_TEXT_CHARS:
        raise HTTPException(status_code=400, detail=f"text longer than {MAX_TEXT_CHARS} characters")
    # One line per call, no text (it may hold a question about a PIN): which client, which device.
    _log.info("siri/hey peer=%s chars=%d", request.client.host if request.client else "-", len(text))
    if text.strip().lower() in _STATUS_PHRASES:
        return {"reply": _status_reply()}
    # Quick-ask prefixes: delegate to the terse /ask pipeline (never a brain slot).
    stripped = text.strip()
    quick_match = _QUICK_PREFIX_RE.match(stripped)
    # A named non-Claude engine (glm, inkling, unknown, malformed): the text goes to the
    # router with that engine or nowhere. quick.ask may use claude/agy/OpenRouter.
    claude_ok = central.may_send_to_claude(engine or "claude")
    if quick_match and claude_ok:
        try:
            answer = (await quick.ask(stripped[quick_match.end():])).answer
        except Exception:
            return {"reply": "quick ask failed, try again"}
        return {"reply": answer or ""}
    # The phone (ios_token, not the shared token) vs. the Siri Shortcut
    # (shared token) — computed once, reused below for the router gate too.
    is_phone = not ios_token_is_shared() and _bearer_matches(
        authorization, config.get_token(name="ios_token")
    )
    # Screen intents (SC7): launch the control page instead of a brain call —
    # the same launch_screen POST /screen/launch uses, never an HTTP self-call.
    # Phone callers only match an exact button payload (see _PHONE_SCREEN_CMDS);
    # the Shortcut's free-form transcript still uses route()'s keyword matching.
    cmd = _PHONE_SCREEN_CMDS.get(stripped.lower()) if is_phone else voice_router.route(text)
    if cmd in _SCREEN_REPLIES:
        await screen.launch_screen(cmd[len("screen_"):])
        return {"reply": _SCREEN_REPLIES[cmd]}
    # Wake intents (§19): the online wait already happened inside wake_pc.
    if _WAKE_RE.fullmatch(stripped):
        try:
            result = await wake.wake_pc()
        except HTTPException as exc:
            if exc.status_code != 400:
                raise
            return {"reply": "no PC MAC configured"}
        if result["online"]:
            return {"reply": f"PC online in {round(result['waited_ms'] / 1000)} seconds"}
        if not result["sent"]:
            return {"reply": "PC wake failed to send — check the Mac and PC are on the same network"}
        return {"reply": "PC didn't come online after 90 seconds — check Wake-on-LAN is enabled"}
    # The dependency already let the bearer in; only the phone (is_phone) goes on
    # to the router. Every other caller here is the shared-token Shortcut — it
    # never reaches central.route; a general question gets a real answer from
    # quick.ask instead.
    # On-phone tool (owner, 2026-11-02): "open a new note and write my pin" -> the Shortcut
    # runs Create Note with `note`. PIN text only for the owner's iPhone; never logged.
    if _NOTE_RE.search(stripped):
        body = None
        if await _from_owner_iphone(request):
            body = quick.code_lookup(stripped, spoken=False)
        if body is None and not quick._CODE_Q_RE.search(stripped):  # no PIN text for other devices
            found = _NOTE_WRITE_RE.search(stripped) or _NOTE_BODY_RE.search(stripped)
            body = found.group(1).strip() if found else None
        if body:
            return {"reply": "Done, I made a note.", "note": body}
    if not is_phone and not claude_ok:
        # The Shortcut never reaches the router with an engine; refuse rather than
        # hand the text to quick.ask or the default-engine task path.
        raise HTTPException(status_code=400, detail="engine needs the app")
    if not is_phone and quick.is_task(stripped) and await _from_owner_iphone(request):
        if not (_THREAD_RE.fullmatch(thread_id) and _THREAD_RE.fullmatch(msg_id)):
            raise HTTPException(status_code=400, detail="invalid thread_id or msg_id")
        if _brain_semaphore.locked() or not _brain_slot_available():
            return {"reply": _BUSY_REPLY}
        async with _brain_semaphore:
            out = await _router_reply(text, thread_id, msg_id, timeout=SHORTCUT_TASK_WAIT_SECONDS)
        # The router keeps classifying; _deliver_late sends its answer to the app + WhatsApp.
        return {"reply": _SHORTCUT_TASK_REPLY if out["reply"] == _TIMEOUT_REPLY else out["reply"]}
    if not is_phone:
        try:
            result = await asyncio.wait_for(quick.ask(stripped, codes=await _from_owner_iphone(request)), timeout=SHARED_TOKEN_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            return {"reply": _SHARED_TOKEN_TIMEOUT_REPLY}
        except Exception:
            return {"reply": _SHARED_TOKEN_NO_ANSWER_REPLY}
        return {"reply": result.answer or _SHARED_TOKEN_NO_ANSWER_REPLY}
    if not _THREAD_RE.fullmatch(thread_id):
        raise HTTPException(status_code=400, detail="invalid thread_id")
    if not _THREAD_RE.fullmatch(msg_id):
        raise HTTPException(status_code=400, detail="invalid msg_id")
    if engine is not None and not (isinstance(engine, str) and central._ENGINE_RE.fullmatch(engine)):
        raise HTTPException(status_code=400, detail="invalid engine")
    if _brain_semaphore.locked() or not _brain_slot_available():
        return {"reply": _BUSY_REPLY}
    async with _brain_semaphore:
        # "New session" (app toggle) never joins the last chat: fresh thread, new_only.
        if client_thread or new_session:
            return await _router_reply(text, thread_id, msg_id, engine=engine, new_session=new_session)
        # A non-Claude engine (glm, inkling, ...): its words never go to the Haiku follow-up
        # check, and its turn is not remembered, so a later Claude turn never carries it either.
        # No engine named = the router's default, claude.
        if not claude_ok:
            _forget_turn()
            return await _router_reply(text, thread_id, msg_id, engine=engine)
        started = time.monotonic()
        prior = await _followup_of_last(stripped)
        routed = text
        if prior:
            thread_id = prior["thread_id"]
            if not prior["session_id"]:
                routed = (f"Earlier in this chat:\n{_history_text(prior['history'])}\n\n"
                          f"Now the owner says (a follow-up to the above):\n{text}")
        # The app gives up at 30 s: the follow-up check comes out of the router's wait.
        left = max(1.0, ROUTER_TIMEOUT_SECONDS - (time.monotonic() - started))
        out = await _router_reply(routed, thread_id, msg_id, timeout=left, engine=engine)
        # The router may join a default-engine turn to a glm/inkling session: remember the
        # turn (for the next Haiku follow-up check) only when it stayed with Claude.
        if central.may_send_to_claude(out.get("kind") or "claude"):
            _remember_turn(thread_id, prior, stripped, out)
        else:
            _forget_turn()
        return out

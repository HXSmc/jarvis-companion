"""Engine privacy (2026-11-29): when the owner picks glm or inkling, that session's
prompt and reply never reach Claude. Two automatic gateway paths used to send them
to `claude -p --model haiku`: the card recap (/central/sessions) and the Siri
follow-up check. Both now go to Claude only for engine "claude" rows that are not
local_only; anything else (glm, inkling, an unknown engine, no engine) fails closed.

The Haiku call is `central._run_claude_plain`; every test replaces it with a
recorder and also makes `subprocess.run` fail, so no real CLI can run.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from common import config
from gateway import central, siri
from gateway.stubs import router_stub
from test_central import IOS, TOKEN, stub_router  # noqa: F401  (autouse fixture)
from test_central_plain import NOW, REAL_GENERATE

REAL_FOLLOWUP = siri._is_followup_blocking  # captured before conftest stubs it

SECRET = {
    "glm": "GLM-PRIVATE-7731",
    "inkling": "INKLING-PRIVATE-4412",
    "local": "LOCALONLY-PRIVATE-9020",
    "unknown": "QWEN-PRIVATE-1188",
    "none": "NOENGINE-PRIVATE-5561",
}


def _row(sid, title, summary, **extra):
    return {"session_id": sid, "kind": "claude", "title": title, "state": "running",
            "phase": "in_progress", "cwd": "/home/user/work/x",
            "updated_at": "2026-10-15T11:59:00Z", "last_activity_at": "2026-10-15T11:59:00Z",
            "summary": summary, **extra}


FAKE_SESSIONS = [
    _row("s-claude", "Claude task", "claude summary ok", engine="claude"),
    _row("s-glm", f"GLM task {SECRET['glm']}", f"glm summary {SECRET['glm']}", engine="glm", kind="glm"),
    _row("s-ink", f"Inkling task {SECRET['inkling']}", f"inkling summary {SECRET['inkling']}", engine="inkling"),
    _row("s-local", f"Local {SECRET['local']}", f"local summary {SECRET['local']}", engine="claude", local_only=True),
    _row("s-qwen", f"Qwen {SECRET['unknown']}", f"qwen summary {SECRET['unknown']}", engine="qwen"),
    _row("s-none", f"No engine {SECRET['none']}", f"none summary {SECRET['none']}"),
]


@pytest.fixture
def haiku(monkeypatch) -> list[str]:
    """Record every prompt that would go to Haiku; no subprocess may run at all."""
    prompts: list[str] = []

    def record(prompt, timeout_s, system=central.PLAIN_INSTRUCTION):
        prompts.append(prompt)
        return None

    def no_subprocess(*a, **k):
        raise AssertionError(f"subprocess.run called: {a[:1]}")

    monkeypatch.setattr(central, "_run_claude_plain", record)
    monkeypatch.setattr(siri, "_is_followup_blocking", REAL_FOLLOWUP)  # the real check, which calls Haiku
    monkeypatch.setattr(central.subprocess, "run", no_subprocess)
    return prompts


def _poll_sessions(monkeypatch, items, events=None):
    monkeypatch.setattr(router_stub, "SESSIONS", items)
    monkeypatch.setattr(central, "_now", lambda: NOW)
    monkeypatch.setattr(central, "_generate_plain", REAL_GENERATE)  # conftest stubs it
    if events is not None:
        monkeypatch.setattr(central.cards, "recent_events", lambda sid: events.get(sid, {}))

    async def run():
        from gateway.app import app

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as c:
            r = await c.get("/central/sessions", headers=IOS)
            await asyncio.gather(*list(central._tasks))
            return r

    resp = asyncio.run(run())
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- may_send_to_claude: the single allowlist -------------------------------------

@pytest.mark.parametrize("engine,local_only,ok", [
    ("claude", False, True), ("claude", None, True),
    ("claude", True, False), ("glm", False, False), ("inkling", False, False),
    ("qwen", False, False), (None, False, False), ("", False, False), (["claude"], False, False),
])
def test_may_send_to_claude(engine, local_only, ok):
    assert central.may_send_to_claude(engine, local_only) is ok


# --- 1. card recap ---------------------------------------------------------------

def test_card_recap_sends_only_claude_rows_to_haiku(monkeypatch, haiku):
    events = {r["session_id"]: {"statuses": [f"status {r['summary']}"], "reply": f"reply {r['summary']}"}
              for r in FAKE_SESSIONS}
    data = _poll_sessions(monkeypatch, FAKE_SESSIONS, events)
    assert len(haiku) == 1, haiku  # exactly one Haiku call: the claude row
    assert "Claude task" in haiku[0]
    for secret in SECRET.values():
        assert secret not in haiku[0]
    # every row still gets a card (the session's own words, no model)
    assert {s["session_id"] for s in data} == {r["session_id"] for r in FAKE_SESSIONS}
    assert all(isinstance(s.get("card"), dict) for s in data)


@pytest.mark.parametrize("sid", ["s-glm", "s-ink", "s-local", "s-qwen", "s-none"])
def test_card_recap_never_calls_haiku_for_non_claude_row(monkeypatch, haiku, sid):
    row = next(r for r in FAKE_SESSIONS if r["session_id"] == sid)
    events = {sid: {"statuses": ["working"], "reply": f"reply {row['summary']}"}}
    for _ in range(3):  # the phone polls every 10 s
        _poll_sessions(monkeypatch, [row], events)
    assert haiku == []


# --- 2. Siri follow-up check -----------------------------------------------------

IOS_TOKEN = "jarvis_ios_test_token_456"


@pytest.fixture
def routed(monkeypatch) -> list[dict]:
    tokens = {"token": "jarvis_test_token_123", "ios_token": IOS_TOKEN}
    monkeypatch.setattr(config, "get_token", lambda path=None, name="token": tokens.get(name))
    seen: list[dict] = []

    async def fake_route(thread_id, msg_id, text, source, **kw):
        seen.append({"thread_id": thread_id, "text": text, **kw})
        return {"action": "answered", "session_id": None,
                "reply": f"{kw.get('engine') or 'claude'} answer {len(seen)}"}

    monkeypatch.setattr(central, "route", fake_route)
    return seen


def _ask(text: str, **extra) -> dict:
    from gateway.app import app

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            r = await c.post("/siri/hey", json={"text": text, **extra},
                             headers={"Authorization": f"Bearer {IOS_TOKEN}"})
            assert r.status_code == 200, r.text
            return r.json()

    return asyncio.run(run())


@pytest.mark.parametrize("engine", ["glm", "inkling", "qwen"])
def test_siri_non_claude_engine_skips_the_haiku_followup_check(routed, haiku, engine):
    _ask("did we fix annotation accuracy?")  # a claude turn to follow
    assert siri._last_turn is not None
    out = _ask(f"secret plan {SECRET['inkling']}", engine=engine)
    assert out["reply"] == f"{engine} answer 2"
    assert haiku == []  # the follow-up check never ran
    assert routed[1]["engine"] == engine
    assert routed[1]["text"] == f"secret plan {SECRET['inkling']}"  # no Claude history pasted in
    assert siri._last_turn is None  # the non-Claude turn is not remembered


def test_siri_next_claude_turn_never_carries_inkling_text(routed, haiku):
    _ask(f"private question {SECRET['inkling']}", engine="inkling")
    _ask("and the weather?")  # claude, the router's default
    assert haiku == []  # nothing remembered -> no follow-up check at all
    assert SECRET["inkling"] not in routed[1]["text"]
    assert "inkling answer" not in routed[1]["text"]


def test_siri_claude_turns_still_get_the_followup_check(routed, haiku):
    _ask("did we fix annotation accuracy?")
    _ask("check the branch then", engine="claude")
    assert len(haiku) == 1 and "did we fix annotation accuracy?" in haiku[0]


# --- 3. quick-ask prefixes and the shared-token Shortcut (security review r1) -------

@pytest.fixture
def quick_ask(monkeypatch) -> list[str]:
    asked: list[str] = []

    async def fake_ask(q, **kw):
        asked.append(q)
        raise AssertionError("quick.ask must not see a non-Claude engine's text")

    monkeypatch.setattr(siri.quick, "ask", fake_ask)
    return asked


@pytest.mark.parametrize("engine", ["glm", "inkling"])
@pytest.mark.parametrize("prefix", ["Question: ", "? ", "quick ", "q: "])
def test_quick_prefix_with_non_claude_engine_goes_to_the_router(routed, haiku, quick_ask, engine, prefix):
    text = f"{prefix}{SECRET['glm']}"
    out = _ask(text, engine=engine)
    assert quick_ask == [] and haiku == []
    assert out["reply"] == f"{engine} answer 1"
    assert routed == [{"thread_id": routed[0]["thread_id"], "text": text, "engine": engine}]


def test_quick_prefix_without_engine_still_uses_quick_ask(routed, monkeypatch):
    seen = []

    class R:
        answer = "42"

    async def fake_ask(q, **kw):
        seen.append(q)
        return R()

    monkeypatch.setattr(siri.quick, "ask", fake_ask)
    assert _ask("Question: meaning of life")["reply"] == "42"
    assert len(seen) == 1 and seen[0].endswith("meaning of life") and routed == []


@pytest.mark.parametrize("engine", ["glm", "inkling"])
def test_shared_token_shortcut_with_non_claude_engine_is_refused(routed, haiku, quick_ask, engine):
    from gateway.app import app

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            return await c.post("/siri/hey", json={"text": f"what is {SECRET['glm']}", "engine": engine},
                                headers={"Authorization": f"Bearer {TOKEN}"})

    r = asyncio.run(run())
    assert r.status_code == 400 and r.json()["detail"] == "engine needs the app"
    assert routed == [] and quick_ask == [] and haiku == []


def test_default_turn_joined_to_a_glm_session_is_not_remembered(routed, haiku, monkeypatch):
    async def fake_route(thread_id, msg_id, text, source, **kw):
        routed.append({"text": text})
        return {"action": "routed", "session_id": "g1", "kind": "glm", "title": f"GLM {SECRET['glm']}"}

    monkeypatch.setattr(central, "route", fake_route)
    _ask("continue the notes")
    assert siri._last_turn is None
    _ask("and the weather?")
    assert haiku == []  # nothing remembered -> no follow-up check carrying the glm title

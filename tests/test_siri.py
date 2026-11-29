"""Stubbed-token checks for /siri/hey (httpx ASGI transport, no live server).

T4.2 fix criteria: bearer 401; `status` answered from the registry in under 2 s
(no router call); a hung router call times out into the canned reply. Monkeypatches
`common.config.get_token` and `gateway.central.route` so the vault and the
mini PC router are never touched.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from common import config

IOS_TOKEN = "jarvis_ios_test_token_456"


@pytest.fixture
def stubbed_token(monkeypatch: pytest.MonkeyPatch) -> str:
    token = "jarvis_test_token_123"
    # Name-aware like conftest's gateway_server: shared + ios tokens, nothing else.
    tokens = {"token": token, "ios_token": IOS_TOKEN}
    monkeypatch.setattr(config, "get_token", lambda path=None, name="token": tokens.get(name))
    return token


@pytest.fixture
def ios_token(stubbed_token: str) -> str:
    """The iPhone app's bearer: the only one /siri/hey forwards to the router."""
    return IOS_TOKEN


def _post(stubbed_token: str | None, text: str) -> tuple[httpx.Response, float]:
    """POST and return (response, wire latency) — latency timed around the request
    only."""
    from gateway.app import app

    async def run() -> tuple[httpx.Response, float]:
        headers = {} if stubbed_token is None else {"Authorization": f"Bearer {stubbed_token}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            start = time.monotonic()
            resp = await client.post("/siri/hey", json={"text": text}, headers=headers)
            return resp, time.monotonic() - start

    return asyncio.run(run())


def test_siri_without_token_is_401(stubbed_token: str) -> None:
    resp, _ = _post(None, "status")
    assert resp.status_code == 401


def test_status_reply_built_from_registry(
    stubbed_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gateway import siri

    monkeypatch.setattr(siri, "roles", lambda: ["ios", "windows"])

    resp, elapsed = _post(stubbed_token, "status")

    assert resp.status_code == 200
    assert resp.json() == {"reply": "Jarvis gateway online. Connected: ios, windows"}
    assert elapsed < 2.0
    # Matching is lowercased+stripped, so any casing/whitespace hits the same path.
    assert _post(stubbed_token, "  STATUS ")[0].json() == {
        "reply": "Jarvis gateway online. Connected: ios, windows"
    }


def test_status_without_registry_says_none(
    stubbed_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gateway import siri

    monkeypatch.setattr(siri, "roles", lambda: [])

    resp, _ = _post(stubbed_token, "ping")

    assert resp.status_code == 200
    assert resp.json() == {"reply": "Jarvis gateway online. Connected: none"}


def _hang_router(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """central.route stub that blocks until the returned event is set (or 30 s)."""
    from gateway import central

    release = asyncio.Event()

    async def hung(*args):
        try:
            await asyncio.wait_for(release.wait(), 30)
        except asyncio.TimeoutError:
            pass
        return {"action": "answered", "reply": "late"}

    monkeypatch.setattr(central, "route", hung)
    return release


def test_hung_router_times_out(ios_token: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from gateway import siri

    _hang_router(monkeypatch)
    monkeypatch.setattr(siri, "ROUTER_TIMEOUT_SECONDS", 1)

    resp, elapsed = _post(ios_token, "tell me a joke")

    assert resp.status_code == 200
    assert resp.json() == {"reply": siri._TIMEOUT_REPLY}
    assert elapsed < 5.0


@pytest.fixture
def fresh_brain_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset the module-level rate-limit window and semaphore between tests."""
    import collections

    from gateway import siri

    monkeypatch.setattr(siri, "_brain_call_times", collections.deque())
    monkeypatch.setattr(siri, "_brain_semaphore", asyncio.Semaphore(2))


def test_third_concurrent_call_gets_busy(
    ios_token: str, monkeypatch: pytest.MonkeyPatch, fresh_brain_limits: None
) -> None:
    """Semaphore(2) full → immediate busy reply, no queueing."""
    from gateway.app import app

    async def run() -> list[httpx.Response]:
        release = _hang_router(monkeypatch)
        headers = {"Authorization": f"Bearer {ios_token}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r1 = asyncio.create_task(client.post("/siri/hey", json={"text": "a"}, headers=headers))
            r2 = asyncio.create_task(client.post("/siri/hey", json={"text": "b"}, headers=headers))
            await asyncio.sleep(0.2)  # let both take a semaphore slot
            third = await client.post("/siri/hey", json={"text": "c"}, headers=headers)
            release.set()
            done = await asyncio.gather(r1, r2)
            return [third, *done]

    third, *done = asyncio.run(run())
    assert third.status_code == 200
    assert third.json() == {"reply": "Jarvis is busy, try again in a moment."}


def test_shared_token_question_answered_via_quick_ask(
    stubbed_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A general question on the shared token gets a real answer from
    quick.ask, not the old canned "Tasks go through the app" reply."""
    from gateway import quick, siri

    calls: list[str] = []

    async def fake_ask(q: str, brain: str = "auto", codes: bool = False) -> quick.QuickAnswer:
        calls.append(q)
        return quick.QuickAnswer("Paris", "web", 10, "agy")

    monkeypatch.setattr(quick, "ask", fake_ask)
    monkeypatch.setattr(siri, "quick", quick)

    resp, _ = _post(stubbed_token, "what is the capital of France")

    assert resp.status_code == 200
    assert resp.json() == {"reply": "Paris"}
    assert calls == ["what is the capital of France"]


def test_shared_token_never_reaches_router(
    stubbed_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1 stays intact: the shared token must never trigger central.route."""
    from gateway import central, quick, siri

    router_calls: list[str] = []

    async def spy_route(*args):
        router_calls.append(args[2])
        return {"reply": "should never be called"}

    async def fake_ask(q: str, brain: str = "auto", codes: bool = False) -> quick.QuickAnswer:
        return quick.QuickAnswer("an answer", "brain", 5, None)

    monkeypatch.setattr(central, "route", spy_route)
    monkeypatch.setattr(quick, "ask", fake_ask)
    monkeypatch.setattr(siri, "quick", quick)

    resp, _ = _post(stubbed_token, "tell me something interesting")

    assert resp.status_code == 200
    assert resp.json() == {"reply": "an answer"}
    assert router_calls == []  # central.route was never invoked


def test_shared_token_no_answer_falls_back_to_app_message(
    stubbed_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """quick.ask with no answer (e.g. an action-shaped utterance) -> the
    speakable "use the app" fallback, never an empty reply."""
    from gateway import quick, siri

    async def fake_ask(q: str, brain: str = "auto", codes: bool = False) -> quick.QuickAnswer:
        return quick.QuickAnswer(None, "brain", 5, None)

    monkeypatch.setattr(quick, "ask", fake_ask)
    monkeypatch.setattr(siri, "quick", quick)

    resp, _ = _post(stubbed_token, "open safari")

    assert resp.status_code == 200
    assert resp.json() == {"reply": siri._SHARED_TOKEN_NO_ANSWER_REPLY}


def test_shared_token_question_times_out_gracefully(
    stubbed_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """quick.ask hanging past SHARED_TOKEN_TIMEOUT_SECONDS -> a speakable
    timeout reply, never a hung Shortcut run."""
    from gateway import quick, siri

    release = asyncio.Event()

    async def hung_ask(q: str, brain: str = "auto", codes: bool = False) -> quick.QuickAnswer:
        await asyncio.wait_for(release.wait(), 30)
        return quick.QuickAnswer("too late", "web", 9999, None)

    monkeypatch.setattr(quick, "ask", hung_ask)
    monkeypatch.setattr(siri, "quick", quick)
    monkeypatch.setattr(siri, "SHARED_TOKEN_TIMEOUT_SECONDS", 0.2)

    resp, elapsed = _post(stubbed_token, "what's the weather like")

    assert resp.status_code == 200
    assert resp.json() == {"reply": siri._SHARED_TOKEN_TIMEOUT_REPLY}
    assert elapsed < 2.0
    release.set()


def test_phone_mention_of_mac_or_pc_does_not_launch_screen(
    ios_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for the owner's bug: the phone must not launch the screen
    just because the text contains "mac"/"pc"/"screen" — only an exact chip
    payload does. Everything else still reaches the router."""
    from gateway import central, screen

    launch_calls: list[str] = []

    async def spy_launch(target: str) -> dict:
        launch_calls.append(target)
        return {}

    async def spy_route(*args):
        return {"action": "answered", "reply": "routed"}

    monkeypatch.setattr(screen, "launch_screen", spy_launch)
    monkeypatch.setattr(central, "route", spy_route)

    for text in ("fix the screen bug on my mac", "screenshot the mini pc"):
        resp, _ = _post(ios_token, text)
        assert resp.status_code == 200, text
        assert resp.json()["reply"] == "routed", text

    assert launch_calls == []


@pytest.mark.parametrize(
    ("payload", "target", "reply"),
    [
        ("Show Mac screen", "mac", "Opening your Mac screen"),
        ("Show PC screen", "windows", "Opening your PC screen"),
        ("Show Mini PC screen", "minipc", "Opening your Mini PC screen"),
    ],
)
def test_phone_exact_button_payload_launches_screen(
    ios_token: str,
    monkeypatch: pytest.MonkeyPatch,
    payload: str,
    target: str,
    reply: str,
) -> None:
    from gateway import screen

    launch_calls: list[str] = []

    async def spy_launch(t: str) -> dict:
        launch_calls.append(t)
        return {}

    monkeypatch.setattr(screen, "launch_screen", spy_launch)

    resp, _ = _post(ios_token, payload)

    assert resp.status_code == 200
    assert resp.json() == {"reply": reply}
    assert launch_calls == [target]


def test_shared_token_screen_phrase_still_launches(
    stubbed_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Siri Shortcut (shared token) keeps today's route() keyword
    behavior — only the phone (ios_token) gets the exact-payload gate."""
    from gateway import screen

    launch_calls: list[str] = []

    async def spy_launch(target: str) -> dict:
        launch_calls.append(target)
        return {}

    monkeypatch.setattr(screen, "launch_screen", spy_launch)

    resp, _ = _post(stubbed_token, "show my mac screen")

    assert resp.status_code == 200
    assert resp.json() == {"reply": "Opening your Mac screen"}
    assert launch_calls == ["mac"]


def test_rate_limit_at_20_per_60s(
    ios_token: str, monkeypatch: pytest.MonkeyPatch, fresh_brain_limits: None
) -> None:
    """21st router call inside the 60 s window → busy reply."""
    from gateway import central, siri

    async def answered(*args):
        return {"action": "answered", "session_id": None, "title": "hi", "reply": "sure"}

    monkeypatch.setattr(central, "route", answered)

    async def run() -> httpx.Response:
        from gateway.app import app

        headers = {"Authorization": f"Bearer {ios_token}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for _ in range(siri._BRAIN_MAX_CALLS):
                resp = await client.post("/siri/hey", json={"text": "hi"}, headers=headers)
                assert resp.json()["reply"] == "sure"
            return await client.post("/siri/hey", json={"text": "hi"}, headers=headers)

    resp = asyncio.run(run())
    assert resp.status_code == 200
    assert resp.json() == {"reply": "Jarvis is busy, try again in a moment."}


# --- engine / new_session forwarding ---------------------------------------------

def _post_fields(token: str, fields: dict) -> httpx.Response:
    """POST /siri/hey with `fields` merged into the body (engine/new_session tests)."""
    from gateway.app import app

    async def run() -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post(
                "/siri/hey", json={"text": "tell me a joke", **fields}, headers=headers)

    return asyncio.run(run())


def _spy_route(monkeypatch: pytest.MonkeyPatch) -> list[tuple[tuple, dict]]:
    from gateway import central

    calls: list[tuple[tuple, dict]] = []

    async def fake_route(*args, **kwargs):
        calls.append((args, kwargs))
        return {"action": "answered", "session_id": None, "title": "hi", "reply": "sure"}

    monkeypatch.setattr(central, "route", fake_route)
    return calls


def test_engine_fields_forwarded_on_router_path(
    ios_token: str, monkeypatch: pytest.MonkeyPatch, fresh_brain_limits: None
) -> None:
    calls = _spy_route(monkeypatch)

    resp = _post_fields(ios_token, {"engine": "glm", "new_session": True})

    assert resp.status_code == 200
    assert resp.json()["reply"] == "sure"
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[3] == "voice"
    assert kwargs == {"engine": "glm", "new_only": True}


def test_no_engine_fields_sends_no_kwargs(
    ios_token: str, monkeypatch: pytest.MonkeyPatch, fresh_brain_limits: None
) -> None:
    calls = _spy_route(monkeypatch)

    resp = _post_fields(ios_token, {})

    assert resp.status_code == 200
    assert len(calls) == 1
    assert calls[0][1] == {}


def test_invalid_engine_is_400_and_route_not_called(
    ios_token: str, monkeypatch: pytest.MonkeyPatch, fresh_brain_limits: None
) -> None:
    calls = _spy_route(monkeypatch)

    resp = _post_fields(ios_token, {"engine": "../x"})

    assert resp.status_code == 400
    assert resp.json()["detail"] == "invalid engine"
    assert calls == []


def test_shared_token_engine_never_reaches_router(
    stubbed_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gateway import quick, siri

    calls = _spy_route(monkeypatch)

    asked: list[str] = []

    async def fake_ask(q: str, brain: str = "auto", **_kw) -> quick.QuickAnswer:
        asked.append(q)
        return quick.QuickAnswer("Paris", "web", 10, "agy")

    monkeypatch.setattr(quick, "ask", fake_ask)
    monkeypatch.setattr(siri, "quick", quick)

    resp = _post_fields(stubbed_token, {"engine": "glm"})

    # 2026-11-29: a named glm/inkling turn never goes to quick.ask (Claude/agy/OpenRouter).
    assert resp.status_code == 400
    assert resp.json() == {"detail": "engine needs the app"}
    assert calls == [] and asked == []


def test_new_session_skips_followup_of_last_chat(
    ios_token: str, monkeypatch: pytest.MonkeyPatch, fresh_brain_limits: None
) -> None:
    """box-deploy: "New session" never joins the previous Home chat thread."""
    from gateway import siri

    calls = _spy_route(monkeypatch)

    async def no_followup(*_a, **_kw):
        raise AssertionError("follow-up lookup must not run for new_session")

    monkeypatch.setattr(siri, "_followup_of_last", no_followup)
    resp = _post_fields(ios_token, {"new_session": True})

    assert resp.status_code == 200
    assert len(calls) == 1 and calls[0][1] == {"new_only": True}

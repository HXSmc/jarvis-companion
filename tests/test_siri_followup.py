"""Home chat follow-ups (owner, 2026-10-25): a follow-up continues the last turn's
thread (and carries the last Q/A when the router only answered directly); a new
topic opens a fresh thread with no history. Router and model are stubbed."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from common import config

IOS_TOKEN = "jarvis_ios_test_token_456"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    from gateway import central

    tokens = {"token": "jarvis_test_token_123", "ios_token": IOS_TOKEN}
    monkeypatch.setattr(config, "get_token", lambda path=None, name="token": tokens.get(name))
    seen: list[dict] = []

    async def fake_route(thread_id, msg_id, text, source):
        seen.append({"thread_id": thread_id, "text": text})
        if "build" in text:
            return {"action": "spawned", "session_id": "s1", "title": "Build"}
        return {"action": "answered", "session_id": None, "reply": f"answer {len(seen)}"}

    monkeypatch.setattr(central, "route", fake_route)
    return seen


def _ask(text: str, **extra) -> dict:
    from gateway.app import app

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            r = await c.post("/siri/hey", json={"text": text, **extra},
                             headers={"Authorization": f"Bearer {IOS_TOKEN}"})
            assert r.status_code == 200
            return r.json()

    return asyncio.run(run())


def _judge(monkeypatch, verdict: bool) -> list:
    from gateway import siri

    asked = []
    monkeypatch.setattr(siri, "_is_followup_blocking",
                        lambda history, text: asked.append((list(history), text)) or verdict)
    return asked


def test_followup_after_direct_answer_carries_history(calls, monkeypatch):
    _ask("did we fix annotation accuracy?")
    asked = _judge(monkeypatch, True)
    _ask("check the branch then")
    assert asked == [([("did we fix annotation accuracy?", "answer 1")], "check the branch then")]
    assert calls[1]["thread_id"] == calls[0]["thread_id"]
    assert "did we fix annotation accuracy?" in calls[1]["text"]
    assert "answer 1" in calls[1]["text"]
    assert calls[1]["text"].endswith("check the branch then")


def test_unrelated_message_starts_fresh_without_history(calls, monkeypatch):
    _ask("did we fix annotation accuracy?")
    _judge(monkeypatch, False)
    _ask("what's the weather")
    assert calls[1]["thread_id"] != calls[0]["thread_id"]
    assert calls[1]["text"] == "what's the weather"


def test_followup_to_session_reuses_thread_with_plain_text(calls, monkeypatch):
    _ask("build the report")
    _judge(monkeypatch, True)
    _ask("add a chart too")
    assert calls[1] == {"thread_id": calls[0]["thread_id"], "text": "add a chart too"}


def test_first_message_and_stale_turn_skip_the_check(calls, monkeypatch):
    from gateway import siri

    asked = _judge(monkeypatch, True)
    _ask("hello")
    assert asked == []  # nothing to follow
    siri._last_turn["at"] -= siri.FOLLOWUP_WINDOW_SECONDS + 1
    _ask("more")
    assert asked == []
    assert calls[1]["thread_id"] != calls[0]["thread_id"]


def test_client_thread_id_is_never_rewritten(calls, monkeypatch):
    _ask("hello")
    asked = _judge(monkeypatch, True)
    _ask("more", thread_id="app-1234abcd")
    assert asked == []
    assert calls[1] == {"thread_id": "app-1234abcd", "text": "more"}


def test_check_failure_falls_back_to_new_chat(calls, monkeypatch):
    from gateway import siri

    _ask("hello")

    def boom(history, text):
        raise RuntimeError

    monkeypatch.setattr(siri, "_is_followup_blocking", boom)
    _ask("more")
    assert calls[1]["thread_id"] != calls[0]["thread_id"]
    assert calls[1]["text"] == "more"


def test_history_keeps_last_three_turns(calls, monkeypatch):
    from gateway import siri

    _judge(monkeypatch, True)
    for i in range(5):
        _ask(f"q{i}")
    assert [q for q, _ in siri._last_turn["history"]] == ["q2", "q3", "q4"]
    assert len({c["thread_id"] for c in calls}) == 1

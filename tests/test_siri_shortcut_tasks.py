"""Siri Shortcut task start (owner, 2026-11-02): the shared token reaches the
router only from the owner's own iPhone (Tailscale whois) and only for
task-shaped requests. `tailscale` and the router are stubbed; nothing live."""

from __future__ import annotations

import asyncio
import collections

import httpx
import pytest

from common import config

TOKEN = "jarvis_test_token_123"
PHONE_IP = "100.64.0.126"
OWNER_ID = 42


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch, tmp_path):
    from gateway import quick, siri

    tokens = {"token": TOKEN, "ios_token": "jarvis_ios_test_token_456"}
    monkeypatch.setattr(config, "get_token", lambda path=None, name="token": tokens.get(name))
    monkeypatch.setattr(siri, "_whois_cache", {})
    devices = tmp_path / "owner_devices.json"
    devices.write_text('{"iphone_stable_ids": ["nPHONE"]}')
    monkeypatch.setattr(siri, "OWNER_DEVICES_FILE", devices)
    # Other suites leave router-slot state behind; start each test with free slots.
    monkeypatch.setattr(siri, "_brain_semaphore", asyncio.Semaphore(2))
    monkeypatch.setattr(siri, "_brain_call_times", collections.deque())
    monkeypatch.setattr(siri, "SHORTCUT_TASK_WAIT_SECONDS", 0.2)

    async def fake_ask(q: str, brain: str = "auto", codes: bool = False) -> quick.QuickAnswer:
        return quick.QuickAnswer(f"answered: {q}" + (" [codes]" if codes else ""), "vault", 1, None)

    monkeypatch.setattr(quick, "ask", fake_ask)


def _whois(monkeypatch, *, os_name="iOS", tags=None, user=OWNER_ID, stable="nPHONE"):
    from gateway import siri

    calls: list[tuple] = []

    async def fake_ts(*args):
        calls.append(args)
        if args[0] == "status":
            return {"Self": {"UserID": OWNER_ID}}
        return {"Node": {"StableID": stable, "Hostinfo": {"OS": os_name}, "Tags": tags},
                "UserProfile": {"ID": user}}

    monkeypatch.setattr(siri, "_tailscale_json", fake_ts)
    return calls


def _router(monkeypatch, delay: float = 0.0, reply: str = "Done: built it"):
    from gateway import central

    seen: list[str] = []

    async def fake_route(thread_id, msg_id, text, source):
        seen.append(text)
        await asyncio.sleep(delay)
        return {"action": "spawned", "session_id": "s1", "title": "Build", "reply": reply}

    monkeypatch.setattr(central, "route", fake_route)
    return seen


def _post(text: str, ip: str = PHONE_IP) -> httpx.Response:
    from gateway.app import app

    async def run() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=(ip, 51000)), base_url="http://test"
        ) as client:
            return await client.post("/siri/hey", json={"text": text},
                                     headers={"Authorization": f"Bearer {TOKEN}"})

    return asyncio.run(run())


def test_owner_iphone_task_reaches_router(monkeypatch) -> None:
    _whois(monkeypatch)
    seen = _router(monkeypatch)
    resp = _post("build me a landing page for riaz")
    assert resp.status_code == 200
    assert resp.json() == {"reply": "Done: built it"}
    assert seen == ["build me a landing page for riaz"]


def test_slow_router_gets_quick_on_it_reply(monkeypatch) -> None:
    from gateway import siri

    _whois(monkeypatch)
    _router(monkeypatch, delay=1.0)
    resp = _post("research flights to Riyadh")
    assert resp.json() == {"reply": siri._SHORTCUT_TASK_REPLY}


def test_owner_iphone_question_stays_on_quick_ask(monkeypatch) -> None:
    _whois(monkeypatch)
    seen = _router(monkeypatch)
    assert _post("what's my fithub pin").json() == {"reply": "answered: what's my fithub pin [codes]"}
    assert seen == []


@pytest.mark.parametrize("kw", [{"os_name": "windows"}, {"tags": ["tag:server"]}, {"user": 7},
                                {"stable": "nFAKEIOS"}])
def test_other_devices_never_reach_router(monkeypatch, kw) -> None:
    """C1 for everyone else: a Windows box, a tagged node, another user."""
    _whois(monkeypatch, **kw)
    seen = _router(monkeypatch)
    assert _post("build me a thing").json() == {"reply": "answered: build me a thing"}
    assert seen == []


def test_non_tailnet_peer_skips_whois(monkeypatch) -> None:
    calls = _whois(monkeypatch)
    seen = _router(monkeypatch)
    assert _post("build me a thing", ip="127.0.0.1").json() == {"reply": "answered: build me a thing"}
    assert seen == [] and calls == []


def test_whois_failure_fails_closed(monkeypatch) -> None:
    from gateway import siri

    async def broken(*args):
        return None

    monkeypatch.setattr(siri, "_tailscale_json", broken)
    seen = _router(monkeypatch)
    assert _post("build me a thing").json() == {"reply": "answered: build me a thing"}
    assert seen == []


def test_codes_only_for_owner_iphone(monkeypatch) -> None:
    _whois(monkeypatch, stable="nOTHER")
    assert _post("what's my fithub pin").json() == {"reply": "answered: what's my fithub pin"}


def test_missing_devices_file_fails_closed(monkeypatch, tmp_path) -> None:
    from gateway import siri

    monkeypatch.setattr(siri, "OWNER_DEVICES_FILE", tmp_path / "absent.json")
    _whois(monkeypatch)
    seen = _router(monkeypatch)
    assert _post("build me a thing").json() == {"reply": "answered: build me a thing"}
    assert seen == []


def test_tailscale_json_flag_before_ip(monkeypatch) -> None:
    """`tailscale whois IP --json` prints text (flags stop at the IP): --json must come first."""
    from gateway import siri

    seen: list[tuple] = []

    class Proc:
        returncode = 0

        async def communicate(self):
            return b"{}", b""

    async def fake_exec(*argv, **kw):
        seen.append(argv)
        return Proc()

    monkeypatch.setattr(siri.asyncio, "create_subprocess_exec", fake_exec)
    assert asyncio.run(siri._tailscale_json("whois", "100.1.2.3")) == {}
    assert seen == [("tailscale", "whois", "--json", "100.1.2.3")]


# --- On-phone note tool (owner, 2026-11-02) ----------------------------------

def _codes(monkeypatch, value="FitHub PIN: 13579"):
    from gateway import quick

    monkeypatch.setattr(quick, "code_lookup", lambda q, secrets_dir=None, spoken=True: value)


def test_note_with_pin_for_owner_iphone(monkeypatch) -> None:
    _whois(monkeypatch)
    _codes(monkeypatch)
    resp = _post("open a new note and write my pin")
    assert resp.json() == {"reply": "Done, I made a note.", "note": "FitHub PIN: 13579"}


def test_note_with_pin_refused_for_other_device(monkeypatch) -> None:
    _whois(monkeypatch, stable="nOTHER")
    _codes(monkeypatch)
    body = _post("open a new note and write my pin").json()
    assert "note" not in body and "13579" not in str(body)


def test_plain_note_any_device(monkeypatch) -> None:
    _whois(monkeypatch, stable="nOTHER")
    _codes(monkeypatch, value=None)
    assert _post("make a note buy milk").json() == {"reply": "Done, I made a note.", "note": "buy milk"}


def test_no_note_key_for_questions(monkeypatch) -> None:
    _whois(monkeypatch)
    assert "note" not in _post("what is a notebook").json()

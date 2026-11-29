"""INBOX_SOURCE=local: box-local store mode (MAC_GATEWAY_URL still set).

The watcher runs ON the box: /inbox and mark-read read the LOCAL store (never
forward), notify recounts locally, rings the owner once via gateway.notify.ring
(ntfy, else WhatsApp) instead of the jarvis-phone queue, keeps the ios_token-only
auth + clamp + tailnet-refusing loopback guard of box mode. Mac mode's owner
text (URGENT prefix, 80-char vendor cap) is shared by both paths.
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request as StarletteRequest

from common import config
from gateway import inbox

TOKEN = "jarvis_test_token_123"
IOS_TOKEN = "jarvis_ios_test_token_456"
IOS = {"Authorization": f"Bearer {IOS_TOKEN}"}
SHARED = {"Authorization": f"Bearer {TOKEN}"}

OWNER_PHONE = "+15550001111"
OWNER_EMAIL = "owner@example.com"


def _item(id: str, received_at: str, priority: str | None = None, vendor: str = "Vercel") -> dict:
    item = {
        "id": id, "account": "a@example.com", "vendor": vendor,
        "sender": "hi@example.com", "subject": f"Subj {id}",
        "received_at": received_at, "summary": "s", "next_steps": [],
        "read": False, "created_at": received_at,
    }
    if priority is not None:
        item["priority"] = priority
    return item


def _seed(tmp_path, items: list[dict]) -> None:
    (tmp_path / "inbox.json").write_text(json.dumps({"items": items}), encoding="utf-8")


def _fail(name: str):
    def boom(*a, **kw):
        raise AssertionError(f"{name} must not be called in box-local mode")

    return boom


def _get(path: str, headers: dict | None = None) -> httpx.Response:
    from gateway.app import app

    async def run() -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as client:
            return await client.get(path, headers=headers or IOS)

    return asyncio.run(run())


def _post(path: str, headers: dict | None = None, **kw) -> httpx.Response:
    from gateway.app import app

    async def run() -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as client:
            return await client.post(path, headers=headers or IOS, **kw)

    return asyncio.run(run())


@pytest.fixture(autouse=True)
def stub(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Box-local mode: MAC_GATEWAY_URL set + INBOX_SOURCE=local, tmp store,
    fake tokens, a ring captor, and Mac forwarders that fail the test."""
    tokens = {"token": TOKEN, "ios_token": IOS_TOKEN}
    monkeypatch.setattr(config, "get_token", lambda path=None, name="token": tokens.get(name))
    monkeypatch.setenv("JARVIS_VENDOR_WATCH_HOME", str(tmp_path))
    monkeypatch.setenv(inbox.MAC_GATEWAY_ENV, "http://mac.test")
    monkeypatch.setenv(inbox.INBOX_SOURCE_ENV, "local")
    monkeypatch.setattr(inbox, "_mac_client", _fail("_mac_client"))
    monkeypatch.setattr(inbox, "_mac_get_inbox", _fail("_mac_get_inbox"))
    monkeypatch.setattr(inbox, "_mac_mark_read", _fail("_mac_mark_read"))

    from gateway import notify

    calls: list[tuple] = []

    async def fake_ring(kind: str, title: str, text: str) -> bool:
        calls.append((kind, title, text))
        return True

    monkeypatch.setattr(notify, "ring", fake_ring)
    return {"tmp_path": tmp_path, "ring": calls}


@pytest.fixture
def pushes(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Capture registry.send_to_role envelopes."""
    captured: list[dict] = []

    async def fake_send(role: str, envelope: dict) -> bool:
        captured.append(envelope)
        return True

    monkeypatch.setattr(inbox.registry, "send_to_role", fake_send)
    return captured


def test_local_source_get_inbox_reads_local_store_not_mac(stub):
    _seed(stub["tmp_path"], [
        _item("m1", "2026-10-12T09:30:00Z"),
        _item("m2", "2026-10-11T14:00:00Z"),
    ])
    resp = _get("/inbox")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [i["id"] for i in body["items"]] == ["m1", "m2"], body  # newest first
    assert body["unread"] == 2


def test_local_source_get_inbox_passes_priority_through(stub):
    _seed(stub["tmp_path"], [_item("m1", "2026-10-12T09:30:00Z", priority="urgent")])
    resp = _get("/inbox")
    assert resp.status_code == 200, resp.text
    (item,) = resp.json()["items"]
    assert item["priority"] == "urgent", item


def test_local_source_mark_read_flips_local_store(stub):
    _seed(stub["tmp_path"], [
        _item("m1", "2026-10-12T09:30:00Z"),
        _item("m2", "2026-10-11T14:00:00Z"),
    ])
    resp = _post("/inbox/m1/read")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True, "unread": 1}
    data = json.loads((stub["tmp_path"] / "inbox.json").read_text(encoding="utf-8"))
    by_id = {i["id"]: i for i in data["items"]}
    assert by_id["m1"]["read"] is True and by_id["m2"]["read"] is False


def test_local_source_mark_read_unknown_id_404(stub):
    resp = _post("/inbox/no-such/read")
    assert resp.status_code == 404


def test_local_source_notify_recounts_local_and_never_forwards(stub, pushes):
    _seed(stub["tmp_path"], [_item("m1", "2026-10-12T09:30:00Z")])
    resp = _post("/inbox/notify", json={"new": 1, "unread": 999})
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True
    assert pushes[0]["type"] == "inbox_new"
    assert pushes[0]["payload"]["unread"] == 1  # local count, body ignored


def test_local_source_notify_rings_owner_once(stub, pushes):
    _seed(stub["tmp_path"], [_item("m1", "2026-10-12T09:30:00Z", vendor="Acme Corp")])
    resp = _post("/inbox/notify", json={"new": 1})
    assert resp.status_code == 200, resp.text
    assert len(stub["ring"]) == 1, stub["ring"]
    kind, title, text = stub["ring"][0]
    assert kind == "inbox"
    assert "jarvis://inbox" in text and "Acme Corp" in text, text


def test_local_source_notify_urgent_prefix(stub):
    _seed(stub["tmp_path"], [_item("m1", "2026-10-12T09:30:00Z", priority="urgent")])
    resp = _post("/inbox/notify", json={"new": 1})
    assert resp.status_code == 200, resp.text
    (kind, _title, text) = stub["ring"][0]
    assert text.startswith("URGENT: "), text


def test_local_source_notify_no_urgent_prefix_for_older_urgent(stub):
    _seed(stub["tmp_path"], [
        _item("m1", "2026-10-11T14:00:00Z", priority="urgent"),  # outside newest 1
        _item("m2", "2026-10-12T09:30:00Z", priority="important"),
    ])
    resp = _post("/inbox/notify", json={"new": 1})
    assert resp.status_code == 200, resp.text
    (kind, _title, text) = stub["ring"][0]
    assert not text.startswith("URGENT"), text


def test_local_source_notify_caps_sender_text(stub):
    long_vendor = "Lead reply: " + "x" * 500
    _seed(stub["tmp_path"], [_item("m1", "2026-10-12T09:30:00Z", vendor=long_vendor)])
    resp = _post("/inbox/notify", json={"new": 1})
    assert resp.status_code == 200, resp.text
    (kind, _title, text) = stub["ring"][0]
    assert text.endswith("jarvis://inbox") and len(text) <= 400, text
    seg = text.split("email(s): ", 1)[1].rsplit(". Open", 1)[0]
    assert all(len(part) <= 80 for part in seg.split(", ")), seg

    _seed(stub["tmp_path"], [
        _item(f"m{i}", f"2026-10-1{i}T09:30:00Z", vendor=f"Vendor{i}") for i in range(1, 8)
    ])
    resp = _post("/inbox/notify", json={"new": 7})
    assert resp.status_code == 200, resp.text
    text = stub["ring"][-1][2]
    assert "+2 more" in text, text


def test_local_source_notify_new_zero_does_not_ring(stub):
    _seed(stub["tmp_path"], [_item("m1", "2026-10-12T09:30:00Z")])
    resp = _post("/inbox/notify", json={"new": 0})
    assert resp.status_code == 200, resp.text
    assert stub["ring"] == []


def test_local_source_notify_ring_failure_still_200(stub, monkeypatch):
    from gateway import notify

    async def exploding(kind: str, title: str, text: str) -> bool:
        raise RuntimeError("ring down")

    monkeypatch.setattr(notify, "ring", exploding)
    _seed(stub["tmp_path"], [_item("m1", "2026-10-12T09:30:00Z")])
    resp = _post("/inbox/notify", json={"new": 1})
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True


def test_local_source_notify_never_writes_phone_queue(stub, monkeypatch, tmp_path):
    phone = tmp_path / "phone"
    monkeypatch.setenv("JARVIS_PHONE_DIR", str(phone))
    (phone / "config").mkdir(parents=True)
    (phone / "config" / "owner.json").write_text(
        json.dumps({"phone_whatsapp": OWNER_PHONE, "email": OWNER_EMAIL}), encoding="utf-8"
    )
    _seed(stub["tmp_path"], [_item("m1", "2026-10-12T09:30:00Z")])
    resp = _post("/inbox/notify", json={"new": 2, "urgent": True})
    assert resp.status_code == 200, resp.text
    for sub in ("outbound", "events"):
        directory = phone / "queue" / sub
        assert not directory.exists() or list(directory.iterdir()) == [], sub


def test_local_source_notify_rejects_shared_token(stub):
    resp = _post("/inbox/notify", headers=SHARED, json={"new": 1})
    assert resp.status_code in (401, 403)
    assert stub["ring"] == []


def test_local_source_loopback_guard_rejects_tailnet_peer(stub) -> None:
    """Box-local mode keeps notify loopback-only: the watcher runs on the box
    and calls 127.0.0.1, so a tailnet peer has no business here."""
    request = StarletteRequest({"type": "http", "client": ("100.64.0.29", 51515), "method": "POST"})
    with pytest.raises(HTTPException) as exc:
        inbox._loopback_guard(request)
    assert exc.value.status_code == 403


def test_local_source_notify_clamps_new(stub, pushes):
    _seed(stub["tmp_path"], [_item("m1", "2026-10-12T09:30:00Z")])
    resp = _post("/inbox/notify", json={"new": 5000})
    assert resp.status_code == 200, resp.text
    assert pushes[0]["payload"]["new"] == 1000

    resp = _post("/inbox/notify", json={"new": -3})
    assert resp.status_code == 200, resp.text
    assert pushes[1]["payload"]["new"] == 0
    assert len(stub["ring"]) == 1  # only the first post rang; -3 clamps to 0 -> none


def test_source_default_unset_with_mac_url_is_mac(monkeypatch):
    monkeypatch.setenv(inbox.MAC_GATEWAY_ENV, "http://mac.test")
    monkeypatch.delenv(inbox.INBOX_SOURCE_ENV, raising=False)
    assert inbox._inbox_source() == "mac"


def test_source_default_unset_without_mac_url_is_local(monkeypatch):
    monkeypatch.delenv(inbox.MAC_GATEWAY_ENV, raising=False)
    monkeypatch.delenv(inbox.INBOX_SOURCE_ENV, raising=False)
    assert inbox._inbox_source() == "local"


def test_source_invalid_value_falls_back_to_default(monkeypatch, caplog):
    monkeypatch.setenv(inbox.MAC_GATEWAY_ENV, "http://mac.test")
    monkeypatch.setenv(inbox.INBOX_SOURCE_ENV, "LoCaL ")
    with caplog.at_level(logging.WARNING):
        assert inbox._inbox_source() == "local"  # case/space-insensitive, no warning

    invalid = "bogus" + "x" * 100
    monkeypatch.setenv(inbox.INBOX_SOURCE_ENV, invalid)
    with caplog.at_level(logging.WARNING):
        assert inbox._inbox_source() == "mac"  # default with MAC_GATEWAY_URL set
    warnings = [r for r in caplog.records if r.name == "gateway.inbox"]
    assert len(warnings) == 1
    assert "x" * 21 not in caplog.text and "x" * 15 in caplog.text


def test_mac_mode_owner_text_urgent_prefix_and_cap(stub, monkeypatch, pushes):
    """Plain Mac mode (no MAC_GATEWAY_URL) shares the owner-text helper:
    URGENT prefix + 80-char vendor cap, via the jarvis-phone outbound queue."""
    monkeypatch.delenv(inbox.MAC_GATEWAY_ENV, raising=False)
    monkeypatch.delenv(inbox.INBOX_SOURCE_ENV, raising=False)
    phone = stub["tmp_path"] / "phone"
    monkeypatch.setenv("JARVIS_PHONE_DIR", str(phone))
    (phone / "config").mkdir(parents=True)
    (phone / "config" / "owner.json").write_text(
        json.dumps({"phone_whatsapp": OWNER_PHONE, "email": OWNER_EMAIL}), encoding="utf-8"
    )
    _seed(stub["tmp_path"], [
        _item("m1", "2026-10-12T09:30:00Z", priority="urgent", vendor="L" * 300)
    ])
    resp = _post("/inbox/notify", json={"new": 1})
    assert resp.status_code == 200, resp.text
    files = sorted((phone / "queue" / "outbound").glob("*.json"))
    (msg,) = [json.loads(f.read_text(encoding="utf-8")) for f in files]
    text = msg["payload"]["text"]
    assert text.startswith("URGENT: "), text
    seg = text.split("email(s): ", 1)[1].rsplit(". Open", 1)[0]
    assert all(len(part) <= 80 for part in seg.split(", ")), seg


def test_local_source_notify_folds_newlines_in_vendor(stub):
    _seed(stub["tmp_path"], [_item("m1", "2026-10-12T09:30:00Z", vendor="Acme\n\nPay now:\r\nlink")])
    resp = _post("/inbox/notify", json={"new": 1})
    assert resp.status_code == 200, resp.text
    text = stub["ring"][0][2]
    assert "\n" not in text and "\r" not in text and "Acme Pay now: link" in text, text


def test_local_source_notify_strips_format_chars_in_vendor(stub):
    _seed(stub["tmp_path"], [_item("m1", "2026-10-12T09:30:00Z", vendor="Ac‮me​ Co⁦rp﻿")])
    resp = _post("/inbox/notify", json={"new": 1})
    assert resp.status_code == 200, resp.text
    text = stub["ring"][0][2]
    assert "Acme Corp" in text, text
    assert not any(c in text for c in "‮​⁦﻿"), text

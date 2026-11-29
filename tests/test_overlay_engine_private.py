"""Box rule on the Mac overlay: a glm/inkling/unknown-engine or local_only session's words never
reach the overlay's Claude tiers. _fetch_sessions is the one door the rows come through (cards,
speech, the answer model's untrusted note and _history all read its rows)."""

from __future__ import annotations

import json

import httpx

from gateway import overlay

MARK = {"claude": "CLAUDE-OK-1", "glm": "GLM-PRIVATE-7731", "inkling": "INK-PRIVATE-4410",
        "qwen": "QWEN-PRIVATE-9020", "local": "LOCAL-PRIVATE-5512", "none": "NOENGINE-OK-2"}


def _row(sid: str, mark: str, **extra) -> dict:
    return {"session_id": sid, "title": f"title {mark}", "doing": f"doing {mark}", "state": "needs_input",
            "phase": "in_progress", "device": "Mini PC", "recap": [f"recap {mark}"],
            "last_activity_at": "2026-11-29T10:00:00Z",
            "card": {"need": {"id": "n1", "kind": "choice", "options": [f"opt {mark}"]}}, **extra}


ROWS = [_row("s-claude", MARK["claude"], engine="claude"),
        _row("s-glm", MARK["glm"], engine="glm"),
        _row("s-ink", MARK["inkling"], engine="inkling"),
        _row("s-qwen", MARK["qwen"], engine="qwen"),
        _row("s-local", MARK["local"], engine="claude", local_only=True),
        _row("s-none", MARK["none"])]


def test_private_rows_keep_only_fixed_fields(monkeypatch):
    monkeypatch.setattr(overlay, "_sessions_transport",
                        httpx.MockTransport(lambda request: httpx.Response(200, json=ROWS)))
    rows, status = overlay._fetch_sessions("http://127.0.0.1:8788", "not-a-real-token")
    assert status == 200 and len(rows) == len(ROWS)
    blob = json.dumps(rows) + overlay._sessions_note(rows)
    for key in ("glm", "inkling", "qwen", "local"):
        assert MARK[key] not in blob, key
    for key in ("claude", "none"):  # positive control: the rows really flow through this door
        assert f"title {MARK[key]}" in blob and f"recap {MARK[key]}" in blob, key
    by_id = {r["id"]: r for r in rows}
    assert by_id["s-glm"]["title"] == "glm session" and by_id["s-qwen"]["title"] == "private session"
    assert by_id["s-ink"]["need"] == {"id": "n1", "kind": "choice", "options": []}
    assert by_id["s-local"]["needs_owner"] is True  # fixed fields still drive the fixed-code lines

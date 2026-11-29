"""Round 1 hardening: a glm card message the router 409s is re-routed with engine="glm" pinned,
so the router can never relaunch that glm session (and its summary) on its default, Claude."""

from __future__ import annotations

import asyncio

from gateway import central


def test_glm_409_reroute_pins_the_glm_engine(monkeypatch):
    monkeypatch.setattr(central.cards, "glm_thread_of", lambda sid: "voice-t1")
    routed: list[dict] = []

    async def fake_router_json(method, path, body=None):
        if path == "/sessions/s-glm/message":
            err = central.RouterError("router error 409")
            err.status = 409
            raise err
        assert (method, path) == ("POST", "/route")
        routed.append(body)
        return {"action": "spawned", "session_id": "s-new", "kind": "glm"}

    monkeypatch.setattr(central, "_router_json", fake_router_json)
    out = asyncio.run(central._send_to_session("s-glm", "m-1", "GLM-PRIVATE do it", "do it"))
    assert out["ok"] is True
    assert len(routed) == 1 and routed[0]["engine"] == "glm", routed

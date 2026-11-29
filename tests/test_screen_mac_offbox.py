"""Box deploy with MAC_GATEWAY_URL lost: off macOS the in-process Mac path must
not import the Quartz driver or run `open -a` (both 500 on Linux). Status says
offline (200, proxy-down shape); frame/input/open answer 503 "mac offline"."""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
import pytest  # noqa: E402

from conftest import AUTH_HEADER, IOS_AUTH_HEADER  # noqa: E402
from gateway import screen  # noqa: E402

OFFLINE = {"target": "mac", "online": False, "tcc_ok": None, "display_asleep": None, "focus_lock": None}


@pytest.fixture
def offbox(monkeypatch):
    """Linux host, no MAC_GATEWAY_URL; any driver import or subprocess call fails the test."""
    monkeypatch.setattr(screen.sys, "platform", "linux")
    monkeypatch.delenv(screen.MAC_GATEWAY_ENV, raising=False)
    monkeypatch.setattr(screen, "_input_times", {})
    monkeypatch.setattr(screen, "_offbox_logged", False)
    # Hide the conftest driver stub: an import attempt would now raise.
    monkeypatch.setitem(sys.modules, "mac.screen", None)
    monkeypatch.setitem(sys.modules, "mac.screen.driver", None)

    def no_subprocess(*args, **kwargs):
        raise AssertionError("open -a must not run off macOS")

    monkeypatch.setattr(screen.subprocess, "run", no_subprocess)


def _calls(gateway_server, headers):
    async def run():
        async with gateway_server() as base, httpx.AsyncClient(base_url=f"http://{base}", headers=headers) as c:
            return (
                await c.get("/screen/mac/status"),
                await c.get("/screen/mac/frame"),
                await c.post("/screen/mac/input", json={"events": [{"type": "tap", "x": 0.5, "y": 0.5}]}),
                await c.post("/screen/mac/open", json={"name": "Safari"}),
            )
    return asyncio.run(run())


def test_offbox_mac_reports_offline(gateway_server, offbox, caplog):
    caplog.set_level(logging.ERROR, logger=screen.logger.name)
    status, frame, tap, opened = _calls(gateway_server, IOS_AUTH_HEADER)
    assert status.status_code == 200, status.text
    assert status.json() == OFFLINE
    for resp in (frame, tap, opened):
        assert resp.status_code == 503, resp.text
        assert resp.json() == {"detail": screen.MAC_OFFLINE_DETAIL}
    errors = [r for r in caplog.records if r.levelno == logging.ERROR and r.name == screen.logger.name]
    assert len(errors) == 1, errors  # one loud line, not one per poll
    assert "MAC_GATEWAY_URL unset on a non-macOS host" in errors[0].getMessage()


def test_offbox_auth_still_first(gateway_server, offbox):
    status, frame, tap, opened = _calls(gateway_server, {})
    for resp in (status, frame, tap, opened):
        assert resp.status_code == 401, resp.text
    status, frame, tap, opened = _calls(gateway_server, AUTH_HEADER)
    for resp in (status, frame, tap, opened):
        assert resp.status_code == 403, resp.text

"""scripts/screen_latency.py summary lines, against a mocked gateway (no network)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import screen_latency  # noqa: E402


def gateway(seen: list):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={})
        if request.headers.get("if-none-match") == '"a"':
            return httpx.Response(304)
        return httpx.Response(200, content=b"x" * 10, headers={"ETag": '"a"'})
    return httpx.Client(transport=httpx.MockTransport(handler), headers={"Authorization": "Bearer T0K"})


def test_frames_uses_etag_and_reports_counts():
    seen: list = []
    args = SimpleNamespace(seconds=0.05, w=786, q=55, no_etag=False)
    line = screen_latency.frames(gateway(seen), "http://gw", args)
    assert "codes={200: 1, 304: " in line and "bytes_med=10" in line and "T0K" not in line
    assert seen[2].headers["if-none-match"] == '"a"'
    assert seen[1].url.params["w"] == "786"


def test_no_etag_never_sends_if_none_match():
    seen: list = []
    args = SimpleNamespace(seconds=0.05, w=786, q=55, no_etag=True)
    line = screen_latency.frames(gateway(seen), "http://gw", args)
    assert "304" not in line
    assert not any("if-none-match" in r.headers for r in seen)


def test_non_https_base_refused_before_the_token_is_read(monkeypatch, capsys):
    monkeypatch.setattr(screen_latency.config, "get_token", lambda **k: pytest.fail("token read"))
    assert screen_latency.main(["--base", "https://gw", "--base", "http://gw.example"]) == 2
    assert "http://gw.example" in capsys.readouterr().err


def test_base_ok_allows_https_and_loopback_http_only():
    ok = ["https://gw", "http://127.0.0.1:8790", "http://localhost:8790", "http://[::1]:8790"]
    bad = ["http://gw", "http://127.0.0.2", "ftp://localhost", "gw:8790"]
    assert all(map(screen_latency.base_ok, ok)) and not any(map(screen_latency.base_ok, bad))


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")  # the death is the point
def test_tap_reports_a_worker_that_died_before_sending(monkeypatch):
    def boom(*a, **k):
        raise OSError("no client")
    seen: list = []
    client = gateway(seen)
    monkeypatch.setattr(screen_latency.httpx, "Client", boom)
    args = SimpleNamespace(tap="0.5,0.5", w=786, q=55)
    assert "died before sending" in screen_latency.tap(client, "http://gw", args, "T0K")

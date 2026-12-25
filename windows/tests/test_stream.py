"""Tests for the PC's H.264 stream: real threads, sockets and processes, with a script
standing in for ffmpeg and a local WebSocket server for the gateway."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve

from windows.agent import commands, stream
from windows.agent import main as agent_main

STREAM_ID = "Ab-_" * 10 + "xyz"
SC = b"\0\0\0\1"


def _tag(body: bytes) -> bytes:
    return b"\x09" + len(body).to_bytes(3, "big") + bytes(7) + body + bytes(4)


FLV = (b"FLV\1\1\0\0\0\x09" + bytes(4)
       + _tag(b"\x17\0\0\0\0" + b"\1\x64\0\x28\xff\xe1\0\4\x67SPS\1\0\4\x68PPS")
       + _tag(b"\x17\1\0\0\0" + b"\0\0\0\4\x65IDR"))
KEYFRAME = SC + b"\x67SPS" + SC + b"\x68PPS" + SC + b"\x65IDR"


@pytest.fixture
def ffmpeg(tmp_path, monkeypatch):
    """Installs a fake ffmpeg; returns a function that sets what it does after its keyframe."""
    path, pids = tmp_path / "ffmpeg.exe", tmp_path / "pids"

    def install(after="time.sleep(60)", encoders="V h264_nvenc", before=""):
        path.write_text(f"#!{sys.executable}\nimport os, sys, time\n"
                        f"if '-encoders' in sys.argv: {before or 'pass'}; print({encoders!r}); sys.exit()\n"
                        f"open({str(pids)!r}, 'a').write(str(os.getpid()) + '\\n')\n"
                        f"sys.stdout.buffer.write({FLV!r}); sys.stdout.flush()\n{after}\n")
        path.chmod(0o755)

    install()
    install.started = lambda: [int(p) for p in pids.read_text().split()] if pids.exists() else []
    monkeypatch.setenv("JARVIS_FFMPEG", str(path))
    return install


@pytest.fixture
def gateway(monkeypatch):
    """A fake gateway whose clock is 5 s ahead. `.frames`, `.requests`, `.closed`, `.drop()`."""

    class Gateway:
        def __init__(self):
            self.frames, self.requests, self.closed = [], [], threading.Event()
            self.ws = self.close_code = None
            self.reads = True

        def handle(self, ws):
            self.ws = ws
            self.requests.append(ws.request)
            try:
                for message in ws:
                    if isinstance(message, bytes):
                        self.frames.append(message)
                    else:
                        t = json.loads(message)["t"]
                        ws.send(json.dumps({"t": t, "s": time.time() * 1000 + 5000}))
                    if not self.reads:  # its buffers fill up, then the PC's sends block
                        self.closed.wait(8)
            except ConnectionClosed:
                pass
            self.close_code = ws.close_code
            self.closed.set()

    gw = Gateway()
    with serve(gw.handle, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setenv("JARVIS_GATEWAY_URL", f"http://127.0.0.1:{server.socket.getsockname()[1]}")
        monkeypatch.setenv("JARVIS_TOKEN", "fixture-token")
        yield gw
        if gw.ws:
            gw.ws.close()
        _until(lambda: not [t for t in threading.enumerate() if t.name.startswith("screen-stream")], 10)
        server.shutdown()


def _until(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.02)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_stream_start_sends_frames_with_gateway_time_and_the_one_time_id(ffmpeg, gateway):
    assert commands.run_command("stream_start", {"id": STREAM_ID}) == (True, "stream starting")
    _until(lambda: gateway.frames)
    flags, ts = stream.FRAME_HEADER.unpack_from(gateway.frames[0])
    assert (flags, gateway.frames[0][9:]) == (1, KEYFRAME)
    assert abs(ts - (time.time() * 1000 + 5000)) < 3000
    request = gateway.requests[0]
    assert request.path == "/screen/windows/stream/host"
    assert request.headers["X-Stream-Id"] == STREAM_ID
    assert request.headers["Authorization"] == "Bearer fixture-token"


def test_stream_start_returns_at_once_with_a_blocked_ffmpeg(ffmpeg, gateway):
    ffmpeg(before="time.sleep(2)")
    started = time.monotonic()
    assert commands.run_command("stream_start", {"id": STREAM_ID})[0] is True
    assert time.monotonic() - started < 0.2
    _until(lambda: gateway.frames)


@pytest.mark.parametrize("args", [
    None, {}, STREAM_ID, {"id": None}, {"id": 7}, {"id": ""}, {"id": STREAM_ID[:-1]}, {"id": STREAM_ID + "x"},
    {"id": STREAM_ID + "\n"}, {"id": STREAM_ID[:-1] + " "}, {"id": STREAM_ID[:-2] + "\r\n"}, {"id": "é" * 43}])
def test_malformed_ids_are_refused(ffmpeg, args, monkeypatch):
    monkeypatch.setattr(stream.threading, "Thread", lambda *a, **k: pytest.fail("a stream started"))
    assert commands.run_command("stream_start", args) == (False, "error: invalid stream id")


def test_argv_is_constant_hardware_only_and_never_a_shell(ffmpeg, gateway, monkeypatch):
    calls, popen = [], subprocess.Popen

    class Recorder(popen):
        def __init__(self, argv, **kwargs):
            calls.append((argv, kwargs))
            super().__init__(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Recorder)
    commands.run_command("stream_start", {"id": STREAM_ID})
    _until(lambda: gateway.frames)
    path = os.environ["JARVIS_FFMPEG"]
    assert [argv for argv, _ in calls] == [[path, "-hide_banner", "-encoders"], stream.ffmpeg_argv(path)]
    assert all(not kwargs.get("shell") and "creationflags" in kwargs for _, kwargs in calls)
    text = " ".join(stream.ffmpeg_argv(path))
    assert "h264_nvenc" in text and "264 " not in text.replace("h264_nvenc", "") and STREAM_ID not in text
    for option in ("-delay 0", "-tune ull", "-bf 0", "-g 30", "-rc vbr -b:v 6M -maxrate 6M -bufsize 400k ", "-f flv",
                   "-filter_complex ddagrab=framerate=30:draw_mouse=1 "):
        assert option in text
    assert "scale" not in text
    assert "-cq" not in text  # it makes NVENC ignore the cap


def test_ffmpeg_must_be_an_absolute_file(tmp_path, monkeypatch):
    (tmp_path / "ffmpeg.exe").write_text("")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    for bad in ("ffmpeg.exe", "./ffmpeg.exe", str(tmp_path / "missing.exe"), str(tmp_path)):
        monkeypatch.setenv("JARVIS_FFMPEG", bad)
        ok, data = commands.run_command("stream_start", {"id": STREAM_ID})
        assert ok is False and "JARVIS_FFMPEG" in data
    monkeypatch.delenv("JARVIS_FFMPEG")
    assert commands.run_command("stream_start", {"id": STREAM_ID}) == (False, "error: ffmpeg not installed")
    link = tmp_path / "local" / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe"
    link.parent.mkdir(parents=True)
    link.write_text("")
    assert stream.ffmpeg_path() == str(link)
    monkeypatch.delenv("LOCALAPPDATA")
    with pytest.raises(RuntimeError):
        stream.ffmpeg_path()


def test_missing_encoder_closes_4005_without_capturing(ffmpeg, gateway):
    ffmpeg(encoders="V libsomething")
    commands.run_command("stream_start", {"id": STREAM_ID})
    assert gateway.closed.wait(5)
    assert gateway.close_code == 4005 and ffmpeg.started() == []


def test_socket_loss_kills_ffmpeg(ffmpeg, gateway):
    commands.run_command("stream_start", {"id": STREAM_ID})
    _until(lambda: gateway.frames)
    pid = ffmpeg.started()[0]
    assert _alive(pid)
    gateway.ws.close()
    _until(lambda: not _alive(pid), 3)
    time.sleep(0.2)
    assert len(ffmpeg.started()) == 1  # and it is not restarted


def test_restart_limit(ffmpeg, gateway, monkeypatch):
    monkeypatch.setattr(stream, "RESTART_DELAY_S", 0.01)
    ffmpeg(after="sys.exit(1)")
    commands.run_command("stream_start", {"id": STREAM_ID})
    assert gateway.closed.wait(10)
    assert len(ffmpeg.started()) == 1 + stream.MAX_RESTARTS
    assert gateway.close_code == 1000


def test_hung_ffmpeg_is_replaced(ffmpeg, gateway, monkeypatch):
    monkeypatch.setattr(stream, "RESTART_DELAY_S", 0.01)
    monkeypatch.setattr(stream, "CLOCK_INTERVAL_S", 0.1)
    monkeypatch.setattr(stream, "FFMPEG_SILENT_S", 0.5)
    commands.run_command("stream_start", {"id": STREAM_ID})
    _until(lambda: len(ffmpeg.started()) >= 2)
    assert not _alive(ffmpeg.started()[0])


def test_gateway_that_stops_reading_ends_the_capture(ffmpeg, gateway, monkeypatch):
    """A blocked send must not leave ffmpeg capturing. The peer keeps its TCP socket open."""
    monkeypatch.setattr(stream, "SEND_STUCK_S", 0.5)
    monkeypatch.setattr(stream, "CLOCK_INTERVAL_S", 0.1)
    frames = stream.frames
    gateway.reads = False
    monkeypatch.setattr(stream, "frames", lambda pipe: ((1, bytes(256 * 1024)) for _ in frames(pipe) for _ in range(500)))
    commands.run_command("stream_start", {"id": STREAM_ID})
    _until(ffmpeg.started)
    pid = ffmpeg.started()[0]
    _until(lambda: not _alive(pid), 4)
    _until(lambda: not [t for t in threading.enumerate() if t.name.startswith("screen-stream")], 3)
    assert len(ffmpeg.started()) == 1


def test_stream_id_and_token_are_never_logged(ffmpeg, gateway, caplog):
    logging.getLogger("websockets").setLevel(logging.INFO)  # as in main(): its DEBUG level dumps headers
    caplog.set_level(logging.DEBUG)
    message = {"id": "1", "type": "command", "payload": {"cmd": "stream_start", "args": {"id": STREAM_ID}}}
    assert agent_main.handle_message(json.dumps(message)) == {"id": "1", "ok": True, "data": "stream starting"}
    _until(lambda: gateway.frames)
    gateway.ws.close()
    _until(lambda: not [t for t in threading.enumerate() if t.name.startswith("screen-stream")])
    commands.run_command("stream_start", {"id": STREAM_ID + "!"})
    assert STREAM_ID not in caplog.text and "fixture-token" not in caplog.text

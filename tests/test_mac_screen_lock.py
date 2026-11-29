"""mac/screen/driver.py focus lock, point check, halt switch and release rule.

Loads driver.py fresh against fake mirroring modules and a fake AX/CG world,
so it runs on any platform. The fake records every CGEvent call (create, set,
post, release) and every sleep in order; sleeps never really sleep."""

from __future__ import annotations

import ast
import ctypes
import importlib.util
import itertools
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DRIVER_PATH = Path(__file__).resolve().parent.parent / "mac" / "screen" / "driver.py"

MOVED, LDOWN, LUP, RDOWN, RUP, DRAGGED = 5, 1, 2, 3, 4, 6
MOD_KEYCODES = {"cmd": 55, "shift": 56, "alt": 58, "ctrl": 59}
SAFARI, TERMINAL = ("Safari", 100), ("Terminal", 300)
WARM = (0.0, 0.0)  # the driver's once-per-process AX warm-up hit-test


class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class CGRect(ctypes.Structure):
    _fields_ = [("origin", CGPoint), ("size", CGPoint)]


class Ev:
    """A fake CGEventRef: its description is what the log records."""

    def __init__(self, *desc):
        self.desc = desc


class FakeMac:
    """The AX tree and CGEvent sink the loaded driver talks to.

    front: (app title, pid) of the focused app, or None (AX error).
    front_window: focused window title, or None (AX error).
    element_at(x, y): (pid, window title or None) under the point, or None.
    on_post(desc): hook run after each post (flip focus, halt, ...).
    """

    def __init__(self):
        self.log: list = []
        self.front = SAFARI
        self.front_window = "Inbox - Mail"
        self.element_at = lambda x, y: (SAFARI[1], "Inbox - Mail")
        self.on_post = lambda desc: None
        self.points: list = []
        self.system_created = 0
        self.handles: dict = {}
        self.created: list = []
        self.released: list = []
        self.keys_made = 0
        self.keys_released = 0
        self.front_errors: list = []  # AX error codes the next AXFocusedApplication reads return
        self.cold = False  # True = a fresh process: focus reads fail until one hit-test succeeded
        self.windows: list = []  # window-server list, front to back: {"pid", "layer"}
        self.apps: dict = {}  # pid -> app title, for AXUIElementCreateApplication
        self.frontmost_pid = None  # the app whose AXFrontmost reads true
        self.frontmost_error = None  # AX error code every AXFrontmost read returns

    @property
    def posted(self) -> list:
        return [entry[1:] for entry in self.log if entry[0] == "post"]

    def _new(self, kind, data=None) -> int:
        handle = 1000 + len(self.handles)
        self.handles[handle] = (kind, data)
        self.created.append(handle)
        return handle

    # --- AX ---
    def create_system_wide(self):
        self.system_created += 1
        return self._new("system")

    def copy_attribute(self, el, key, out):
        kind, data = self.handles[el]
        name = key.decode()
        value = None
        if kind == "system" and name == "AXFocusedApplication":
            self.log.append(("ax", name))
            if self.front_errors:
                return self.front_errors.pop(0)
            if self.cold:
                return -25204  # kAXErrorCannotComplete
        if kind == "system" and name == "AXFocusedApplication" and self.front:
            value = self._new("app", self.front)
        elif kind == "app" and name == "AXFrontmost":
            if self.frontmost_error is not None:
                return self.frontmost_error
            value = self._new("bool", self.frontmost_pid == data[1])
        elif kind == "app" and name == "AXTitle":
            value = self._new("str", data[0])
        elif kind == "app" and name == "AXFocusedWindow" and self.front_window is not None:
            value = self._new("win", self.front_window)
        elif kind == "win" and name == "AXTitle":
            value = self._new("str", data)
        elif kind == "el" and name == "AXWindow" and data[1] is not None:
            value = self._new("win", data[1])
        if value is None:
            return -25212  # kAXErrorNoValue
        out._obj.value = value
        return 0

    def create_application(self, pid):
        return self._new("app", (self.apps.get(pid), pid))

    def get_pid(self, el, out):
        kind, data = self.handles[el]
        out._obj.value = data[1] if kind == "app" else data[0]
        return 0

    def element_at_position(self, system, x, y, out):
        assert self.handles[system][0] == "system"
        self.points.append((x, y))
        found = self.element_at(x, y)
        if found is None:
            return -25205  # kAXErrorAttributeUnsupported
        self.cold = False
        out._obj.value = self._new("el", found)
        return 0

    def cfstr_value(self, handle):
        kind, data = self.handles[handle]
        assert kind == "str"
        return data

    def cfstr(self, s):
        self.keys_made += 1
        return s.encode()

    # --- CF ---
    def cf_release(self, obj):
        if isinstance(obj, Ev):
            self.log.append(("release",) + obj.desc)
        elif isinstance(obj, bytes):
            self.keys_released += 1
        else:
            self.released.append(obj)

    # --- CGEvent ---
    def mouse(self, source, kind, p, button):
        ev = Ev("mouse", kind, p.x, p.y, button)
        self.log.append(("new",) + ev.desc)
        return ev

    def keyboard(self, source, keycode, down):
        ev = Ev("key", keycode, down)
        self.log.append(("new",) + ev.desc)
        return ev

    def scroll(self, source, units, count, dy, dx, dz):
        ev = Ev("scroll", units, count, dy, dx, dz)
        self.log.append(("new",) + ev.desc)
        return ev

    def post(self, tap, ev):
        self.log.append(("post",) + ev.desc)
        self.on_post(ev.desc)


@pytest.fixture
def load(monkeypatch):
    def _load():
        mirroring = types.ModuleType("mac.mirroring.driver")
        mirroring.UNICODE_CHUNK = 20
        mirroring.kCGEventLeftMouseDown = LDOWN
        mirroring.kCGEventLeftMouseUp = LUP
        mirroring.kCGEventMouseMoved = MOVED
        mirroring.kCGHIDEventTap = 0
        window = types.ModuleType("mac.mirroring.window")
        window.AX, window.CF, window.CG = MagicMock(), MagicMock(), MagicMock()
        window.CGPoint, window.CGRect = CGPoint, CGRect
        window._cfstr = lambda s: s.encode()
        window._cfstr_value = lambda v: None
        window._enum_windows = lambda: []
        pkg = types.ModuleType("mac.mirroring")
        pkg.driver, pkg.window = mirroring, window
        for name, mod in (("mac.mirroring", pkg), ("mac.mirroring.driver", mirroring),
                          ("mac.mirroring.window", window)):
            monkeypatch.setitem(sys.modules, name, mod)
        monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: MagicMock())  # driver CDLLs ImageIO
        spec = importlib.util.spec_from_file_location("_screen_lock_driver", DRIVER_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        mac = FakeMac()
        mod._main_bounds = lambda: CGRect(CGPoint(0, 0), CGPoint(100, 100))
        mod.time = types.SimpleNamespace(sleep=lambda s: mac.log.append(("sleep", s)))
        mod._cfstr = mac.cfstr
        mod._cfstr_value = mac.cfstr_value
        mod.AX.AXUIElementCreateSystemWide = mac.create_system_wide
        mod.AX.AXUIElementCopyAttributeValue = mac.copy_attribute
        mod.AX.AXUIElementGetPid = mac.get_pid
        mod.AX.AXUIElementCreateApplication = mac.create_application
        mod._enum_windows = lambda: list(mac.windows)
        mod._is_true = lambda v: mac.handles[v] == ("bool", True)
        mod.AX.AXUIElementCopyElementAtPosition = mac.element_at_position
        mod.CF.CFRelease = mac.cf_release
        mod.AX.CGEventCreateMouseEvent = mac.mouse
        mod.AX.CGEventCreateKeyboardEvent = mac.keyboard
        mod.AX.CGEventCreateScrollWheelEvent2 = mac.scroll
        mod.AX.CGEventSetIntegerValueField = lambda ev, field, value: mac.log.append(("field", field, value))
        mod.AX.CGEventSetFlags = lambda ev, mask: mac.log.append(("flags", mask))
        mod.AX.CGEventKeyboardSetUnicodeString = lambda ev, n, buf: mac.log.append(("unicode", n, buf.raw))
        mod.AX.CGEventPost = mac.post
        return mod, mac
    return _load


def assert_pairs(posted: list) -> None:
    """Every posted mouse-down / key-down has its up before anything else is
    pressed, and nothing is left held at the end."""
    held = None
    for desc in posted:
        if desc[0] == "mouse" and desc[1] in (LDOWN, RDOWN):
            assert held is None, posted
            held = ("mouse", desc[1] + 1)
        elif desc[0] == "mouse" and desc[1] in (LUP, RUP):
            assert held == ("mouse", desc[1]), posted
            held = None
        elif desc[0] == "key" and desc[2]:
            assert held is None, posted
            held = ("key", desc[1])
        elif desc[0] == "key" and desc[1] in MOD_KEYCODES.values() and held is None:
            pass  # the flags-0 modifier release _key posts after a shortcut
        elif desc[0] == "key":
            assert held == ("key", desc[1]), posted
            held = None
    assert held is None, posted


def no_title_in(exc, *titles) -> None:
    dump = repr(exc) + str(exc) + repr(vars(exc))
    for title in titles:
        assert title not in dump


def key_posts(code, mods) -> list:
    """A key's down and up, then one flags-0 key-up per distinct modifier."""
    return ([("key", code, True), ("key", code, False)]
            + [("key", MOD_KEYCODES[m], False) for m in dict.fromkeys(mods)])


def key_flags(mask, mods) -> list:
    return [mask, mask] + [0] * len(dict.fromkeys(mods))


def tap(x=0.5, y=0.5, **lock) -> dict:
    return {"type": "tap", "x": x, "y": y, **lock}


def tap_posts(x, y) -> list:
    return [("mouse", MOVED, x, y, 0), ("mouse", LDOWN, x, y, 0), ("mouse", LUP, x, y, 0)]


LOCK = {"require_app": "Safari"}


# a
def test_locked_tap_match_posts_move_down_up(load):
    mod, mac = load()
    mod.send_events([tap(**LOCK)])
    assert mac.posted == tap_posts(50.0, 50.0)
    assert mac.points == [WARM, (50.0, 50.0), (50.0, 50.0)]  # the posted point, checked before move and down


# b
def test_app_mismatch_refuses_before_anything(load):
    mod, mac = load()
    mac.front = TERMINAL
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([tap(**LOCK)])
    e = exc.value
    assert (e.reason, e.index, e.partial, e.expected_app, e.actual_app) == ("app", 0, False, "Safari", "Terminal")
    assert mac.posted == []


# c
def test_window_mismatch_refuses_and_keeps_no_title(load):
    mod, mac = load()
    mac.front_window = "Drafts"
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([tap(require_app="Safari", require_window="Inbox")])
    assert (exc.value.reason, exc.value.window_matched) == ("window", False)
    assert mac.posted == []
    no_title_in(exc.value, "Drafts", "Inbox")


# d
def test_point_over_another_app_refuses(load):
    mod, mac = load()
    mac.element_at = lambda x, y: (TERMINAL[1], "zsh")
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([tap(**LOCK)])
    assert (exc.value.reason, exc.value.index, exc.value.actual_app) == ("point", 0, "Safari")
    assert mac.posted == []


def test_point_over_another_window_of_the_app_refuses(load):
    mod, mac = load()
    mac.element_at = lambda x, y: (SAFARI[1], "Other window")
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([tap(require_app="Safari", require_window="Inbox")])
    assert (exc.value.reason, exc.value.window_matched) == ("point", True)
    assert mac.posted == []
    no_title_in(exc.value, "Other window", "Inbox")


# e
def test_focus_change_mid_batch_stops_at_that_event(load):
    mod, mac = load()

    def flip(desc):
        if desc[:2] == ("mouse", LUP):
            mac.front = TERMINAL
    mac.on_post = flip
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([tap(0.1, 0.1, **LOCK), tap(0.2, 0.2, **LOCK), tap(0.3, 0.3, **LOCK)])
    assert (exc.value.index, exc.value.partial, exc.value.reason) == (1, False, "app")
    assert mac.posted == tap_posts(10.0, 10.0)


# f
def test_focus_change_between_move_and_down_posts_only_the_move(load):
    mod, mac = load()

    def flip(desc):
        if desc[:2] == ("mouse", MOVED):
            mac.front = TERMINAL
    mac.on_post = flip
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([tap(**LOCK)])
    assert (exc.value.index, exc.value.partial) == (0, True)
    assert mac.posted == [("mouse", MOVED, 50.0, 50.0, 0)]


# g
def test_halt_refuses_until_resume(load):
    mod, mac = load()
    mod.halt()
    assert mod.is_halted()
    with pytest.raises(mod.InputHalted) as exc:
        mod.send_events([tap()])  # unlocked callers are halted too
    assert (exc.value.index, exc.value.partial) == (0, False)
    assert mac.posted == []
    mod.resume()
    assert not mod.is_halted()
    mod.send_events([tap()])
    assert mac.posted == tap_posts(50.0, 50.0)


def test_halt_works_while_a_batch_holds_the_lock(load):
    mod, _ = load()
    with mod._LOCK:
        mod.halt()  # a threading.Event, never waits on _LOCK
    assert mod.is_halted()


def test_halt_during_event_one_stops_events_two_and_three(load):
    mod, mac = load()

    def halt_on_down(desc):
        if desc[:2] == ("mouse", LDOWN):
            mod.halt()
    mac.on_post = halt_on_down
    with pytest.raises(mod.InputHalted) as exc:
        mod.send_events([tap(0.1, 0.1), tap(0.2, 0.2), tap(0.3, 0.3)])
    assert exc.value.index == 1
    assert mac.posted == tap_posts(10.0, 10.0)  # the down still got its up
    assert_pairs(mac.posted)


# h
def test_halt_between_key_down_and_up_still_posts_the_up(load):
    mod, mac = load()

    def halt_on_key_down(desc):
        if desc[0] == "key" and desc[2]:
            mod.halt()
    mac.on_post = halt_on_key_down
    with pytest.raises(mod.InputHalted) as exc:
        mod.send_events([{"type": "key", "key": "return", "mods": []},
                         {"type": "key", "key": "tab", "mods": []}])
    assert exc.value.index == 1
    assert mac.posted == [("key", 36, True), ("key", 36, False)]
    assert_pairs(mac.posted)


def test_halt_mid_text_releases_the_chunk_and_stops(load):
    mod, mac = load()

    def halt_on_key_down(desc):
        if desc[0] == "key" and desc[2]:
            mod.halt()
    mac.on_post = halt_on_key_down
    with pytest.raises(mod.InputHalted) as exc:
        mod.send_events([{"type": "text", "text": "a" * 45}])  # 3 chunks
    assert (exc.value.index, exc.value.partial) == (0, True)
    assert mac.posted == [("key", 0, True), ("key", 0, False)]


def test_halt_mid_drag_releases_the_button(load):
    mod, mac = load()
    moves = []

    def halt_on_third_held_move(desc):
        if desc[:2] == ("mouse", DRAGGED) and any(d[:2] == ("mouse", LDOWN) for d in mac.posted):
            moves.append(desc)
            if len(moves) == 3:
                mod.halt()
    mac.on_post = halt_on_third_held_move
    with pytest.raises(mod.InputHalted):
        mod.send_events([{"type": "drag", "x": 0.1, "y": 0.1, "dx": 0.2, "dy": 0.2}])
    assert moves[-1][2:4] != (10.0, 10.0)  # the pointer had left the start point
    assert mac.posted[-1] == ("mouse", LUP, 10.0, 10.0, 0)  # released at the checked start point
    assert sum(d[:2] == ("mouse", LUP) for d in mac.posted) == 1
    assert_pairs(mac.posted)


# i (round 1 hub ruling: end point checked before the down; late refusal releases at p1)
def test_drag_end_point_over_another_app_presses_nothing(load):
    mod, mac = load()
    mac.element_at = lambda x, y: (SAFARI[1] if x < 79 else TERMINAL[1], None)
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([{"type": "drag", "x": 0.2, "y": 0.2, "dx": 0.6, "dy": 0.0, **LOCK}])
    assert (exc.value.reason, exc.value.index) == ("point", 0)
    assert mac.posted == [("mouse", MOVED, 20.0, 20.0, 0)]  # pointer moved to the start, no down
    assert mac.points[-1] == (80.0, 20.0)  # the end point was what got checked
    assert_pairs(mac.posted)


def test_drag_focus_change_mid_drag_releases_at_start_point(load):
    mod, mac = load()
    held = []

    def flip_on_fifth_held_move(desc):
        if desc[:2] == ("mouse", DRAGGED) and any(d[:2] == ("mouse", LDOWN) for d in mac.posted):
            held.append(desc)
            if len(held) == 5:
                mac.front = TERMINAL
    mac.on_post = flip_on_fifth_held_move
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([{"type": "drag", "x": 0.2, "y": 0.2, "dx": 0.6, "dy": 0.0, **LOCK}])
    assert (exc.value.reason, exc.value.partial, exc.value.index) == ("app", True, 0)
    assert mac.posted[1] == ("mouse", LDOWN, 20.0, 20.0, 0)
    assert len(mac.posted) == 2 + 10 + 1
    assert mac.posted[-1] == ("mouse", LUP, 20.0, 20.0, 0)  # back at p1, never an unchecked point
    assert sum(d[:2] == ("mouse", LUP) for d in mac.posted) == 1
    assert_pairs(mac.posted)


def test_locked_drag_match_releases_at_end_point(load):
    mod, mac = load()
    mod.send_events([{"type": "drag", "x": 0.2, "y": 0.2, "dx": 0.6, "dy": 0.0, **LOCK}])
    assert mac.posted[-1] == ("mouse", LUP, 80.0, 20.0, 0)
    assert len(mac.posted) == 14
    # start (move), end (before the down), start (down), end (before the up)
    assert mac.points == [WARM, (20.0, 20.0), (80.0, 20.0), (20.0, 20.0), (80.0, 20.0)]


# j
def test_text_focus_loss_after_first_chunk_is_partial(load):
    mod, mac = load()
    key_ups = []

    def flip_after_first_text_chunk(desc):
        if desc == ("key", 0, False):
            key_ups.append(desc)
            mac.front = TERMINAL
    mac.on_post = flip_after_first_text_chunk
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([{"type": "key", "key": "tab", "mods": [], **LOCK},
                         {"type": "text", "text": "b" * 45, **LOCK}])
    assert (exc.value.index, exc.value.partial, exc.value.reason) == (1, True, "app")
    assert mac.posted == [("key", 48, True), ("key", 48, False), ("key", 0, True), ("key", 0, False)]
    assert mac.points == [WARM]  # keyboard events have no point check, only the warm-up
    assert_pairs(mac.posted)


# k
def _golden() -> list:
    """The exact CGEvent call sequence (with cadence sleeps) the ci-ipa driver
    produced for ALL_TYPES; verified once against that driver file."""
    def mouse(kind, x, y, btn=0):
        d = ("mouse", kind, x, y, btn)
        return [("new",) + d, ("flags", 0), ("post",) + d, ("release",) + d]

    def key(code, down, extra=()):
        d = ("key", code, down)
        return [("new",) + d, *extra, ("post",) + d, ("release",) + d, ("sleep", 0.02)]

    out = mouse(MOVED, 10.0, 20.0)
    out += mouse(MOVED, 50.0, 50.0) + [("sleep", 0.06)] + mouse(LDOWN, 50.0, 50.0) + [("sleep", 0.03)]
    out += mouse(LUP, 50.0, 50.0)
    out += mouse(MOVED, 30.0, 30.0) + [("sleep", 0.06), ("new", "mouse", LDOWN, 30.0, 30.0, 0), ("flags", 0),
                                         ("field", 1, 2), ("post", "mouse", LDOWN, 30.0, 30.0, 0),
                                         ("release", "mouse", LDOWN, 30.0, 30.0, 0), ("sleep", 0.03)]
    out += mouse(LUP, 30.0, 30.0)
    out += mouse(MOVED, 40.0, 40.0) + [("sleep", 0.06)] + mouse(RDOWN, 40.0, 40.0, 1) + [("sleep", 0.03)]
    out += mouse(RUP, 40.0, 40.0, 1)
    a, b = 0.1 * 100, (0.1 + 0.2) * 100  # same float arithmetic as to_points
    out += mouse(MOVED, a, a) + [("sleep", 0.1)] + mouse(LDOWN, a, a)
    for i in range(1, 11):
        f = i / 11
        out += mouse(DRAGGED, a + (b - a) * f, a + (b - a) * f) + [("sleep", 0.03)]
    out += mouse(DRAGGED, b, b) + mouse(LUP, b, b)
    s = ("scroll", 1, 2, 5, -3, 0)
    out += [("new",) + s, ("flags", 0), ("post",) + s, ("release",) + s]
    hi = "hi".encode("utf-16-le")
    # Flags are set on every key down AND up (0 for text): a NULL-source event
    # would otherwise inherit live modifiers (stuck Cmd turned typing into Cmd+char).
    out += key(0, True, [("flags", 0), ("unicode", 2, hi)]) + key(0, False, [("flags", 0), ("unicode", 2, hi)])
    out += key(48, True, [("flags", 0x100000)]) + key(48, False, [("flags", 0x100000)])[:-1]
    out += key(55, False, [("flags", 0)])  # cmd released with flags 0 after the shortcut
    return out


NONE_LOCK = {"require_app": None, "require_window": None}  # what model_dump() sends
ALL_TYPES = [
    {"type": "move", "x": 0.1, "y": 0.2, **NONE_LOCK},
    {"type": "tap", "x": 0.5, "y": 0.5, **NONE_LOCK},
    {"type": "dblclick", "x": 0.3, "y": 0.3, **NONE_LOCK},
    {"type": "right", "x": 0.4, "y": 0.4, **NONE_LOCK},
    {"type": "drag", "x": 0.1, "y": 0.1, "dx": 0.2, "dy": 0.2, **NONE_LOCK},
    {"type": "scroll", "dy": 0.5, "dx": -0.3, **NONE_LOCK},
    {"type": "text", "text": "hi", **NONE_LOCK},
    {"type": "key", "key": "tab", "mods": ["cmd"], **NONE_LOCK},
]


def test_unlocked_batch_is_byte_for_byte_unchanged(load):
    mod, mac = load()
    mod.send_events(ALL_TYPES)
    assert mac.log == _golden()
    assert mac.system_created == 0 and mac.points == []  # no AX probe at all


# l
def test_locked_scroll_checks_point_moves_then_scrolls(load):
    mod, mac = load()
    mod.send_events([{"type": "scroll", "dy": 0.5, "dx": None, "x": 0.25, "y": 0.75, **LOCK}])
    assert mac.posted == [("mouse", MOVED, 25.0, 75.0, 0), ("scroll", 1, 2, 5, 0, 0)]
    assert mac.points == [WARM, (25.0, 75.0), (25.0, 75.0)]


def test_locked_scroll_over_another_app_refuses(load):
    mod, mac = load()
    mac.element_at = lambda x, y: (TERMINAL[1], None)
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([{"type": "scroll", "dy": 0.5, "x": 0.25, "y": 0.75, **LOCK}])
    assert exc.value.reason == "point"
    assert mac.posted == []


def test_locked_scroll_without_point_posts_nothing(load):
    mod, mac = load()
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([{"type": "scroll", "dy": 0.5, "x": None, "y": None, **LOCK}])
    assert exc.value.reason == "invalid"
    assert mac.posted == []


def test_locked_mode_rejects_scroll_without_point_before_any_post(load):
    mod, mac = load()
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([{"type": "key", "key": "return", "mods": [], **LOCK},
                         {"type": "scroll", "dy": 0.5, "x": None, "y": None, **LOCK}], locked=True)
    assert (exc.value.reason, exc.value.index) == ("invalid", 1)
    assert mac.posted == [] and mac.system_created == 0


@pytest.mark.parametrize("locked", [False, True])
@pytest.mark.parametrize("fields", [
    {"require_app": "Safari", "require_window": ""},
    {"require_app": "", "require_window": "Inbox"},
    {"require_window": "Inbox"},
])
def test_malformed_lock_fields_refuse_never_skip_the_check(load, fields, locked):
    mod, mac = load()
    mac.front_window = "Other"  # would fail a real window check
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([{"type": "key", "key": "return", "mods": [], **fields}], locked=locked)
    assert exc.value.reason in ("invalid", "unlocked")
    assert mac.posted == [] and mac.system_created == 0


# m
def test_scroll_and_drag_accept_none_deltas(load):
    mod, mac = load()
    mod.send_events([{"type": "scroll", "dy": 0.5, "dx": None},
                     {"type": "drag", "x": 0.1, "y": 0.1, "dx": None, "dy": 0.2}])
    assert mac.posted[0] == ("scroll", 1, 2, 5, 0, 0)
    assert mac.posted[-1] == ("mouse", LUP, 0.1 * 100, (0.1 + 0.2) * 100, 0)


# n
def test_locked_mode_refuses_unlocked_event_before_any_post(load):
    mod, mac = load()
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([tap(**LOCK), tap()], locked=True)
    assert (exc.value.reason, exc.value.index, exc.value.partial) == ("unlocked", 1, False)
    assert mac.posted == [] and mac.system_created == 0
    mod.send_events([tap(**LOCK), tap(**LOCK)], locked=True)
    assert mac.posted == tap_posts(50.0, 50.0) * 2


# o
@pytest.mark.parametrize("break_it", ["front_app", "front_window", "point", "point_window"])
def test_any_ax_failure_fails_closed(load, break_it):
    mod, mac = load()
    if break_it == "front_app":
        mac.front = None
    elif break_it == "front_window":
        mac.front_window = None
    elif break_it == "point":
        mac.element_at = lambda x, y: None
    else:
        mac.element_at = lambda x, y: (SAFARI[1], None)
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([tap(require_app="Safari", require_window="Inbox")])
    assert exc.value.reason == "probe_failed"
    assert mac.posted == []
    assert sorted(mac.created) == sorted(mac.released)


# round 2: a cold process's first AX read returns kAXErrorCannotComplete
CANNOT_COMPLETE, API_DISABLED = -25204, -25211
FOCUS_READ = ("ax", "AXFocusedApplication")


def probe_log(mac) -> list:
    """Focus reads, sleeps and posts in order (event creation dropped)."""
    return [e for e in mac.log if e[0] in ("ax", "sleep", "post")]


def test_cannot_complete_once_then_success_posts_once(load):
    mod, mac = load()
    mac.front_errors = [CANNOT_COMPLETE]
    mod.send_events([{"type": "key", "key": "return", "mods": [], **LOCK}])
    assert [d for d in mac.posted if d[2] is True] == [("key", 36, True)]  # exactly one press
    assert probe_log(mac)[:4] == [FOCUS_READ, ("sleep", 0.05), FOCUS_READ, ("post", "key", 36, True)]
    assert sorted(mac.created) == sorted(mac.released) and mac.keys_made == mac.keys_released


def test_cannot_complete_on_every_try_refuses(load):
    mod, mac = load()
    mac.front_errors = [CANNOT_COMPLETE] * 3
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([tap(**LOCK)])
    assert exc.value.reason == "probe_failed"
    assert mac.posted == []
    assert probe_log(mac) == [FOCUS_READ, ("sleep", 0.05), FOCUS_READ, ("sleep", 0.05), FOCUS_READ]


def test_other_ax_error_refuses_without_retry(load):
    mod, mac = load()
    mac.front_errors = [API_DISABLED]
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([tap(**LOCK)])
    assert exc.value.reason == "probe_failed"
    assert mac.posted == [] and probe_log(mac) == [FOCUS_READ]


def test_system_wide_element_failure_fails_closed(load):
    mod, mac = load()
    mod.AX.AXUIElementCreateSystemWide = lambda: None
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([{"type": "key", "key": "return", "mods": [], **LOCK}])
    assert exc.value.reason == "probe_failed"
    assert mac.posted == []


# round 3: a fresh process cannot read the focused app until one hit-test ran
KEY_RETURN = {"type": "key", "key": "return", "mods": [], **LOCK}


@pytest.mark.parametrize("ev, posts", [
    (tap(**LOCK), tap_posts(50.0, 50.0)),
    (KEY_RETURN, [("key", 36, True), ("key", 36, False)]),
])
def test_fresh_process_first_locked_event_passes_with_right_app(load, ev, posts):
    mod, mac = load()  # module loaded fresh = process state reset
    mac.cold = True
    mod.send_events([ev, ev])
    assert mac.posted == posts * 2
    assert mac.points.count(WARM) == 1  # warm-up once per process
    assert mac.points[0] == WARM  # ...and before the first focus read
    assert probe_log(mac)[:2] == [FOCUS_READ, ("post",) + posts[0]]  # first read succeeded, no retry
    assert_pairs(mac.posted)
    assert sorted(mac.created) == sorted(mac.released)


def test_fresh_process_first_locked_tap_refused_with_wrong_app(load):
    mod, mac = load()
    mac.cold = True
    mac.front = TERMINAL
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([tap(**LOCK)])
    assert (exc.value.reason, exc.value.actual_app, exc.value.index) == ("app", "Terminal", 0)
    assert mac.posted == []


def test_fresh_process_failed_warm_up_fails_closed_and_retries_next_time(load):
    mod, mac = load()
    mac.cold = True
    mac.element_at = lambda x, y: None  # every hit-test fails, so the process stays cold
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([KEY_RETURN])
    assert exc.value.reason == "probe_failed" and mac.posted == []
    assert mod._ax_warm is False
    mac.element_at = lambda x, y: (SAFARI[1], "Inbox - Mail")
    mod.send_events([tap(**LOCK)])  # next guard warms up again, then passes
    assert mac.posted == tap_posts(50.0, 50.0)
    assert mac.points.count(WARM) == 2 and mod._ax_warm is True


# p
@pytest.mark.parametrize("element_pid", [SAFARI[1], TERMINAL[1]])
def test_every_ax_object_is_released_once(load, element_pid):
    mod, mac = load()
    mac.element_at = lambda x, y: (element_pid, "Inbox - Mail")
    try:
        mod.send_events([tap(require_app="Safari", require_window="Inbox")])
    except mod.FocusMismatch:
        assert element_pid == TERMINAL[1]
    assert mac.created  # the probe really ran
    assert sorted(mac.created) == sorted(mac.released)  # each created/copied AX object released once
    assert mac.keys_made == mac.keys_released  # every attribute-name CFString too


# criterion 3: only two CGEventPost call sites, and they are the two doors
def test_cgeventpost_has_exactly_two_doors():
    tree = ast.parse(DRIVER_PATH.read_text())
    owners = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for node in ast.walk(fn):
                if isinstance(node, ast.Attribute) and node.attr == "CGEventPost":
                    owners.append(fn.name)
    assert sorted(owners) == ["_guarded_post", "_post_release"]
    assert DRIVER_PATH.read_text().count("CGEventPost(") == 2


# criterion 6, end to end: a real refusal rendered as the route's 409 body
@pytest.mark.parametrize("break_it", ["focused_window", "point_window"])
def test_refusal_body_never_carries_a_window_title(load, break_it):
    import json

    from gateway import screen

    mod, mac = load()
    if break_it == "focused_window":
        mac.front_window = "SECRET-TITLE"
    else:
        mac.element_at = lambda x, y: (SAFARI[1], "SECRET-TITLE")
        mac.front_window = "WANTED doc"
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([tap(require_app="Safari", require_window="WANTED")])
    body = json.dumps(screen._refusal_detail(exc.value))
    assert "SECRET-TITLE" not in body and "WANTED" not in body
    assert json.loads(body)["error"] == "focus_mismatch"


# round 4 (live): VS Code (Electron) fails the system-wide focused-app read
# even with Accessibility trusted; the window server + AXFrontmost fallback
CODE = ("Code", 500)
CODE_LOCK = {"type": "key", "key": "down", "mods": [], "require_app": "Code"}


def electron_front(mac, *, top_pid=CODE[1], frontmost_pid=CODE[1]) -> None:
    mac.front = None  # system-wide AXFocusedApplication -> kAXErrorNoValue
    mac.apps = {CODE[1]: CODE[0], TERMINAL[1]: TERMINAL[0]}
    mac.windows = [{"pid": 900, "layer": 25}, {"pid": top_pid, "layer": 0},
                   {"pid": TERMINAL[1], "layer": 0}]
    mac.frontmost_pid = frontmost_pid


def test_electron_front_app_read_falls_back_and_posts(load):
    mod, mac = load()
    electron_front(mac)
    mod.send_events([CODE_LOCK])
    assert mac.posted == [("key", 125, True), ("key", 125, False)]
    assert sorted(mac.created) == sorted(mac.released) and mac.keys_made == mac.keys_released


def test_electron_fallback_window_and_point_checks_still_run(load):
    mod, mac = load()
    electron_front(mac)
    mac.front_window = "scratch.txt - jf2"
    mac.element_at = lambda x, y: (CODE[1], "scratch.txt - jf2")
    mod.send_events([tap(require_app="Code", require_window="scratch.txt")])
    assert mac.posted == tap_posts(50.0, 50.0)
    mac.element_at = lambda x, y: (TERMINAL[1], "scratch.txt - jf2")
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([tap(require_app="Code", require_window="scratch.txt")])
    assert exc.value.reason == "point"
    assert sorted(mac.created) == sorted(mac.released)


@pytest.mark.parametrize("case", ["not_frontmost", "frontmost_error", "no_layer0_window",
                                  "pid_mismatch", "wrong_app"])
def test_electron_fallback_fails_closed(load, case):
    mod, mac = load()
    electron_front(mac)
    reason = "probe_failed"
    if case == "not_frontmost":  # a stale or lying window order: the app says it is not frontmost
        mac.frontmost_pid = TERMINAL[1]
    elif case == "frontmost_error":
        mac.frontmost_error = CANNOT_COMPLETE
    elif case == "no_layer0_window":
        mac.windows = [{"pid": 900, "layer": 25}]
    elif case == "pid_mismatch":
        real = mac.get_pid
        mac.get_pid = lambda el, out: (real(el, out), setattr(out._obj, "value", 1))[0]
        mod.AX.AXUIElementGetPid = mac.get_pid
    else:  # Terminal really is front: the fallback answers, the lock refuses
        electron_front(mac, top_pid=TERMINAL[1], frontmost_pid=TERMINAL[1])
        reason = "app"
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([CODE_LOCK])
    assert exc.value.reason == reason and mac.posted == []
    assert sorted(mac.created) == sorted(mac.released)


# ---- macgw3: system-wide shortcut deny (log out, lock screen, screenshots) -


def _denied_variants(mods: list, key: str) -> list[tuple[str, list]]:
    """Every (key, mods) spelling of one denied combo the matcher must fold:
    every mod order, duplicated mods, mixed case, and macOS alias names."""
    spellings = [list(p) for p in itertools.permutations(mods)]
    spellings.append(mods + mods)  # duplicated mods fold to the same set
    alias_opts = [{"cmd": ["command"], "alt": ["option", "opt"],
                   "ctrl": ["control"]}.get(m, [m]) for m in mods]
    spellings += [list(p) for p in itertools.product(*alias_opts)]
    cases = [(key, spelling) for spelling in spellings]
    cases.append((key.upper(),
                  [m.upper() if m == "cmd" else m.capitalize() for m in mods]))
    return cases


def assert_nothing_built(mac) -> None:
    """A denied shortcut builds nothing: no event created, no flag written,
    no attribute-name CFString."""
    assert mac.posted == [], mac.log
    assert not [e for e in mac.log if e[0] == "flags"], mac.log
    assert not [e for e in mac.log if e[:2] == ("new", "key")], mac.log
    assert mac.keys_made == 0, mac.log


@pytest.mark.parametrize("mods,expected", [
    (["ctrl", "cmd"], "lock_screen"),
    (["cmd", "shift"], "log_out"),
    (["cmd", "alt", "shift"], "log_out"),
    (["ctrl", "cmd", "shift"], "log_out"),
])
def test_logout_and_lock_screen_denied_without_lock_post_nothing(load, mods, expected):
    for key, variant in _denied_variants(mods, key="q"):
        for lock in ({}, {"require_app": SAFARI[0]}):
            mod, mac = load()
            with pytest.raises(mod.ShortcutDenied) as exc:
                mod.send_events([{"type": "key", "key": key, "mods": variant, **lock}])
            assert exc.value.shortcut == expected, (key, variant)
            assert_nothing_built(mac)


SCREENSHOT_COMBOS = [("3", ["cmd", "shift"]), ("3", ["ctrl", "cmd", "shift"]),
                     ("4", ["cmd", "shift"]), ("4", ["ctrl", "cmd", "shift"]),
                     ("5", ["cmd", "shift"]), ("5", ["ctrl", "cmd", "shift"]),
                     ("4", ["alt", "cmd", "shift"])]


@pytest.mark.parametrize("key,mods", SCREENSHOT_COMBOS)
def test_screenshot_denied_only_with_lock(load, key, mods):
    for variant_key, variant in _denied_variants(mods, key=key):
        for lock in ({"require_app": SAFARI[0]},
                     {"require_app": SAFARI[0], "require_window": "Inbox"}):
            mod, mac = load()
            with pytest.raises(mod.ShortcutDenied) as exc:
                mod.send_events([{"type": "key", "key": variant_key,
                                  "mods": variant, **lock}])
            assert exc.value.shortcut == "screenshot", (variant_key, variant)
            assert_nothing_built(mac)
    for perm in itertools.permutations(mods):  # unlocked: the digit just types
        mod, mac = load()
        mod.send_events([{"type": "key", "key": key, "mods": list(perm)}])
        code, mask = mod.KEYCODES[key], 0
        for m in perm:
            mask |= mod._FLAG_MASKS[m]
        assert mac.posted == key_posts(code, perm), (key, perm)
        assert_pairs(mac.posted)
        assert [e[1] for e in mac.log if e[0] == "flags"] == key_flags(mask, perm), (key, perm)


@pytest.mark.parametrize("key,mods", [
    ("q", ["cmd"]), ("t", ["cmd", "shift"]), ("f", ["ctrl", "cmd"]),
    ("q", []), ("q", ["shift"]), ("q", ["alt", "cmd"]),
    ("3", ["cmd"]), ("3", ["shift"]), ("3", ["ctrl", "shift"]),
    ("6", ["cmd", "shift"]), ("esc", []),
])
def test_near_miss_combos_still_post_with_lock(load, key, mods):
    mod, mac = load()
    mod.send_events([{"type": "key", "key": key, "mods": list(mods),
                      "require_app": SAFARI[0]}])
    code, mask = mod.KEYCODES[key], 0
    for m in mods:
        mask |= mod._FLAG_MASKS[m]
    assert mac.posted == key_posts(code, mods), (key, mods)
    assert_pairs(mac.posted)
    assert [e[1] for e in mac.log if e[0] == "flags"] == key_flags(mask, mods), (key, mods)


def test_denied_shortcut_stops_batch_at_that_event(load):
    mod, mac = load()
    with pytest.raises(mod.ShortcutDenied) as exc:
        mod.send_events([{"type": "key", "key": "esc", "mods": []},
                         {"type": "key", "key": "q", "mods": ["cmd", "shift"]},
                         {"type": "key", "key": "return", "mods": []}])
    assert (exc.value.shortcut, exc.value.index, exc.value.partial) == ("log_out", 1, False)
    assert mac.posted == [("key", 53, True), ("key", 53, False)], mac.log  # only esc ran
    assert not [e for e in mac.log if e[:3] == ("new", "key", 36)], mac.log
    assert_pairs(mac.posted)


def test_denied_shortcut_wins_over_focus_and_halt(load):
    shot = {"type": "key", "key": "3", "mods": ["cmd", "shift"], "require_app": SAFARI[0]}
    mod, mac = load()
    mac.front = TERMINAL  # a wrong front app would be a FocusMismatch if the guard ran first
    with pytest.raises(mod.ShortcutDenied) as exc:
        mod.send_events([dict(shot)])
    assert exc.value.shortcut == "screenshot"
    assert mac.system_created == 0 and mac.posted == [], mac.log

    mod, mac = load()
    mod.halt()
    with pytest.raises(mod.ShortcutDenied) as exc:
        mod.send_events([dict(shot)])
    assert exc.value.shortcut == "screenshot"
    assert mac.system_created == 0 and mac.posted == [], mac.log
    mod.resume()


@pytest.mark.parametrize("text", ["3", "q"])
@pytest.mark.parametrize("mods", [["cmd", "shift"], ["ctrl", "cmd"]])
def test_text_event_cannot_carry_a_shortcut(load, text, mods):
    for lock in ({}, {"require_app": SAFARI[0]}):
        mod, mac = load()
        mod.send_events([{"type": "text", "text": text, "mods": list(mods), **lock}])
        assert mac.posted == [("key", 0, True), ("key", 0, False)], (text, mods, mac.log)
        assert [e[1] for e in mac.log if e[0] == "flags"] == [0, 0], (text, mods)
        assert {e[2] for e in mac.log if e[:2] == ("new", "key")} == {0}, (text, mods)
        assert not [e for e in mac.log
                    if e[:2] == ("new", "key") and e[2] in (20, 12)], mac.log


def test_no_raw_keycode_or_modifier_key_path(load):
    mod, _mac = load()
    assert not (set(mod.KEYCODES.values()) & set(range(54, 64))), sorted(mod.KEYCODES.values())
    # every postable mod name folds to itself, so a new _FLAG_MASKS entry cannot skip the deny match
    assert all(mod._MOD_ALIASES[m] == m for m in mod._FLAG_MASKS), mod._MOD_ALIASES
    for fn in ast.walk(ast.parse(DRIVER_PATH.read_text())):
        if not isinstance(fn, ast.FunctionDef):
            continue
        for node in ast.walk(fn):
            if (isinstance(node, ast.Name) and node.id == "_FLAG_MASKS"
                    and isinstance(node.ctx, ast.Load)):
                assert fn.name == "_key", fn.name
            if isinstance(node, ast.Attribute) and node.attr == "CGEventCreateKeyboardEvent":
                assert fn.name == "_key_event", fn.name
            if isinstance(node, ast.Name) and node.id == "_MOD_KEYCODES":
                assert fn.name == "_key", fn.name
            # a modifier keycode is only ever built as a flags-0 key-up (a release, never a press)
            if (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_key_event"
                    and isinstance(node.args[0], ast.Subscript)
                    and getattr(node.args[0].value, "id", None) == "_MOD_KEYCODES"):
                assert [ast.literal_eval(a) for a in node.args[1:]] == [False, 0], ast.dump(node)


def test_shortcut_refusal_body(load):
    import json

    from gateway import screen

    mod, mac = load()
    with pytest.raises(mod.ShortcutDenied) as exc:
        mod.send_events([{"type": "key", "key": "esc", "mods": []},
                         {"type": "key", "key": "4", "mods": ["cmd", "shift"],
                          "require_app": SAFARI[0], "require_window": "SECRET-TITLE"}])
    body = screen._refusal_detail(exc.value)
    assert set(body) == {"error", "shortcut", "refused_index", "events_run", "partial",
                         "message"}, body
    assert body["error"] == "system_shortcut_denied", body
    assert body["shortcut"] == "screenshot", body
    assert (body["refused_index"], body["events_run"], body["partial"]) == (1, 1, False), body
    dump = json.dumps(body)
    assert "SECRET-TITLE" not in dump and SAFARI[0] not in dump, body


def test_key_refuses_before_building_any_event():
    key_fn = next(fn for fn in ast.walk(ast.parse(DRIVER_PATH.read_text()))
                  if isinstance(fn, ast.FunctionDef) and fn.name == "_key")
    first = key_fn.body[0]
    assert isinstance(first, ast.If), ast.dump(first)
    assert any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
               and n.func.id == "_system_shortcut" for n in ast.walk(first.test)), \
        ast.dump(first.test)
    builds = [lambda n: isinstance(n, ast.Name) and n.id == "_FLAG_MASKS",
              lambda n: isinstance(n, ast.Attribute)
              and n.attr == "CGEventCreateKeyboardEvent"]
    assert not any(is_build(n) for is_build in builds for n in ast.walk(first)), ast.dump(first)
    hits = [i for i, stmt in enumerate(key_fn.body)
            if any(is_build(n) for is_build in builds for n in ast.walk(stmt))]
    assert hits and hits[0] > 0, hits


# jfollow10i: held moves are real LeftMouseDragged events (AppKit/WebKit drag)
def test_drag_posts_dragged_not_moved(load):
    mod, mac = load()
    mod.send_events([{"type": "drag", "x": 0.2, "y": 0.2, "dx": 0.6, "dy": 0.0}])
    assert mac.posted == (
        [("mouse", MOVED, 20.0, 20.0, 0), ("mouse", LDOWN, 20.0, 20.0, 0)]
        + [("mouse", DRAGGED, pytest.approx(20 + 60 * i / 11), 20.0, 0) for i in range(1, 11)]
        + [("mouse", DRAGGED, 80.0, 20.0, 0), ("mouse", LUP, 80.0, 20.0, 0)])
    down = mac.posted.index(("mouse", LDOWN, 20.0, 20.0, 0))
    assert all(d[:2] != ("mouse", MOVED) for d in mac.posted[down:])
    assert_pairs(mac.posted)


def test_drag_end_refused_at_last_check_releases_at_start(load):
    mod, mac = load()
    held = []

    def flip_end_owner_on_tenth_drag(desc):
        if desc[:2] == ("mouse", DRAGGED):
            held.append(desc)
            if len(held) == 10:
                mac.element_at = lambda x, y: (SAFARI[1] if x < 79 else TERMINAL[1], None)
    mac.on_post = flip_end_owner_on_tenth_drag
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([{"type": "drag", "x": 0.2, "y": 0.2, "dx": 0.6, "dy": 0.0, **LOCK}])
    assert (exc.value.reason, exc.value.partial, exc.value.index) == ("point", True, 0)
    assert ("mouse", DRAGGED, 80.0, 20.0, 0) not in mac.posted  # nothing posted at the refused end
    assert mac.posted[-1] == ("mouse", LUP, 20.0, 20.0, 0)  # released at the checked start point
    assert sum(d[:2] == ("mouse", LUP) for d in mac.posted) == 1
    assert_pairs(mac.posted)

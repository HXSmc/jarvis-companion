"""mac/screen/driver.py clean modifier state: private event source, explicit
flags on every posted event, modifier release after every shortcut.

Regression for a Dock tap that landed as Cmd+click ("Show in Finder"): the
previous cmd+W left Command as the last posted flags and NULL-source mouse
events copied it. Reuses the fake Quartz world of test_mac_screen_lock."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_mac_screen_lock import (DRAGGED, LDOWN, LOCK, LUP, MOVED, RDOWN,  # noqa: E402,F401  (fixture)
                                  RUP, TERMINAL, load, tap)

SOURCE = object()  # the private CGEventSourceRef the fake hands out
CMD, SHIFT = 0x100000, 0x20000


def track(mod, mac, source=SOURCE):
    """Tag every created event with its source and flags; return the list of
    (desc, source, flags) per post, plus the CGEventSourceCreate calls."""
    made, posts = [], []

    def tagged(create):
        def wrapper(src, *args):
            ev = create(src, *args)
            ev.source, ev.flags = src, None
            return ev
        return wrapper

    def set_flags(ev, mask):
        ev.flags = mask
        mac.log.append(("flags", mask))

    def post(tap_, ev):
        posts.append((ev.desc, ev.source, ev.flags))
        mac.post(tap_, ev)

    mod.AX.CGEventSourceCreate = lambda state: made.append(state) or source
    mod.AX.CGEventCreateMouseEvent = tagged(mac.mouse)
    mod.AX.CGEventCreateKeyboardEvent = tagged(mac.keyboard)
    mod.AX.CGEventCreateScrollWheelEvent2 = tagged(mac.scroll)
    mod.AX.CGEventSetFlags = set_flags
    mod.AX.CGEventPost = post
    return posts, made


# a: the owner sequence
def test_tap_after_cmd_shortcut_is_a_plain_click(load):
    mod, mac = load()
    posts, made = track(mod, mac)
    mod.send_events([{"type": "key", "key": "w", "mods": ["cmd"]}, tap(0.5, 0.9)])
    assert made == [-1]  # kCGEventSourceStatePrivate, created once for the batch
    assert posts[3:] == [(("mouse", MOVED, 50.0, 90.0, 0), SOURCE, 0),
                         (("mouse", LDOWN, 50.0, 90.0, 0), SOURCE, 0),
                         (("mouse", LUP, 50.0, 90.0, 0), SOURCE, 0)]
    assert posts[2] == (("key", 55, False), SOURCE, 0)  # Command released before the tap


# b
def test_every_pointer_event_has_flags_zero(load):
    mod, mac = load()
    posts, _ = track(mod, mac)
    mod.send_events([{"type": "move", "x": 0.1, "y": 0.1}, tap(), {"type": "dblclick", "x": 0.2, "y": 0.2},
                     {"type": "right", "x": 0.3, "y": 0.3}, {"type": "drag", "x": 0.1, "y": 0.1, "dx": 0.2, "dy": 0},
                     {"type": "scroll", "dy": 1.0}, {"type": "scroll", "x": 0.4, "y": 0.4, "dy": -1.0, **LOCK}])
    kinds = {d[1] for d, _, _ in posts if d[0] == "mouse"}
    assert kinds == {MOVED, LDOWN, LUP, RDOWN, RUP, DRAGGED}
    assert sum(d[0] == "scroll" for d, _, _ in posts) == 2
    assert all(src is SOURCE and flags == 0 for _, src, flags in posts), posts


def test_text_uses_private_source_and_flags_zero(load):
    mod, mac = load()
    posts, _ = track(mod, mac)
    mod.send_events([{"type": "text", "text": "hi"}])
    assert [(d, s, f) for d, s, f in posts] == [(("key", 0, True), SOURCE, 0), (("key", 0, False), SOURCE, 0)]


# c
def test_cmd_shift_key_releases_each_modifier_with_flags_zero(load):
    mod, mac = load()
    posts, _ = track(mod, mac)
    mod.send_events([{"type": "key", "key": "t", "mods": ["cmd", "shift"]}])
    t = mod.KEYCODES["t"]
    assert posts == [(("key", t, True), SOURCE, CMD | SHIFT), (("key", t, False), SOURCE, CMD | SHIFT),
                     (("key", 55, False), SOURCE, 0), (("key", 56, False), SOURCE, 0)]


def test_key_without_mods_posts_nothing_extra(load):
    mod, mac = load()
    posts, _ = track(mod, mac)
    mod.send_events([{"type": "key", "key": "return", "mods": []}])
    assert posts == [(("key", 36, True), SOURCE, 0), (("key", 36, False), SOURCE, 0)]


def test_modifiers_release_even_if_the_key_up_fails(load):
    mod, mac = load()
    posts, _ = track(mod, mac)
    real_post = mod.AX.CGEventPost

    def flaky(tap_, ev):
        if ev.desc == ("key", mod.KEYCODES["c"], False):
            raise OSError("post failed")
        real_post(tap_, ev)
    mod.AX.CGEventPost = flaky
    with pytest.raises(OSError):
        mod.send_events([{"type": "key", "key": "c", "mods": ["cmd"]}])
    assert posts[-1] == (("key", 55, False), SOURCE, 0)


# d: design = release only what was pressed; a refused key-down pressed nothing.
def test_denied_shortcut_posts_nothing(load):
    mod, mac = load()
    posts, _ = track(mod, mac)
    with pytest.raises(mod.ShortcutDenied):
        mod.send_events([{"type": "key", "key": "q", "mods": ["cmd", "shift"]}])
    assert posts == []


def test_focus_refused_key_posts_no_modifier_release(load):
    mod, mac = load()
    posts, _ = track(mod, mac)
    mac.front = TERMINAL
    with pytest.raises(mod.FocusMismatch) as exc:
        mod.send_events([{"type": "key", "key": "w", "mods": ["cmd"], **LOCK}])
    assert (exc.value.reason, exc.value.partial) == ("app", False)
    assert posts == []


def test_modifier_release_is_never_refused_by_halt(load):
    mod, mac = load()
    posts, _ = track(mod, mac)

    def halt_after_down(desc):
        if desc == ("key", mod.KEYCODES["w"], True):
            mod.halt()
    mac.on_post = halt_after_down
    try:
        with pytest.raises(mod.InputHalted) as exc:
            mod.send_events([{"type": "key", "key": "w", "mods": ["cmd"]}, tap()])
    finally:
        mod.resume()
    assert exc.value.index == 1
    assert [d for d, _, _ in posts] == [("key", 13, True), ("key", 13, False), ("key", 55, False)]


# e
def test_private_source_failure_falls_back_to_null(load, caplog):
    mod, mac = load()
    posts, made = track(mod, mac, source=None)
    mod.send_events([tap()])
    mod.send_events([tap()])
    assert made == [-1]  # tried once, never retried per event
    assert len(posts) == 6 and all(src is None and flags == 0 for _, src, flags in posts)
    assert sum("CGEventSourceCreate" in r.getMessage() for r in caplog.records) == 1


def test_click_cadence_constants(load):
    mod, mac = load()
    track(mod, mac)
    mod.send_events([tap()])
    assert (mod.CLICK_SETTLE_S, mod.CLICK_HOLD_S) == (0.06, 0.03)
    assert [e for e in mac.log if e[0] == "sleep"] == [("sleep", 0.06), ("sleep", 0.03)]

"""mac/screen/driver.py capture path: JPEG quality reaches ImageIO, and an
unchanged scaled bitmap skips the re-encode. Fake Quartz world from
test_mac_screen_lock; no real frameworks, no network."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_mac_screen_lock import load  # noqa: E402,F401  (fixture)

W, H = 4, 2  # scaled bitmap size (src 8x4 -> w=4)


def capture_world(mod):
    """Wire capture_jpeg's CG calls to one real pixel buffer; count encodes."""
    pixels = ctypes.create_string_buffer(W * H * 4)
    mod.display_asleep = lambda: False
    mod.CG.CGDisplayCreateImage.return_value = 11
    mod.CG.CGImageGetWidth.return_value = 8
    mod.CG.CGImageGetHeight.return_value = 4
    mod.CG.CGBitmapContextCreate.return_value = 12
    mod.CG.CGBitmapContextCreateImage.return_value = 13
    mod.CG.CGBitmapContextGetData.return_value = ctypes.addressof(pixels)
    mod.CF.CFRelease = lambda obj: None
    encodes = []
    mod._jpeg_bytes = lambda img, q: encodes.append(q) or (b"jpeg%d-%d" % (q, len(encodes)), W, H)
    return pixels, encodes


def test_unchanged_frame_returns_cached_jpeg(load):
    mod, _mac = load()
    pixels, encodes = capture_world(mod)
    first = mod.capture_jpeg(W, 55)
    assert mod.capture_jpeg(W, 55) == first
    assert encodes == [55]
    pixels[0] = b"\x01"  # the screen changed
    changed = mod.capture_jpeg(W, 55)
    assert changed != first and encodes == [55, 55]
    assert mod.capture_jpeg(W, 45) != changed and encodes == [55, 55, 45]  # new q = new entry
    assert mod.capture_jpeg(W, 55) != changed and encodes == [55, 55, 45, 55]  # one entry only
    mod.CG.CGBitmapContextGetData.assert_called_with(12)


def test_quality_goes_to_add_image_not_create(load, monkeypatch):
    mod, _mac = load()
    out = ctypes.create_string_buffer(b"JPG")
    monkeypatch.setattr(ctypes.c_void_p, "in_dll", classmethod(lambda cls, lib, name: ctypes.c_void_p(77)))
    mod.CF.CFDataCreateMutable.return_value = 21
    mod.CF.CFNumberCreate.return_value = 22
    mod.CF.CFDictionaryCreate.return_value = 23
    mod.CF.CFDataGetLength.return_value = 3
    mod.CF.CFDataGetBytePtr.return_value = ctypes.addressof(out)
    mod.CF.CFRelease = lambda obj: None
    mod.IIO.CGImageDestinationCreateWithData.return_value = 24
    mod.IIO.CGImageDestinationFinalize.return_value = True
    mod.CG.CGImageGetWidth.return_value, mod.CG.CGImageGetHeight.return_value = W, H
    assert mod._jpeg_bytes(13, 45) == (b"JPG", W, H)
    create = mod.IIO.CGImageDestinationCreateWithData.call_args.args
    assert create[0] == 21 and create[2] == 1 and create[3] is None
    mod.IIO.CGImageDestinationAddImage.assert_called_once_with(24, 13, 23)
    number = mod.CF.CFNumberCreate.call_args.args
    assert ctypes.cast(number[2], ctypes.POINTER(ctypes.c_double)).contents.value == 0.45


def test_zoom_crop_captures_only_the_region_at_native_width(load):
    """crop = (x, y, w, h) normalized -> CGDisplayCreateImageForRect in display
    points; the output never upscales past the region's own pixels; the crop
    is part of the cache key."""
    mod, _mac = load()
    pixels, encodes = capture_world(mod)
    mod.CG.CGDisplayCreateImageForRect.return_value = 11
    mod.CG.CGImageGetWidth.return_value, mod.CG.CGImageGetHeight.return_value = W, H  # region = the pixel buffer
    mod._main_bounds = lambda: mod.CGRect(mod.CGPoint(0, 0), mod.CGPoint(1000, 500))
    crop = (0.5, 0.25, 0.25, 0.25)
    mod.capture_jpeg(100, 70, crop)
    display, rect = mod.CG.CGDisplayCreateImageForRect.call_args.args
    assert (rect.origin.x, rect.origin.y, rect.size.x, rect.size.y) == (500, 125, 250, 125)
    ctx_args = mod.CG.CGBitmapContextCreate.call_args.args
    assert (ctx_args[1], ctx_args[2]) == (W, H)  # min(w=100, the region's own width)
    mod.CG.CGContextSetInterpolationQuality.assert_called_with(12, mod.kCGInterpolationHigh)
    mod.capture_jpeg(100, 70, crop)
    assert encodes == [70]  # unchanged region: cached
    mod.capture_jpeg(100, 70, (0, 0, 0.25, 0.25))
    assert encodes == [70, 70]  # another region: re-encoded

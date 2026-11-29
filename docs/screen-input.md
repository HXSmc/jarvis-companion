# Screen control: synthesized input on the Mac

`mac/screen/driver.py` turns the phone's screen events into Quartz events.
Two rules keep those events from carrying modifiers nobody pressed.

## Private source, explicit flags

- Every `CGEventCreate*` call uses one private event source
  (`CGEventSourceCreate(kCGEventSourceStatePrivate)`, created once). If creation
  fails the driver logs once and falls back to the NULL source.
- Every mouse event (move, down, up, dragged, both buttons) and every scroll
  event gets `CGEventSetFlags(event, 0)` before it is posted (`_mouse_event`,
  `_no_flags`). Text events carry flags 0. A key event carries only the
  modifiers sent with it.

## Modifiers are released after every shortcut

A key with mods posts key-down and key-up with the modifier mask, then a
flags-0 key-up for each modifier it pressed (cmd 55, shift 56, alt 58,
ctrl 59). The releases go through `_post_release`, so a halt or a focus
refusal never blocks them. A key that was refused before its key-down posted
(denied shortcut, focus mismatch) pressed nothing and releases nothing. A key
without mods posts nothing extra.

## Why

A NULL-source event with no explicit flags copies the session's live
modifier state, and a shortcut's key-up used to leave Command as the last
posted flags. A later tap on a Dock icon then arrived as Cmd+click, which
macOS treats as "Show in Finder": Finder opened with the app selected instead
of the app coming to the front.

## Frame path

- The page requests `w = fit width x min(devicePixelRatio, 2)` (320..1600).
- JPEG quality is passed to `CGImageDestinationAddImage`.
- An unchanged scaled bitmap at the same (w, q) returns the previous JPEG
  without re-encoding.
- `scripts/screen_latency.py --base URL` measures frame round trip and fps;
  `--tap X,Y` times one tap to its first changed frame.

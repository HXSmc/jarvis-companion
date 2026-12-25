<div align="center">

# Jarvis Companion

**Run a fleet of Claude Code sessions from your iPhone.**
See every agent on one live floor, answer their questions with one tap,
let them ask you to plug in a cable, and only read the email that needs you.

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![SwiftUI](https://img.shields.io/badge/iOS-SwiftUI-F05138?logo=swift&logoColor=white)
![FastAPI](https://img.shields.io/badge/gateway-FastAPI-009688?logo=fastapi&logoColor=white)
![Claude Code](https://img.shields.io/badge/brain-Claude%20Code-D97757)
![Tests](https://img.shields.io/badge/tests-545%20passing-brightgreen)
![License](https://img.shields.io/badge/license-Apache--2.0-blue)
![Self-hosted](https://img.shields.io/badge/cloud-none-lightgrey)

<img src="docs/images/floor.png" alt="Agency Floor: an isometric office where every Claude Code session is a worker at a desk" width="100%">

</div>

You start ten Claude Code sessions across a Mac, a Windows PC and a headless mini PC.
Twenty minutes later one is waiting on a yes/no, one finished, one is stuck, and you are
on the couch with your phone. Jarvis Companion is the phone side of that setup: a SwiftUI
app plus a small FastAPI gateway that runs on your own machines and talks over Tailscale.
No hosted server, no account, no telemetry. The models run on your own Claude login.

## What it does

### 🏢 The Floor: your agents as an office

A live isometric view of every session. Each project is a room; each session is a worker
at a desk, drawn with a sprite for its role: planner with a clipboard, fixer with a
toolbox, reviewer with a magnifier, researcher with books, security with a shield. Speech
bubbles show what each one just said. Lines between desks are real messages between
sessions, streamed from the router's feed. Sub-sessions sit next to the session that
spawned them, so you can see who delegated to whom.

<img src="docs/images/floor-focus.png" alt="Tapping a worker opens its task, summary, state and last feed lines" width="280" align="right">

Tap a worker to get its task, a plain-words summary, its state, the last feed lines and
**Open chat**. Zoom into one room; tap **Overview** to go back.

The whole floor is one HTML file (`gateway/static/floor.html`): canvas, no build step,
no external assets.

<br clear="right">

### 💬 Interactive sessions: agents ask, you tap

Any session puts a card on your phone with one shell command:

```bash
jarvis-card doing "Building the card layout"
jarvis-card ask approve "Plan ready" --file plan.md          # Approve / Revise
jarvis-card ask choice "Which voice?" --option Daniel --option George
jarvis-card ask yesno "Restart the gateway now?"
jarvis-card ask checklist "Test on your phone" --item "Open the board" --item "Tap Approve"
jarvis-card ask preview "New header" --file shot.png         # Looks good / Change it
jarvis-card delegate CHILD_SESSION_ID "handed notifications"
```

Your tap goes back into that session as a normal message and the agent carries on.
No terminal, no SSH, no copy-paste.

The Sessions board is a kanban: In progress, Needs you, Done, plus a red Attention lane
for stuck or failed sessions. Every card has:

- **One plain line** of what it is doing now, and a short recap. A small Haiku call
  rewrites the agent's last reply into plain words, so "Now I'll update REPORT.md" never
  shows up as a status.
- **An honest health line**: "Working, last activity 20s ago", "Waiting for you",
  "Stalled, no activity 14 min". A session that says DONE but fails its done-check gets an
  amber *check* badge instead of a green tick.
- **Files** the session attached: plans, reports, screenshots, PDFs.
- **Chat**: open the thread, type, attach a photo or file, send.

When a session needs you, the phone rings: an in-app note, a push from your own
[ntfy](https://ntfy.sh) server, or WhatsApp-to-self when the app is asleep. Notes sent
while you were offline are caught up when you open the app.

#### Step progress on session cards

A card can show where the session is in its plan: "3/6 Render hook video" means step 3 of
6 is running, with a thin bar under it. The total can grow: when the session adds steps,
3/4 becomes 3/6 and the bar moves back.

The steps fill in by themselves from the session's own Claude Code task list (TaskCreate
and TaskUpdate). `scripts/jarvis-steps-hook` sends each change to the card. To turn it on,
add a PostToolUse hook in `~/.claude/settings.json` with the matcher
`TaskCreate|TaskUpdate|TodoWrite` that runs the hook, and set
`CLAUDE_CODE_ENABLE_TODO_TOOLS=1` so Claude Code has the task tools:

```json
"env": { "CLAUDE_CODE_ENABLE_TODO_TOOLS": "1" },
"hooks": { "PostToolUse": [ { "matcher": "TaskCreate|TaskUpdate|TodoWrite",
  "hooks": [ { "type": "command", "command": "/path/to/jarvis-companion/scripts/jarvis-steps-hook" } ] } ] }
```

For a plan you name by hand, use `jarvis-card steps set "Plan" "Build" "Test"`, then
`steps next`, `steps add "Fix CI"` and `steps done`. A hand-named plan wins over the task
list until `steps clear`.

On the board, the steps stay one line until you tap the step row. Open the session on the
phone or on the PC and you see every step: done ones ticked, the current one highlighted
with its detail, and the ones still to come. Tap the header to fold it again.

<table><tr>
<td valign="top"><img src="docs/images/steps-card.png" alt="Session card on the phone with the folded step row: 3/6 Render hook video and a progress bar" width="280"></td>
<td valign="top"><img src="docs/images/steps-expanded.png" alt="Open session on the phone: the full list of 6 steps, 2 done, 1 running, 3 to come" width="280"></td>
</tr></table>

<img src="docs/images/steps-desktop.png" alt="Desktop Jarvis: the open session panel listing every step, 2 done, 1 running, 3 to come" width="520">

### 🔧 Hardware Mode: an agent that sees through your camera

Point the phone at a PC case, a Raspberry Pi or an Arduino and talk. Jarvis looks at the
live frame, answers out loud in a sentence or two, and **draws on the part**: a tight box,
an arrow for the motion (press, pull, slide, rotate, plug), and a step card ("Step 3 of 7").
The overlay stays on the part as you move the phone.

- Put a finger on a connector and ask "is this it?". It answers about *that* spot.
- It sees when a step is already done in the picture and moves on.
- **SAM 2.1** (Hiera-Tiny, ONNX, CPU) turns the box into the part's real outline, about
  30 ms per mask.
- The voice is **Kokoro** TTS running locally (British `bm_daniel`). Without the model
  files the phone uses its own voice.
- The brain is a stripped-down `claude` CLI session: own system prompt, no tools, no MCP.
  A turn costs about 1-2k tokens and comes back in about a second. Frames alone never
  call the model; only your question does.

**Your other agents can ask for hands.** A coding session that needs a cable reseated runs
`jarvis-hw-request`. Its card on your phone shows **Open Hardware Mode**; you do the
physical step with Jarvis guiding you, and the summary goes back to that session.

### 📥 Focused inbox: only the mail that needs you

Not another email client. A watcher reads your inboxes twice a day and keeps **only mail
from senders you listed**: vendors, suppliers, your accountant. Each email is summarised
against a plain-text `context.md` you write about your business, into:

- one or two sentences on who wrote and what *this* email is about, and
- up to three **next steps you have to take because of it**. No invented steps. If the
  ball is in their court, it says "waiting on X".

On the phone, tick the steps you want done, type "start on these", and the email plus the
picked steps go to a new Claude session. The email body is fenced off as untrusted data on
the way, so a hostile email cannot steer the agent. A run with no new mail makes zero LLM
calls.

### 🖥️ Desktop Jarvis: the phone app in a PC browser

At your desk, the same app runs as one page in any browser on your tailnet:
`https://<ts-host>:8790/desktop`. It has Home (ask Jarvis, quick answers, wake the PC,
files), the Sessions board with card asks and attachments, session chat, the Floor, the
remote Screen and the Inbox. Hardware Mode stays on the phone because it needs the camera.

There is no password to type. A one-time link logs the browser in:

1. Anything holding the `ios_token` calls `POST /desktop/launch` and gets a link that
   works once, for 60 seconds. `scripts/desktop_link.py --target windows` mints one and
   types it into the focused address bar on the PC for you.
2. Opening the link sets a 7-day cookie and drops the code from the address bar. The
   cookie is HttpOnly, Secure, SameSite=Strict, and bound to that machine's tailnet IP,
   so copying it to another device gets you nothing.
3. The browser never sees the `ios_token`. The gateway swaps the cookie for it, and only
   on the exact routes the phone app uses. Log out from the page, or delete
   `~/.jarvis/desktop_sessions.json` and restart the gateway to sign out every browser.

### Also in the box

- **Remote screen**: drive the Mac, Windows PC or mini PC desktop from the phone or the
  desktop page (JPEG frames for Mac and PC, noVNC through the gateway for the mini PC).
- **"Hey Jarvis"**: wake word on Mac and Windows (openWakeWord), Siri Shortcut on iPhone.
- **Windows agent**: query and control the PC by voice or from a Claude session.
- **iPhone Mirroring driver**: lets an agent tap through an iPhone app from the Mac.
- **One-tap handoffs** for flight booking and sign-in flows.

## How it fits together

```mermaid
flowchart LR
    phone["iPhone app<br/>(SwiftUI)"] -- "HTTPS + WebSocket<br/>over Tailscale" --> gw["Gateway<br/>(FastAPI, 127.0.0.1:8788)"]
    gw -- "allowlisted routes" --> router["Session router<br/>(Claude Code sessions)"]
    gw --> hw["Hardware Mode brain<br/>claude CLI + SAM 2.1 + Kokoro"]
    gw --> inbox["Inbox store"]
    watcher["vendor_watch.py<br/>(twice a day)"] --> inbox
    sessions["Claude sessions"] -- "jarvis-card / jarvis-hw-request" --> gw
    gw -- "WebSocket" --> win["Windows agent"]
    desk["PC browser<br/>(/desktop)"] -- "one-time link,<br/>then cookie" --> gw
    gw -- "noVNC" --> screens["Mac / PC / mini PC screens"]
```

- **The phone holds one token** (`ios_token`) and never sees the router's token. Each phone
  route maps to exactly one router call; there is no generic passthrough.
- **Sessions use a separate shared token**, read in-process and never printed.
- **Nothing faces the internet.** The gateway binds to loopback; `tailscale serve` puts TLS
  in front of it for your tailnet only.

## Try the Floor in a minute

No phone, router or tokens needed. The demo runs the real gateway on canned data:

```bash
git clone https://github.com/HXSmc/jarvis-companion.git && cd jarvis-companion
python3 -m venv .venv && .venv/bin/pip install fastapi uvicorn websockets httpx pyDes psutil
.venv/bin/python -m gateway.stubs.floor_demo 8899
```

Then open `http://127.0.0.1:8899/central/floor` with
`window.__JARVIS = {token: "demo-ios-token"}` set before the page loads. The iOS app does
this with a `WKUserScript`; on desktop use a userscript at `document-start` or Playwright's
`add_init_script`. Loopback only, fake tokens.

## Full setup

| Piece | Where | Notes |
|---|---|---|
| Gateway | an always-on Mac or Linux box | Python 3.11+, `pip install -e .` |
| Tailscale | every device | `scripts/serve.sh` publishes the gateway on your tailnet |
| Claude Code | the box that runs sessions | your own login, `claude` on `PATH` |
| iPhone app | `ios/JarvisCompanion` | free Apple ID; sideload with Xcode or AltStore. CI builds an unsigned IPA on every push to `ci-ipa` |
| Session router | the box that runs sessions | **not in this repo yet.** The gateway talks to it over a small HTTP API; see `gateway/central.py` |
| Hardware Mode extras | optional | SAM 2.1 ONNX files in `~/.local/share/sam2.1-tiny`, Kokoro files in `~/.local/share/kokoro`, plus `onnxruntime`, `Pillow`, `kokoro-onnx` |

```bash
cp .env.example .env          # your URLs and accounts; a missing one is named at startup
scripts/install-hooks.sh      # privacy guard, see below
.venv/bin/pip install pytest && .venv/bin/python -m pytest -q   # no .env needed
```

The inbox summariser calls OpenRouter (`gemini-2.5-flash-lite`) only when new mail
arrives. Put your sender domains in `JARVIS_VENDOR_DOMAINS` and write
`~/.jarvis/vendor-watch/context.md`.

### Remote screen notes

- Open `https://<ts-host>:8790/screen` from the app or any Bearer-capable client; the
  session cookie lasts 12 h.
- The page also controls the mini PC desktop over noVNC through the gateway
  (`gateway/vnc.py`). Edits to `gateway/screen.py` or `gateway/vnc.py` need a gateway
  restart; `screen.html` is live-reloaded.
- Latency: when the gateway is not on the Mac, it reaches the Mac's own gateway over one
  kept-alive connection (`MAC_GATEWAY_URL`). With the gateway on the mini PC, point
  `MINIPC_VNC_WS` at websockify on loopback (`ws://127.0.0.1:6080/websockify`), not at the
  `tailscale serve` URL. The page pulls frames back to back while you are driving and
  every 300 ms when idle.
- Disable with `SCREEN_CONTROL=0` and restart. Smoke test: `.venv/bin/python -m mac.screen.smoke`.

#### Live video (H.264)

Off until you list a target in `SCREEN_STREAM_TARGETS`. The page then swaps its JPEG or noVNC
picture for hardware-encoded video. It goes back by itself when the stream drops, the browser has
no hardware decoder, or you zoom in past the video's own pixels.

| Target | Capture and encoder | Route to the phone |
|---|---|---|
| `mac` | ScreenCaptureKit, VideoToolbox, 1440 px wide | straight from the Mac's gateway, never through the box |
| `windows` | ffmpeg `ddagrab`, `h264_nvenc`, native size | the agent sends it to the gateway, which passes it on |
| `minipc` | ffmpeg `x11grab`, `h264_vaapi`, native size | from the gateway; noVNC stays connected for input |

| Setting | Set it on | Value |
|---|---|---|
| `SCREEN_STREAM_TARGETS` | every gateway | comma list of `mac`, `windows`, `minipc` |
| `SCREEN_STREAM_ORIGINS` | the Mac's gateway | exact `https://` origin of the page that may open the Mac stream |
| `SCREEN_STREAM_DISPLAY` | the mini PC | X display, default `:1` |
| `JARVIS_FFMPEG` | the Windows PC | absolute path to `ffmpeg.exe`; default is WinGet's per-user link |

- **Mac:** run `scripts/install-screen-stream.sh` (`--dry-run` shows what it does). It compiles the
  helper into `~/.jarvis/bin` and needs the Xcode command line tools. With the page on the box, put
  `mac` in the setting on both gateways and the box's `/screen` origin in the Mac's `SCREEN_STREAM_ORIGINS`.
- **Windows:** `winget install -e --id BtbN.FFmpeg.LGPL.9.0 --scope user`, then rerun
  `windows/install.ps1`, which checks for ffmpeg but never installs it. Needs an NVIDIA GPU.
- **Mini PC:** the service needs the GPU's render node. Run
  `sudo systemctl edit jarvis-gateway.service`, add the two lines below, and restart the unit.
  Only the service gets the group, not your login.

  ```ini
  [Service]
  SupplementaryGroups=render
  ```

  On a GPU like the one we tested, leave `minipc` out of `SCREEN_STREAM_TARGETS`. Its VAAPI driver has
  no rate limit, so keyframes are large, and noVNC is faster on a mostly still screen: 33 ms against
  50 ms on a direct link, and 100 ms against 716 ms (p50) on a simulated phone link.

Each session logs one line when it ends, for example
`screen stream: target=mac secs=61 frames=1500 p50=88 p95=170 fps=24.6 hw=1 code=1001`. `p50` and
`p95` are milliseconds until the frame is decoded. The Mac counts from capture; the other two count
from when ffmpeg emits the frame, so capture and encoding time are missing there.
`hw=0` means the browser had no hardware decoder.

| Close code | Meaning |
|---|---|
| 1008 | not signed in, or the wrong Origin |
| 1009 | a message was too big |
| 4004 | two viewers already watch this target |
| 4005 | this target cannot stream here: not listed, no helper or ffmpeg, no access to the render node, no `h264_nvenc` in the PC's ffmpeg, or an old agent |
| 4006 | the capture stopped or went silent, the PC is offline, or the Mac or mini PC has no hardware encoder |
| 4007 | the viewer went silent |

To turn one target off, take it out of `SCREEN_STREAM_TARGETS` and restart that gateway. An empty
list turns all video off, and JPEG and noVNC work as before.

### Box deploy (Linux mini PC)

The box runs the gateway from a checkout that tracks `origin/main` and only
fast-forwards: on the box, `~/jarvis-gateway/scripts/deploy_box.sh` (fetch,
`merge --ff-only`, pytest, restart `jarvis-gateway.service`, roll back on any
failure). Box-private values live outside the repo: `.env` (0600), token files
`~/.config/jarvis-gateway/<name>` (0600, owned by the service user), and
systemd drop-ins (`MAC_GATEWAY_URL`, ntfy). After an env-only change, restart
the unit by hand.

## Privacy guard

This repo grew out of a private setup, so every commit and push is scanned before it
leaves your machine. `scripts/install-hooks.sh` points git at `.githooks/`, which blocks
any added line that contains a value from your `.env`, a pattern from an optional
`.privacy-patterns` file, or a generic leak: tailnet hostnames, LAN IPs, home paths, MAC
addresses, private-key headers. It also runs [gitleaks](https://github.com/gitleaks/gitleaks)
when installed. Feel free to lift it for your own public repos.

## Status

Built for one person's daily use across a Mac, a Windows PC, a mini PC and an iPhone, and
shared as it is. It is not packaged: expect to read code, set env vars and own your
Tailscale config. 545 tests pass under plain `pytest`; the live Hardware Mode test also
needs Pillow.

Issues and PRs are welcome. The most wanted one: a standalone session router, so the
Sessions board and the Floor work without the author's setup.

## License

Code: [Apache-2.0](LICENSE).

`silero_vad.onnx` in `models/` is from [Silero VAD](https://github.com/snakers4/silero-vad) (MIT).

The "Hey Jarvis" wake-word models are not in this repo. `mac/voice/wakeword.py` downloads
them from [openWakeWord](https://github.com/dscripka/openWakeWord)'s releases on first run.
They have their own license, [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)
(non-commercial).

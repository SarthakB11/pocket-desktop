# pocket-desktop

![pocket-desktop: your desktop, in your pocket](docs/assets/hero.gif)

**Control your computer from your phone.**

pocket-desktop is a from-scratch remote-desktop system: a Python server on a Windows laptop
captures the screen and injects mouse/keyboard input, and a single-file phone web app (PWA)
displays the stream and sends input back over one WebSocket. It exists as a teaching artifact —
a complete, working remote-desktop stack small enough to read in an afternoon. No framework,
no build step on the client, no cloud dependency. Just sockets, JPEG frames, and a lot of small
correctness decisions that matter once you actually try to use this from a moving phone.

This is not a polished product. It is a codebase meant to be _read_.

[![Python](https://img.shields.io/badge/python-3.9%2B-blue)](server/requirements.txt)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Platform](https://img.shields.io/badge/server-Windows-0078D6)](#quick-start)
[![Client size](https://img.shields.io/badge/web%20client-~72KB-lightgrey)](web/index.html)
[![Client deps](https://img.shields.io/badge/client%20dependencies-zero-brightgreen)](web/index.html)

## What it does

- Live screen mirroring from a Windows laptop to any phone browser
- Touch → mouse mapping: tap, drag, double-tap, right-click, scroll, pinch-zoom
- On-screen keyboard, including modifier keys phone keyboards can't produce
- A Claude Code shortcut palette (Ctrl+J, Shift+Tab, Esc, Ctrl+C/L/R, history, chords)
- One-tap preset buttons that launch apps and window-manager actions
- An installable PWA (Add to Home Screen) and a tiny native Android wrapper app
- Works over your LAN, or remotely over Tailscale with no port-forwarding

## Demo

![pocket-desktop demo: launching apps, typing a prompt, and watching Claude Code from a phone](docs/assets/demo.gif)

The phone in landscape: tapping the **Files** and **Chrome** presets, launching **Claude Code**,
typing a two-line prompt using the **Ctrl+J** palette button, hiding the controls for a full-bleed
view while the reply streams in, then **pinch-zooming** to read the terminal.

**How this was recorded, honestly:** the UI is the real `web/index.html`, driven by real touch
events in a headless browser, speaking the real wire protocol — the message counts are asserted
during recording (`preset`, `text`, `combo`, `key`). The _desktop being controlled_ is simulated
([`tools/demo_server.py`](tools/demo_server.py)) rather than a real Windows machine, because the
recording runs headless in CI-like conditions. Everything you see the client do, it really does.
Reproduce it yourself with `python3 tools/record_demo.py`.

A higher-quality MP4 is at [`docs/assets/demo.mp4`](docs/assets/demo.mp4).
**Real screenshots and GIFs from actual hardware are a very welcome contribution.**

The UI, laid out:

```
┌─────────────────────────────────────────────┐
│ ● live   ⌨        λ CC   ⤢ reset   ⋯  ⚙      │  <- status dot, keyboard, Claude Code
├─────────────────────────────────────────────┤     palette, zoom-reset, hide-controls,
│                                               │     settings
│                                               │
│              < live screen canvas >          │
│         (pinch to zoom, drag to move          │
│          the cursor, two-finger to scroll)    │
│                                               │
├─────────────────────────────────────────────┤
│ [Start] [Explorer] [Chrome] [Term] [Claude]…  │  <- preset strip
├─────────────────────────────────────────────┤
│ [Ctrl+J][Shift+Tab][Esc][Ctrl+C][↑][↓][More]  │  <- quick keys / CC palette
└─────────────────────────────────────────────┘
```

## Architecture

```
 ┌──────────────┐        WebSocket (/ws)        ┌───────────────────┐
 │   Phone       │  <──── binary JPEG frames ───│                   │
 │  (PWA, one    │                               │  Python server    │
 │  HTML file)   │ ──── JSON control msgs ─────> │  (aiohttp)        │
 └──────────────┘                               └─────────┬─────────┘
                                                             │
                                              ┌──────────────┴──────────────┐
                                              │                              │
                                         mss (capture)                 pynput (inject)
                                              │                              │
                                              └───────────► Windows desktop ◄┘
```

| Path                                   | What it is                                                                     | Size                                     |
| -------------------------------------- | ------------------------------------------------------------------------------ | ---------------------------------------- |
| `server/server.py`                     | The entire server: capture, encode, WebSocket, input injection, presets, auth  | 917 lines, 1 file                        |
| `server/requirements.txt`              | `aiohttp>=3.9`, `mss>=9.0`, `Pillow>=10.0`, `pynput>=1.7`                      | 4 deps                                   |
| `web/index.html`                       | The entire phone client: UI, canvas rendering, gesture state machine, keyboard | 1973 lines, ~69 KB                       |
| `web/sw.js`                            | Service worker (PWA offline shell / install support)                           | —                                        |
| `web/manifest.webmanifest`             | PWA manifest (Add to Home Screen metadata)                                     | —                                        |
| `web/icon.svg`                         | App icon                                                                       | —                                        |
| `android/`                             | Kotlin WebView wrapper app (plain `Activity`, no AppCompat/Material)           | `MainActivity.kt` 211 lines, APK ~788 KB |
| [`docs/PROTOCOL.md`](docs/PROTOCOL.md) | Authoritative wire protocol spec — server and client must both match it        | —                                        |
| `start.ps1` / `start.bat`              | Launchers (PowerShell preferred, cmd fallback)                                 | —                                        |
| `tools/`                               | Media generators: the hero animation, the simulated desktop, the demo recorder | 3 scripts                                |
| `docs/`                                | Architecture deep dive, protocol spec, and the README media                    | —                                        |

Total web payload (client + service worker + manifest + icon): **~72 KB**, zero external
frameworks or CDN assets.

## How it works

### 1. Capturing and streaming the screen

Each frame: `mss` grabs the raw framebuffer, Pillow encodes it to JPEG, and the bytes go out as a
**binary** WebSocket frame. Both steps are blocking C-level calls, so they run in a thread-pool
executor via `run_in_executor` — the asyncio event loop is never blocked waiting on a screen grab
or a JPEG encode.

Before encoding, the server computes a `zlib.adler32` checksum of the raw framebuffer inside the
worker thread. If it's identical to the last frame's checksum, nothing is encoded or sent — the
loop just idles a bit longer. This means a static screen (someone reading, not moving the mouse)
costs almost nothing. A `force_encode` flag overrides this when quality/fps/width settings change,
so a settings change is never silently dropped by the diff check.

A newly-connecting client is immediately sent the **last encoded frame** from a cache, so it never
sees a blank canvas while waiting for the next real frame.

→ Read: the capture loop and `last_frame` cache in `server/server.py`.

### 2. Sending input back

The client never sends screen pixels — it sends normalized coordinates `x, y` in `[0, 1]` relative
to the **screen** (not the video stream, not the zoomed viewport). The server maps them with
`px = round(x * screen_w)` (plus a monitor-origin offset for multi-monitor setups). Normalizing
means the client and server never have to agree on a shared notion of stream resolution vs.
screen resolution vs. zoom level — one division and one multiplication, no coordinate-system bugs.

`pynput` performs the actual OS-level mouse/keyboard injection. Presets (see below) are just
scripted sequences of `pynput` calls, serialized behind an `asyncio.Lock` so a double-tap on
"Claude" can't interleave two launches' keystrokes into a garbled command.

→ Read: `run_preset()` and the coordinate mapping in `server/server.py`; the "Coordinate mapping"
section of [`docs/PROTOCOL.md`](docs/PROTOCOL.md).

### 3. The touch gesture state machine

| Gesture                       | Result                                      |
| ----------------------------- | ------------------------------------------- |
| Tap                           | Left click                                  |
| Double-tap                    | Double click                                |
| Long-press, or two-finger tap | Right click                                 |
| One-finger drag               | Mouse drag (down → move → up)               |
| Two-finger drag               | Scroll (at 1x zoom) or pan (when zoomed in) |
| Pinch                         | Zoom                                        |

Pinch-zoom is implemented as a plain CSS `transform` on the `<canvas>` element — no re-rendering,
no coordinate math baked into the zoom. The same `mapPoint()` function that turns a touch into a
normalized `x, y` reads the canvas's _actual_ on-screen box via `getBoundingClientRect()`, so taps
stay pixel-accurate at any zoom level for free.

→ Read: the touch handlers and `mapPoint()` in `web/index.html`.

### 4. Making a phone keyboard usable

Two real problems, two real fixes:

- **Android's IME reports `keyCode 229`** ("unidentified") for composed characters, so a plain
  `keydown` listener cannot reliably capture typed text. The client keeps a hidden `<input>`
  pre-loaded with a zero-width-space (`U+200B`) sentinel, and diffs its `value` on every `input`
  event to recover the actual typed characters (and backspaces), independent of what `keydown`
  reports.
- **Phone soft keyboards cannot produce Ctrl/Shift/chord combinations.** That's what the
  Claude Code shortcut palette is for: on-screen buttons that send `key`/`combo` messages for
  Ctrl+J (newline), Shift+Tab (cycle mode), Esc, Ctrl+C, Ctrl+L, history up/down, Ctrl+R, plus a
  "More" row. Chords are serialized through a queue so rapid taps can't interleave.

→ Read: the hidden-input diffing logic and the shortcut palette handlers in `web/index.html`.

### 5. Keeping it robust

- A **per-connection `asyncio.Lock`** wraps every WebSocket send, so the broadcast task and the
  per-connection message handler can never interleave writes and corrupt a frame mid-send.
- The **capture task has a supervisor**: a done-callback restarts the capture loop if it ever
  dies, and the loop body catches per-frame exceptions so one bad frame (sleep/resume, a
  resolution change) can't permanently kill the stream.
- The server is **idle when no authenticated client is connected** — no capture, no encoding, no
  wasted CPU/battery.
- Runtime-mutable server state lives on a plain `State` object, not on the aiohttp
  `Application` mapping — mutating `app[key]` after startup is deprecated in aiohttp 3.14.

→ Read: the capture supervisor and the `State` class in `server/server.py`.

## Documentation

| Document                                     | What's in it                                                                                      |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | The deep dive: frame pipeline, input pipeline, concurrency model, reliability, security internals |
| [docs/PROTOCOL.md](docs/PROTOCOL.md)         | The authoritative wire protocol — every message type and field                                    |
| [CONTRIBUTING.md](CONTRIBUTING.md)           | Dev setup, the "stay small" rule, and good first issues                                           |
| [CHANGELOG.md](CHANGELOG.md)                 | Release history                                                                                   |
| [android/README.md](android/README.md)       | Building the Android APK from source                                                              |

If you're here to learn, read this README's [How it works](#how-it-works) section first, then
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) with `server/server.py` open beside it.

## Quick start

**Prerequisites:** a Windows laptop with **native Windows Python 3.9+** (`py -3`, installed from
python.org or the Microsoft Store) — **not WSL**, because WSL is headless and cannot drive the
real Windows desktop that `mss`/`pynput` need to touch.

1. Install dependencies and start the server (PowerShell, run from the repo root):

   ```powershell
   .\start.ps1 -Pin 1234
   ```

   This auto-detects your LAN IP (Wi-Fi-first, skipping VPN/virtual adapters), prints a URL to
   open on your phone, and prints a Tailscale URL too if Tailscale is installed.

2. Allow the port through Windows Firewall (one-time):

   ```powershell
   New-NetFirewallRule -DisplayName "pocket-desktop" -Direction Inbound -Protocol TCP -LocalPort 8765 -Action Allow
   ```

3. Sanity-check locally first, on the laptop itself: open `http://127.0.0.1:8765` in a browser.
   If that doesn't load, nothing on the phone will either.

4. On the phone, open the LAN URL that `start.ps1` printed, enter the PIN, and use **Add to Home
   Screen** to install it as a PWA.

No PowerShell? `start.bat` is the cmd equivalent.

## Install the Android app (optional)

The Python server also serves a small native APK, for a slightly more app-like experience than
the PWA.

1. On the phone (connected to the server), open `http://<server-ip>:8765/app.apk`.
2. Allow "install from unknown sources" when prompted.
3. On first launch, enter the server URL (host:port).

To rebuild it from source instead of using the pre-built APK:

```bash
gradle -p android assembleDebug
# then copy the output into the web dir so the server can serve it:
cp android/app/build/outputs/apk/debug/app-debug.apk web/app.apk
```

Built with AGP 8.5.2, Gradle 8.9, Kotlin 1.9.24, compileSdk/targetSdk 34, minSdk 24,
applicationId `com.mla.remote`. This is a debug-signed build, not a Play Store release.

## Configuration

All flags are read by `server/server.py` (see `--help` for the live list):

| Flag         | Default                        | What it does                                           |
| ------------ | ------------------------------ | ------------------------------------------------------ |
| `--host`     | `0.0.0.0`                      | Bind address                                           |
| `--port`     | `8765`                         | Bind port                                              |
| `--pin`      | none (or `ACCESS_PIN` env var) | PIN required before a client can stream                |
| `--quality`  | `70`                           | JPEG quality, 1–95                                     |
| `--fps`      | `15`                           | Target frames per second, 1–30                         |
| `--width`    | `1280`                         | Max stream width in px (downscale only, never upscale) |
| `--monitor`  | `1`                            | `mss` monitor index to capture                         |
| `--chrome`   | `chrome`                       | App name typed to launch Chrome via the Start menu     |
| `--terminal` | `wt`                           | App name typed to launch a terminal via the Start menu |
| `--claude`   | `claude`                       | Command typed inside the terminal to launch Claude     |

Presets implemented server-side (`{"t":"preset","id":"<id>"}`):
`start`, `search`, `file_explorer`, `chrome`, `terminal`, `claude`, `switch`, `task_view`,
`show_desktop`, `close_window`, `copy`, `paste`.

Quality/fps/width can also be changed live from the client's Settings panel, which sends
`{"t":"q", ...}` — see [`docs/PROTOCOL.md`](docs/PROTOCOL.md).

## Using it away from home (Tailscale)

The recommended way to reach your laptop when you're not on the same LAN is
[Tailscale](https://tailscale.com) — a WireGuard mesh VPN between your own devices.

1. Install Tailscale on the Windows laptop and on your phone; sign in to the same account.
2. Start the server as usual (`.\start.ps1 -Pin 1234`) — it will print a `100.x.x.x` Tailscale
   URL alongside the LAN one.
3. On the phone, open the Tailscale URL — it works over cellular data too.

Why this instead of port-forwarding: the laptop gets a **permanent private `100.x` address**
reachable only from your own authenticated devices, over an encrypted mesh, with nothing exposed
to the public internet.

**Do not port-forward port 8765 to the public internet.** This server was not built to be
internet-facing.

## Security

pocket-desktop grants **full control of the machine** to anyone who can reach the port and guess
or steal the PIN. Treat it accordingly.

- **Always run with `--pin`** (or `ACCESS_PIN`).
- The PIN is checked with `hmac.compare_digest` (constant-time comparison).
- Failed attempts are throttled per-IP with a growing delay, and locked out for 30s after 5
  failures.
- The WebSocket enforces a 64 KB max message size, and a cap on how many messages a connection
  may send before authenticating.

What it deliberately does **not** do: there is **no TLS on the LAN path** — traffic is plaintext
HTTP/WS. Use it only on a trusted LAN or over a Tailscale tailnet, never on an untrusted or public
network.

**Threat model, in two sentences:** anyone who can reach the port and pass the PIN check has the
same capabilities as someone sitting at the keyboard, so the PIN and network boundary (LAN /
Tailscale) _are_ the entire security model. There is no user separation, no audit log, and no
attempt to sandbox what an authenticated client can do.

## Troubleshooting

| Symptom                                      | Try                                                                                                                                                                                                                               |
| -------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Phone can't connect                          | Confirm the firewall rule above is in place; confirm you're using the Wi-Fi adapter's IP, not a VPN/virtual adapter's IP; check the phone and laptop are on the same network (guest Wi-Fi often isolates clients from each other) |
| Stream is laggy                              | Lower fps/quality/width in the client's Settings panel                                                                                                                                                                            |
| Blank or wrong screen on a multi-monitor rig | Pass `--monitor <n>` to pick the right display                                                                                                                                                                                    |
| On-screen keyboard won't appear              | Tap the keyboard icon in the top bar to toggle it                                                                                                                                                                                 |
| `python`/`py` not found                      | Install Python 3.9+ from python.org or the Microsoft Store; make sure it's the native Windows install, not a WSL one                                                                                                              |

## Learning path / exercises

1. **[Easy]** Add a new preset button (e.g. "lock screen") end-to-end: server macro, client button, protocol id.
2. **[Easy]** Add a new CLI flag, e.g. `--jpeg-subsample`, and wire it through to the Pillow encode call.
3. **[Medium]** Add a clipboard-sync message type (`{"t":"clipboard","text":"..."}`) in both directions.
4. **[Medium]** Swap JPEG for WebP in the encode step and measure the size/CPU tradeoff at the same quality setting.
5. **[Medium]** Add multi-monitor switching from the client UI instead of a server CLI flag.
6. **[Hard]** Implement tile-based delta encoding (only re-send changed regions) instead of full-frame JPEGs.
7. **[Hard]** Add TLS (`wss://`) support, including how that changes the "screenshots welcome" LAN setup story.
8. **[Hard]** Port the server to macOS/Linux — `mss` and `pynput` are both cross-platform, but every preset (`start`, `file_explorer`, `switch`, `task_view`, `show_desktop`...) is Windows-Start-menu-shaped and would need rewriting per platform.

## Limitations / non-goals

- Windows-first: the server's preset macros are Windows-specific (Start menu, `wt`, Task View).
- No audio.
- No file transfer.
- Full-frame JPEG streaming, not a real video codec — no motion prediction, no delta frames beyond the identical-frame skip.
- Single user / single connection at a time is the assumed use case, not a multi-viewer product.
- LAN or tailnet only — never designed or hardened for the public internet.
- The Android APK is debug-signed, not a Play Store release.

## Contributing

Contributions welcome, especially screenshots/GIFs of the UI in action. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT — see [LICENSE](LICENSE).

## Acknowledgements / provenance

This project was built collaboratively with an AI coding assistant (Claude Code), with every
stage put through adversarial code review rather than accepted on the first pass. That process
caught real bugs — including a showstopper where a Python `@dataclass` with default `eq=True`
silently gets `__hash__` set to `None`, making instances unhashable, so adding a connected client
to a `set()` raised `TypeError` on **every single connection**. It's a good example of why "it
compiles" (or even "it ran once") is not the same thing as "it works" — and why the review pass
matters as much as the code itself.

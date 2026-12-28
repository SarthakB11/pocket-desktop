# pocket-desktop

![pocket-desktop: your desktop, in your pocket](docs/assets/hero.gif)

**Control your Windows laptop from your phone.**

A small Python server on the laptop streams the screen as JPEG over one WebSocket and injects
mouse and keyboard input. The phone side is a single HTML file, installed or opened in the browser,
with no framework, no build step and no cloud service in between. It works on your LAN, or from
anywhere over Tailscale.

[![Python](https://img.shields.io/badge/python-3.9%2B-blue)](server/requirements.txt)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Platform](https://img.shields.io/badge/server-Windows-0078D6)](#quick-start)
[![Client deps](https://img.shields.io/badge/client%20dependencies-zero-brightgreen)](web/index.html)

## Features

- Live screen mirroring with adjustable quality, FPS and width; idle frames are skipped, and the
  server does nothing when no client is connected
- Touch input: tap, double-tap, long-press or two-finger tap for right click, drag, two-finger
  scroll, pinch zoom
- **Rotate** the view for landscape use, with input mapping kept correct
- **Floating dock**: a draggable, translucent control strip that stays out of the way
- **Navigation while zoomed**: minimap, **Fit**, **1:1**, recenter on cursor, edge auto-pan
- **Pan / Click mode** toggle, so dragging either moves the view or drives the mouse
- **Sticky Ctrl / Alt / Shift**, Esc and function keys, for chords a phone keyboard cannot type
- **Connection watchdog**: ping/pong liveness detection with automatic reconnect; it pauses while the
  page is in the background and checks again on resume
- **Masked PIN entry** in the page
- **Keep screen awake** toggle (Screen Wake Lock, where the browser allows it)
- **Text transfer**: send single-line Unicode text from phone to the focused Windows app without pressing Enter; works for long passwords, prompts, or commands that need review before submission
- **Clipboard snapshot**: fetch the current Windows clipboard text to the phone with one explicit tap (opt-in with `--clipboard-read`, requires PIN); read-only, no sync or polling
- **Log tail** (opt-in): view the last lines of a few laptop log files you list at startup with `--log-tail-config`; requires PIN, explicit refresh only, UTF-8 text, 8 KiB per snapshot, no polling (see below)
- **Usage insights** (opt-in): view aggregate successful uses of optional Pocket Desktop tools over the last three months; local-only counters with no content, paths, timestamps, or telemetry
- **Phone notifications** through [ntfy](https://ntfy.sh): see [docs/NOTIFICATIONS.md](docs/NOTIFICATIONS.md)
- **Origin check** on the WebSocket, so other web pages cannot drive your desktop
- Preset buttons for the Start menu, Explorer, Chrome, a terminal, Claude Code, window switching and more
- Optional native Android wrapper (WebView) served by the same server

The web client is one file (`web/index.html`, about 105 KB) with zero dependencies and no external
requests.

## Quick start

You need a Windows laptop with **native Windows Python 3.9+** (not WSL, which cannot drive the real
desktop) and a phone on the same network, or both on the same Tailscale account.

1. On the laptop, from the repo root in PowerShell:

   ```powershell
   .\start.ps1 -Pin 1234
   ```

   It installs the dependencies, then prints the addresses to try: your LAN IP, the computer name,
   and a Tailscale `100.x` address if it finds a Tailscale adapter. (That printing is done by
   `start.ps1`; `server/server.py` itself prints no URL.) `start.bat` is the cmd equivalent.

2. Allow the port through Windows Firewall, once:

   ```powershell
   New-NetFirewallRule -DisplayName "pocket-desktop" -Direction Inbound -Protocol TCP -LocalPort 8765 -Action Allow
   ```

3. Check it on the laptop first: open `http://127.0.0.1:8765`. If that fails, the phone will too.

4. On the phone, open one of the printed URLs and enter the PIN.

### Log tail

Create a JSON file outside `web/` that lists up to 8 existing log files by absolute path:

```json
{"version": 1, "logs": [{"id": "solver", "label": "Solver", "path": "C:\\work\\run.log"}]}
```

Start with `--pin <code> --log-tail-config <that file>`. A PIN is mandatory. The phone only sees the
IDs and labels and taps Refresh for a snapshot of up to 200 lines (64 KiB scanned, 8 KiB returned).
Only the phone that asked receives it, and the text clears after 60 seconds or when the panel
closes. Limits: UTF-8 text only (binary files are refused), files must exist at startup, no
symlinks or network paths, and the file is a best-effort snapshot, not a live stream. Logs can
contain secrets, so list only files you are happy to read on the phone.

### Usage insights

Start with `--pin <code> --usage-insights <absolute local file path>`. This explicitly enables a
small local file containing only seven aggregate integer counters in the current calendar month and
the two preceding months. The authenticated Settings card shows only their three-month totals and a
coarse coverage label. It has a manual Refresh and a confirmed Clear usage history action.

The counters increment only after a successful `prev_window`, text send, clipboard snapshot, file
pull, log snapshot, or event-rule arm/disarm action. The file never stores screen data, typed text,
clipboard/log/file content, names, paths, event-rule details, hosts, timestamps, session data, or
any other machine activity. It is limited to 4 KiB, kept outside `web/`, written atomically at most
once per minute and on graceful shutdown, and is never served, logged, uploaded, or sent over the
network. Delete the configured local file manually if recovery is needed.

### Remote access with Tailscale

Install [Tailscale](https://tailscale.com) on the laptop and the phone, sign in to the same account,
and open `http://<laptop-100.x-address>:8765` on the phone. It works over mobile data and nothing is
exposed to the public internet.

If you use a MagicDNS name (such as `laptop.tailnet.ts.net`) instead of an IP, the server must be
told about it or it will reject the connection:

```powershell
python server\server.py --pin 1234 --allow-host laptop.tailnet.ts.net
```

`--allow-host` can be repeated, or set `ALLOW_HOSTS` to a comma-separated list. IP addresses,
`localhost` and the laptop's own computer name are always accepted.

## Configuration

Flags for `server/server.py` (`--help` lists them live). `start.ps1` exposes the first ten as
parameters; for `--ntfy`, `--notify-click` and `--allow-host`, run `server.py` directly.

| Flag             | Default                        | What it does                                                    |
| ---------------- | ------------------------------ | --------------------------------------------------------------- |
| `--host`         | `0.0.0.0`                      | Bind address                                                    |
| `--port`         | `8765`                         | Bind port                                                       |
| `--pin`          | none (or `ACCESS_PIN` env var) | PIN required before a client can stream                         |
| `--quality`      | `70`                           | JPEG quality, 1-95                                              |
| `--fps`          | `15`                           | Target frames per second, 1-30                                  |
| `--width`        | `1280`                         | Max stream width in px (downscale only)                         |
| `--monitor`      | `1`                            | `mss` monitor index to capture                                  |
| `--chrome`       | `chrome`                       | App name typed to launch Chrome via the Start menu              |
| `--terminal`     | `wt`                           | App name typed to launch a terminal via the Start menu          |
| `--claude`       | `claude`                       | Command typed in the terminal to launch Claude                  |
| `--ntfy`         | none (or `NTFY_URL`)           | ntfy topic URL; enables `POST /notify`. Treat it as a password  |
| `--notify-click` | none (or `NOTIFY_CLICK_URL`)   | URL opened when a notification is tapped                        |
| `--allow-host`   | none (or `ALLOW_HOSTS`)        | Extra host name accepted for `/ws`; repeatable                  |
| `--presets`      | none                           | JSON file with custom presets (see [Custom Presets](#custom-presets)); requires `--pin` |
| `--usage-insights` | none                         | Local-only aggregate usage counter file outside `web/`; requires `--pin` |

Quality, FPS and width can also be changed live from the client's settings panel.

## Notifications

The laptop sends one HTTP POST to ntfy and the free ntfy phone app shows it. No account, no keys.
Any script can trigger it, for example when a build or a Claude Code task finishes. Setup, the
"Claude needs you" hooks, iOS notes and privacy are in [docs/NOTIFICATIONS.md](docs/NOTIFICATIONS.md).

## Custom Presets

Custom presets let you add laptop-specific launchers and text macros to the phone interface without
editing code. They are defined in a JSON file, loaded once at server startup.

**Requirements**: `--presets <path>` and `--pin` must both be set. The file is code-equivalent
configuration, so it must be writable only by the laptop owner.

**Example** (`%LOCALAPPDATA%\pocket-desktop\presets.json`):

```json
{
  "version": 1,
  "presets": [
    {
      "id": "vscode",
      "label": "VS Code",
      "kind": "launch",
      "argv": ["C:\\Program Files\\Microsoft VS Code\\Code.exe"]
    },
    {
      "id": "pr-review",
      "label": "PR review",
      "kind": "text",
      "text": "Please review the latest diff and list any blockers."
    }
  ]
}
```

Then run:

```powershell
python server\server.py --pin 1234 --presets $env:LOCALAPPDATA\pocket-desktop\presets.json
```

**Launch presets** execute a fixed command with `shell=False`. The phone cannot change arguments.
Pocket-desktop secrets (PIN, ntfy URL) are stripped from the child environment.

**Text presets** type a bounded single-line string without pressing Enter. Use them for short prompts
or commands; for longer text, see the roadmap.

**Limits**: 1-20 presets, IDs must not collide with built-ins (`start`, `chrome`, `paste`, etc.),
and labels are 1-40 characters. Changes require a server restart.

**Security note**: The preset file is intentionally code-equivalent. Do not point it at a file a
non-owner can write. The phone receives only IDs and labels, never the command or text.

## Limits of plain HTTP

The server speaks plain HTTP and WebSocket, and the phone opens `http://192.168.x.x:8765` or
`http://100.x.x.x:8765`. Browsers treat that as an insecure context, so:

- **No service worker and no Web Push.** `web/sw.js` only runs on `localhost`. That is why
  notifications go through ntfy and not through the page.
- **"Add to Home Screen" is likely a plain shortcut**, not a full standalone PWA, depending on the
  browser. The Android wrapper app avoids the browser chrome.
- **Keep screen awake may be unavailable in the browser**, because the Wake Lock API also needs a
  secure context. The client then disables the toggle and says so. The Android wrapper keeps the
  screen on itself.

HTTPS on a trusted name would lift these limits. Tailscale can issue a certificate for your
`*.ts.net` name, but the server does not terminate TLS today.

## Android app (optional)

The server also serves a small native wrapper at `http://<server-ip>:8765/app.apk` (allow installs
from unknown sources on the phone, then enter the server URL on first launch). It is a debug-signed
build, not a Play Store release. To rebuild it, see [android/README.md](android/README.md).

## Security

pocket-desktop gives **full control of the machine** to anyone who can reach the port and pass the
PIN. Treat it that way.

- **Always run with `--pin`** (or `ACCESS_PIN`). `start.ps1` warns loudly when you do not.
- The PIN is compared in constant time. Failed attempts are throttled per IP with a growing delay,
  and an IP is locked out for 30 seconds after 5 failures.
- WebSocket messages are capped at 64 KB, and a connection can only send a few messages before it
  authenticates.
- `/ws` rejects browser connections whose `Origin` does not match the `Host`, and rejects host names
  that are not an IP, `localhost`, the computer name or listed with `--allow-host`. This blocks other
  web pages and DNS-rebinding attacks. Clients with no `Origin` header (scripts) are not affected.
- `POST /notify` accepts only local requests from the laptop itself. Do not put it behind a reverse
  proxy or `tailscale serve`.
- The page remembers the PIN in the phone browser's local storage so you do not retype it. Clear site
  data on a lost phone, and change the PIN.
- **There is no TLS.** Traffic, including the PIN, is plaintext. Use a trusted LAN or Tailscale, which
  encrypts the link. **Never port-forward 8765 to the internet.**
- **Clipboard readback is off by default.** Enable it with `--clipboard-read` (requires `--pin`). It
  fetches one snapshot of the Windows clipboard text when you explicitly tap the button. The PIN and
  clipboard content travel unencrypted on plain HTTP. Clipboard text may contain passwords or tokens,
  so use Tailscale or a trusted LAN for sensitive clipboard use.

There is no user separation and no audit log. The PIN and the network boundary are the whole model.

## Troubleshooting

| Symptom                                | Try                                                                                                                              |
| -------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| Phone can't connect                    | Check the firewall rule, use the Wi-Fi adapter's IP (not a VPN's), and make sure guest Wi-Fi is not isolating clients            |
| Page loads but the stream never connects | A host name the server does not know is rejected (HTTP 403, logged as "rejected /ws"). Add it with `--allow-host`            |
| Stream is laggy                        | Lower fps, quality or width in settings                                                                                          |
| Wrong or blank screen                  | Pass `--monitor <n>`                                                                                                             |
| Notification test returns 404          | `--ntfy` (or `NTFY_URL`) is not set                                                                                              |
| `python` / `py` not found              | Install Python 3.9+ natively on Windows, not inside WSL                                                                          |

## Documentation

| Document                                     | What is in it                                                  |
| -------------------------------------------- | -------------------------------------------------------------- |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | How it works: frame and input pipelines, concurrency, security |
| [docs/PROTOCOL.md](docs/PROTOCOL.md)         | The WebSocket protocol, every message and field                |
| [docs/NOTIFICATIONS.md](docs/NOTIFICATIONS.md) | ntfy setup and the `/notify` endpoint                        |
| [docs/ROADMAP.md](docs/ROADMAP.md)           | Audit, UX research and planned work                            |
| [CONTRIBUTING.md](CONTRIBUTING.md)           | Dev setup and contribution guidelines                          |
| [CHANGELOG.md](CHANGELOG.md)                 | Release history                                                |

## Scope

Windows server, one user at a time, no audio, no file transfer, and full-frame JPEG rather than a
video codec. The preset buttons are Windows Start-menu macros. Built for a LAN or a tailnet, not for
the public internet.

## License

MIT, see [LICENSE](LICENSE).

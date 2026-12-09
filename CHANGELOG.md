# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Rotate: one-tap rotation of the remote view, with input mapping kept correct at any zoom.
- Floating, draggable, translucent control dock.
- Navigation while zoomed: minimap, Fit, 1:1 and recenter-on-cursor buttons, edge auto-pan.
- Pan / Click mode toggle for one-finger drags.
- Sticky Ctrl, Alt and Shift, Esc, and F1-F12 keys.
- Masked in-page PIN prompt.
- Keep-screen-awake toggle (Screen Wake Lock; unavailable over plain HTTP, and not needed in the Android wrapper).
- `tools/pd-notify` and `tools/pd-notify.cmd`: run a command and send one generic notification when it finishes, see `docs/NOTIFICATIONS.md`.
- `pd-notify --say TEXT` (and `pd-notify.cmd --say`): send one fixed text of up to 40 bytes from an agent hook, never reading stdin, with a per-text `PD_COOLDOWN` (default 60 s) and exit 1 (never 2) on errors. `docs/NOTIFICATIONS.md` documents Claude Code `Notification`, `Stop` and `StopFailure` hooks.
- Port rules for `--event-rules-config` (B14): a one-shot rule that fires when a TCP listener on a configured local port stops or starts, read from the Windows listener table (no connection, no process id). Sees services forwarded from WSL.
- `--event-rules-config`: operator-defined, one-shot process-exit and window-title-state notification rules (Windows only) that the phone arms or disarms by id, see `docs/PROTOCOL.md`.
- Collapsible soft-key row for agent CLIs (Enter, Esc, Tab, Shift+Tab, Ctrl+C, Up, Down, y, n, Continue), hidden while the phone keyboard is open. The web client grew by about 2.5 KB.
- Lightweight `tests/` suite (stdlib `unittest`, run with `python -m unittest discover -s tests -t .`).
- Phone notifications through ntfy: `POST /notify` on the server, `--ntfy` / `--notify-click` flags, see `docs/NOTIFICATIONS.md`.
- Origin and Host check on `/ws`, with `--allow-host` / `ALLOW_HOSTS` for MagicDNS names.
- `docs/ROADMAP.md`: product audit, touch UX research and planned work.
- **Custom presets (B4)**: `--presets <path>` loads laptop-file-only launchers and text macros at startup. Launch presets execute with `shell=False` and stripped secrets; text presets type bounded single-line strings without Enter. Requires `--pin`. Phone receives only IDs and labels; cannot edit, parameterize or reorder. Dynamic preset strip with accessible status announcements.
- **Text transfer (B7)**: send single-line Unicode text (up to 16 KiB) from phone to the focused Windows app via `SendInput` with `KEYEVENTF_UNICODE`. Never presses Enter. Preserves all accepted characters exactly. Rejects control characters (CR, LF, tab, NUL, C0/C1). One transfer sheet with byte counter, accessible status, and copy fallback for plain HTTP. Available after authentication on Windows with pynput.
- **Clipboard snapshot (B7)**: fetch the current Windows `CF_UNICODETEXT` clipboard once per explicit tap. Opt-in with `--clipboard-read` (requires `--pin`). Read-only (never modifies clipboard). One 60-second timeout, cleared on close/hide/disconnect. Clipboard text may contain passwords; plaintext warning shown. Available only when server started with the flag.

### Changed

- Connection liveness is now ping/pong based and starts only after authentication. It pauses while the page is hidden and re-checks on resume.
- Rotation follows the device's shape instead of the momentary viewport.
- README rewritten for the current product; it states the plain-HTTP limits (no service worker, no Web Push) and that the Tailscale URL is printed by `start.ps1`, not by the server.
- `docs/ARCHITECTURE.md` updated for the code above.
- The web client grew from about 69 KB to about 105 KB (B4 added 2.5 KB, B7 added ~6 KB), still one file with no dependencies.

### Fixed

- `pd-notify.cmd` never notified when the wrapped command was itself a batch file (`npm`, `npx` and other `.cmd` shims) because control did not return to the wrapper. Batch targets are now started with `call`; executables keep the plain path so `%` and `^` in their arguments are unchanged.
- `docs/NOTIFICATIONS.md` suggested a `127.0.0.1` `/notify` hook that cannot reach the server from WSL2 in NAT mode; the hook recipe now uses `pd-notify` with `NTFY_URL`.
- Rotation flip when the on-screen keyboard opened, stale rotate-button state, and wrong layout height in the rotated view.
- Hidden keyboard input now has an accessible name.

## [1.0.0] - 2026-07-27

Initial public release.

### Added

**Streaming**

- Screen capture and streaming to the browser over a single WebSocket (`/ws`), JPEG frames as binary frames, JSON control messages as text frames.
- Frame differencing (adler32 checksum) so identical frames are not re-encoded or re-sent.
- Adjustable stream quality, FPS, and width at runtime via the `q` message, with live settings echoed back in `info`.
- Last-frame cache so a newly connected client sees the current screen immediately instead of a blank canvas.

**Input**

- Touch input mapping: normalized `x,y` coordinates translated to real screen pixels, with multi-monitor origin offsets.
- Full gesture set: tap (click), double-tap (double click), long-press / two-finger tap (right click), one-finger drag (mouse drag), two-finger drag (scroll or pan when zoomed), pinch (zoom).
- Pinch-zoom implemented as a CSS transform on the canvas, keeping tap coordinates pixel-accurate at any zoom level.
- On-screen keyboard with IME-safe text capture (handles Android's keyCode 229 composing behavior via a zero-width-space sentinel and input diffing).
- Claude Code shortcut palette: dedicated buttons for Ctrl+J, Shift+Tab, Esc, Ctrl+C, Ctrl+L, history up/down, Ctrl+R, and a "More" row of additional chords, for phone keyboards that can't produce modifier combinations.
- Preset app-launch buttons: `start`, `search`, `file_explorer`, `chrome`, `terminal`, `claude`, `switch`, `task_view`, `show_desktop`, `close_window`, `copy`, `paste`, with configurable target app names.

**Client**

- Single-file PWA web client (`web/index.html`), installable, zero external frameworks or assets.
- Landscape / immersive layout with pinch-zoom support.
- Android WebView wrapper app for a native app-like experience, served by the same server at `/app.apk`.

**Security**

- PIN-based authentication with constant-time comparison (`hmac.compare_digest`).
- Per-IP brute-force throttling: growing delay on repeated failures and a 30-second lockout after 5 failed attempts.
- Tailscale remote-access support as the recommended path for controlling a machine off the local network.

### Documentation

- Hero explainer animation and a recorded demo of the client UI in the README.

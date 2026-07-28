# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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

### Notes

This project was built collaboratively with an AI assistant (Claude Code), with every stage put through adversarial code review. Those reviews caught real bugs, including a showstopper: a Python `@dataclass` with default `eq=True` has `__hash__` set to `None`, making instances unhashable, so adding a connected client to a `set()` raised `TypeError` on every single connection. It compiled. It did not work.

### Documentation

- Hero explainer animation and a recorded demo of the client UI in the README.

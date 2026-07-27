# Contributing to pocket-desktop

Thanks for considering a contribution. pocket-desktop is a small, educational remote-desktop
system — a Python server that captures a Windows screen and injects input, and a single-file
PWA client that displays it and drives it from a phone. This document explains how to work on it
and what kind of changes fit the project.

## The goal: stay small and readable

This project exists to be read, not just used. The server is one 917-line Python file with four
dependencies. The web client is one self-contained HTML file with no framework and no build step.
That's deliberate.

**A PR that adds a framework, a bundler, a transpiler, or any build step to the web client will
likely be declined.** Same goes for splitting the server into a package with a dozen modules, or
adding an ORM, a config-file format, or a dependency to solve a problem four lines of stdlib can
solve. The constraint is the point: someone should be able to open `server/server.py` or
`web/index.html`, read it top to bottom, and understand the entire system. Optimize for that over
"correct" software-engineering structure.

Small, focused PRs that fit within the existing style are very welcome.

## Setting up a dev environment

**Server** — the server drives the real Windows desktop via `mss` (screen capture) and `pynput`
(input injection). It must run on **native Windows Python**, not WSL — WSL has no access to the
physical display or input devices, so it's effectively headless for this purpose.

```powershell
py -3 -m venv .venv
.venv\Scripts\activate
pip install -r server/requirements.txt
py -3 server/server.py --pin 1234
```

Or just use the launcher: `start.ps1` (preferred — it also detects your LAN IP and prints ready-to-use
URLs) or `start.bat` as a cmd fallback.

**Web client** — there's nothing to install or build. `web/index.html` is a plain file; edit it and
reload the page in your browser. `web/sw.js`, `web/manifest.webmanifest`, and `web/icon.svg` are
also plain files served as-is.

**Android app** — the wrapper app is a thin WebView around the same client. You need JDK 17+ and
the Android SDK (compileSdk/targetSdk 34, minSdk 24). Build it with:

```
gradle -p android assembleDebug
```

This produces `android/app/build/outputs/apk/debug/app-debug.apk`. Copy that file to `web/app.apk`
so the server serves it at `GET /app.apk` (this is why `web/app.apk` is the one `.apk` file kept
in version control — see `.gitignore`).

## Testing changes manually

There's no automated test suite; changes are verified by hand:

1. Start the server locally and open `http://127.0.0.1:8765` (or whatever port you passed) in a
   desktop browser first. Confirm the stream connects, input works, and presets fire correctly.
2. Then open the same URL from a phone on the same network (or over Tailscale) and repeat the
   check on a touchscreen — gestures, the on-screen keyboard, and the Claude Code shortcut palette
   all behave differently on touch than with a mouse, so desktop-only testing isn't sufficient.
3. If you touched the Android wrapper, rebuild the APK, reinstall it on a device, and confirm it
   still loads and streams.

## The protocol contract

`docs/PROTOCOL.md` is the authoritative spec for every message sent over the `/ws` WebSocket:
message types, field names, coordinate mapping, and preset ids. **Any change to it must update
`server/server.py` and `web/index.html` in the same PR.** The two sides share no code, so this
document — kept in sync with both implementations — is the only thing that keeps them talking the
same language. If your PR changes what a message means or adds a new one, update the doc as part
of the diff, not as a follow-up.

## Code style

**Server**: standard library plus the four declared dependencies (`aiohttp`, `mss`, `Pillow`,
`pynput`). Don't add a new dependency without discussing it first in an issue — the point of a
917-line single file is that it's auditable at a glance. Comments should explain _why_ a piece of
code exists (e.g. why blocking calls are pushed to an executor, why a lock guards sends), not just
restate what the line does.

**Client**: vanilla JavaScript, one HTML file, no build step, no external assets, no CDN. Same
comment expectation — the touch gesture state machine and the IME text-capture workaround in
particular are non-obvious and should stay explained inline.

## Good first issues

Concrete, scoped things that would genuinely help:

1. **Add real screenshots to the README.** The README currently has no images of the phone client
   or the desktop stream in action — a couple of annotated screenshots would help a lot.
2. **macOS/Linux preset support.** The current presets (`chrome`, `terminal`, `claude`, etc.) shell
   out to Windows-specific key sequences. Adding an macOS/Linux preset table (guarded on `sys.platform`)
   would extend the server beyond Windows-only use.
3. **Clipboard sync.** There's currently no way to move clipboard text between the phone and the
   desktop; a `clipboard` message type (plus the platform calls behind it) would close that gap.
4. **WebP encoding experiment.** The server encodes frames as JPEG via Pillow. Prototyping a WebP
   path and comparing size/quality/CPU cost at the same settings would be a useful, self-contained
   experiment.
5. **A file-transfer message type.** A minimal `{"t":"file", ...}` message (with matching client
   UI) to push a file from phone to desktop, without touching audio or anything else out of scope.

If you want to work on something not listed here, open an issue first and describe it — that's
faster for both of us than a surprise PR that doesn't fit the project's scope.

## Reporting a bug

Please include:

- **Server console output** — the full terminal output from `server.py`, especially any traceback.
- **Phone browser or app** — which browser (and version) you used, or whether you used the Android
  wrapper app, and the OS version.
- **Network setup** — same Wi-Fi, different networks via Tailscale, or something else, and whether
  a PIN was configured.

The more of that you can paste, the faster a bug gets found.

## Code of conduct

Be respectful. That's the whole policy.

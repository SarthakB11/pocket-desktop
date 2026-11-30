# Contributing to pocket-desktop

pocket-desktop lets you control a Windows laptop from your phone: a small Python server streams the
screen and injects input, and a single-file web client runs on the phone. Contributions are welcome
as long as they keep it lightweight.

## What fits

- The web client stays one file (`web/index.html`) with zero dependencies, no build step and no
  external requests.
- The server stays a single Python file with a short dependency list (`aiohttp`, `mss`, `Pillow`,
  `pynput`). Do not add a dependency for something the standard library does in a few lines.
- No frameworks, bundlers, accounts, relays or cloud services. See "Explicitly not recommended" in
  [docs/ROADMAP.md](docs/ROADMAP.md) for what has already been ruled out.
- Keep the idle cost near zero: the server does nothing with no client connected.

Small, focused PRs are easiest to review. For anything larger, open an issue first.

## Development setup

The server drives the real desktop, so run it on native Windows Python (not WSL):

```powershell
py -3 -m venv .venv
.venv\Scripts\activate
pip install -r server/requirements.txt
py -3 server/server.py --pin 1234
```

`start.ps1` (or `start.bat`) does the same and prints ready-to-use URLs. For UI-only work on any
OS, `tools/demo_server.py` serves the client with a synthetic screen.

The client needs no install: edit `web/index.html` and reload. The optional Android wrapper needs
JDK 17+ and the Android SDK; build it with `gradle -p android assembleDebug`.

## Testing

A small automated suite covers the server, the notify wrappers and the client's structure (no browser).
Run it from the repo root:

```
python -m unittest discover -s tests -t .
```

It cannot prove touch, keyboard, rotation or Windows behavior, so also check changes by hand:

1. Open the client in a desktop browser: stream connects, input works, presets fire.
2. Repeat on a real phone (same Wi-Fi or Tailscale). Touch gestures, the soft keyboard and rotation
   behave differently from a mouse, so desktop-only testing is not enough.
3. If you touched the Android wrapper, rebuild, reinstall and confirm it still streams.

## Protocol

[docs/PROTOCOL.md](docs/PROTOCOL.md) is the spec for every `/ws` message. The server and client
share no code, so any message change must update `server/server.py`, `web/index.html` and the
protocol doc in the same PR.

## Style

Comment the why, not the what. The touch gesture state machine and the soft-keyboard text capture
are non-obvious and should stay explained inline. Write plain commit messages and keep commits small.

## Bug reports

Include the server console output (with any traceback), the phone browser and OS version, and the
network setup (same Wi-Fi or Tailscale, PIN on or off).

## Conduct

Be respectful.

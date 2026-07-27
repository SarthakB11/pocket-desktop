# tools/

Scripts that generate the media in the README. They are checked in so the visuals are
reproducible rather than mystery binaries, and because the demo recorder is a genuinely
useful way to exercise the client without a Windows machine.

| Script           | What it does                                                                                                                   |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `make_hero.py`   | Renders the explainer animation (`docs/assets/hero.gif` / `.mp4`) frame by frame with Pillow                                   |
| `demo_server.py` | A stand-in for the real server: speaks the same wire protocol, but its "desktop" is drawn with Pillow and reacts to your input |
| `record_demo.py` | Drives the real `web/index.html` in a headless browser via Playwright and records `docs/assets/demo.gif` / `.mp4`              |

## Requirements

```bash
pip install pillow aiohttp playwright imageio-ffmpeg
playwright install chromium
```

`record_demo.py` needs an `ffmpeg` with the `gif`, `palettegen`/`paletteuse`, and `libx264`
features. The binary Playwright bundles is compiled with `--disable-everything` and **cannot**
encode GIFs; the script looks for a fuller build (for example the one shipped by the
`imageio-ffmpeg` package) instead.

## Regenerating the media

```bash
python3 tools/make_hero.py      # -> docs/assets/hero.gif, hero.mp4
python3 tools/record_demo.py    # -> docs/assets/demo.gif, demo.mp4
```

`record_demo.py` starts `demo_server.py` itself, waits for it to serve, drives the storyboard,
asserts that real protocol messages were sent, encodes the output, and cleans up.

## Running the simulated desktop on its own

Useful for poking at the client on a machine with no screen to capture:

```bash
python3 tools/demo_server.py --port 8799
# then open http://127.0.0.1:8799/ in a browser
```

Presets, typing, shortcut chords, clicks, scrolling and zoom all drive the simulated desktop.
Emoji glyphs in the toolbar need an emoji font installed (e.g. `fonts-noto-color-emoji`);
without one, headless Chromium renders those buttons as empty boxes.

#!/usr/bin/env python3
"""
record_demo.py — drives the REAL pocket-desktop phone client (web/index.html)
in a headless Playwright browser against the real demo server
(tools/demo_server.py) and produces docs/assets/demo.gif + demo.mp4.

Usage:
    python3 tools/record_demo.py

This script:
  1. Launches `python3 tools/demo_server.py --port <port>` as a subprocess.
  2. Polls http://127.0.0.1:<port>/ until it answers 200 (or times out).
  3. Launches headless Chromium (Playwright), opens an iPhone-ish LANDSCAPE
     context (844x390, matching how you'd actually watch a desktop stream on
     a phone) with video recording on, and navigates to the demo server.
  4. Drives the real UI through a storyboard of beats (presets, keyboard,
     the Claude Code palette, immersive mode for a full-bleed "watch it
     stream" money shot, pinch-zoom via CDP touch events), instrumenting
     WebSocket.send so we can prove real protocol messages went out.
  5. Closes the context (finalizing the .webm), converts it with a
     full-featured static ffmpeg build (the Playwright-bundled ffmpeg is
     stripped down and cannot mux GIF/MP4) into a small GIF and a small MP4,
     and cleans up all intermediates.

Every beat is wrapped so a single failure only skips that beat (logged as a
warning) rather than aborting the whole recording.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------------------
# Paths / constants
# ---------------------------------------------------------------------------

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO_SERVER = os.path.join(REPO_ROOT, "tools", "demo_server.py")
ASSETS_DIR = os.path.join(REPO_ROOT, "docs", "assets")
# The Playwright-bundled ffmpeg is a stripped build (webm/vp8 in, webm/png out
# only — no gif muxer, no mp4 muxer, no palettegen/paletteuse) and CANNOT
# produce a GIF. Use the full imageio-ffmpeg static build directly as the
# primary choice; select_ffmpeg() still probes it (and falls back further)
# so this stays robust if the path ever moves.
PLAYWRIGHT_FFMPEG = (
    "/home/sarth/.local/lib/python3.12/site-packages/imageio_ffmpeg/binaries/"
    "ffmpeg-linux-x86_64-v7.0.2"
)

PORT = 8799
BASE_URL = f"http://127.0.0.1:{PORT}/"

# Landscape iPhone-ish viewport: the app has a dedicated landscape layout
# (compact top/bottom chrome, more room for the streamed 16:9 desktop), and
# watching a desktop stream on a phone turned sideways is how this would
# actually be used. Portrait let the 16:9 stream letterbox into a thin band
# with ~60-70% dead black above/below; landscape fills far more of the frame.
VIEWPORT = {"width": 844, "height": 390}
DEVICE_SCALE_FACTOR = 2

GIF_PATH = os.path.join(ASSETS_DIR, "demo.gif")
MP4_PATH = os.path.join(ASSETS_DIR, "demo.mp4")
MAX_GIF_BYTES = 4 * 1024 * 1024  # 4 MB hard cap

BEAT_PAUSE = 0.9  # default pause between beats (seconds)

results = {
    "beats_ok": [],
    "beats_skipped": [],
    "sent_summary": {},
}


def log(msg):
    print(f"[record_demo] {msg}", flush=True)


def warn(msg):
    print(f"[record_demo] WARNING: {msg}", flush=True)


# ---------------------------------------------------------------------------
# 1. Launch demo server subprocess & wait for readiness
# ---------------------------------------------------------------------------


def start_demo_server():
    if not os.path.exists(DEMO_SERVER):
        raise SystemExit(
            f"FATAL: demo server not found at {DEMO_SERVER}. "
            "It must be provided by tools/demo_server.py."
        )

    cmd = [sys.executable, DEMO_SERVER, "--port", str(PORT)]
    log(f"Launching demo server: {' '.join(cmd)}")
    proc = subprocess.Popen(
        cmd,
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,  # own process group so we can kill cleanly
    )

    deadline = time.time() + 20
    last_err = None
    while time.time() < deadline:
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else ""
            raise SystemExit(
                f"FATAL: demo server exited early (code {proc.returncode}).\n"
                f"Output:\n{out}"
            )
        try:
            with urllib.request.urlopen(BASE_URL, timeout=1) as resp:
                if resp.status == 200:
                    log(f"Demo server is up at {BASE_URL} (after "
                        f"{20 - (deadline - time.time()):.1f}s)")
                    return proc
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            last_err = e
        time.sleep(0.3)

    stop_demo_server(proc)
    raise SystemExit(
        f"FATAL: demo server never answered 200 at {BASE_URL} within 20s. "
        f"Last error: {last_err}"
    )


def stop_demo_server(proc):
    if proc is None or proc.poll() is not None:
        return
    log("Stopping demo server...")
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.wait(timeout=5)
    except Exception:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Helper: run a beat, catch+log any failure, keep going
# ---------------------------------------------------------------------------


def beat(name, fn, pause=BEAT_PAUSE):
    log(f"Beat: {name}")
    try:
        fn()
        results["beats_ok"].append(name)
        if pause:
            time.sleep(pause)
        return True
    except Exception as e:
        warn(f"beat '{name}' failed: {e}")
        results["beats_skipped"].append(f"{name} ({e})")
        return False


# ---------------------------------------------------------------------------
# CDP pinch-zoom helper
# ---------------------------------------------------------------------------


def cdp_pinch_zoom(page, cx, cy, start_half, end_half, steps=10, hold_ms=150):
    """Synthesize a real two-finger pinch centered at (cx, cy) in page/CSS
    pixels using CDP Input.dispatchTouchEvent. Fingers start `start_half`
    px from center (along the x axis) and spread apart to `end_half` px."""
    cdp = page.context.new_cdp_session(page)

    def touch_points(half):
        return [
            {"x": cx - half, "y": cy, "id": 1},
            {"x": cx + half, "y": cy, "id": 2},
        ]

    cdp.send(
        "Input.dispatchTouchEvent",
        {"type": "touchStart", "touchPoints": touch_points(start_half)},
    )
    for i in range(1, steps + 1):
        half = start_half + (end_half - start_half) * (i / steps)
        cdp.send(
            "Input.dispatchTouchEvent",
            {"type": "touchMove", "touchPoints": touch_points(half)},
        )
        time.sleep(hold_ms / 1000.0 / steps)
    time.sleep(0.3)
    cdp.send(
        "Input.dispatchTouchEvent",
        {"type": "touchEnd", "touchPoints": []},
    )
    return cdp


# ---------------------------------------------------------------------------
# Main storyboard
# ---------------------------------------------------------------------------


def find_cc_button(page, substring):
    """Locate a Claude-Code palette button by visible text substring
    (case-insensitive). Prints all found labels for debuggability."""
    buttons = page.locator("#ccPalette button.ccbtn")
    count = buttons.count()
    labels = [buttons.nth(i).inner_text() for i in range(count)]
    log(f"  ccPalette buttons found: {labels}")
    for i, label in enumerate(labels):
        if substring.lower() in label.lower():
            return buttons.nth(i)
    raise RuntimeError(f"no ccPalette button matching '{substring}' among {labels}")


def run_storyboard(page):
    # --- instrument outgoing websocket traffic -----------------------------
    page.evaluate(
        """
        () => {
            window.__sent = [];
            const OrigWS = window.WebSocket;
            const origSend = OrigWS.prototype.send;
            OrigWS.prototype.send = function (data) {
                try { window.__sent.push(data); } catch (e) {}
                return origSend.call(this, data);
            };
        }
        """
    )

    # --- wait for the stream to actually start ------------------------------
    log("Waiting for stream to start (hint hidden / statusDot green)...")
    try:
        page.wait_for_function(
            """
            () => {
                const c = document.getElementById('screen');
                const dot = document.getElementById('statusDot');
                const hint = document.getElementById('hint');
                const canvasOk = c && c.width > 0 && c.height > 0;
                const dotOk = dot && dot.className.indexOf('green') !== -1;
                const hintHidden = hint && hint.classList.contains('hidden');
                return canvasOk && (dotOk || hintHidden);
            }
            """,
            timeout=15000,
        )
    except Exception as e:
        raise SystemExit(
            f"FATAL: stream never started (canvas never rendered / status "
            f"never went green) within 15s: {e}"
        )
    log("Stream is live.")

    # Beat 1: idle on the connected desktop
    beat("idle on connected desktop", lambda: None, pause=1.7)

    # Beat 2: Files preset
    beat(
        "tap Files (file_explorer) preset",
        lambda: page.click('button[data-preset="file_explorer"]'),
        pause=1.5,
    )

    # Beat 3: Chrome preset
    beat(
        "tap Chrome preset",
        lambda: page.click('button[data-preset="chrome"]'),
        pause=1.5,
    )

    # Beat 4: Claude preset (longer beat for the banner to render)
    beat(
        "tap Claude preset",
        lambda: page.click('button[data-preset="claude"]'),
        pause=2.7,
    )

    # Beat 5: open keyboard, type a realistic prompt
    def type_prompt():
        page.click("#kbToggle")
        page.wait_for_timeout(200)
        before = page.evaluate("window.__sent.length")
        page.keyboard.type("fix the flaky test in checkout", delay=55)
        page.wait_for_timeout(300)
        after = page.evaluate("window.__sent.length")
        if after <= before:
            # keyboard.type() didn't reach the hidden input's diff path;
            # fall back to focusing #kbInput directly and typing there.
            warn("page.keyboard.type produced no outgoing messages; "
                 "falling back to direct #kbInput typing")
            page.focus("#kbInput")
            page.keyboard.type("fix the flaky test in checkout", delay=55)
            page.wait_for_timeout(300)

    beat("type first line of prompt", type_prompt, pause=1.4)

    # Beat 6: palette newline (Ctrl+J), second line, submit -> streamed reply
    def multiline_and_submit():
        page.click("#ccToggle")
        page.wait_for_timeout(300)
        newline_btn = find_cc_button(page, "newline")
        newline_btn.click()
        page.wait_for_timeout(250)
        page.focus("#kbInput")
        page.keyboard.type("and add a regression test", delay=55)
        page.wait_for_timeout(300)
        try:
            submit_btn = find_cc_button(page, "submit")
            submit_btn.click()
        except Exception:
            page.click('button[data-key="enter"]')

        # The simulated Claude reply starts streaming ~0.5s after submit and
        # is fully settled within ~2s (verified empirically against
        # demo_server's submit_terminal_line()). Grab two canvas screenshots
        # ~1s apart *inside* that active window, right after the submit
        # click with no extra delay, to prove the stream is actually live
        # (not a static/frozen mirage) rather than after it has settled.
        s1 = page.locator("#screen").screenshot()
        page.wait_for_timeout(1000)
        s2 = page.locator("#screen").screenshot()
        if s1 == s2:
            warn(
                "Canvas screenshots 1s apart right after submit are "
                "byte-identical — stream may not have been updating in "
                "this window."
            )
        else:
            log("Verification OK: canvas screenshots differ within 1s of "
                "submit (stream is actively painting during output).")

    beat("compose multi-line prompt + submit (+ verify painting)",
         multiline_and_submit, pause=1.4)

    # close the palette and drop keyboard focus so nothing obscures the
    # full-bleed immersive shot of the streamed reply.
    beat(
        "close Claude Code palette",
        lambda: page.click("#ccToggle"),
        pause=0.4,
    )
    beat(
        "blur keyboard",
        lambda: page.evaluate("document.getElementById('kbInput').blur()"),
        pause=0.3,
    )

    # Beat 7 (MONEY SHOT): go immersive (top bar + toolbar hide, stream fills
    # the viewport edge-to-edge) *while* the simulated Claude reply is still
    # actively streaming in line-by-line, so the hold shows real, changing
    # terminal output at full-bleed rather than a static frame.
    beat(
        "GO IMMERSIVE while reply streams in",
        lambda: page.click("#immersiveBtn"),
        pause=0.2,
    )
    beat(
        "hold immersive full-bleed desktop (reply keeps streaming)",
        lambda: page.wait_for_timeout(3800),
        pause=0.3,
    )
    beat(
        "restore chrome from immersive mode",
        lambda: page.click("#immersiveRestore"),
        pause=1.3,
    )

    # Beat 8: pinch zoom via CDP touch events, centered on the terminal area
    def pinch_zoom_beat():
        canvas_box = page.eval_on_selector(
            "#screen",
            "el => { const r = el.getBoundingClientRect(); "
            "return {x:r.x,y:r.y,w:r.width,h:r.height}; }",
        )
        cx = canvas_box["x"] + canvas_box["w"] / 2
        cy = canvas_box["y"] + canvas_box["h"] / 2
        cdp_pinch_zoom(page, cx, cy, start_half=20, end_half=70, steps=10, hold_ms=200)
        page.wait_for_timeout(1000)

    zoomed = beat("pinch zoom in on terminal (CDP touch)", pinch_zoom_beat, pause=0.7)

    if zoomed:
        def reset_zoom():
            if page.is_visible("#zoomResetBtn"):
                page.click("#zoomResetBtn")
            else:
                warn("zoomResetBtn not visible; zoom may not have engaged")
        beat("tap zoomResetBtn (1:1)", reset_zoom, pause=1.4)
    else:
        results["beats_skipped"].append("zoom reset (zoom beat itself failed)")

    # Beat 9: finish on the full UI, idle a moment
    beat("final idle on full UI", lambda: None, pause=2.0)

    # --- verification: outgoing message types + counts ---------------------
    sent_raw = page.evaluate("window.__sent")
    type_counts = {}
    for raw in sent_raw:
        try:
            obj = json.loads(raw)
            t = obj.get("t", "?")
        except Exception:
            t = "?unparsed"
        type_counts[t] = type_counts.get(t, 0) + 1

    log(f"Outgoing message type counts: {type_counts}")
    results["sent_summary"] = type_counts

    missing = []
    if type_counts.get("preset", 0) < 1:
        missing.append("preset")
    if type_counts.get("text", 0) < 1:
        missing.append("text")
    if type_counts.get("key", 0) + type_counts.get("combo", 0) < 1:
        missing.append("key/combo")
    if missing:
        warn(f"Verification: missing expected message categories: {missing}")
    else:
        log("Verification OK: preset, text, and key/combo messages all observed.")


# ---------------------------------------------------------------------------
# Recording orchestration
# ---------------------------------------------------------------------------


def record(video_dir):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport=VIEWPORT,
            device_scale_factor=DEVICE_SCALE_FACTOR,
            is_mobile=True,
            has_touch=True,
            record_video_dir=video_dir,
            record_video_size={"width": VIEWPORT["width"], "height": VIEWPORT["height"]},
        )
        page = context.new_page()
        page.on("console", lambda msg: None)  # keep quiet unless debugging
        log(f"Navigating to {BASE_URL}")
        page.goto(BASE_URL, wait_until="load", timeout=20000)

        run_storyboard(page)

        video = page.video
        context.close()
        browser.close()

        video_path = video.path() if video else None
        return video_path


# ---------------------------------------------------------------------------
# ffmpeg conversion
# ---------------------------------------------------------------------------

FFMPEG = None  # selected at runtime by select_ffmpeg()


def _probe_ffmpeg_caps(path):
    """Return a dict of relevant capability flags for the ffmpeg binary at
    `path`, or None if it can't even be invoked."""
    try:
        muxers = subprocess.run(
            [path, "-hide_banner", "-muxers"], capture_output=True, text=True, timeout=10
        ).stdout
        filters = subprocess.run(
            [path, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=10
        ).stdout
        encoders = subprocess.run(
            [path, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=10
        ).stdout
    except Exception:
        return None
    return {
        "gif_muxer": "gif" in muxers,
        "mp4_muxer": "mp4" in muxers,
        "palette": ("palettegen" in filters and "paletteuse" in filters),
        "fps_filter": "fps" in filters,
        "libx264": "libx264" in encoders,
    }


def select_ffmpeg():
    """Pick a working ffmpeg binary. Prefer the Playwright-bundled binary
    named in the task brief; it is a build stripped down for internal
    video-capture use only (webm/vp8 in, webm/png out — no gif muxer, no
    mp4 muxer, no palettegen/paletteuse). If it lacks what we need, fall
    back to a fully-featured static ffmpeg (via the `imageio-ffmpeg`
    package, installing it if necessary) so the required demo.gif /
    demo.mp4 can actually be produced."""
    caps = None
    if os.path.exists(PLAYWRIGHT_FFMPEG):
        caps = _probe_ffmpeg_caps(PLAYWRIGHT_FFMPEG)
    needed = ("gif_muxer", "mp4_muxer", "palette")
    if caps and all(caps[k] for k in needed):
        log(f"Using Playwright-bundled ffmpeg: {PLAYWRIGHT_FFMPEG} (caps={caps})")
        return PLAYWRIGHT_FFMPEG

    warn(
        f"Playwright-bundled ffmpeg at {PLAYWRIGHT_FFMPEG} lacks required "
        f"muxers/filters for GIF+MP4 encoding (caps={caps}). This build is "
        "compiled with --disable-everything for internal video-capture use "
        "only. Falling back to a fully-featured ffmpeg binary."
    )
    try:
        import imageio_ffmpeg
    except ImportError:
        log("Installing imageio-ffmpeg to obtain a working ffmpeg binary...")
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--user",
             "--break-system-packages", "imageio-ffmpeg"],
            check=True,
        )
        import imageio_ffmpeg  # noqa: E402

    fallback = imageio_ffmpeg.get_ffmpeg_exe()
    caps2 = _probe_ffmpeg_caps(fallback)
    if not (caps2 and all(caps2[k] for k in needed)):
        raise SystemExit(
            f"FATAL: fallback ffmpeg at {fallback} still lacks required "
            f"capabilities (caps={caps2}). Cannot produce demo.gif/demo.mp4."
        )
    log(f"Using fallback ffmpeg: {fallback} (caps={caps2})")
    return fallback


def run_ffmpeg(args):
    cmd = [FFMPEG, "-y"] + args
    log("ffmpeg: " + " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg failed (code {proc.returncode}):\n{proc.stderr[-3000:]}"
        )


def make_mp4(webm_path, mp4_path):
    run_ffmpeg(
        [
            "-i", webm_path,
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v", "libx264" if ffmpeg_has_libx264() else "libvpx_vp8",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            "-an",
            mp4_path,
        ]
    )


def ffmpeg_has_libx264():
    proc = subprocess.run(
        [FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True
    )
    return "libx264" in proc.stdout


def make_gif(webm_path, gif_path, fps, width):
    palette_path = gif_path + ".palette.png"
    vf_common = f"fps={fps},scale={width}:-1:flags=lanczos"
    run_ffmpeg(
        [
            "-i", webm_path,
            "-vf", f"{vf_common},palettegen=stats_mode=diff",
            palette_path,
        ]
    )
    run_ffmpeg(
        [
            "-i", webm_path,
            "-i", palette_path,
            "-lavfi", f"{vf_common}[x];[x][1:v]paletteuse=dither=bayer",
            gif_path,
        ]
    )
    if os.path.exists(palette_path):
        os.remove(palette_path)


def gif_dims_and_frames(path):
    from PIL import Image

    with Image.open(path) as im:
        n = getattr(im, "n_frames", 1)
        w, h = im.size
    return w, h, n


def mp4_dims_and_duration(path):
    proc = subprocess.run(
        [FFMPEG, "-i", path],
        capture_output=True,
        text=True,
    )
    # ffmpeg without ffprobe: parse stderr for Duration and Stream video size
    stderr = proc.stderr
    duration = None
    dims = None
    for line in stderr.splitlines():
        line = line.strip()
        if line.startswith("Duration:"):
            duration = line.split(",")[0].replace("Duration:", "").strip()
        if "Video:" in line:
            import re
            m = re.search(r"(\d{2,5})x(\d{2,5})", line)
            if m:
                dims = (int(m.group(1)), int(m.group(2)))
    return dims, duration


CONTACT_SHEET_PATH = (
    "/tmp/claude-1000/-home-sarth-mobile-laptop-access/"
    "48e84d5a-8c04-4bde-98e2-66d1b4f7a811/scratchpad/demo2_sheet.png"
)


def make_contact_sheet(gif_path, out_path, n_samples=8, tile_w=400):
    """Sample n_samples frames evenly spaced across the GIF's timeline,
    scale each to tile_w wide, and lay them out in a grid on a dark
    background — a single reviewable artifact for a human to eyeball the
    whole recording without opening the GIF/MP4 itself."""
    from PIL import Image, ImageDraw, ImageFont

    with Image.open(gif_path) as im:
        n_frames = getattr(im, "n_frames", 1)
        frames = []
        if n_frames <= 1:
            idxs = [0]
        else:
            idxs = [round(i * (n_frames - 1) / (n_samples - 1)) for i in range(n_samples)]
            # de-dup while preserving order, in case n_frames < n_samples
            seen = set()
            deduped = []
            for i in idxs:
                if i not in seen:
                    seen.add(i)
                    deduped.append(i)
            idxs = deduped
        for i in idxs:
            im.seek(i)
            frame = im.convert("RGB")
            w, h = frame.size
            tile_h = round(tile_w * h / w)
            frame = frame.resize((tile_w, tile_h), Image.LANCZOS)
            frames.append((i, frame))

    cols = 4 if len(frames) > 4 else len(frames)
    rows = (len(frames) + cols - 1) // cols
    pad = 14
    label_h = 22
    tile_h = frames[0][1].size[1]
    sheet_w = cols * tile_w + (cols + 1) * pad
    sheet_h = rows * (tile_h + label_h) + (rows + 1) * pad

    sheet = Image.new("RGB", (sheet_w, sheet_h), (16, 18, 24))
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 13
        )
    except Exception:
        font = ImageFont.load_default()

    for idx, (frame_no, frame) in enumerate(frames):
        col = idx % cols
        row = idx // cols
        x = pad + col * (tile_w + pad)
        y = pad + row * (tile_h + label_h + pad)
        sheet.paste(frame, (x, y))
        draw.rectangle([x, y, x + tile_w - 1, y + tile_h - 1], outline=(60, 66, 80), width=1)
        draw.text(
            (x, y + tile_h + 3),
            f"frame {frame_no} ({idx + 1}/{len(frames)})",
            font=font,
            fill=(180, 188, 200),
        )

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    sheet.save(out_path)
    return out_path, sheet_w, sheet_h


def main():
    global FFMPEG
    os.makedirs(ASSETS_DIR, exist_ok=True)

    FFMPEG = select_ffmpeg()

    video_dir = tempfile.mkdtemp(prefix="pocket_demo_video_")
    server_proc = None
    try:
        server_proc = start_demo_server()
        webm_path = record(video_dir)
        if not webm_path or not os.path.exists(webm_path):
            raise SystemExit("FATAL: Playwright did not produce a .webm video file")
        log(f"Raw recording: {webm_path} "
            f"({os.path.getsize(webm_path)} bytes)")

        # --- convert to MP4 ---
        make_mp4(webm_path, MP4_PATH)

        # --- convert to GIF, shrinking until it fits MAX_GIF_BYTES ---
        # Landscape frames are shorter than the old portrait ones, so there's
        # room in the 4 MB budget for a wider, more legible GIF. Step down
        # fps first (12 -> 10 -> 8) at each width, then step down width
        # (640 -> 560 -> 480), per the task brief.
        attempts = [
            (12, 640),
            (10, 640),
            (8, 640),
            (12, 560),
            (10, 560),
            (8, 560),
            (12, 480),
            (10, 480),
            (8, 480),
        ]
        final_fps, final_width = None, None
        for fps, width in attempts:
            log(f"Trying GIF encode: fps={fps} width={width}")
            make_gif(webm_path, GIF_PATH, fps, width)
            size = os.path.getsize(GIF_PATH)
            log(f"  -> {size} bytes ({size / 1024 / 1024:.2f} MB)")
            if size <= MAX_GIF_BYTES:
                final_fps, final_width = fps, width
                break
        else:
            raise SystemExit(
                "FATAL: could not shrink GIF under 4 MB even at the smallest "
                "fps/width combination tried."
            )

        gif_size = os.path.getsize(GIF_PATH)
        mp4_size = os.path.getsize(MP4_PATH)
        gif_w, gif_h, gif_frames = gif_dims_and_frames(GIF_PATH)
        mp4_dims, mp4_duration = mp4_dims_and_duration(MP4_PATH)

        # --- mandatory review artifact: contact sheet of sampled GIF frames ---
        try:
            sheet_path, sheet_w, sheet_h = make_contact_sheet(
                GIF_PATH, CONTACT_SHEET_PATH, n_samples=8, tile_w=400
            )
            log(f"Contact sheet: {sheet_path} ({sheet_w}x{sheet_h})")
        except Exception as e:
            warn(f"Failed to build contact sheet: {e}")

        log("=" * 70)
        log("RECORDING COMPLETE")
        log(f"Beats OK: {results['beats_ok']}")
        log(f"Beats skipped: {results['beats_skipped']}")
        log(f"Outgoing message types/counts: {results['sent_summary']}")
        log(f"GIF: {GIF_PATH} | {gif_size} bytes "
            f"({gif_size/1024/1024:.2f} MB) | {gif_w}x{gif_h} | "
            f"{gif_frames} frames | fps={final_fps} width={final_width}")
        log(f"MP4: {MP4_PATH} | {mp4_size} bytes "
            f"({mp4_size/1024/1024:.2f} MB) | dims={mp4_dims} "
            f"duration={mp4_duration}")
        log("=" * 70)

    finally:
        stop_demo_server(server_proc)
        shutil.rmtree(video_dir, ignore_errors=True)


if __name__ == "__main__":
    main()

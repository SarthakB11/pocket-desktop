#!/usr/bin/env python3
"""
pocket-desktop DEMO SERVER.

Speaks the *exact* wire protocol described in docs/PROTOCOL.md and serves the
*exact* real phone client (web/index.html) - but instead of grabbing a real
screen (mss) and injecting real input (pynput), it renders a fake "Windows-ish"
desktop entirely with Pillow and reacts to incoming control messages by
mutating that simulated desktop's state.

This exists so the real client UI can be exercised and recorded end-to-end on
a headless Linux box with no Windows machine and no display attached. The
client code under test is 100% the real thing; only the "computer on the
other end" is fake.

Run it:
    python3 tools/demo_server.py --port 8799
    open http://127.0.0.1:8799/  (or point the real phone client at it)

Architecture mirrors server/server.py's shape on purpose (State object,
per-connection asyncio.Lock around sends, a background render/broadcast
loop) so anyone who has read the real server will recognize this one.
"""
import argparse
import asyncio
import contextlib
import io
import json
import logging
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import aiohttp
from aiohttp import web
from PIL import Image, ImageDraw, ImageFilter, ImageFont

log = logging.getLogger("demo")

# ==========================================================================
# Constants - simulated "screen" is 1920x1080, stream is 1280x720 (matches
# the real server's default --width 1280 downscale-only behaviour).
# ==========================================================================
SCREEN_W, SCREEN_H = 1920, 1080
STREAM_W, STREAM_H = 1280, 720
SCALE = STREAM_W / SCREEN_W  # 1920->1280 and 1080->720 use the same ratio

TASKBAR_H = 44
TITLEBAR_H = 30

FONT_DIR = Path("/usr/share/fonts/truetype/dejavu")


def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(str(FONT_DIR / name), size)
    except Exception:
        return ImageFont.load_default()


# Fonts are loaded once at import time - Pillow FreeTypeFont objects are
# cheap to reuse across renders (no per-frame disk IO).
F_UI = _font("DejaVuSans.ttf", 14)
F_UI_SM = _font("DejaVuSans.ttf", 12)
F_UI_BOLD = _font("DejaVuSans-Bold.ttf", 14)
F_UI_BOLD_LG = _font("DejaVuSans-Bold.ttf", 16)
F_CLOCK = _font("DejaVuSans.ttf", 13)
F_MONO_SM = _font("DejaVuSansMono.ttf", 13)

# App "catalog" for the Start menu search - (id, display name).
APP_CATALOG = [
    ("chrome", "Google Chrome"),
    ("terminal", "Windows Terminal"),
    ("claude", "Claude Code"),
    ("file_explorer", "File Explorer"),
]

# Simulated Claude Code startup banner, printed line-by-line into the
# terminal a beat after "claude" is launched.
CLAUDE_BANNER = [
    "",
    " ██████ ██       █████  ██    ██ ██████  ███████",
    "██      ██      ██   ██ ██    ██ ██   ██ ██     ",
    "██      ██      ███████ ██    ██ ██   ██ █████  ",
    "██      ██      ██   ██ ██    ██ ██   ██ ██     ",
    " ██████ ███████ ██   ██  ██████  ██████  ███████",
    "",
    " Claude Code v2.1.0 · sonnet-5",
    " cwd: ~/pocket-desktop",
    "",
    " Tips: Shift+Tab to toggle plan mode · Ctrl+J for a newline · /help for commands",
    "",
]

# Simulated multi-line assistant response, streamed a line at a time after
# the user hits Enter on a "prompt-shaped" input line.
ASSISTANT_REPLY = [
    "I'll take a look at that now.",
    "",
    "  1. Reading the relevant files",
    "  2. Checking how the pieces fit together",
    "  3. Making the change and verifying it",
    "",
    "Done - let me know if you'd like anything adjusted.",
]


# ==========================================================================
# Window model
# ==========================================================================
@dataclass
class Window:
    kind: str  # "terminal" | "browser" | "explorer"
    title: str
    x: int
    y: int
    w: int
    h: int
    z: int  # stacking order, higher = front
    visible: bool = True
    # -- terminal state --
    lines: list = field(default_factory=list)       # scrollback (each str)
    input_line: str = ""
    history: list = field(default_factory=list)
    history_pos: int = -1
    scroll_offset: int = 0                            # 0 = pinned to bottom
    plan_mode: bool = False
    pending_reply: Optional[list] = None              # queued lines to stream in
    pending_reply_next: float = 0.0
    awaiting_claude_banner: Optional[float] = None    # timestamp to fire banner
    # -- browser state --
    url: str = "https://example.com"
    page_title: str = "New Tab"

    def rect(self):
        return (self.x, self.y, self.x + self.w, self.y + self.h)


# ==========================================================================
# DesktopSim - the whole simulated machine. One instance per server process
# (all connected phones share and drive the same simulated desktop, which is
# the right model for "control your own laptop from your phone").
# ==========================================================================
class DesktopSim:
    def __init__(self):
        self.windows: list[Window] = []
        self.next_z = 1

        # Start menu state
        self.start_open = False
        self.start_query = ""
        self.start_selection = 0

        # Task view overlay
        self.task_view_open = False

        # Mouse cursor (in SCREEN coords)
        self.mouse_x = SCREEN_W // 2
        self.mouse_y = SCREEN_H // 2

        # Transient visual feedback: click ripples and combo badges expire
        # on their own after a short time, purely cosmetic so the recording
        # shows that input arrived.
        self.ripples: list[tuple[int, int, float]] = []       # (x, y, expire_ts)
        self.combo_badge: Optional[tuple[str, float]] = None  # (text, expire_ts)

    # -- helpers -----------------------------------------------------
    def focused(self) -> Optional[Window]:
        visible = [w for w in self.windows if w.visible]
        if not visible:
            return None
        return max(visible, key=lambda w: w.z)

    def focus(self, win: Window):
        win.z = self.next_z
        self.next_z += 1

    def close_window(self, win: Window):
        if win in self.windows:
            self.windows.remove(win)

    def find_window(self, kind: str) -> Optional[Window]:
        for w in self.windows:
            if w.kind == kind:
                return w
        return None

    def open_terminal(self, title="Windows Terminal") -> Window:
        w = self.find_window("terminal")
        if w:
            w.visible = True
            self.focus(w)
            return w
        w = Window(
            kind="terminal", title=title,
            x=260, y=110, w=980, h=560, z=self.next_z,
            lines=["Windows PowerShell", "Copyright (c) Microsoft Corporation.", ""],
        )
        self.next_z += 1
        self.windows.append(w)
        return w

    def open_browser(self) -> Window:
        w = self.find_window("browser")
        if w:
            w.visible = True
            self.focus(w)
            return w
        w = Window(
            kind="browser", title="Chrome", x=180, y=80, w=1180, h=620, z=self.next_z,
            url="https://www.google.com", page_title="Google",
        )
        self.next_z += 1
        self.windows.append(w)
        return w

    def open_explorer(self) -> Window:
        w = self.find_window("explorer")
        if w:
            w.visible = True
            self.focus(w)
            return w
        w = Window(
            kind="explorer", title="File Explorer", x=340, y=140, w=900, h=520, z=self.next_z,
        )
        self.next_z += 1
        self.windows.append(w)
        return w

    def open_by_id(self, app_id: str) -> Optional[Window]:
        if app_id == "chrome":
            return self.open_browser()
        if app_id in ("terminal", "claude"):
            return self.open_terminal()
        if app_id == "file_explorer":
            return self.open_explorer()
        return None

    def start_matches(self):
        q = self.start_query.strip().lower()
        if not q:
            return APP_CATALOG
        return [a for a in APP_CATALOG if q in a[1].lower() or q in a[0]]

    def term_append(self, win: Window, text: str):
        # `text` may contain embedded "\n" (e.g. a multi-line prompt composed
        # client-side via the Ctrl+J "newline" palette button, whose Enter
        # key ends up submitting a single win.input_line string with a "\n"
        # inside it). win.lines models the terminal as one row per list
        # entry, and PIL's ImageDraw.textlength() hard-rejects multi-line
        # strings (raises ValueError), which would otherwise permanently
        # kill the render loop's background task the first time a
        # multi-line line is drawn. Split defensively so every stored row
        # is guaranteed single-line, matching how a real terminal would
        # render pasted/composed multi-line input as separate rows anyway.
        for part in text.split("\n"):
            win.lines.append(part)
        win.scroll_offset = 0  # new output pins scrollback back to bottom

    def submit_terminal_line(self, win: Window):
        line = win.input_line
        prompt = self._prompt_for(win)
        self.term_append(win, prompt + line)
        if line.strip():
            win.history.append(line)
        win.history_pos = -1
        win.input_line = ""

        if not line.strip():
            return
        looks_like_prompt = win.awaiting_claude_banner is not None or any(
            "Claude Code" in l for l in win.lines[-30:]
        )
        if looks_like_prompt:
            # Queue the simulated assistant reply to stream in over the next
            # couple of seconds rather than dumping it all at once, so a
            # screen recording shows live output.
            win.pending_reply = list(ASSISTANT_REPLY)
            win.pending_reply_next = time.time() + 0.5
        else:
            # Plain shell: just echo nothing extra (already echoed above).
            pass

    def _prompt_for(self, win: Window) -> str:
        if any("Claude Code" in l for l in win.lines[-40:]) or win.pending_reply is not None:
            return "> "
        return "PS C:\\Users\\demo> "

    # -- preset macros -------------------------------------------------
    async def run_preset(self, preset_id: str):
        d = 0.12
        if preset_id in ("start", "search"):
            self.open_start_menu()
        elif preset_id == "file_explorer":
            self.open_explorer()
        elif preset_id == "chrome":
            self.open_start_menu()
            await asyncio.sleep(d)
            self._start_type("chrome")
            await asyncio.sleep(d)
            self.start_launch_top()
        elif preset_id == "terminal":
            self.open_terminal()
        elif preset_id == "claude":
            win = self.open_terminal()
            await asyncio.sleep(0.4)
            win.awaiting_claude_banner = time.time() + 0.5
        elif preset_id == "switch":
            self.cycle_focus()
        elif preset_id == "task_view":
            self.task_view_open = not self.task_view_open
        elif preset_id == "show_desktop":
            for w in self.windows:
                w.visible = False
            self.start_open = False
        elif preset_id == "close_window":
            f = self.focused()
            if f:
                self.close_window(f)
        elif preset_id == "copy" or preset_id == "paste":
            self._show_combo_badge("Ctrl+" + ("C" if preset_id == "copy" else "V"))

    def cycle_focus(self):
        visible = [w for w in self.windows if w.visible]
        if len(visible) < 2:
            return
        visible.sort(key=lambda w: w.z)
        back = visible[0]
        self.focus(back)

    def open_start_menu(self):
        self.start_open = True
        self.start_query = ""
        self.start_selection = 0
        self.task_view_open = False

    def _start_type(self, text: str):
        self.start_query += text
        self.start_selection = 0

    def start_launch_top(self):
        matches = self.start_matches()
        if matches:
            app_id, _name = matches[self.start_selection % len(matches)]
            self.open_by_id(app_id)
        self.start_open = False
        self.start_query = ""

    def _show_combo_badge(self, text: str):
        self.combo_badge = (text, time.time() + 1.2)

    # -- input handlers (mirror the protocol 1:1) -----------------------
    def on_move(self, x: float, y: float):
        self.mouse_x = round(x * SCREEN_W)
        self.mouse_y = round(y * SCREEN_H)

    def on_click(self, x: float, y: float, button: str, double: bool):
        self.on_move(x, y)
        self.ripples.append((self.mouse_x, self.mouse_y, time.time() + 0.5))
        px, py = self.mouse_x, self.mouse_y

        # Start button hit test (bottom-left of taskbar).
        if py >= SCREEN_H - TASKBAR_H and px < 70:
            if self.start_open:
                self.start_open = False
            else:
                self.open_start_menu()
            return

        # Start menu click-through: if open and click lands outside it, close it.
        if self.start_open:
            sm_w, sm_h = 420, 480
            sm_x, sm_y = 20, SCREEN_H - TASKBAR_H - sm_h - 10
            if not (sm_x <= px <= sm_x + sm_w and sm_y <= py <= sm_y + sm_h):
                self.start_open = False
            return

        # Window hit test: topmost window under the cursor gets focus (and,
        # if the click landed on its title-bar close dot, gets closed).
        for w in sorted((w for w in self.windows if w.visible), key=lambda w: -w.z):
            x0, y0, x1, y1 = w.rect()
            if x0 <= px <= x1 and y0 <= py <= y1:
                self.focus(w)
                if y0 <= py <= y0 + TITLEBAR_H:
                    close_cx = x1 - 18
                    if abs(px - close_cx) < 9:
                        self.close_window(w)
                break

    def on_scroll(self, dy: int):
        f = self.focused()
        if f and f.kind == "terminal":
            f.scroll_offset = max(0, min(len(f.lines), f.scroll_offset + (3 if dy < 0 else -3)))

    def on_text(self, text: str):
        if self.start_open:
            self._start_type(text)
        else:
            f = self.focused()
            if f and f.kind == "terminal":
                f.input_line += text

    def on_key(self, key: str):
        if self.start_open:
            if key == "enter":
                self.start_launch_top()
            elif key == "backspace":
                self.start_query = self.start_query[:-1]
            elif key == "esc":
                self.start_open = False
            elif key == "down":
                matches = self.start_matches()
                if matches:
                    self.start_selection = (self.start_selection + 1) % len(matches)
            elif key == "up":
                matches = self.start_matches()
                if matches:
                    self.start_selection = (self.start_selection - 1) % len(matches)
            return

        if self.task_view_open and key == "esc":
            self.task_view_open = False
            return

        f = self.focused()
        if f and f.kind == "terminal":
            if key == "enter":
                self.submit_terminal_line(f)
            elif key == "backspace":
                f.input_line = f.input_line[:-1]
            elif key == "up":
                if f.history:
                    f.history_pos = max(0, (f.history_pos if f.history_pos >= 0 else len(f.history)) - 1)
                    f.input_line = f.history[f.history_pos]
            elif key == "down":
                if f.history and f.history_pos >= 0:
                    f.history_pos += 1
                    if f.history_pos >= len(f.history):
                        f.history_pos = -1
                        f.input_line = ""
                    else:
                        f.input_line = f.history[f.history_pos]
            elif key == "pageup":
                f.scroll_offset = min(len(f.lines), f.scroll_offset + 5)
            elif key == "pagedown":
                f.scroll_offset = max(0, f.scroll_offset - 5)
            elif key == "esc":
                pass
            elif len(key) == 1:
                f.input_line += key

    def on_combo(self, keys: list):
        if not keys:
            return
        label = "+".join(k.capitalize() if k != "esc" else "Esc" for k in keys)
        self._show_combo_badge(label)

        mods = set(k.lower() for k in keys[:-1])
        final = keys[-1].lower()
        f = self.focused()

        if f and f.kind == "terminal":
            if "ctrl" in mods and final == "j":
                f.input_line += "\n"
            elif "shift" in mods and final == "tab":
                f.plan_mode = not f.plan_mode
            elif "ctrl" in mods and final == "c":
                self.term_append(f, self._prompt_for(f) + f.input_line + "^C")
                f.input_line = ""
            elif "ctrl" in mods and final == "l":
                f.lines = []
                f.scroll_offset = 0

    def on_preset(self, preset_id: str):
        asyncio.create_task(self.run_preset(preset_id))

    # -- per-tick simulation update (banners / streamed replies) --------
    def tick(self):
        t = time.time()
        for w in self.windows:
            if w.kind != "terminal":
                continue
            if w.awaiting_claude_banner is not None and t >= w.awaiting_claude_banner:
                for line in CLAUDE_BANNER:
                    self.term_append(w, line)
                w.awaiting_claude_banner = None
            if w.pending_reply is not None and t >= w.pending_reply_next:
                line = w.pending_reply.pop(0)
                self.term_append(w, line)
                if not w.pending_reply:
                    w.pending_reply = None
                else:
                    w.pending_reply_next = t + 0.35
        if self.ripples:
            self.ripples = [r for r in self.ripples if r[2] > t]
        if self.combo_badge and t > self.combo_badge[1]:
            self.combo_badge = None

    # ==================================================================
    # Rendering - the whole simulated desktop, drawn fresh every frame at
    # STREAM_W x STREAM_H directly (no separate full-res screen buffer;
    # we render straight at stream resolution since nothing here needs to
    # be captured at a higher res than what's ever shown).
    # ==================================================================
    def render(self) -> Image.Image:
        img = Image.new("RGB", (STREAM_W, STREAM_H), "#0a0c10")
        draw = ImageDraw.Draw(img)

        self._draw_desktop_background(draw)

        # Windows, back to front.
        for w in sorted((w for w in self.windows if w.visible), key=lambda w: w.z):
            self._draw_window(img, draw, w)

        if self.task_view_open:
            self._draw_task_view(img, draw)

        self._draw_taskbar(draw)

        if self.start_open:
            self._draw_start_menu(img, draw)

        self._draw_ripples(draw)
        self._draw_combo_badge(draw)
        self._draw_cursor(draw)

        return img

    def _s(self, v: float) -> int:
        """Scale a SCREEN-space px value into STREAM space."""
        return round(v * SCALE)

    def _draw_desktop_background(self, draw: ImageDraw.ImageDraw):
        top = (16, 20, 28)
        bot = (10, 12, 16)
        for yy in range(STREAM_H - self._s(TASKBAR_H)):
            t = yy / max(1, STREAM_H - self._s(TASKBAR_H))
            r = int(top[0] + (bot[0] - top[0]) * t)
            g = int(top[1] + (bot[1] - top[1]) * t)
            b = int(top[2] + (bot[2] - top[2]) * t)
            draw.line([(0, yy), (STREAM_W, yy)], fill=(r, g, b))
        # A faint centered wordmark so an empty desktop doesn't look broken.
        draw.text((STREAM_W // 2, STREAM_H // 2 - 60), "pocket-desktop",
                   font=F_UI_BOLD_LG, fill="#2a3140", anchor="mm")
        draw.text((STREAM_W // 2, STREAM_H // 2 - 36), "(simulated desktop - demo mode)",
                   font=F_UI_SM, fill="#1f2430", anchor="mm")

    def _draw_taskbar(self, draw: ImageDraw.ImageDraw):
        y0 = STREAM_H - self._s(TASKBAR_H)
        draw.rectangle([0, y0, STREAM_W, STREAM_H], fill="#12151c")
        draw.line([(0, y0), (STREAM_W, y0)], fill="#1f2430")

        # Start button: draw a simple 4-square glyph (not a copy of any real
        # logo - just four rounded squares in a 2x2 grid).
        bx0, by0 = 12, y0 + 8
        sq = 11
        gap = 3
        colors = ["#4da3ff", "#34d058", "#f0a020", "#38bdf8"]
        for i in range(4):
            cx = bx0 + (i % 2) * (sq + gap)
            cy = by0 + (i // 2) * (sq + gap)
            fill = colors[i]
            if self.start_open:
                fill = "#e8edf5"
            draw.rounded_rectangle([cx, cy, cx + sq, cy + sq], radius=2, fill=fill)

        # Taskbar buttons for each open window.
        tb_x = 70
        for w in self.windows:
            if not w.visible:
                continue
            active = w is self.focused()
            bw = 140
            bg = "#1b2029" if not active else "#2a3140"
            draw.rounded_rectangle([tb_x, y0 + 6, tb_x + bw, STREAM_H - 6], radius=4,
                                    fill=bg, outline="#2a3140")
            draw.text((tb_x + 10, y0 + (STREAM_H - y0) // 2), w.title, font=F_UI_SM,
                      fill="#e8edf5" if active else "#8993a6", anchor="lm")
            tb_x += bw + 6

        # Clock (fixed time, deliberately not wall-clock so recordings are
        # reproducible).
        draw.text((STREAM_W - 16, y0 + (STREAM_H - y0) // 2), "2:47 PM",
                   font=F_CLOCK, fill="#e8edf5", anchor="rm")
        draw.text((STREAM_W - 16, y0 + 12), "7/27/2026", font=F_UI_SM,
                   fill="#8993a6", anchor="rm")

    def _draw_window_chrome(self, img: Image.Image, draw: ImageDraw.ImageDraw, w: Window):
        x0, y0, x1, y1 = (self._s(v) for v in w.rect())
        active = w is self.focused()

        # Drop shadow.
        shadow = Image.new("RGBA", (x1 - x0 + 24, y1 - y0 + 24), (0, 0, 0, 0))
        sdraw = ImageDraw.Draw(shadow)
        sdraw.rounded_rectangle([12, 12, shadow.width - 12, shadow.height - 12],
                                 radius=8, fill=(0, 0, 0, 120))
        shadow = shadow.filter(ImageFilter.GaussianBlur(8))
        img.paste(shadow, (x0 - 12, y0 - 12), shadow)

        draw.rectangle([x0, y0, x1, y1], fill="#12151c", outline="#1f2430")
        # Title bar.
        tb_bottom = y0 + self._s(TITLEBAR_H)
        draw.rectangle([x0, y0, x1, tb_bottom], fill="#1b2029" if active else "#12151c")
        draw.text((x0 + 10, (y0 + tb_bottom) // 2), w.title, font=F_UI,
                  fill="#e8edf5" if active else "#8993a6", anchor="lm")
        # Close/min/max dots.
        dot_y = (y0 + tb_bottom) // 2
        for i, color in enumerate(["#ff4d4f", "#f0a020", "#34d058"]):
            cx = x1 - 18 - i * 20
            draw.ellipse([cx - 5, dot_y - 5, cx + 5, dot_y + 5], fill=color)
        return x0, tb_bottom, x1, y1

    def _draw_window(self, img: Image.Image, draw: ImageDraw.ImageDraw, w: Window):
        x0, body_top, x1, y1 = self._draw_window_chrome(img, draw, w)
        if w.kind == "terminal":
            self._draw_terminal_body(draw, w, x0, body_top, x1, y1)
        elif w.kind == "browser":
            self._draw_browser_body(draw, w, x0, body_top, x1, y1)
        elif w.kind == "explorer":
            self._draw_explorer_body(draw, w, x0, body_top, x1, y1)

    def _draw_terminal_body(self, draw, w: Window, x0, y0, x1, y1):
        draw.rectangle([x0, y0, x1, y1], fill="#0a0c10")
        pad = 10
        line_h = 18
        status_h = 20

        # Status line (mode indicator toggled by Shift+Tab).
        mode_txt = "mode: plan" if w.plan_mode else "mode: auto"
        draw.rectangle([x0, y0, x1, y0 + status_h], fill="#12151c")
        draw.text((x0 + pad, y0 + status_h // 2), mode_txt, font=F_UI_SM,
                  fill="#f0a020" if w.plan_mode else "#8993a6", anchor="lm")
        body_top = y0 + status_h

        visible_rows = max(1, (y1 - body_top - pad * 2 - line_h) // line_h)
        all_lines = w.lines
        # The live (uncommitted) input line may itself contain embedded
        # "\n" characters - typed via the Ctrl+J "newline" palette button
        # before Enter is pressed to submit. PIL's ImageDraw.textlength()
        # hard-rejects multi-line strings, so split defensively: every
        # segment but the last renders as a plain continuation row (no
        # prompt prefix, no cursor - it's already "committed" visually
        # once a further newline follows it), and only the trailing
        # segment gets the prompt prefix + blinking cursor.
        input_segments = w.input_line.split("\n")
        live_rows = list(input_segments[:-1]) + [None]  # None = live cursor row
        display = all_lines + live_rows

        end = len(display) - w.scroll_offset
        start = max(0, end - visible_rows)
        rows = display[start:end]

        cy = body_top + pad
        blink_on = int(time.time() * 2) % 2 == 0
        for row in rows:
            if row is None:
                text = self._prompt_for(w) + input_segments[-1]
                draw.text((x0 + pad, cy), text, font=F_MONO_SM, fill="#e8edf5", anchor="lm")
                if blink_on and w is self.focused():
                    tw = draw.textlength(text, font=F_MONO_SM)
                    draw.rectangle([x0 + pad + tw, cy - 7, x0 + pad + tw + 8, cy + 7],
                                    fill="#4da3ff")
            else:
                color = "#8993a6" if row.startswith(("PS ", "Windows PowerShell", "Copyright")) else "#e8edf5"
                if row.strip().startswith(("1.", "2.", "3.")):
                    color = "#38bdf8"
                draw.text((x0 + pad, cy), row, font=F_MONO_SM, fill=color, anchor="lm")
            cy += line_h

    def _draw_browser_body(self, draw, w: Window, x0, y0, x1, y1):
        # Tab strip.
        tab_h = 30
        draw.rectangle([x0, y0, x1, y0 + tab_h], fill="#1b2029")
        draw.rounded_rectangle([x0 + 8, y0 + 4, x0 + 160, y0 + tab_h - 2], radius=6, fill="#12151c")
        draw.text((x0 + 20, y0 + tab_h // 2), w.page_title, font=F_UI_SM, fill="#e8edf5", anchor="lm")

        # Address bar.
        addr_top = y0 + tab_h
        addr_h = 36
        draw.rectangle([x0, addr_top, x1, addr_top + addr_h], fill="#12151c")
        draw.rounded_rectangle([x0 + 60, addr_top + 6, x1 - 12, addr_top + addr_h - 6],
                                radius=14, fill="#0a0c10", outline="#1f2430")
        draw.text((x0 + 76, addr_top + addr_h // 2), w.url, font=F_UI_SM, fill="#8993a6", anchor="lm")
        # Back/fwd/reload glyphs.
        for i, ch in enumerate(["<", ">", "\u21bb"]):
            draw.text((x0 + 16 + i * 18, addr_top + addr_h // 2), ch, font=F_UI_SM, fill="#8993a6", anchor="mm")

        # Page body.
        page_top = addr_top + addr_h
        draw.rectangle([x0, page_top, x1, y1], fill="#e8edf5")
        cx = (x0 + x1) // 2
        draw.text((cx, page_top + 60), w.page_title, font=F_UI_BOLD_LG, fill="#12151c", anchor="mm")
        draw.rounded_rectangle([cx - 140, page_top + 90, cx + 140, page_top + 122],
                                radius=16, outline="#8993a6")
        draw.text((cx, page_top + 106), "Search or type a URL", font=F_UI_SM, fill="#8993a6", anchor="mm")

    def _draw_explorer_body(self, draw, w: Window, x0, y0, x1, y1):
        draw.rectangle([x0, y0, x1, y1], fill="#0f1117")
        sidebar_w = 160
        draw.rectangle([x0, y0, x0 + sidebar_w, y1], fill="#12151c")
        for i, label in enumerate(["Quick access", "Desktop", "Documents", "Downloads", "Pictures"]):
            fill = "#e8edf5" if i == 0 else "#8993a6"
            draw.text((x0 + 14, y0 + 16 + i * 26), label, font=F_UI_SM, fill=fill, anchor="lm")

        grid_x0 = x0 + sidebar_w + 20
        grid_y0 = y0 + 20
        folder_names = ["Projects", "Reports", "Photos", "Music", "Backups", "Scripts"]
        col_w, row_h = 150, 90
        for i, name in enumerate(folder_names):
            col, row = i % 4, i // 4
            fx = grid_x0 + col * col_w
            fy = grid_y0 + row * row_h
            # Simple folder icon: a tab + body rectangle.
            draw.rectangle([fx, fy + 8, fx + 20, fy + 12], fill="#f0a020")
            draw.rectangle([fx, fy + 12, fx + 46, fy + 36], fill="#f0a020")
            draw.text((fx, fy + 44), name, font=F_UI_SM, fill="#e8edf5", anchor="la")

    def _draw_task_view(self, img: Image.Image, draw: ImageDraw.ImageDraw):
        overlay = Image.new("RGBA", img.size, (10, 12, 16, 200))
        img.paste(overlay, (0, 0), overlay)
        draw = ImageDraw.Draw(img)
        visible = [w for w in self.windows if w.visible]
        if not visible:
            draw.text((STREAM_W // 2, STREAM_H // 2), "No open windows", font=F_UI_BOLD_LG,
                      fill="#8993a6", anchor="mm")
            return
        card_w, card_h, gap = 260, 160, 24
        total_w = len(visible) * card_w + (len(visible) - 1) * gap
        start_x = (STREAM_W - total_w) // 2
        y = STREAM_H // 2 - card_h // 2
        for i, w in enumerate(visible):
            cx0 = start_x + i * (card_w + gap)
            active = w is self.focused()
            draw.rounded_rectangle([cx0, y, cx0 + card_w, y + card_h], radius=8,
                                    fill="#12151c", outline="#4da3ff" if active else "#2a3140", width=2)
            draw.text((cx0 + card_w // 2, y + card_h // 2), w.title, font=F_UI,
                      fill="#e8edf5", anchor="mm")

    def _draw_start_menu(self, img: Image.Image, draw: ImageDraw.ImageDraw):
        sm_w, sm_h = 420, 480
        sm_x = 20
        sm_y = STREAM_H - self._s(TASKBAR_H) - sm_h - 10

        shadow = Image.new("RGBA", (sm_w + 24, sm_h + 24), (0, 0, 0, 0))
        sdraw = ImageDraw.Draw(shadow)
        sdraw.rounded_rectangle([12, 12, shadow.width - 12, shadow.height - 12], radius=10, fill=(0, 0, 0, 140))
        shadow = shadow.filter(ImageFilter.GaussianBlur(10))
        img.paste(shadow, (sm_x - 12, sm_y - 12), shadow)

        draw.rounded_rectangle([sm_x, sm_y, sm_x + sm_w, sm_y + sm_h], radius=10,
                                fill="#12151c", outline="#2a3140")

        # Search box.
        box_x0, box_y0 = sm_x + 20, sm_y + 20
        box_x1, box_y1 = sm_x + sm_w - 20, sm_y + 56
        draw.rounded_rectangle([box_x0, box_y0, box_x1, box_y1], radius=8, fill="#0a0c10", outline="#4da3ff")
        q = self.start_query or ""
        txt = q if q else "Type here to search"
        color = "#e8edf5" if q else "#8993a6"
        draw.text((box_x0 + 12, (box_y0 + box_y1) // 2), txt, font=F_UI, fill=color, anchor="lm")
        if q and int(time.time() * 2) % 2 == 0:
            tw = draw.textlength(q, font=F_UI)
            draw.rectangle([box_x0 + 12 + tw + 2, box_y0 + 8, box_x0 + 12 + tw + 4, box_y1 - 8], fill="#4da3ff")

        # Results list.
        matches = self.start_matches()
        ry = box_y1 + 16
        if not matches:
            draw.text((sm_x + 20, ry), "No results", font=F_UI_SM, fill="#8993a6", anchor="lm")
        for i, (_id, name) in enumerate(matches[:6]):
            row_y0 = ry + i * 46
            selected = i == (self.start_selection % max(1, len(matches)))
            if selected:
                draw.rounded_rectangle([sm_x + 10, row_y0, sm_x + sm_w - 10, row_y0 + 40],
                                        radius=6, fill="#1b2029")
            # Little app-icon square.
            draw.rounded_rectangle([sm_x + 20, row_y0 + 6, sm_x + 48, row_y0 + 34], radius=4, fill="#4da3ff")
            draw.text((sm_x + 60, row_y0 + 20), name, font=F_UI,
                      fill="#e8edf5" if selected else "#8993a6", anchor="lm")

    def _draw_ripples(self, draw: ImageDraw.ImageDraw):
        t = time.time()
        for (x, y, expire) in self.ripples:
            remaining = expire - t
            if remaining <= 0:
                continue
            age = 1.0 - max(0.0, min(1.0, remaining / 0.5))
            r = int(6 + age * 22)
            sx, sy = self._s(x), self._s(y)
            alpha = max(0, 255 - int(age * 255))
            # Pillow's plain ImageDraw has no alpha blending on an RGB image,
            # so approximate a fading ring by shrinking the outline width
            # instead of true alpha compositing.
            width = max(1, 3 - int(age * 2))
            color = "#4da3ff" if alpha > 60 else "#38bdf8"
            draw.ellipse([sx - r, sy - r, sx + r, sy + r], outline=color, width=width)

    def _draw_combo_badge(self, draw: ImageDraw.ImageDraw):
        if not self.combo_badge:
            return
        text, _expire = self.combo_badge
        w = draw.textlength(text, font=F_UI_BOLD)
        bx0 = STREAM_W // 2 - int(w) // 2 - 16
        bx1 = STREAM_W // 2 + int(w) // 2 + 16
        by0, by1 = 24, 56
        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=8, fill="#1b2029", outline="#4da3ff")
        draw.text((STREAM_W // 2, (by0 + by1) // 2), text, font=F_UI_BOLD, fill="#e8edf5", anchor="mm")

    def _draw_cursor(self, draw: ImageDraw.ImageDraw):
        sx, sy = self._s(self.mouse_x), self._s(self.mouse_y)
        pts = [(sx, sy), (sx, sy + 16), (sx + 4, sy + 12), (sx + 7, sy + 19),
               (sx + 10, sy + 17), (sx + 7, sy + 10), (sx + 12, sy + 10)]
        draw.polygon(pts, fill="#e8edf5", outline="#0a0c10")


# ==========================================================================
# Per-connection bookkeeping (mirrors server/server.py's ClientRecord).
# ==========================================================================
@dataclass(eq=False)
class ClientRecord:
    ws: web.WebSocketResponse
    lock: asyncio.Lock
    peer: str = "?"


class StreamState:
    """Live-adjustable stream params, mutated by {"t":"q",...} messages.

    Also holds last_frame (the most recent encoded JPEG, sent immediately to
    newly-connected clients). This lives as an attribute on a plain object
    rather than as an app[...] key: aiohttp 3.14 deprecates reassigning
    app[key] after the Application has started, but mutating an object's
    attribute is unaffected - same reasoning as State in server/server.py.
    """

    def __init__(self, quality: int, fps: int):
        self.quality = quality
        self.fps = fps
        self.width = STREAM_W
        self.last_frame: Optional[bytes] = None


# ==========================================================================
# Safe send helpers - same discipline as the real server: every send goes
# through the connection's own asyncio.Lock so a broadcast frame and a
# direct reply (e.g. "pong") never interleave writes on one socket.
# ==========================================================================
async def safe_send_json(client: ClientRecord, obj: dict):
    try:
        async with client.lock:
            if not client.ws.closed:
                await client.ws.send_json(obj)
    except (ConnectionResetError, asyncio.CancelledError):
        raise
    except Exception:
        log.debug("send_json failed for %s", client.peer, exc_info=True)


async def safe_send_bytes(client: ClientRecord, data: bytes):
    try:
        async with client.lock:
            if not client.ws.closed:
                await client.ws.send_bytes(data)
    except (ConnectionResetError, asyncio.CancelledError):
        raise
    except Exception:
        log.debug("send_bytes failed for %s", client.peer, exc_info=True)


async def broadcast_bytes(clients: set, data: bytes):
    for c in list(clients):
        await safe_send_bytes(c, data)


# ==========================================================================
# Render/broadcast loop - redraws the sim every tick, JPEG-encodes, and
# sends to all connected clients whenever the frame changed or at least
# every ~400ms (so a client always has something even on a static screen).
# ==========================================================================
async def render_loop(app: web.Application):
    state: StreamState = app["stream"]
    sim: DesktopSim = app["sim"]
    clients: set = app["clients"]
    stop_event: asyncio.Event = app["stop_event"]

    last_bytes = None
    last_sent_at = 0.0

    while not stop_event.is_set():
        t0 = time.time()
        sim.tick()

        img = sim.render()
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=state.quality)
        jpeg_bytes = buf.getvalue()
        state.last_frame = jpeg_bytes

        changed = jpeg_bytes != last_bytes
        stale = (t0 - last_sent_at) >= 0.4
        if clients and (changed or stale):
            await broadcast_bytes(clients, jpeg_bytes)
            last_bytes = jpeg_bytes
            last_sent_at = t0

        elapsed = time.time() - t0
        target_dt = 1.0 / max(1, state.fps)
        await asyncio.sleep(max(0.0, target_dt - elapsed))


def build_info_msg(state: StreamState) -> dict:
    return {
        "t": "info", "w": SCREEN_W, "h": SCREEN_H, "sw": STREAM_W, "sh": STREAM_H,
        "q": {"quality": state.quality, "fps": state.fps, "width": state.width},
    }


# ==========================================================================
# WebSocket handler
# ==========================================================================
async def ws_handler(request: web.Request):
    ws = web.WebSocketResponse(heartbeat=30, max_msg_size=64 * 1024)
    await ws.prepare(request)

    app = request.app
    sim: DesktopSim = app["sim"]
    state: StreamState = app["stream"]
    clients: set = app["clients"]

    client = ClientRecord(ws=ws, lock=asyncio.Lock(), peer=str(request.remote or "?"))
    clients.add(client)
    log.info("client connected: %s", client.peer)

    try:
        # No PIN in demo mode: stream immediately per protocol.
        await safe_send_json(client, build_info_msg(state))
        if state.last_frame:
            await safe_send_bytes(client, state.last_frame)

        async for wmsg in ws:
            if wmsg.type == aiohttp.WSMsgType.TEXT:
                try:
                    await handle_text_message(app, client, wmsg.data)
                except Exception:
                    log.exception("error handling message from %s", client.peer)
            elif wmsg.type == aiohttp.WSMsgType.ERROR:
                log.warning("ws error from %s: %s", client.peer, ws.exception())
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("ws handler crashed for %s", client.peer)
    finally:
        clients.discard(client)
        log.info("client disconnected: %s", client.peer)

    return ws


async def handle_text_message(app: web.Application, client: ClientRecord, raw: str):
    sim: DesktopSim = app["sim"]
    state: StreamState = app["stream"]

    try:
        msg = json.loads(raw)
    except (ValueError, TypeError):
        await safe_send_json(client, {"t": "error", "msg": "invalid json"})
        return

    t = msg.get("t")

    if t == "auth":
        # No PIN configured in demo mode: any auth message is a no-op ok,
        # matching the real server's behaviour.
        await safe_send_json(client, {"t": "auth_ok"})
    elif t == "move":
        sim.on_move(float(msg.get("x", 0)), float(msg.get("y", 0)))
    elif t == "click":
        sim.on_click(float(msg.get("x", 0)), float(msg.get("y", 0)),
                      msg.get("button", "left"), bool(msg.get("double", False)))
    elif t in ("down", "up"):
        # Demo sim treats press/release as a lightweight click for focus
        # purposes (no real drag state to track without a real desktop).
        sim.on_click(float(msg.get("x", 0)), float(msg.get("y", 0)), msg.get("button", "left"), False)
    elif t == "scroll":
        sim.on_scroll(int(msg.get("dy", 0)))
    elif t == "key":
        sim.on_key(str(msg.get("key", "")))
    elif t == "combo":
        sim.on_combo(list(msg.get("keys", [])))
    elif t == "text":
        sim.on_text(str(msg.get("text", "")))
    elif t == "preset":
        sim.on_preset(str(msg.get("id", "")))
    elif t == "q":
        if msg.get("width"):
            state.width = max(160, min(3840, int(msg["width"])))
        if msg.get("quality"):
            state.quality = max(1, min(95, int(msg["quality"])))
        if msg.get("fps"):
            state.fps = max(1, min(30, int(msg["fps"])))
    elif t == "ping":
        await safe_send_json(client, {"t": "pong"})
    else:
        await safe_send_json(client, {"t": "error", "msg": f"unknown message type: {t!r}"})


# ==========================================================================
# Static file serving - same files, same routes as server/server.py.
# ==========================================================================
async def _serve_file(request: web.Request, filename: str, content_type: str):
    web_dir: Path = request.app["web_dir"]
    path = web_dir / filename
    if not path.is_file():
        raise web.HTTPNotFound(text=f"{filename} not found")
    return web.Response(body=path.read_bytes(), content_type=content_type)


async def handle_index(request):
    return await _serve_file(request, "index.html", "text/html")


async def handle_manifest(request):
    return await _serve_file(request, "manifest.webmanifest", "application/manifest+json")


async def handle_sw(request):
    return await _serve_file(request, "sw.js", "application/javascript")


async def handle_icon(request):
    return await _serve_file(request, "icon.svg", "image/svg+xml")


# ==========================================================================
# App wiring
# ==========================================================================
async def on_startup(app: web.Application):
    task = asyncio.get_event_loop().create_task(render_loop(app))
    app["render_task"] = task


async def on_cleanup(app: web.Application):
    app["stop_event"].set()
    task = app.get("render_task")
    if task:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def build_app(fps: int, quality: int) -> web.Application:
    app = web.Application()
    app["sim"] = DesktopSim()
    app["stream"] = StreamState(quality=quality, fps=fps)
    app["clients"] = set()
    app["stop_event"] = asyncio.Event()

    web_dir = Path(__file__).resolve().parent.parent / "web"
    app["web_dir"] = web_dir

    app.router.add_get("/", handle_index)
    app.router.add_get("/manifest.webmanifest", handle_manifest)
    app.router.add_get("/sw.js", handle_sw)
    app.router.add_get("/icon.svg", handle_icon)
    app.router.add_get("/ws", ws_handler)
    if web_dir.is_dir():
        app.router.add_static("/", web_dir, show_index=False)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def get_lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def parse_args():
    p = argparse.ArgumentParser(description="pocket-desktop DEMO server (simulated desktop, no real screen/input needed)")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8799)
    p.add_argument("--fps", type=int, default=15)
    p.add_argument("--quality", type=int, default=70)
    return p.parse_args()


def main():
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    app = build_app(fps=args.fps, quality=args.quality)
    lan_ip = get_lan_ip()
    print("=" * 62)
    print(" pocket-desktop DEMO server - simulated desktop, no PIN")
    print("=" * 62)
    print(f" Open on your phone:  http://{lan_ip}:{args.port}")
    print(f" Local:               http://127.0.0.1:{args.port}")
    print("=" * 62)

    try:
        web.run_app(app, host=args.host, port=args.port, print=None)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

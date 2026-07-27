#!/usr/bin/env python3
"""
Generates docs/assets/hero.gif and docs/assets/hero.mp4 -- the top-of-README
explainer animation for pocket-desktop.

Renders every frame with Pillow (2x supersampled, then LANCZOS-downscaled for
anti-aliasing), writes PNGs to a temp dir, then encodes with ffmpeg using a
palettegen/paletteuse two-pass chain for a small, good-looking GIF, plus an
h264 MP4.

Run:  python3 tools/make_hero.py
"""

import math
import os
import shutil
import subprocess
import sys

from PIL import Image, ImageDraw, ImageFont

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

W, H = 1200, 600          # logical canvas
SS = 2                     # supersample factor
FPS = 14
REPO = "/home/sarth/pocket-desktop"
FRAMES_DIR = os.path.join(REPO, "tools", "_hero_frames")
OUT_GIF = os.path.join(REPO, "docs", "assets", "hero.gif")
OUT_MP4 = os.path.join(REPO, "docs", "assets", "hero.mp4")
# NOTE: The ffmpeg bundled with Playwright (ms-playwright/ffmpeg-1011/ffmpeg-linux) was
# specified as the tool to use, but it turns out to be a stripped-down build compiled with
# --disable-everything, enabling only what Playwright's own video-capture feature needs
# (image2pipe -> libvpx/webm). It has no gif muxer, no palettegen/paletteuse filters, and no
# libx264 encoder -- verified via `-muxers`/`-encoders`/`-filters`. It cannot do this task.
# Falling back to the full static ffmpeg build already present on this machine as a
# dependency of the installed `imageio-ffmpeg` pip package (a real local binary, not a
# network fetch) which has gif/palettegen/paletteuse/libx264/mp4 all available.
FFMPEG = "/home/sarth/.local/lib/python3.12/site-packages/imageio_ffmpeg/binaries/ffmpeg-linux-x86_64-v7.0.2"

FONT_DIR = "/usr/share/fonts/truetype/dejavu"
F_REG = os.path.join(FONT_DIR, "DejaVuSans.ttf")
F_BOLD = os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf")
F_MONO = os.path.join(FONT_DIR, "DejaVuSansMono.ttf")
F_MONO_B = os.path.join(FONT_DIR, "DejaVuSansMono-Bold.ttf")

# Brand palette
BG = (10, 12, 16)
PANEL = (18, 21, 28)
BORDER = (31, 36, 48)
BTN = (27, 32, 41)
BTN_BORDER = (42, 49, 64)
TEXT = (232, 237, 245)
MUTED = (137, 147, 166)
CYAN = (77, 163, 255)
CYAN2 = (56, 189, 248)
GREEN = (52, 208, 88)
AMBER = (240, 160, 32)
RED = (255, 77, 79)

MARGIN = 50  # outer margin in logical px

# ---------------------------------------------------------------------------
# Scene timing (seconds)
# ---------------------------------------------------------------------------
T1 = 3.0    # title
T2 = 5.0    # the idea
T3 = 7.0    # how it works
T4 = 6.0    # what you can do
T5 = 4.0    # numbers + cta
XFADE = 0.5  # crossfade duration between scenes

SCENE_BOUNDS = []
_t = 0.0
for dur in (T1, T2, T3, T4, T5):
    SCENE_BOUNDS.append((_t, _t + dur))
    _t += dur
TOTAL = _t
N_FRAMES = int(round(TOTAL * FPS))

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def font(path, size):
    return ImageFont.truetype(path, size * SS)


def smoothstep(t):
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


def ease_out_cubic(t):
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def ease_in_out(t):
    return smoothstep(t)


def lerp(a, b, t):
    return a + (b - a) * t


def lerp_color(c1, c2, t):
    return tuple(int(lerp(c1[i], c2[i], t)) for i in range(3))


def clamp01(x):
    return max(0.0, min(1.0, x))


def text_w(draw, s, f):
    bbox = draw.textbbox((0, 0), s, font=f)
    return bbox[2] - bbox[0]


def text_h(draw, s, f):
    bbox = draw.textbbox((0, 0), s, font=f)
    return bbox[3] - bbox[1]


def draw_text_c(draw, cx, cy, s, f, fill, anchor="mm"):
    """Draw text centered at (cx, cy) in supersampled space."""
    draw.text((cx, cy), s, font=f, fill=fill, anchor=anchor)


def rrect(draw, box, radius, **kw):
    draw.rounded_rectangle(box, radius=radius, **kw)


def S(v):
    """Scale a logical-px value into supersampled space."""
    return v * SS


def P(x, y):
    """Scale a logical-px point into supersampled space."""
    return (x * SS, y * SS)


def fade_alpha(img, alpha):
    """Return a copy of RGBA img with overall alpha multiplied by `alpha`."""
    if alpha >= 0.999:
        return img
    r, g, b, a = img.split()
    a = a.point(lambda v: int(v * alpha))
    return Image.merge("RGBA", (r, g, b, a))


# ---------------------------------------------------------------------------
# Fonts (pre-created at supersampled sizes)
# ---------------------------------------------------------------------------

FONTS = {
    "title": font(F_BOLD, 64),
    "tagline": font(F_REG, 24),
    "h2": font(F_BOLD, 30),
    "caption": font(F_REG, 20),
    "caption_sm": font(F_REG, 17),
    "label": font(F_BOLD, 16),
    "label_sm": font(F_BOLD, 14),
    "mono": font(F_MONO, 15),
    "mono_sm": font(F_MONO, 13),
    "stat_num": font(F_BOLD, 40),
    "stat_label": font(F_REG, 18),
    "cta_mono": font(F_MONO_B, 22),
    "card_title": font(F_BOLD, 18),
    "card_sub": font(F_REG, 15),
    "small": font(F_REG, 14),
}


# ---------------------------------------------------------------------------
# Reusable drawing primitives: laptop / phone
# ---------------------------------------------------------------------------


def draw_laptop(draw, cx, cy, scale, screen_content=None, alpha=1.0):
    """Draw a laptop centered at (cx, cy) at given scale (logical px units).
    screen_content: callable(draw, box) to render inside the screen, or None.
    Returns the screen box (x0,y0,x1,y1) in logical coords for further use.
    """
    sw, sh = 300 * scale, 190 * scale
    screen_x0 = cx - sw / 2
    screen_y0 = cy - sh / 2 - 18 * scale
    screen_x1 = cx + sw / 2
    screen_y1 = cy + sh / 2 - 18 * scale

    bez = 10 * scale
    # outer bezel
    rrect(draw, [S(screen_x0 - bez), S(screen_y0 - bez), S(screen_x1 + bez), S(screen_y1 + bez)],
          radius=S(10 * scale), fill=(24, 27, 34), outline=BORDER, width=max(1, int(S(1.5))))
    # screen
    rrect(draw, [S(screen_x0), S(screen_y0), S(screen_x1), S(screen_y1)],
          radius=S(4 * scale), fill=(6, 8, 11))
    if screen_content:
        screen_content(draw, (screen_x0, screen_y0, screen_x1, screen_y1))

    # base (keyboard deck), a trapezoid-ish rounded rect wider than screen
    base_y0 = screen_y1 + bez
    base_y1 = base_y0 + 14 * scale
    base_over = 22 * scale
    base_x0 = screen_x0 - bez - base_over
    base_x1 = screen_x1 + bez + base_over
    draw.polygon(
        [
            P(base_x0 + 6 * scale, base_y0),
            P(base_x1 - 6 * scale, base_y0),
            P(base_x1, base_y1),
            P(base_x0, base_y1),
        ],
        fill=(20, 23, 30),
        outline=BORDER,
    )
    # hinge notch
    notch_w = 40 * scale
    rrect(draw, [S(cx - notch_w / 2), S(base_y0 - 2 * scale), S(cx + notch_w / 2), S(base_y0 + 2 * scale)],
          radius=S(2 * scale), fill=BORDER)

    return (screen_x0, screen_y0, screen_x1, screen_y1)


def draw_phone(draw, cx, cy, scale, screen_content=None, glow=0.0):
    """Draw a phone centered at (cx, cy). Returns screen box in logical coords."""
    pw, ph = 130 * scale, 260 * scale
    x0, y0, x1, y1 = cx - pw / 2, cy - ph / 2, cx + pw / 2, cy + ph / 2
    rad = 22 * scale

    if glow > 0:
        # soft glow behind phone using accent cyan, drawn as translucent expanding rounded rect
        glow_pad = 14 * scale * glow
        gcol = (77, 163, 255, int(70 * glow))
        rrect(draw, [S(x0 - glow_pad), S(y0 - glow_pad), S(x1 + glow_pad), S(y1 + glow_pad)],
              radius=S(rad + glow_pad), fill=gcol)

    # body
    rrect(draw, [S(x0), S(y0), S(x1), S(y1)], radius=S(rad), fill=(22, 25, 32), outline=BORDER,
          width=max(1, int(S(2))))
    # screen inset
    bez = 8 * scale
    sx0, sy0, sx1, sy1 = x0 + bez, y0 + bez, x1 - bez, y1 - bez
    rrect(draw, [S(sx0), S(sy0), S(sx1), S(sy1)], radius=S(rad - 6 * scale), fill=(6, 8, 11))
    if screen_content:
        screen_content(draw, (sx0, sy0, sx1, sy1))
    # notch
    notch_w, notch_h = 34 * scale, 6 * scale
    rrect(draw, [S(cx - notch_w / 2), S(y0 + 3 * scale), S(cx + notch_w / 2), S(y0 + 3 * scale + notch_h)],
          radius=S(notch_h / 2), fill=(10, 12, 16))
    return (sx0, sy0, sx1, sy1)


def draw_mini_desktop(draw, box, t=0.0):
    """A tiny desktop scene inside a screen box: dark bg + a terminal window."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    draw.rectangle([S(x0), S(y0), S(x1), S(y1)], fill=(13, 15, 20))
    # terminal window
    tw, th = w * 0.72, h * 0.62
    tx0 = x0 + (w - tw) / 2
    ty0 = y0 + (h - th) / 2
    tx1, ty1 = tx0 + tw, ty0 + th
    rrect(draw, [S(tx0), S(ty0), S(tx1), S(ty1)], radius=S(4), fill=(17, 20, 27), outline=BORDER,
          width=max(1, int(S(1))))
    # title bar
    bar_h = th * 0.16
    rrect(draw, [S(tx0), S(ty0), S(tx1), S(ty0 + bar_h)], radius=S(4), fill=(24, 28, 36))
    draw.rectangle([S(tx0), S(ty0 + bar_h - S(1) / SS), S(tx1), S(ty0 + bar_h)], fill=(24, 28, 36))
    dot_r = bar_h * 0.16
    for i, col in enumerate((RED, AMBER, GREEN)):
        dcx = tx0 + bar_h * 0.5 + i * bar_h * 0.55
        draw.ellipse([S(dcx - dot_r), S(ty0 + bar_h / 2 - dot_r), S(dcx + dot_r), S(ty0 + bar_h / 2 + dot_r)],
                     fill=col)
    # fake text lines with a blinking cursor feel (t used for cursor blink)
    line_x = tx0 + w * 0.04
    line_y = ty0 + bar_h + th * 0.12
    line_h = th * 0.12
    widths = [0.5, 0.75, 0.35, 0.6]
    for i, ww in enumerate(widths):
        yy = line_y + i * line_h
        col = CYAN2 if i == 0 else (90, 98, 112)
        draw.rectangle([S(line_x), S(yy), S(line_x + tw * 0.85 * ww), S(yy + line_h * 0.35)], fill=col)
    if (t % 1.0) < 0.6:
        cy0 = line_y + len(widths) * line_h
        draw.rectangle([S(line_x), S(cy0), S(line_x + tw * 0.03), S(cy0 + line_h * 0.4)], fill=CYAN2)


def draw_mini_home(draw, box, lit_index=-1):
    """A tiny 'app home' scene for the phone screen with 4 preset-like icons."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    draw.rectangle([S(x0), S(y0), S(x1), S(y1)], fill=(11, 13, 17))
    # status strip
    draw.rectangle([S(x0), S(y0), S(x1), S(y0 + h * 0.06)], fill=(16, 19, 25))
    # grid of small tiles
    cols, rows = 2, 2
    pad = w * 0.10
    gx = w * 0.06
    gy = h * 0.05
    tile_w = (w - 2 * pad - gx) / cols
    tile_h = (h * 0.7 - gy) / rows
    top = y0 + h * 0.18
    idx = 0
    labels = ["chrome", "files", "term", "claude"]
    cols_ = [CYAN2, GREEN, AMBER, CYAN]
    for r in range(rows):
        for c in range(cols):
            tx0 = x0 + pad + c * (tile_w + gx)
            ty0 = top + r * (tile_h + gy)
            lit = idx == lit_index
            fill = (30, 40, 54) if lit else (20, 23, 30)
            outline = cols_[idx] if lit else BORDER
            rrect(draw, [S(tx0), S(ty0), S(tx0 + tile_w), S(ty0 + tile_h)], radius=S(6),
                  fill=fill, outline=outline, width=max(1, int(S(1.4))))
            idx += 1


# ---------------------------------------------------------------------------
# Canvas setup
# ---------------------------------------------------------------------------


def new_canvas():
    img = Image.new("RGB", (S(W), S(H)), BG)
    d = ImageDraw.Draw(img, "RGBA")
    return img, d


def draw_logo_mark(draw, cx, cy, scale, alpha=1.0):
    """Small drawn logo: laptop outline with a phone in front, accent cyan."""
    col = tuple(list(CYAN) + [int(255 * alpha)])
    lw = max(1, int(S(2.2 * scale)))
    # laptop outline (simple open-book shape)
    lap_w, lap_h = 74 * scale, 46 * scale
    lx0, ly0 = cx - lap_w / 2 - 6 * scale, cy - lap_h / 2 - 6 * scale
    lx1, ly1 = lx0 + lap_w, ly0 + lap_h
    rrect(draw, [S(lx0), S(ly0), S(lx1), S(ly1 - 8 * scale)], radius=S(4 * scale), outline=col, width=lw)
    draw.line([P(lx0 - 8 * scale, ly1), P(lx1 + 8 * scale, ly1)], fill=col, width=lw)
    draw.line([P(lx0 - 8 * scale, ly1), P(lx0, ly1 - 8 * scale)], fill=col, width=lw)
    draw.line([P(lx1 + 8 * scale, ly1), P(lx1, ly1 - 8 * scale)], fill=col, width=lw)
    # phone in front, slightly overlapping bottom-right
    ph_w, ph_h = 30 * scale, 52 * scale
    px0 = cx + lap_w / 2 - 14 * scale
    py0 = cy + lap_h / 2 - 20 * scale
    fillcol = (10, 12, 16, int(255 * alpha))
    rrect(draw, [S(px0), S(py0), S(px0 + ph_w), S(py0 + ph_h)], radius=S(7 * scale),
          outline=col, width=lw, fill=fillcol)


# ---------------------------------------------------------------------------
# SCENE 1 -- TITLE
# ---------------------------------------------------------------------------


def scene_title(img, d, t, dur):
    """t: local time within scene [0, dur]."""
    cx, cy = W / 2, H / 2

    fade_in = ease_out_cubic(clamp01(t / 0.6))
    logo_alpha = fade_in

    logo_y = cy - 118
    draw_logo_mark(d, cx, logo_y, 1.0, alpha=logo_alpha)

    title_alpha = ease_out_cubic(clamp01((t - 0.15) / 0.6))
    title_rise = lerp(14, 0, ease_out_cubic(clamp01((t - 0.15) / 0.6)))
    title_col = tuple(list(TEXT) + [int(255 * title_alpha)])
    draw_text_c(d, S(cx), S(cy - 22 + title_rise), "pocket-desktop", FONTS["title"], title_col)

    tag_alpha = ease_out_cubic(clamp01((t - 0.45) / 0.6))
    tag_col = tuple(list(MUTED) + [int(255 * tag_alpha)])
    draw_text_c(d, S(cx), S(cy + 34), "your desktop, in your pocket", FONTS["tagline"], tag_col)

    # underline sweep
    sweep_t = ease_out_cubic(clamp01((t - 0.75) / 0.9))
    if sweep_t > 0:
        line_w = 220
        x0 = cx - line_w / 2
        x1 = x0 + line_w * sweep_t
        y = cy + 62
        d.line([P(x0, y), P(x1, y)], fill=CYAN2, width=max(1, int(S(3))))

    # soft pulse dot at line end after sweep completes
    if t > 1.7:
        pulse = (math.sin((t - 1.7) * 3.2) + 1) / 2
        r = 3 + pulse * 2.2
        px = cx + 220 / 2
        py = cy + 62
        glow_a = int(180 * fade_in)
        d.ellipse([S(px - r - 4), S(py - r - 4), S(px + r + 4), S(py + r + 4)],
                  fill=(56, 189, 248, int(glow_a * 0.35)))
        d.ellipse([S(px - r), S(py - r), S(px + r), S(py + r)], fill=(56, 189, 248, glow_a))


# ---------------------------------------------------------------------------
# SCENE 2 -- THE IDEA
# ---------------------------------------------------------------------------


def scene_idea(img, d, t, dur):
    cx = W / 2
    lap_cx, lap_cy = W * 0.30, H * 0.44
    phone_cx, phone_cy = W * 0.74, H * 0.46

    def laptop_screen(dd, box):
        draw_mini_desktop(dd, box, t=t)

    lap_box = draw_laptop(d, lap_cx, lap_cy, 1.15, screen_content=laptop_screen)

    # animation: rectangle flies from laptop screen to phone screen between 1.0s and 3.0s
    fly_start, fly_end = 1.0, 3.2
    fly_t = clamp01((t - fly_start) / (fly_end - fly_start))
    fly_e = ease_in_out(fly_t)

    phone_lit = fly_t >= 0.999

    def phone_screen(dd, box):
        if phone_lit:
            draw_mini_desktop(dd, box, t=t)
        else:
            dd.rectangle([S(box[0]), S(box[1]), S(box[2]), S(box[3])], fill=(9, 11, 15))

    phone_box = draw_phone(d, phone_cx, phone_cy, 1.0, screen_content=phone_screen,
                            glow=0.6 if phone_lit else 0.0)

    if 0.0 < fly_t < 1.0:
        lx0, ly0, lx1, ly1 = lap_box
        px0, py0, px1, py1 = phone_box
        cx0 = lerp((lx0 + lx1) / 2, (px0 + px1) / 2, fly_e)
        cy0 = lerp((ly0 + ly1) / 2, (py0 + py1) / 2, fly_e)
        ww = lerp(lx1 - lx0, px1 - px0, fly_e) * lerp(1.0, 0.55, fly_e)
        hh = lerp(ly1 - ly0, py1 - py0, fly_e) * lerp(1.0, 0.55, fly_e)
        alpha = 1.0 - 0.15 * fly_e
        box_img = Image.new("RGBA", (max(2, int(S(ww))), max(2, int(S(hh)))), (0, 0, 0, 0))
        bd = ImageDraw.Draw(box_img, "RGBA")
        mini_box = (0, 0, ww, hh)
        draw_mini_desktop(bd, mini_box, t=t)
        rrect(bd, [0, 0, S(ww) - 1, S(hh) - 1], radius=S(4), outline=CYAN2, width=max(1, int(S(2))))
        box_img = fade_alpha(box_img, alpha)
        # rotate slightly for a "flying" feel
        rot = lerp(0, -6, fly_e)
        box_img = box_img.rotate(rot, resample=Image.BICUBIC, expand=True)
        paste_x = int(S(cx0) - box_img.width / 2)
        paste_y = int(S(cy0) - box_img.height / 2)
        img.alpha_composite(box_img, (paste_x, paste_y))

    caption_alpha = ease_out_cubic(clamp01((t - 3.4) / 0.6)) if t > 3.4 else ease_out_cubic(clamp01(t / 0.5))
    cap_col = tuple(list(TEXT) + [int(255 * min(1.0, caption_alpha + 0.55))])
    draw_text_c(d, S(cx), S(H - 56), "See your laptop screen on your phone.", FONTS["h2"], cap_col)


# ---------------------------------------------------------------------------
# SCENE 3 -- HOW IT WORKS
# ---------------------------------------------------------------------------

PACKET_UP = [
    ('{"t":"click"}', CYAN2),
    ('{"t":"text"}', CYAN2),
    ('{"t":"preset"}', CYAN2),
]
PACKET_DOWN = ["JPEG frame", "JPEG frame", "JPEG frame"]


def scene_how(img, d, t, dur):
    phone_cx, phone_cy = W * 0.17, H * 0.46
    lap_cx, lap_cy = W * 0.80, H * 0.42

    def phone_screen(dd, box):
        draw_mini_home(dd, box, lit_index=-1)

    def laptop_screen(dd, box):
        draw_mini_desktop(dd, box, t=t)

    phone_box = draw_phone(d, phone_cx, phone_cy, 0.9, screen_content=phone_screen)
    lap_box = draw_laptop(d, lap_cx, lap_cy, 1.05, screen_content=laptop_screen)

    # channel between them
    chan_x0 = phone_box[2] + 34
    chan_x1 = lap_box[0] - 34
    chan_y_top = H * 0.30
    chan_y_bot = H * 0.56

    # channel label
    label_alpha = ease_out_cubic(clamp01(t / 0.5))
    lbl_col = tuple(list(MUTED) + [int(255 * label_alpha)])
    draw_text_c(d, S((chan_x0 + chan_x1) / 2), S((chan_y_top + chan_y_bot) / 2 - 42),
                "one WebSocket", FONTS["label"], lbl_col)

    # faint channel guide lines
    guide_col = (BORDER[0], BORDER[1], BORDER[2], int(180 * label_alpha))
    d.line([P(chan_x0, chan_y_top), P(chan_x1, chan_y_top)], fill=guide_col, width=max(1, int(S(1))))
    d.line([P(chan_x0, chan_y_bot), P(chan_x1, chan_y_bot)], fill=guide_col, width=max(1, int(S(1))))

    # --- animated packets ---
    # top lane: laptop -> phone (cyan), JPEG frame
    # bottom lane: phone -> laptop (green), JSON control msgs
    def draw_packet(cx0, cy0, text, base_col, fnt, alpha):
        tw = text_w(d, text, fnt)
        pad_x, pad_y = 14, 8
        bw, bh = tw + S(pad_x) * 2, text_h(d, text, fnt) + S(pad_y) * 2
        col = tuple(list(base_col) + [int(220 * alpha)])
        rrect(d, [S(cx0) - bw / 2, S(cy0) - bh / 2, S(cx0) + bw / 2, S(cy0) + bh / 2],
              radius=bh * 0.28, fill=(base_col[0] // 5, base_col[1] // 5, base_col[2] // 5, int(230 * alpha)),
              outline=col, width=max(1, int(S(1.6))))
        txt_col = tuple(list(base_col) + [int(255 * alpha)])
        draw_text_c(d, S(cx0), S(cy0) - S(pad_y) * 0 + 1, text, fnt, txt_col)

    cycle = 1.9  # seconds per packet launch
    n_lanes = 3
    for lane in range(n_lanes):
        # top lane: travels laptop(right) -> phone(left)
        phase = (t - lane * cycle / n_lanes) % cycle
        travel_dur = 1.55
        if phase < travel_dur:
            e = ease_in_out(phase / travel_dur)
            x = lerp(chan_x1, chan_x0, e)
            y = chan_y_top
            a_in = clamp01(phase / 0.15)
            a_out = clamp01((travel_dur - phase) / 0.25)
            a = min(a_in, a_out) * ease_out_cubic(clamp01(t / 0.3))
            if a > 0.02:
                draw_packet(x, y, "JPEG frame", CYAN2, FONTS["mono_sm"], a)

        # bottom lane: travels phone(left) -> laptop(right), offset phase
        phase2 = (t - lane * cycle / n_lanes + cycle * 0.5) % cycle
        if phase2 < travel_dur:
            e2 = ease_in_out(phase2 / travel_dur)
            x2 = lerp(chan_x0, chan_x1, e2)
            y2 = chan_y_bot
            a_in2 = clamp01(phase2 / 0.15)
            a_out2 = clamp01((travel_dur - phase2) / 0.25)
            a2 = min(a_in2, a_out2) * ease_out_cubic(clamp01(t / 0.3))
            label = PACKET_UP[lane % len(PACKET_UP)][0]
            if a2 > 0.02:
                draw_packet(x2, y2, label, GREEN, FONTS["mono_sm"], a2)

    # side captions
    cap_alpha = ease_out_cubic(clamp01((t - 0.9) / 0.7))
    cap1_col = tuple(list(CYAN2) + [int(255 * cap_alpha)])
    cap2_col = tuple(list(GREEN) + [int(255 * cap_alpha)])

    cap1 = "screen captured with mss, JPEG-encoded, sent as binary frames"
    cap2 = "taps & keys sent as JSON, injected with pynput"
    draw_text_c(d, S(W / 2), S(chan_y_top - 78), cap1, FONTS["caption_sm"], cap1_col)
    draw_text_c(d, S(W / 2), S(chan_y_bot + 66), cap2, FONTS["caption_sm"], cap2_col)

    title_alpha = ease_out_cubic(clamp01(t / 0.4))
    draw_text_c(d, S(W / 2), S(48), "How it works", FONTS["h2"],
                tuple(list(TEXT) + [int(255 * title_alpha)]))


# ---------------------------------------------------------------------------
# SCENE 4 -- WHAT YOU CAN DO
# ---------------------------------------------------------------------------

FEATURES = [
    ("Preset buttons", "Launch Chrome, Files, Terminal", "preset"),
    ("Type on your phone", "On-screen keyboard", "keyboard"),
    ("Claude Code palette", "Ctrl+J, Shift+Tab & friends", "palette"),
    ("Pinch to zoom", "Read small text clearly", "zoom"),
]

CARD_POS = [
    (W * 0.20, H * 0.30),
    (W * 0.80, H * 0.30),
    (W * 0.20, H * 0.68),
    (W * 0.80, H * 0.68),
]


def draw_feature_icon(d, cx, cy, r, kind, col):
    lw = max(1, int(S(2.4)))
    if kind == "preset":
        # 2x2 grid of small squares
        sz = r * 0.55
        gap = r * 0.28
        for ox, oy in [(-1, -1), (1, -1), (-1, 1), (1, 1)]:
            x0 = cx + ox * (sz / 2 + gap / 2) - sz / 2
            y0 = cy + oy * (sz / 2 + gap / 2) - sz / 2
            rrect(d, [S(x0), S(y0), S(x0 + sz), S(y0 + sz)], radius=S(3), outline=col, width=lw)
    elif kind == "keyboard":
        kw, kh = r * 1.7, r * 1.0
        x0, y0 = cx - kw / 2, cy - kh / 2
        rrect(d, [S(x0), S(y0), S(x0 + kw), S(y0 + kh)], radius=S(5), outline=col, width=lw)
        rows = 3
        for row in range(rows):
            ky = y0 + kh * (0.22 + row * 0.28)
            n_keys = 4 if row < 2 else 1
            key_w = (kw * 0.7) / n_keys if row < 2 else kw * 0.5
            start_x = cx - (n_keys * key_w + (n_keys - 1) * 4) / 2 if row < 2 else cx - key_w / 2
            for k in range(n_keys):
                kx = start_x + k * (key_w + 4)
                d.rectangle([S(kx), S(ky), S(kx + key_w * 0.8), S(ky + kh * 0.12)], fill=col)
    elif kind == "palette":
        # command palette: rounded box with a ">" prompt and blinking line
        pw, ph = r * 1.8, r * 1.1
        x0, y0 = cx - pw / 2, cy - ph / 2
        rrect(d, [S(x0), S(y0), S(x0 + pw), S(y0 + ph)], radius=S(6), outline=col, width=lw)
        draw_text_c(d, S(x0 + pw * 0.16), S(y0 + ph * 0.5), "⌃J", FONTS["label_sm"], col)
        d.line([P(x0 + pw * 0.42, y0 + ph * 0.3), P(x0 + pw * 0.42, y0 + ph * 0.7)], fill=col, width=lw)
        d.rectangle([S(x0 + pw * 0.55), S(y0 + ph * 0.44), S(x0 + pw * 0.85), S(y0 + ph * 0.56)], fill=col)
    elif kind == "zoom":
        # magnifying glass
        gr = r * 0.55
        gx, gy = cx - r * 0.12, cy - r * 0.12
        d.ellipse([S(gx - gr), S(gy - gr), S(gx + gr), S(gy + gr)], outline=col, width=lw)
        hx0, hy0 = gx + gr * 0.7, gy + gr * 0.7
        hx1, hy1 = hx0 + gr * 0.9, hy0 + gr * 0.9
        d.line([P(hx0, hy0), P(hx1, hy1)], fill=col, width=lw + 2)
        # small "+" inside
        d.line([P(gx - gr * 0.4, gy), P(gx + gr * 0.4, gy)], fill=col, width=max(1, lw - 1))
        d.line([P(gx, gy - gr * 0.4), P(gx, gy + gr * 0.4)], fill=col, width=max(1, lw - 1))


def scene_do(img, d, t, dur):
    cx, cy = W / 2, H / 2

    title_alpha = ease_out_cubic(clamp01(t / 0.4))
    draw_text_c(d, S(cx), S(46), "What you can do", FONTS["h2"], tuple(list(TEXT) + [int(255 * title_alpha)]))

    lit_index = -1
    reveal_start = 0.5
    reveal_step = 0.85
    for i in range(4):
        card_t = t - (reveal_start + i * reveal_step)
        if card_t > 0:
            lit_index = i

    def phone_screen(dd, box):
        draw_mini_home(dd, box, lit_index=lit_index)

    phone_box = draw_phone(d, cx, cy + 8, 1.0, screen_content=phone_screen,
                            glow=0.5 if lit_index >= 0 else 0.0)

    card_w, card_h = 250, 92
    for i, (title, sub, kind) in enumerate(FEATURES):
        card_t = clamp01((t - (reveal_start + i * reveal_step)) / 0.55)
        if card_t <= 0.0:
            continue
        e = ease_out_cubic(card_t)
        tx, ty = CARD_POS[i]
        # slide in from outer edge toward target position
        side = -1 if tx < cx else 1
        start_x = tx + side * 70
        x = lerp(start_x, tx, e)
        y = ty
        alpha = e

        x0, y0 = x - card_w / 2, y - card_h / 2
        x1, y1 = x + card_w / 2, y + card_h / 2
        fill = (PANEL[0], PANEL[1], PANEL[2], int(235 * alpha))
        outline = (BTN_BORDER[0], BTN_BORDER[1], BTN_BORDER[2], int(255 * alpha))
        rrect(d, [S(x0), S(y0), S(x1), S(y1)], radius=S(12), fill=fill, outline=outline, width=max(1, int(S(1.4))))

        icon_col = tuple(list(CYAN2) + [int(255 * alpha)])
        icon_cx = x0 + 34
        icon_cy = (y0 + y1) / 2
        draw_feature_icon(d, icon_cx, icon_cy, 20, kind, icon_col)

        text_x = x0 + 66
        title_col = tuple(list(TEXT) + [int(255 * alpha)])
        sub_col = tuple(list(MUTED) + [int(255 * alpha)])
        d.text((S(text_x), S((y0 + y1) / 2 - 16)), title, font=FONTS["card_title"], fill=title_col, anchor="lm")
        d.text((S(text_x), S((y0 + y1) / 2 + 14)), sub, font=FONTS["card_sub"], fill=sub_col, anchor="lm")


# ---------------------------------------------------------------------------
# SCENE 5 -- NUMBERS + CTA
# ---------------------------------------------------------------------------

STATS = [
    ("917", "line server"),
    ("69 KB", "client, zero dependencies"),
    ("788 KB", "Android app"),
]


def scene_numbers(img, d, t, dur):
    cx = W / 2

    stats_top = H * 0.30
    slot_w = W / 3
    stat_alpha_all = 0.0
    for i, (num, label) in enumerate(STATS):
        start = 0.15 + i * 0.28
        a = ease_out_cubic(clamp01((t - start) / 0.5))
        if a <= 0:
            continue
        stat_alpha_all = max(stat_alpha_all, a)
        rise = lerp(16, 0, a)
        sx = slot_w * (i + 0.5)
        num_col = tuple(list(CYAN2) + [int(255 * a)])
        lbl_col = tuple(list(MUTED) + [int(255 * a)])
        draw_text_c(d, S(sx), S(stats_top - rise), num, FONTS["stat_num"], num_col)
        draw_text_c(d, S(sx), S(stats_top + 34 - rise), label, FONTS["stat_label"], lbl_col)

    line_alpha = ease_out_cubic(clamp01((t - 1.1) / 0.5))
    line_col = tuple(list(TEXT) + [int(255 * line_alpha)])
    draw_text_c(d, S(cx), S(H * 0.62), "Small enough to read in an afternoon.", FONTS["h2"], line_col)

    cta_alpha = ease_out_cubic(clamp01((t - 1.5) / 0.5))
    cta_col = tuple(list(MUTED) + [int(255 * cta_alpha)])
    cta_text = "python server/server.py --pin 1234"
    tw = text_w(d, cta_text, FONTS["cta_mono"])
    pad_x, pad_y = 20, 12
    bx0 = S(cx) - tw / 2 - S(pad_x)
    bx1 = S(cx) + tw / 2 + S(pad_x)
    by0 = S(H * 0.70)
    by1 = by0 + text_h(d, cta_text, FONTS["cta_mono"]) + S(pad_y) * 2
    if cta_alpha > 0.02:
        rrect(d, [bx0, by0, bx1, by1], radius=S(8),
              fill=(BTN[0], BTN[1], BTN[2], int(220 * cta_alpha)),
              outline=(BTN_BORDER[0], BTN_BORDER[1], BTN_BORDER[2], int(255 * cta_alpha)),
              width=max(1, int(S(1.3))))
        draw_text_c(d, S(cx), (by0 + by1) / 2, cta_text, FONTS["cta_mono"], cta_col)

    # end on a clean mini title (loop feels intentional)
    end_alpha = ease_out_cubic(clamp01((t - 2.7) / 0.9))
    if end_alpha > 0:
        draw_logo_mark(d, cx, H * 0.86, 0.55, alpha=end_alpha)
        small_title_col = tuple(list(TEXT) + [int(255 * end_alpha * 0.9)])
        draw_text_c(d, S(cx), S(H * 0.92), "pocket-desktop", FONTS["label"], small_title_col)


SCENES = [scene_title, scene_idea, scene_how, scene_do, scene_numbers]


# ---------------------------------------------------------------------------
# Frame rendering with crossfade between scenes
# ---------------------------------------------------------------------------


def render_scene_rgba(scene_fn, t, dur):
    bg_layer = Image.new("RGBA", (S(W), S(H)), tuple(list(BG) + [255]))
    d = ImageDraw.Draw(bg_layer, "RGBA")
    scene_fn(bg_layer, d, t, dur)
    return bg_layer


# Flat background frame used as the midpoint of every transition, so outgoing
# and incoming scene content never overlap -- each transition fades the
# outgoing scene down to this, then fades the incoming scene up from it.
_BG_IMG_RGB = Image.new("RGB", (S(W), S(H)), BG)


def fade_through_bg(outgoing_rgb, incoming_rgb, progress):
    """Blend two rendered scene images via the flat background instead of
    dissolving them directly into each other.

    progress: 0..1, 0 = fully outgoing, 1 = fully incoming. First half fades
    outgoing -> BG, second half fades BG -> incoming, so at no point do the
    two scenes' pixels get mixed together.
    """
    progress = clamp01(progress)
    if progress < 0.5:
        t2 = progress / 0.5
        return Image.blend(outgoing_rgb, _BG_IMG_RGB, t2)
    else:
        t2 = (progress - 0.5) / 0.5
        return Image.blend(_BG_IMG_RGB, incoming_rgb, t2)


def render_frame(global_t):
    # find current scene index and local time, handle crossfade windows
    for i, (s0, s1) in enumerate(SCENE_BOUNDS):
        if s0 <= global_t < s1 or (i == len(SCENE_BOUNDS) - 1 and global_t >= s1):
            local_t = global_t - s0
            dur = s1 - s0
            cur_idx = i
            break
    else:
        cur_idx = 0
        local_t = global_t

    dur = SCENE_BOUNDS[cur_idx][1] - SCENE_BOUNDS[cur_idx][0]
    cur_img = render_scene_rgba(SCENES[cur_idx], local_t, dur)

    # transition into next scene during last XFADE seconds
    time_to_end = dur - local_t
    if time_to_end < XFADE and cur_idx < len(SCENES) - 1:
        progress = 1.0 - smoothstep(time_to_end / XFADE)  # 0..1, 0=cur, 1=next
        next_img = render_scene_rgba(SCENES[cur_idx + 1], 0.0, SCENE_BOUNDS[cur_idx + 1][1] - SCENE_BOUNDS[cur_idx + 1][0])
        cur_img = fade_through_bg(cur_img.convert("RGB"), next_img.convert("RGB"), progress).convert("RGBA")
    # transition from previous scene during first XFADE seconds (loop-friendly + smooth in general)
    elif local_t < XFADE and cur_idx > 0:
        progress = smoothstep(local_t / XFADE)  # 0..1, 0=prev, 1=cur
        prev_dur = SCENE_BOUNDS[cur_idx - 1][1] - SCENE_BOUNDS[cur_idx - 1][0]
        prev_img = render_scene_rgba(SCENES[cur_idx - 1], prev_dur, prev_dur)
        cur_img = fade_through_bg(prev_img.convert("RGB"), cur_img.convert("RGB"), progress).convert("RGBA")

    return cur_img.convert("RGB")


def main():
    if os.path.isdir(FRAMES_DIR):
        shutil.rmtree(FRAMES_DIR)
    os.makedirs(FRAMES_DIR, exist_ok=True)

    print(f"Rendering {N_FRAMES} frames at {FPS}fps ({TOTAL:.1f}s total)...")
    for fi in range(N_FRAMES):
        gt = fi / FPS
        frame = render_frame(gt)
        frame_small = frame.resize((W, H), Image.LANCZOS)
        frame_small.save(os.path.join(FRAMES_DIR, f"{fi:05d}.png"))
        if fi % 20 == 0 or fi == N_FRAMES - 1:
            print(f"  frame {fi + 1}/{N_FRAMES}")

    print("Encoding GIF...")
    gif_cmd = [
        FFMPEG, "-y", "-framerate", str(FPS),
        "-i", os.path.join(FRAMES_DIR, "%05d.png"),
        "-vf",
        "scale=900:-1:flags=lanczos,split[a][b];"
        "[a]palettegen=max_colors=100:stats_mode=diff[p];"
        "[b][p]paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle",
        "-loop", "0",
        OUT_GIF,
    ]
    subprocess.run(gif_cmd, check=True, capture_output=True)

    print("Encoding MP4...")
    mp4_cmd = [
        FFMPEG, "-y", "-framerate", str(FPS),
        "-i", os.path.join(FRAMES_DIR, "%05d.png"),
        "-vf", "scale=1200:-2:flags=lanczos",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "23", "-preset", "medium",
        OUT_MP4,
    ]
    subprocess.run(mp4_cmd, check=True, capture_output=True)

    shutil.rmtree(FRAMES_DIR)

    for p in (OUT_GIF, OUT_MP4):
        size = os.path.getsize(p)
        print(f"{p}: {size} bytes ({size / 1024 / 1024:.2f} MB)")


if __name__ == "__main__":
    main()

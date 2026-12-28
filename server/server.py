#!/usr/bin/env python3
"""
Mobile Laptop Access - backend server.

Streams the desktop over a single WebSocket connection as JPEG binary frames
and accepts JSON control messages (mouse/keyboard/presets) to drive the
desktop remotely from a phone browser.

Wire protocol is authoritative in ../PROTOCOL.md - do not rename fields here
without updating that document and the web client in lockstep.

Runs on Windows (primary target, drives the Windows desktop via pynput) but
stays cross-platform-friendly for local testing on Linux/X11 and macOS.
"""
import argparse
import asyncio
import contextlib
import hmac
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
import stat
import sys
import threading
import time
import unicodedata
import zlib
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlsplit

import aiohttp
from aiohttp import web
from PIL import Image

# --------------------------------------------------------------------------
# Screen capture (mss) - required. Fail loudly with a helpful message if
# it's missing, since there is no meaningful degraded mode without it.
# --------------------------------------------------------------------------
try:
    import mss
except ImportError:
    print(
        "FATAL: the 'mss' package is required for screen capture.\n"
        "       Install dependencies with: pip install -r requirements.txt",
        file=sys.stderr,
    )
    raise

# --------------------------------------------------------------------------
# Input injection (pynput) - optional. On headless boxes (e.g. CI, some
# Linux servers with no X/Wayland session) importing pynput can raise. In
# that case we still want to serve video, just with input as a no-op.
# --------------------------------------------------------------------------
PYNPUT_AVAILABLE = True
try:
    from pynput.mouse import Button, Controller as MouseController
    from pynput.keyboard import Controller as KeyboardController, Key
except Exception as _pynput_err:  # pragma: no cover - environment dependent
    PYNPUT_AVAILABLE = False
    Button = None
    Key = None
    MouseController = None
    KeyboardController = None
    logging.basicConfig(level=logging.INFO)
    logging.warning(
        "pynput unavailable (%s); input control disabled - server will "
        "still stream video, but mouse/keyboard messages are no-ops.",
        _pynput_err,
    )

log = logging.getLogger("mla")

# Pillow resampling filter name moved between versions; support both.
try:
    RESAMPLE = Image.Resampling.LANCZOS
except AttributeError:  # Pillow < 9.1
    RESAMPLE = Image.LANCZOS


# ==========================================================================
# Key/button maps (protocol KEY NAMES section)
# ==========================================================================
if PYNPUT_AVAILABLE:
    KEY_MAP = {
        "enter": Key.enter,
        "esc": Key.esc,
        "tab": Key.tab,
        "backspace": Key.backspace,
        "delete": Key.delete,
        "up": Key.up,
        "down": Key.down,
        "left": Key.left,
        "right": Key.right,
        "home": Key.home,
        "end": Key.end,
        "pageup": Key.page_up,
        "pagedown": Key.page_down,
        "space": Key.space,
        "insert": Key.insert,
    }
    for _i in range(1, 13):
        KEY_MAP[f"f{_i}"] = getattr(Key, f"f{_i}")

    MODIFIER_MAP = {
        "ctrl": Key.ctrl,
        "alt": Key.alt,
        "shift": Key.shift,
        "win": Key.cmd,
    }

    BUTTON_MAP = {
        "left": Button.left,
        "right": Button.right,
        "middle": Button.middle,
    }
else:
    KEY_MAP = {}
    MODIFIER_MAP = {}
    BUTTON_MAP = {}


# ==========================================================================
# Config / client bookkeeping
# ==========================================================================
@dataclass
class Config:
    host: str
    port: int
    pin: Optional[str]
    quality: int
    fps: int
    width: int
    monitor: int
    chrome: str
    terminal: str
    claude: str
    ntfy: Optional[str] = None          # full topic URL; acts as a password, never log it
    notify_click: Optional[str] = None  # tap-to-open link, from config only
    allow_hosts: tuple = ()             # extra Host names accepted for /ws browser connections
    presets_path: Optional[str] = None  # B4: path to presets JSON file, None means no custom presets
    clipboard_read: bool = False        # B7: enable clipboard readback, requires PIN
    usage_insights_path: Optional[str] = None  # B15: local-only aggregate counter file, requires PIN


@dataclass(eq=False)
class ClientRecord:
    ws: web.WebSocketResponse
    lock: asyncio.Lock
    authed: bool
    peer: str = "?"
    preauth_count: int = 0  # pre-auth message counter, see FIX S5
    last_b7_operation: float = 0.0  # B7: timestamp of last send_text or clipboard_get for rate limit
    last_log_tail: float = 0.0      # B9: timestamp of last log_tail_get for rate limit
    last_prev_window: float = 0.0   # B6: timestamp of last prev_window for rate limit
    last_file_pull: float = 0.0     # B8: timestamp of last file_pull_request for rate limit
    last_event_arm: float = 0.0     # B11: timestamp of last event_arm for rate limit


class State:
    """Single container for all runtime-mutable server state.

    Everything here gets reassigned continuously (every capture frame,
    every control message). Keeping it as attributes on one plain object
    instead of individual app[key] entries avoids aiohttp 3.14's
    "Changing state of started or joined application is deprecated"
    warning, which fires on every `app[key] = value` performed after the
    Application has started - mutating an object's attributes is not
    affected by that warning. Constructed once in build_app, before
    web.run_app starts the app.
    """

    def __init__(self, cfg: Config):
        self.clients = set()
        self.stop_event = asyncio.Event()
        self.screen_dims = (0, 0)    # physical screen (w, h), filled in on first grab
        self.stream_dims = (0, 0)   # encoded stream (w, h) after downscale
        self.stream_info = None     # last broadcast {"t":"info", ...}
        self.target_width = cfg.width
        self.quality = cfg.quality
        self.fps = cfg.fps
        self.last_frame = None        # last encoded JPEG, sent to newly-connected clients immediately
        self.force_encode = False     # set True to bypass the checksum-skip on the next capture
        self.monitor_origin = (0, 0)  # (left, top) of the captured monitor in virtual-desktop coords
        self.preset_lock = asyncio.Lock()  # serializes presets against the shared pynput controller
        self.auth_fails = {}          # per-IP brute-force throttle state, see handle_auth
        self.capture_task = None
        self.http = None              # shared aiohttp.ClientSession for ntfy, created on startup
        self.notify_tokens = NOTIFY_BURST  # token bucket for /notify
        self.notify_stamp = time.monotonic()
        self.notify_tasks = set()
        self.custom_presets = None    # B4: compiled custom presets list, None when --presets not used
        self.clipboard_transfer_lock = asyncio.Lock()  # B7: global lock for send_text and clipboard_get
        self.log_tail = None          # B9: {id: {"label", "path"}} from startup config, None when disabled
        self.log_tail_lock = asyncio.Lock()  # B9: one log read at a time, globally
        self.file_pull = None         # B8: {id: {"alias", "path", "max_bytes"}} startup config, None when disabled
        self.file_slot = None         # B8: the single outstanding/in-flight capability (holds the open fd), None when idle
        self.event_rules = None       # B11: {poll, ttl, rules} from startup config, None when disabled
        self.event_armed = {}         # B11: server-wide armed rules {id: {base, strikes, expires}}, never persisted
        self.event_wake = asyncio.Event()
        self.event_task = None
        self.event_arm_lock = asyncio.Lock()
        self.event_unknown = 0
        self.event_tokens = EVENT_BURST
        self.event_stamp = time.monotonic()
        self.event_hour = []
        self.usage_insights = None       # B15: optional local aggregate counters only


NOTIFY_BURST = 5          # token bucket: burst size, refilled at 1 token/s
NOTIFY_MAX_BODY = 4096    # bytes
NOTIFY_MAX_CHARS = 200
NOTIFY_TIMEOUT = 5        # seconds, total, for the upstream ntfy request


# ==========================================================================
# Input controller - wraps pynput, no-ops cleanly if unavailable.
# ==========================================================================
class InputController:
    def __init__(self):
        self.available = PYNPUT_AVAILABLE
        self.mouse = MouseController() if self.available else None
        self.keyboard = KeyboardController() if self.available else None

    # -- mouse -------------------------------------------------------
    def move(self, x: float, y: float, w: int, h: int, ox: int = 0, oy: int = 0):
        if not self.available or w <= 0 or h <= 0:
            return
        # ox/oy are the captured monitor's (left, top) in virtual-desktop
        # coords - required so multi-monitor setups land taps on the right
        # monitor instead of always the primary one at (0, 0).
        self.mouse.position = (ox + round(x * w), oy + round(y * h))

    def click(self, x: float, y: float, w: int, h: int, button: str = "left", double: bool = False, ox: int = 0, oy: int = 0):
        if not self.available:
            return
        self.move(x, y, w, h, ox, oy)
        btn = BUTTON_MAP.get(button, Button.left)
        self.mouse.click(btn, 2 if double else 1)

    def down(self, x: float, y: float, w: int, h: int, button: str = "left", ox: int = 0, oy: int = 0):
        if not self.available:
            return
        self.move(x, y, w, h, ox, oy)
        self.mouse.press(BUTTON_MAP.get(button, Button.left))

    def up(self, x: float, y: float, w: int, h: int, button: str = "left", ox: int = 0, oy: int = 0):
        if not self.available:
            return
        self.move(x, y, w, h, ox, oy)
        self.mouse.release(BUTTON_MAP.get(button, Button.left))

    def scroll(self, x: float, y: float, w: int, h: int, dy: int = 0, dx: int = 0, ox: int = 0, oy: int = 0):
        if not self.available:
            return
        self.move(x, y, w, h, ox, oy)
        # pynput: positive vertical arg scrolls up. Protocol says dy>0 means
        # "scroll content down", so we negate to match.
        self.mouse.scroll(dx, -dy)

    # -- keyboard ------------------------------------------------------
    def _tap_key(self, name: str):
        """Press+release a named special/modifier key, or type it literally."""
        key_obj = KEY_MAP.get(name) or MODIFIER_MAP.get(name)
        if key_obj is not None:
            self.keyboard.press(key_obj)
            self.keyboard.release(key_obj)
        elif name:
            self.keyboard.type(name)

    def key(self, name: str):
        if not self.available:
            return
        self._tap_key(name)

    def tap_mod(self, name: str):
        """Tap a modifier key alone (used by presets, e.g. lone Win press)."""
        if not self.available:
            return
        mod = MODIFIER_MAP.get(name)
        if mod is None:
            return
        self.keyboard.press(mod)
        self.keyboard.release(mod)

    def combo(self, keys):
        if not self.available or not keys:
            return
        *mods, final = keys
        mod_keys = [MODIFIER_MAP[m] for m in mods if m in MODIFIER_MAP]
        # Track only the modifiers we actually managed to press, so a raise
        # partway through a press (or from _tap_key) never leaves an
        # unreleased modifier stuck down - a stuck Ctrl/Alt/Win corrupts
        # every subsequent keystroke until the user notices and taps it
        # again manually.
        pressed = []
        try:
            for mk in mod_keys:
                self.keyboard.press(mk)
                pressed.append(mk)
            self._tap_key(final)
        finally:
            for mk in reversed(pressed):
                self.keyboard.release(mk)

    def text(self, s: str):
        if not self.available or not s:
            return
        self.keyboard.type(s)


# ==========================================================================
# B7 Win32 helpers - Unicode injection and clipboard readback
# ==========================================================================

# Platform detection - only Windows supports SendInput and Clipboard APIs
IS_WINDOWS = sys.platform == "win32"

# B7 is functional only on Windows
B7_AVAILABLE = IS_WINDOWS and PYNPUT_AVAILABLE

def _send_unicode_text_win32(text: str) -> bool:
    """Send Unicode text via SendInput with KEYEVENTF_UNICODE.
    
    Returns True if all input records were accepted by Windows, False otherwise.
    This is a module-level function (not a method) so tests can patch it easily.
    
    Windows-only. On non-Windows, returns False immediately."""
    if not IS_WINDOWS:
        return False
        
    try:
        # Encode to UTF-16LE and emit press/release for each code unit
        utf16_units = text.encode("utf-16-le")
        
        # Each UTF-16 code unit needs 2 INPUT records (press + release)
        num_units = len(utf16_units) // 2
        num_records = num_units * 2
        
        if num_records == 0:
            return True
            
        # Define INPUT structure for keyboard events
        # This is a simplified version - full INPUT is a union
        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", ctypes.c_ushort),
                ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
            ]
            
        class INPUT(ctypes.Structure):
            _fields_ = [
                ("type", ctypes.c_ulong),  # 1 = KEYBOARD
                ("ki", KEYBDINPUT),
                ("_padding", ctypes.c_ubyte * 8),  # Pad to match union size
            ]
        
        KEYEVENTF_UNICODE = 0x0004
        KEYEVENTF_KEYUP = 0x0002
        INPUT_KEYBOARD = 1
        
        # Build INPUT records
        inputs = (INPUT * num_records)()
        for i in range(num_units):
            # Get the UTF-16 code unit (little-endian)
            code_unit = utf16_units[i*2] | (utf16_units[i*2 + 1] << 8)
            
            # Press
            inputs[i*2].type = INPUT_KEYBOARD
            inputs[i*2].ki.wVk = 0
            inputs[i*2].ki.wScan = code_unit
            inputs[i*2].ki.dwFlags = KEYEVENTF_UNICODE
            inputs[i*2].ki.time = 0
            inputs[i*2].ki.dwExtraInfo = None
            
            # Release
            inputs[i*2 + 1].type = INPUT_KEYBOARD
            inputs[i*2 + 1].ki.wVk = 0
            inputs[i*2 + 1].ki.wScan = code_unit
            inputs[i*2 + 1].ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP
            inputs[i*2 + 1].ki.time = 0
            inputs[i*2 + 1].ki.dwExtraInfo = None
        
        # Call SendInput
        user32 = ctypes.windll.user32
        sent = user32.SendInput(num_records, ctypes.byref(inputs), ctypes.sizeof(INPUT))
        
        return sent == num_records
    except Exception:
        # Any exception means failure
        return False


def _get_clipboard_text_win32() -> tuple[bool, Optional[str], str]:
    """Read CF_UNICODETEXT from Windows clipboard.
    
    Returns (success, text, error_code):
    - (True, text, ""): success
    - (False, None, "busy"): clipboard locked
    - (False, None, "no_text"): no Unicode text available
    - (False, None, "too_large"): text exceeds 16 KiB UTF-8
    - (False, None, "failed"): other failure
    
    Windows-only. On non-Windows, returns (False, None, "unsupported")."""
    if not IS_WINDOWS:
        return (False, None, "unsupported")
        
    try:
        CF_UNICODETEXT = 13
        
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        
        # Check if CF_UNICODETEXT is available
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return (False, None, "no_text")
        
        # Try to open clipboard with bounded retries
        opened = False
        for attempt in range(5):
            if user32.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.05)  # 50ms between attempts, 250ms total max
        
        if not opened:
            return (False, None, "busy")
        
        try:
            # Get clipboard data handle
            h_data = user32.GetClipboardData(CF_UNICODETEXT)
            if not h_data:
                return (False, None, "no_text")
            
            # Lock global memory
            p_data = kernel32.GlobalLock(h_data)
            if not p_data:
                return (False, None, "failed")
            
            try:
                # Read as null-terminated wide string
                text = ctypes.wstring_at(p_data)
                
                # Validate size after encoding to UTF-8
                utf8_bytes = text.encode("utf-8", errors="strict")
                if len(utf8_bytes) > 16 * 1024:
                    return (False, None, "too_large")
                
                return (True, text, "")
            finally:
                kernel32.GlobalUnlock(h_data)
        finally:
            user32.CloseClipboard()
            
    except Exception:
        # Catch any unexpected exception
        try:
            user32.CloseClipboard()
        except:
            pass
        return (False, None, "failed")


# ==========================================================================
# B4 Presets - Laptop-file configuration loader
# ==========================================================================
BUILTIN_PRESET_IDS = frozenset([
    "start", "search", "file_explorer", "chrome", "terminal", "claude",
    "switch", "task_view", "show_desktop", "close_window", "copy", "paste",
])


def load_presets_file(path: str) -> list:
    """Load and strictly validate presets JSON at startup. Returns list of
    compiled preset dicts. Exits with error on any validation failure."""
    path_obj = Path(path)
    
    # Check it's a regular file
    try:
        stat = path_obj.stat()
        if not path_obj.is_file():
            sys.exit(f"ERROR: --presets path is not a regular file: {path}")
    except FileNotFoundError:
        sys.exit(f"ERROR: --presets file not found: {path}")
    except OSError as e:
        sys.exit(f"ERROR: cannot stat --presets file: {e}")
    
    # Enforce 64 KiB cap
    if stat.st_size > 64 * 1024:
        sys.exit(f"ERROR: --presets file too large: {stat.st_size} bytes (max 64 KiB)")
    
    # Read and decode as strict UTF-8
    try:
        raw = path_obj.read_bytes()
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        sys.exit(f"ERROR: --presets file is not valid UTF-8")
    except OSError as e:
        sys.exit(f"ERROR: cannot read --presets file: {e}")
    
    # Parse JSON with duplicate-key detection
    try:
        doc = json.loads(text, strict=True, parse_constant=_reject_nan_inf)
        # Detect duplicate keys by re-parsing with object_pairs_hook
        json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except ValueError as e:
        sys.exit(f"ERROR: --presets file is not valid JSON: {e}")
    
    # Validate top-level structure
    if not isinstance(doc, dict):
        sys.exit("ERROR: --presets JSON root must be an object")
    
    version = doc.get("version")
    if version != 1:
        sys.exit(f"ERROR: --presets unsupported version: {version} (only version 1 is supported)")
    
    for key in doc:
        if key not in ("version", "presets"):
            sys.exit(f"ERROR: --presets unknown top-level key: {key!r}")
    
    presets_raw = doc.get("presets")
    if not isinstance(presets_raw, list):
        sys.exit("ERROR: --presets 'presets' field must be an array")
    
    # Validate count
    if len(presets_raw) < 1:
        sys.exit("ERROR: --presets must contain at least 1 preset")
    if len(presets_raw) > 20:
        sys.exit(f"ERROR: --presets too many presets: {len(presets_raw)} (max 20)")
    
    # Validate and compile each preset
    seen_ids = set()
    compiled = []
    
    for idx, entry in enumerate(presets_raw):
        if not isinstance(entry, dict):
            sys.exit(f"ERROR: --presets entry {idx} is not an object")
        
        # Validate id
        preset_id = entry.get("id")
        if not isinstance(preset_id, str):
            sys.exit(f"ERROR: --presets entry {idx} 'id' must be a string")
        if not re.match(r"^[a-z][a-z0-9_-]{0,31}$", preset_id):
            sys.exit(f"ERROR: --presets entry {idx} 'id' invalid: {preset_id!r}")
        if preset_id in seen_ids:
            sys.exit(f"ERROR: --presets duplicate id: {preset_id!r}")
        if preset_id in BUILTIN_PRESET_IDS:
            sys.exit(f"ERROR: --presets id collides with built-in: {preset_id!r}")
        seen_ids.add(preset_id)
        
        # Validate label
        label = entry.get("label")
        if not isinstance(label, str):
            sys.exit(f"ERROR: --presets entry {idx} 'label' must be a string")
        label = label.strip()
        if not (1 <= len(label) <= 40):
            sys.exit(f"ERROR: --presets entry {idx} 'label' must be 1-40 chars after trim")
        # Reject control chars and bidi controls
        for ch in label:
            cat = unicodedata.category(ch)
            if cat[0] == "C":  # C0, C1, Cc, Cf, ...
                sys.exit(f"ERROR: --presets entry {idx} 'label' contains control character")
            # Unicode bidi override chars
            if ch in ("\u202a", "\u202b", "\u202c", "\u202d", "\u202e", "\u2066", "\u2067", "\u2068", "\u2069"):
                sys.exit(f"ERROR: --presets entry {idx} 'label' contains bidi control character")
        
        # Validate kind
        kind = entry.get("kind")
        if kind not in ("launch", "text"):
            sys.exit(f"ERROR: --presets entry {idx} 'kind' must be 'launch' or 'text'")
        
        # Build compiled entry
        compiled_entry = {"id": preset_id, "label": label, "kind": kind}
        
        if kind == "launch":
            # Validate argv
            argv = entry.get("argv")
            if not isinstance(argv, list):
                sys.exit(f"ERROR: --presets entry {idx} 'argv' must be an array")
            if not (1 <= len(argv) <= 16):
                sys.exit(f"ERROR: --presets entry {idx} 'argv' must have 1-16 elements")
            
            total_len = 0
            validated_argv = []
            for arg_idx, arg in enumerate(argv):
                if not isinstance(arg, str):
                    sys.exit(f"ERROR: --presets entry {idx} 'argv[{arg_idx}]' must be a string")
                if not arg:
                    sys.exit(f"ERROR: --presets entry {idx} 'argv[{arg_idx}]' must not be empty")
                if len(arg) > 2048:
                    sys.exit(f"ERROR: --presets entry {idx} 'argv[{arg_idx}]' too long (max 2048 chars)")
                # Reject NUL and control chars
                for ch in arg:
                    if ord(ch) < 32 or ord(ch) == 127:
                        sys.exit(f"ERROR: --presets entry {idx} 'argv[{arg_idx}]' contains control character")
                total_len += len(arg)
                validated_argv.append(arg)
            
            if total_len > 8192:
                sys.exit(f"ERROR: --presets entry {idx} 'argv' total length exceeds 8192 chars")
            
            # Resolve argv[0] - either absolute path or bare executable via PATH
            exe = validated_argv[0]
            if os.path.isabs(exe):
                resolved = exe
            elif os.sep in exe or (os.altsep and os.altsep in exe):
                sys.exit(f"ERROR: --presets entry {idx} 'argv[0]' relative paths not allowed: {exe!r}")
            else:
                resolved = shutil.which(exe)
                if resolved is None:
                    sys.exit(f"ERROR: --presets entry {idx} 'argv[0]' not found in PATH: {exe!r}")
            
            compiled_entry["argv"] = tuple(validated_argv)
            compiled_entry["resolved_exe"] = resolved
            
            # Check for unknown keys
            for key in entry:
                if key not in ("id", "label", "kind", "argv"):
                    sys.exit(f"ERROR: --presets entry {idx} unknown key: {key!r}")
        
        elif kind == "text":
            # Validate text
            text = entry.get("text")
            if not isinstance(text, str):
                sys.exit(f"ERROR: --presets entry {idx} 'text' must be a string")
            if not (1 <= len(text) <= 512):
                sys.exit(f"ERROR: --presets entry {idx} 'text' must be 1-512 chars")
            # Reject control chars (including CR, LF, tab, NUL)
            for ch in text:
                if ord(ch) < 32 or ord(ch) == 127 or (128 <= ord(ch) < 160):
                    sys.exit(f"ERROR: --presets entry {idx} 'text' contains control character")
            
            compiled_entry["text"] = text
            
            # Check for unknown keys
            for key in entry:
                if key not in ("id", "label", "kind", "text"):
                    sys.exit(f"ERROR: --presets entry {idx} unknown key: {key!r}")
        
        compiled.append(compiled_entry)
    
    return compiled


def _reject_nan_inf(val):
    raise ValueError(f"NaN/Infinity not allowed: {val}")


def _reject_duplicate_keys(pairs):
    seen = set()
    for key, _ in pairs:
        if key in seen:
            raise ValueError(f"Duplicate key: {key!r}")
        seen.add(key)
    return dict(pairs)


# ==========================================================================
# Presets - server-side macros. Small sleeps give the OS/app time to react.
# ==========================================================================
PRESET_DELAY = 0.12
PRESET_LAUNCH_DELAY = 1.2  # extra settle time for a fresh terminal window


async def run_preset(ctl: InputController, cfg: Config, preset_id: str, state: State = None):
    """Run a built-in preset macro. Custom presets are handled separately."""
    d = PRESET_DELAY
    if preset_id in ("start", "search"):
        ctl.tap_mod("win")
    elif preset_id == "file_explorer":
        ctl.combo(["win", "e"])
    elif preset_id == "chrome":
        ctl.tap_mod("win")
        await asyncio.sleep(d)
        ctl.text(cfg.chrome)
        await asyncio.sleep(d)
        ctl.key("enter")
    elif preset_id == "terminal":
        ctl.tap_mod("win")
        await asyncio.sleep(d)
        ctl.text(cfg.terminal)
        await asyncio.sleep(d)
        ctl.key("enter")
    elif preset_id == "claude":
        ctl.tap_mod("win")
        await asyncio.sleep(d)
        ctl.text(cfg.terminal)
        await asyncio.sleep(d)
        ctl.key("enter")
        await asyncio.sleep(PRESET_LAUNCH_DELAY)
        ctl.text(cfg.claude)
        await asyncio.sleep(d)
        ctl.key("enter")
    elif preset_id == "switch":
        ctl.combo(["alt", "tab"])
    elif preset_id == "task_view":
        ctl.combo(["win", "tab"])
    elif preset_id == "show_desktop":
        ctl.combo(["win", "d"])
    elif preset_id == "close_window":
        ctl.combo(["alt", "f4"])
    elif preset_id == "copy":
        ctl.combo(["ctrl", "c"])
    elif preset_id == "paste":
        ctl.combo(["ctrl", "v"])
    else:
        raise ValueError(f"unknown preset id: {preset_id!r}")


async def run_custom_preset(ctl: InputController, preset: dict):
    """Execute one validated custom preset (launch or text)."""
    import subprocess
    
    kind = preset["kind"]
    if kind == "launch":
        # Prepare clean environment: strip pocket-desktop secrets
        env = os.environ.copy()
        for secret_key in ("ACCESS_PIN", "NTFY_URL", "NOTIFY_CLICK_URL"):
            env.pop(secret_key, None)
        
        # Launch with shell=False and the resolved argv
        subprocess.Popen(
            list(preset["argv"]),
            shell=False,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    elif kind == "text":
        # Type the fixed text exactly once, no Enter
        ctl.text(preset["text"])


async def run_preset_safe(app: web.Application, preset_id: str, origin_client: "ClientRecord" = None):
    """Fire-and-forget wrapper so a slow/broken preset never blocks the
    connection's receive loop or takes down the process.

    Presets share one pynput keyboard controller with no queuing: two
    presets running concurrently (e.g. a double-tap on the "claude" button)
    would interleave their keystrokes and corrupt what gets typed/launched.
    Rather than queue the second one (which could fire a stale preset late),
    we just drop it - a double-tap becomes a no-op instead of corruption.
    
    B4: now returns a result to the origin client via preset_result message."""
    state: State = app["state"]
    lock: asyncio.Lock = state.preset_lock
    
    if lock.locked():
        log.debug("preset %r dropped: another preset is already running", preset_id)
        if origin_client:
            await safe_send_json(origin_client, {
                "t": "preset_result",
                "id": preset_id,
                "ok": False,
                "code": "busy",
            })
        return
    
    async with lock:
        # Find the preset: check custom first, then built-ins
        custom_presets = state.custom_presets or []
        custom = next((p for p in custom_presets if p["id"] == preset_id), None)
        
        if custom is None and preset_id not in BUILTIN_PRESET_IDS:
            # Unknown preset
            if origin_client:
                await safe_send_json(origin_client, {
                    "t": "preset_result",
                    "id": preset_id,
                    "ok": False,
                    "code": "not_found",
                })
            return
        
        try:
            if custom:
                await run_custom_preset(app["ctl"], custom)
            else:
                await run_preset(app["ctl"], app["cfg"], preset_id, state)
            
            # Success
            if origin_client:
                await safe_send_json(origin_client, {
                    "t": "preset_result",
                    "id": preset_id,
                    "ok": True,
                })
        except Exception:
            log.exception("preset %r failed", preset_id)
            # Fixed error response, no details
            if origin_client:
                await safe_send_json(origin_client, {
                    "t": "preset_result",
                    "id": preset_id,
                    "ok": False,
                    "code": "failed",
                })


# ==========================================================================
# Screen capture (runs blocking mss calls in the default thread-pool executor)
# ==========================================================================
_thread_local = threading.local()


def _get_sct():
    sct = getattr(_thread_local, "sct", None)
    if sct is None:
        # mss.mss() is deprecated in mss 10.x in favor of mss.MSS; prefer the
        # new class when available while staying compatible with older mss
        # releases that only have the mss() factory function.
        sct = (getattr(mss, "MSS", None) or mss.mss)()
        _thread_local.sct = sct
    return sct


def _grab_frame(monitor_idx: int):
    """Blocking: grab the current frame for the configured monitor. Runs in
    a worker thread; each thread keeps its own mss instance (not thread-safe
    to share across threads). Returns (shot, monitor_dict, checksum) - the
    monitor dict carries "left"/"top", needed to map input coords into
    virtual-desktop space on multi-monitor setups. The checksum (adler32 of
    the raw frame bytes) is computed here too, off the event loop, since it's
    an ~8MB scan every capture and would otherwise block the loop thread."""
    sct = _get_sct()
    monitors = sct.monitors
    idx = monitor_idx if 0 <= monitor_idx < len(monitors) else 1
    shot = sct.grab(monitors[idx])
    checksum = zlib.adler32(shot.raw)
    return shot, monitors[idx], checksum


def _encode_jpeg(raw: bytes, screen_w: int, screen_h: int, target_width: int, quality: int):
    """Blocking: BGRA -> RGB, downscale-only to target_width, JPEG-encode.
    Returns (jpeg_bytes, stream_w, stream_h)."""
    img = Image.frombytes("RGBA", (screen_w, screen_h), raw, "raw", "BGRA")
    img = img.convert("RGB")
    scale = 1.0
    if screen_w > 0 and target_width and target_width < screen_w:
        scale = target_width / float(screen_w)
    if scale < 1.0:
        stream_w = max(1, round(screen_w * scale))
        stream_h = max(1, round(screen_h * scale))
        img = img.resize((stream_w, stream_h), RESAMPLE)
    else:
        stream_w, stream_h = screen_w, screen_h
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue(), stream_w, stream_h


async def capture_loop(app: web.Application):
    """Single background task: grab -> (maybe) encode -> broadcast, forever."""
    loop = asyncio.get_event_loop()
    state: State = app["state"]
    stop_event: asyncio.Event = state.stop_event
    last_checksum = None

    while not stop_event.is_set():
        if not any(c.authed for c in state.clients):
            # Nobody to stream to - idle instead of burning CPU capturing/encoding.
            # Reset last_checksum so the next connect gets a fresh frame right away.
            last_checksum = None
            await asyncio.sleep(0.3)
            continue

        t0 = loop.time()
        try:
            shot, mon, checksum = await loop.run_in_executor(None, _grab_frame, app["cfg"].monitor)
        except Exception:
            log.exception("screen capture failed; retrying in 1s")
            await asyncio.sleep(1.0)
            continue

        # Everything below (encode + broadcast) is wrapped too: on
        # sleep/resume or a resolution change mid-grab, Image.frombytes can
        # raise (e.g. buffer size no longer matches screen_w/h) and we must
        # not let that propagate out of the loop - that would silently kill
        # the capture task forever and freeze the stream for every client.
        try:
            state.monitor_origin = (mon["left"], mon["top"])
            screen_w, screen_h = shot.size
            raw = shot.raw
            dims_changed = state.screen_dims != (screen_w, screen_h)
            if dims_changed:
                state.screen_dims = (screen_w, screen_h)

            force = state.force_encode
            if checksum == last_checksum and not dims_changed and not force:
                # Nothing changed on screen - idle longer to save CPU/bandwidth.
                idle_sleep = max(0.25, 2.0 / max(state.fps, 1))
                await asyncio.sleep(idle_sleep)
                continue
            state.force_encode = False
            last_checksum = checksum

            target_width = state.target_width
            quality = state.quality
            jpeg_bytes, stream_w, stream_h = await loop.run_in_executor(
                None, _encode_jpeg, raw, screen_w, screen_h, target_width, quality
            )
            state.last_frame = jpeg_bytes

            info_changed = dims_changed or state.stream_dims != (stream_w, stream_h)
            state.stream_dims = (stream_w, stream_h)
            if info_changed or state.stream_info is None:
                info = {
                    "t": "info", "w": screen_w, "h": screen_h, "sw": stream_w, "sh": stream_h,
                    # Live stream settings so a newly-connected/reconnecting client can
                    # sync its quality/fps/width sliders to what the server is actually doing.
                    "q": {"quality": state.quality, "fps": state.fps, "width": state.target_width},
                }
                state.stream_info = info
                await broadcast_json(app, info)

            await broadcast_bytes(app, jpeg_bytes)
        except Exception:
            log.exception("capture loop iteration failed; skipping this frame")
            await asyncio.sleep(0.05)
            continue

        elapsed = loop.time() - t0
        target_dt = 1.0 / max(state.fps, 1)
        await asyncio.sleep(max(0.0, target_dt - elapsed))


# ==========================================================================
# Safe send helpers - every ws.send_* call goes through the connection's
# lock so the broadcast task and this connection's own replies never
# interleave writes on the same socket.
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


async def safe_close(client: ClientRecord):
    try:
        async with client.lock:
            if not client.ws.closed:
                await client.ws.close()
    except Exception:
        log.debug("close failed for %s", client.peer, exc_info=True)


async def broadcast_json(app: web.Application, obj: dict):
    for c in list(app["state"].clients):
        if c.authed:
            await safe_send_json(c, obj)


async def broadcast_bytes(app: web.Application, data: bytes):
    for c in list(app["state"].clients):
        if c.authed:
            await safe_send_bytes(c, data)


# ==========================================================================
# B15 usage insights - explicit local-only aggregate counters
# ==========================================================================
USAGE_INSIGHTS_MAX_BYTES = 4 * 1024
USAGE_INSIGHTS_SUMMARY_MAX_BYTES = 1024
USAGE_INSIGHT_MAX_COUNT = 1_000_000_000
USAGE_INSIGHT_COUNTERS = (
    "prev_window", "send_text", "clipboard_snapshot", "file_pull",
    "log_snapshot", "event_rule_arm", "event_rule_disarm",
)
USAGE_INSIGHT_LABELS = {
    "prev_window": "Previous window",
    "send_text": "Send text",
    "clipboard_snapshot": "Clipboard snapshot",
    "file_pull": "File pull",
    "log_snapshot": "Log snapshot",
    "event_rule_arm": "Arm event rule",
    "event_rule_disarm": "Disarm event rule",
}
_USAGE_MONTH_RE = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")


class UsageInsights:
    """Server-local aggregate state. It never contains request content or IDs."""

    def __init__(self, path: str):
        self.path = path
        self.months = {}
        self.available = True
        self.reason = ""
        self.dirty = False
        self.last_flush = 0.0
        self.flush_task = None


def _usage_month_now() -> str:
    return date.today().strftime("%Y-%m")


def _usage_previous_months(current: str) -> tuple:
    year, month = (int(part) for part in current.split("-"))
    values = []
    for _ in range(3):
        values.append("%04d-%02d" % (year, month))
        month -= 1
        if month == 0:
            year -= 1
            month = 12
    return tuple(values)


def _usage_retain_months(months: dict, current: str = None) -> bool:
    keep = set(_usage_previous_months(current or _usage_month_now()))
    changed = False
    for key in list(months):
        if key not in keep:
            del months[key]
            changed = True
    return changed


def _usage_file_stat_or_raise(path: str):
    listed = os.lstat(path)
    if (not stat.S_ISREG(listed.st_mode) or listed.st_nlink != 1
            or getattr(listed, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
        raise OSError
    return listed


def _read_usage_insights_safely(path: str) -> bytes:
    """Read one unlinked regular state file through an identity-stable fd."""
    before = _usage_file_stat_or_raise(path)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        after_open = _usage_file_stat_or_raise(path)
        if not os.path.samestat(before, opened) or not os.path.samestat(opened, after_open):
            raise OSError
        raw = b""
        while len(raw) <= USAGE_INSIGHTS_MAX_BYTES:
            chunk = os.read(fd, USAGE_INSIGHTS_MAX_BYTES + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
        after_read = _usage_file_stat_or_raise(path)
        if not os.path.samestat(opened, after_read):
            raise OSError
        return raw
    finally:
        os.close(fd)


def _usage_path_or_exit(path: str) -> str:
    if not isinstance(path, str) or not path or "\x00" in path or not os.path.isabs(path):
        sys.exit("ERROR: --usage-insights must be an absolute local file path outside web/")
    normalized = path.replace("\\", "/")
    if normalized.startswith("//") or ".." in normalized.split("/"):
        sys.exit("ERROR: --usage-insights must be an absolute local file path outside web/")
    candidate = os.path.abspath(path)
    parent = os.path.dirname(candidate)
    try:
        if (not os.path.isdir(parent)
                or os.path.normcase(os.path.realpath(parent)) != os.path.normcase(parent)):
            raise OSError
        if os.path.lexists(candidate):
            _usage_file_stat_or_raise(candidate)
            if os.path.normcase(os.path.realpath(candidate)) != os.path.normcase(candidate):
                raise OSError
        web_dir = os.path.realpath(Path(__file__).resolve().parent.parent / "web")
        if os.path.commonpath([os.path.normcase(candidate), os.path.normcase(web_dir)]) == os.path.normcase(web_dir):
            raise OSError
    except (OSError, ValueError):
        sys.exit("ERROR: --usage-insights path rejected")
    return candidate


def _usage_doc_or_raise(raw: bytes) -> dict:
    if len(raw) > USAGE_INSIGHTS_MAX_BYTES:
        raise ValueError
    text = raw.decode("utf-8", errors="strict")
    doc = json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_nan_inf)
    if not isinstance(doc, dict) or set(doc) != {"version", "months"} or doc["version"] != 1:
        raise ValueError
    months = doc["months"]
    if not isinstance(months, dict) or len(months) > 3:
        raise ValueError
    for month, counters in months.items():
        if not isinstance(month, str) or not _USAGE_MONTH_RE.fullmatch(month):
            raise ValueError
        if not isinstance(counters, dict) or set(counters) != set(USAGE_INSIGHT_COUNTERS):
            raise ValueError
        for value in counters.values():
            if type(value) is not int or not (0 <= value <= USAGE_INSIGHT_MAX_COUNT):
                raise ValueError
    return doc


def _usage_document(store: UsageInsights) -> bytes:
    doc = {"version": 1, "months": store.months}
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    if len(raw) > USAGE_INSIGHTS_MAX_BYTES:
        raise OSError
    return raw


def _write_usage_insights(store: UsageInsights):
    raw = _usage_document(store)
    directory, name = os.path.dirname(store.path), os.path.basename(store.path)
    if os.path.lexists(store.path):
        _usage_file_stat_or_raise(store.path)
    temp = os.path.join(directory, ".%s.%s.tmp" % (name, secrets.token_hex(8)))
    fd = None
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as output:
            fd = None
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp, store.path)
        _usage_file_stat_or_raise(store.path)
        with contextlib.suppress(OSError):
            os.chmod(store.path, 0o600)
    finally:
        if fd is not None:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)


def load_usage_insights_state(path: str) -> UsageInsights:
    store = UsageInsights(_usage_path_or_exit(path))
    if not os.path.exists(store.path):
        return store
    try:
        doc = _usage_doc_or_raise(_read_usage_insights_safely(store.path))
        store.months = doc["months"]
        if _usage_retain_months(store.months):
            _write_usage_insights(store)
    except (OSError, UnicodeError, ValueError, TypeError):
        store.available = False
        store.reason = "unavailable"
        store.months = {}
    return store


def _schedule_usage_flush(app: web.Application):
    store = app["state"].usage_insights
    if store is None or not store.available or not store.dirty:
        return
    if store.flush_task is None or store.flush_task.done():
        delay = max(0.0, 60.0 - (time.monotonic() - store.last_flush))
        store.flush_task = asyncio.get_running_loop().create_task(_flush_usage_after(app, delay))


def record_usage_insight(app: web.Application, counter: str, month: str = None):
    if counter not in USAGE_INSIGHT_COUNTERS:
        raise ValueError("unknown usage insight counter")
    store = app["state"].usage_insights
    if store is None or not store.available:
        return
    current = month or _usage_month_now()
    if not _USAGE_MONTH_RE.fullmatch(current):
        raise ValueError("invalid usage month")
    _usage_retain_months(store.months, current)
    bucket = store.months.setdefault(current, {name: 0 for name in USAGE_INSIGHT_COUNTERS})
    if bucket[counter] < USAGE_INSIGHT_MAX_COUNT:
        bucket[counter] += 1
    store.dirty = True
    _schedule_usage_flush(app)


async def _flush_usage_after(app: web.Application, delay: float):
    if delay:
        await asyncio.sleep(delay)
    await flush_usage_insights(app)


async def flush_usage_insights(app: web.Application):
    store = app["state"].usage_insights
    if store is None or not store.available:
        return
    if _usage_retain_months(store.months):
        store.dirty = True
    if not store.dirty:
        return
    try:
        await asyncio.to_thread(_write_usage_insights, store)
    except Exception:
        store.available = False
        store.reason = "unavailable"
        store.dirty = False
        return
    store.dirty = False
    store.last_flush = time.monotonic()


def _usage_summary(store: UsageInsights) -> dict:
    if not store.available:
        return {"t": "usage_insights_summary", "status": "unavailable"}
    if _usage_retain_months(store.months):
        store.dirty = True
    totals = {name: 0 for name in USAGE_INSIGHT_COUNTERS}
    for bucket in store.months.values():
        for name in USAGE_INSIGHT_COUNTERS:
            totals[name] += bucket[name]
    items = [{"label": USAGE_INSIGHT_LABELS[name], "count": totals[name]} for name in USAGE_INSIGHT_COUNTERS]
    coverage = "three-month window complete" if len(store.months) == 3 else "partial three-month window"
    summary = {"t": "usage_insights_summary", "status": "ok", "coverage": coverage, "items": items}
    if len(json.dumps(summary, separators=(",", ":")).encode("utf-8")) > USAGE_INSIGHTS_SUMMARY_MAX_BYTES:
        return {"t": "usage_insights_summary", "status": "unavailable"}
    return summary


async def send_usage_insights_capability(app: web.Application, client: ClientRecord):
    if app["state"].usage_insights is not None:
        await safe_send_json(client, {"t": "usage_insights_capability"})


async def handle_usage_insights(app: web.Application, client: ClientRecord, msg: dict):
    if set(msg) != {"t"}:
        await safe_send_json(client, {"t": "usage_insights_result", "status": "invalid_request"})
        return
    summary = _usage_summary(app["state"].usage_insights)
    _schedule_usage_flush(app)
    await safe_send_json(client, summary)


async def handle_usage_insights_clear(app: web.Application, client: ClientRecord, msg: dict):
    if set(msg) != {"t"}:
        await safe_send_json(client, {"t": "usage_insights_result", "status": "invalid_request"})
        return
    store = app["state"].usage_insights
    if not store.available:
        await safe_send_json(client, {"t": "usage_insights_clear_result", "status": "unavailable"})
        return
    store.months = {}
    store.dirty = True
    await flush_usage_insights(app)
    status = "ok" if store.available else "unavailable"
    await safe_send_json(client, {"t": "usage_insights_clear_result", "status": status})
    await safe_send_json(client, _usage_summary(store))


# ==========================================================================
# B7 message handlers - safe text transfer and clipboard readback
# ==========================================================================

async def send_b7_capabilities(app: web.Application, client: ClientRecord):
    """Send B7 capability advertisement after authentication."""
    cfg: Config = app["cfg"]
    
    capabilities = []
    
    # send_text is available only on Windows with pynput
    if B7_AVAILABLE:
        capabilities.append("send_text")
    
    # clipboard_read requires explicit flag and Windows platform
    if cfg.clipboard_read and B7_AVAILABLE:
        capabilities.append("clipboard_read")
    
    # Only send if there are capabilities to advertise
    if capabilities:
        await safe_send_json(client, {"t": "capabilities", "items": capabilities})


def _validate_send_text(msg: dict) -> tuple[bool, Optional[str], str]:
    """Validate send_text message.
    
    Returns (valid, text, error_code):
    - (True, text, ""): valid
    - (False, None, "invalid_text"): validation error
    - (False, None, "too_large"): exceeds 16 KiB UTF-8
    - (False, None, "unsupported"): platform not supported
    """
    # Check exact keys
    if set(msg.keys()) != {"t", "text"}:
        return (False, None, "invalid_text")
    
    # Must be a string
    text = msg.get("text")
    if not isinstance(text, str):
        return (False, None, "invalid_text")
    
    # Must not be empty
    if not text:
        return (False, None, "invalid_text")
    
    # Encode to UTF-8 and check size
    try:
        utf8_bytes = text.encode("utf-8", errors="strict")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return (False, None, "invalid_text")
    
    if len(utf8_bytes) > 16 * 1024:
        return (False, None, "too_large")
    
    # Check for control characters (C0 and C1)
    for ch in text:
        code = ord(ch)
        # C0 controls: 0x00-0x1F (except we might allow some)
        # C1 controls: 0x80-0x9F
        # Reject: NUL(0x00), TAB(0x09), LF(0x0A), CR(0x0D), DEL(0x7F)
        if code == 0x00 or code == 0x09 or code == 0x0A or code == 0x0D or code == 0x7F:
            return (False, None, "invalid_text")
        # Reject all other C0 and C1 controls
        if (0x00 <= code <= 0x1F) or (0x80 <= code <= 0x9F):
            return (False, None, "invalid_text")
    
    return (True, text, "")


async def handle_prev_window(app: web.Application, ctl, client: ClientRecord, msg: dict):
    """B6-Lite: one fixed Alt+Tab. No window metadata is read, logged or returned."""
    async def reply(code=None):
        out = {"t": "prev_window_result", "ok": code is None}
        if code:
            out["code"] = code
        await safe_send_json(client, out)

    if set(msg) != {"t"}:
        return await reply("invalid_request")
    now = time.monotonic()
    if now - client.last_prev_window < 1.0:
        return await reply("rate_limited")
    if not ctl.available:
        return await reply("unsupported")
    client.last_prev_window = now
    try:
        ctl.combo(["alt", "tab"])
    except Exception:
        return await reply("failed")
    record_usage_insight(app, "prev_window")
    await reply()


async def handle_send_text(app: web.Application, client: ClientRecord, msg: dict):
    """Handle send_text message: Unicode injection without Enter."""
    state: State = app["state"]
    
    # Rate limit check
    now = time.monotonic()
    if now - client.last_b7_operation < 1.0:
        await safe_send_json(client, {"t": "send_text_result", "ok": False, "code": "rate_limited"})
        return
    
    # Platform check
    if not B7_AVAILABLE:
        await safe_send_json(client, {"t": "send_text_result", "ok": False, "code": "unsupported"})
        return
    
    # Validation
    valid, text, error_code = _validate_send_text(msg)
    if not valid:
        await safe_send_json(client, {"t": "send_text_result", "ok": False, "code": error_code})
        return
    
    # Try to acquire global lock (non-blocking)
    if state.clipboard_transfer_lock.locked():
        await safe_send_json(client, {"t": "send_text_result", "ok": False, "code": "busy"})
        return
    
    async with state.clipboard_transfer_lock:
        client.last_b7_operation = now
        
        # Run SendInput in a thread to avoid blocking the event loop
        success = await asyncio.to_thread(_send_unicode_text_win32, text)
        
        if success:
            record_usage_insight(app, "send_text")
            await safe_send_json(client, {"t": "send_text_result", "ok": True})
        else:
            await safe_send_json(client, {"t": "send_text_result", "ok": False, "code": "failed"})


async def handle_clipboard_get(app: web.Application, client: ClientRecord, msg: dict):
    """Handle clipboard_get message: snapshot of CF_UNICODETEXT."""
    cfg: Config = app["cfg"]
    state: State = app["state"]
    
    # Check if feature is enabled
    if not cfg.clipboard_read:
        await safe_send_json(client, {"t": "clipboard_result", "ok": False, "code": "disabled"})
        return
    
    # Platform check
    if not B7_AVAILABLE:
        await safe_send_json(client, {"t": "clipboard_result", "ok": False, "code": "unsupported"})
        return
    
    # Validate exact keys
    if set(msg.keys()) != {"t"}:
        await safe_send_json(client, {"t": "clipboard_result", "ok": False, "code": "failed"})
        return
    
    # Rate limit check
    now = time.monotonic()
    if now - client.last_b7_operation < 1.0:
        await safe_send_json(client, {"t": "clipboard_result", "ok": False, "code": "rate_limited"})
        return
    
    # Try to acquire global lock (non-blocking)
    if state.clipboard_transfer_lock.locked():
        await safe_send_json(client, {"t": "clipboard_result", "ok": False, "code": "busy"})
        return
    
    async with state.clipboard_transfer_lock:
        client.last_b7_operation = now
        
        # Run clipboard read in a thread
        success, text, error_code = await asyncio.to_thread(_get_clipboard_text_win32)
        
        if success:
            record_usage_insight(app, "clipboard_snapshot")
            await safe_send_json(client, {"t": "clipboard_result", "ok": True, "text": text})
        else:
            await safe_send_json(client, {"t": "clipboard_result", "ok": False, "code": error_code})


# ==========================================================================
# B9-Lite log tail - operator-allowlisted files, manual bounded snapshots
# ==========================================================================
LOG_TAIL_MAX_ENTRIES = 8
LOG_TAIL_MAX_LINES = 200
LOG_TAIL_MAX_SCAN = 64 * 1024
LOG_TAIL_MAX_OUT = 8 * 1024
LOG_TAIL_MAX_CONFIG = 64 * 1024
_BIDI = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f\u061c")


def _log_tail_label_ok(label: str) -> bool:
    return all(unicodedata.category(c)[0] != "C" and c not in _BIDI for c in label)


def _resolve_allowlist_path(raw, web_dir: str, fail: str) -> str:
    """Validate one operator-configured absolute path and return its canonical
    form. Shared by the B9 log-tail and B8 file-pull loaders so the most
    security-critical path checks live in exactly one place. Rejects anything
    that is not a plain absolute path to an existing regular file whose exact
    spelling resolves to itself (no symlink/junction/reparse redirect, no UNC,
    no ``..``, nothing under ``web/``). Calls ``sys.exit(fail)`` on any problem;
    ``fail`` must never contain the path."""
    if not isinstance(raw, str) or not raw or "\x00" in raw or not os.path.isabs(raw):
        sys.exit(fail)
    norm = raw.replace("\\", "/")
    if norm.startswith("//") or ".." in norm.split("/"):
        sys.exit(fail)
    try:
        lst = os.lstat(raw)  # final component must itself be a regular file (no symlink)
        if not stat.S_ISREG(lst.st_mode):
            sys.exit(fail)
        if getattr(lst, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            sys.exit(fail)
        canon = os.path.realpath(raw)
    except OSError:
        sys.exit(fail)
    if os.path.normcase(canon) != os.path.normcase(os.path.abspath(raw)):
        sys.exit(fail)  # a parent link/junction redirects it; require the exact spelling
    try:
        if os.path.commonpath([os.path.normcase(canon), os.path.normcase(web_dir)]) == os.path.normcase(web_dir):
            sys.exit(fail)
    except ValueError:
        pass  # different drives: cannot be under web/
    return canon


def load_log_tail_config(path: str) -> dict:
    """Strictly load the startup-only log allowlist. Returns {id: {label, path}}
    with canonical absolute paths. Exits on any problem; messages name the
    entry id at most, never a path."""
    try:
        cfg_path = Path(path)
        st = cfg_path.stat()
        if not cfg_path.is_file():
            sys.exit("ERROR: --log-tail-config is not a regular file")
        if st.st_size > LOG_TAIL_MAX_CONFIG:
            sys.exit("ERROR: --log-tail-config too large (max 64 KiB)")
        text = cfg_path.read_bytes().decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        sys.exit("ERROR: --log-tail-config is not valid UTF-8")
    except OSError:
        sys.exit("ERROR: cannot read --log-tail-config")
    try:
        doc = json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_nan_inf)
    except ValueError:
        sys.exit("ERROR: --log-tail-config is not valid JSON")
    if not isinstance(doc, dict) or set(doc) != {"version", "logs"} or doc["version"] != 1:
        sys.exit("ERROR: --log-tail-config must be an object with version 1 and logs")
    logs = doc["logs"]
    if not isinstance(logs, list) or not (1 <= len(logs) <= LOG_TAIL_MAX_ENTRIES):
        sys.exit("ERROR: --log-tail-config logs must have 1-8 entries")
    web_dir = os.path.realpath(Path(__file__).resolve().parent.parent / "web")
    out = {}
    for idx, e in enumerate(logs):
        if not isinstance(e, dict) or set(e) != {"id", "label", "path"}:
            sys.exit(f"ERROR: --log-tail-config entry {idx} must have exactly id, label, path")
        lid, label, raw = e["id"], e["label"], e["path"]
        if not isinstance(lid, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", lid):
            sys.exit(f"ERROR: --log-tail-config entry {idx} id invalid")
        if lid in out:
            sys.exit(f"ERROR: --log-tail-config duplicate id {lid}")
        if not isinstance(label, str) or not (1 <= len(label.strip()) <= 40) or not _log_tail_label_ok(label.strip()):
            sys.exit(f"ERROR: --log-tail-config {lid}: label invalid")
        fail = f"ERROR: --log-tail-config {lid}: path rejected"
        canon = _resolve_allowlist_path(raw, web_dir, fail)
        out[lid] = {"label": label.strip(), "path": canon}
    cfg_real = os.path.realpath(path)
    try:
        if os.path.commonpath([os.path.normcase(cfg_real), os.path.normcase(web_dir)]) == os.path.normcase(web_dir):
            sys.exit("ERROR: --log-tail-config must not be under web/")
    except ValueError:
        pass
    return out


def _open_log_safely(canon: str) -> int:
    """Open the canonical path read-only; raise OSError unless the path still
    is that exact regular file (no link, same identity before and after open)."""
    lst = os.lstat(canon)
    if not stat.S_ISREG(lst.st_mode):
        raise OSError("not regular")
    if getattr(lst, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        raise OSError("reparse")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(canon, flags)
    try:
        st1 = os.fstat(fd)
        if not stat.S_ISREG(st1.st_mode) or not st1.st_ino:
            raise OSError("identity")
        if os.path.normcase(os.path.realpath(canon)) != os.path.normcase(canon):
            raise OSError("moved")
        st2 = os.lstat(canon)
        if not stat.S_ISREG(st2.st_mode) or not os.path.samestat(st1, st2):
            raise OSError("swapped")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _render_log_tail(data: bytes, nlines: int, from_start: bool):
    """Bytes -> (code, text, shown_lines, clipped). UTF-8 only, controls escaped."""
    clipped = False
    if b"\x00" in data:
        return ("not_text", "", 0, False)
    if not from_start:
        i = data.find(b"\n")
        if i >= 0:
            data = data[i + 1:]
        else:
            clipped = True
            k = 0
            while k < 3 and k < len(data) and 0x80 <= data[k] <= 0xBF:
                k += 1
            data = data[k:]
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return ("not_text", "", 0, False)
    text = text.replace("\r\n", "\n")
    if text.endswith("\n"):
        text = text[:-1]
    lines = text.split("\n") if text else []
    lines = lines[-nlines:]

    def esc(ch):
        if ch == "\t":
            return ch
        o = ord(ch)
        if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp", "Cs") or ch in _BIDI:
            return "\\x%02x" % o if o < 256 else "\\u%04x" % o
        return ch

    lines = ["".join(esc(c) for c in ln) for ln in lines]
    while len(lines) > 1 and len("\n".join(lines).encode("utf-8")) > LOG_TAIL_MAX_OUT:
        lines.pop(0)
        clipped = True
    out = "\n".join(lines)
    raw = out.encode("utf-8")
    if len(raw) > LOG_TAIL_MAX_OUT:
        out = raw[-LOG_TAIL_MAX_OUT:].decode("utf-8", errors="ignore")
        clipped = True
    return ("ok", out, len(lines), clipped)


def _read_log_tail(canon: str, nlines: int):
    """Blocking bounded read (run via asyncio.to_thread). Fixed failure codes only."""
    try:
        fd = _open_log_safely(canon)
    except OSError:
        return ("read_failed", "", 0, False)
    try:
        size = os.fstat(fd).st_size
        start = max(0, size - LOG_TAIL_MAX_SCAN)
        os.lseek(fd, start, os.SEEK_SET)
        chunks, got = [], 0
        while got < LOG_TAIL_MAX_SCAN:
            b = os.read(fd, LOG_TAIL_MAX_SCAN - got)
            if not b:
                break
            chunks.append(b)
            got += len(b)
    except OSError:
        return ("read_failed", "", 0, False)
    finally:
        os.close(fd)
    return _render_log_tail(b"".join(chunks), nlines, start == 0)


async def send_log_tail_catalog(app: web.Application, client: ClientRecord):
    table = app["state"].log_tail
    if table:
        items = [{"id": k, "label": v["label"]} for k, v in table.items()]
        await safe_send_json(client, {"t": "log_tail_catalog", "items": items})


async def handle_log_tail_get(app: web.Application, client: ClientRecord, msg: dict):
    """Unicast only: never use broadcast_json here."""
    state: State = app["state"]

    async def fail(code):
        await safe_send_json(client, {"t": "log_tail_result", "ok": False, "code": code})

    lid, n = msg.get("id"), msg.get("lines")
    if (set(msg) != {"t", "id", "lines"} or not isinstance(lid, str)
            or type(n) is not int or not (1 <= n <= LOG_TAIL_MAX_LINES)
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", lid)):
        return await fail("invalid_request")
    entry = state.log_tail.get(lid)
    if entry is None:
        return await fail("not_found")
    now = time.monotonic()
    if now - client.last_log_tail < 1.0:
        return await fail("rate_limited")
    if state.log_tail_lock.locked():
        return await fail("busy")
    async with state.log_tail_lock:
        client.last_log_tail = now
        try:
            code, text, shown, clipped = await asyncio.to_thread(_read_log_tail, entry["path"], n)
        except Exception:
            code, text, shown, clipped = "read_failed", "", 0, False
    if code != "ok":
        return await fail(code)
    record_usage_insight(app, "log_snapshot")
    await safe_send_json(client, {"t": "log_tail_result", "ok": True, "id": lid,
                                  "text": text, "lines": shown, "clipped": clipped})


# ==========================================================================
# B8-Lite file pull - operator-allowlisted exact files, one-use capability
# over the authenticated WS, redeemed once on a Host-defended HTTP GET.
#
# Bytes never ride the WS binary channel (that is the JPEG frame path). The
# phone supplies no path: it names a catalog id over the authed socket, the
# server opens and verifies the file with the same opened-handle discipline
# as B9 (_open_log_safely), mints a short-lived single-use token bound to
# that already-open fd, and streams from that fd on GET /file. No
# web.FileResponse / sendfile-by-path: those reopen by name at send time and
# reintroduce the TOCTOU the opened-handle check exists to close.
# ==========================================================================
FILE_PULL_MAX_ENTRIES = 16
FILE_PULL_MAX_BYTES = 5 * 1024 * 1024   # 5 MiB hard global cap
FILE_PULL_CHUNK = 64 * 1024             # stream buffer; memory is O(chunk)
FILE_PULL_MAX_CONFIG = 64 * 1024
FILE_PULL_TOKEN_TTL = 15.0              # seconds a minted capability stays valid
FILE_PULL_MAX_ALIAS = 128

# Positive allowlist of passive file extensions. Active web content
# (HTML/SVG/XML/JS/WASM) and executables are excluded by construction: an
# extension not in this set is rejected at startup. Bytes are always served
# as application/octet-stream with attachment + nosniff, so nothing here is
# ever rendered inline from the app origin.
FILE_PULL_ALLOWED_EXT = frozenset({
    ".txt", ".log", ".csv", ".tsv", ".json", ".md", ".markdown",
    ".pdf", ".xlsx", ".xls", ".docx", ".png", ".jpg", ".jpeg", ".webp", ".gif",
})
# Windows reserved device names (any extension) - never a safe download alias.
_WIN_RESERVED = frozenset(
    ["con", "prn", "aux", "nul"]
    + ["com%d" % i for i in range(1, 10)]
    + ["lpt%d" % i for i in range(1, 10)]
)


def _file_alias_ok(alias: str) -> bool:
    """A download alias must be a bare, passive-typed basename with no path,
    control, bidi, or reserved-device content."""
    if not isinstance(alias, str) or not (1 <= len(alias) <= FILE_PULL_MAX_ALIAS):
        return False
    if any(c in alias for c in "/\\:\x00") or "\r" in alias or "\n" in alias:
        return False
    if not _log_tail_label_ok(alias):  # no control / bidi characters
        return False
    if alias != alias.strip() or alias.endswith(".") or alias.endswith(" "):
        return False
    stem, ext = os.path.splitext(alias)
    if ext.lower() not in FILE_PULL_ALLOWED_EXT:
        return False
    if stem.split(".")[0].lower() in _WIN_RESERVED:
        return False
    return True


def load_file_pull_config(path: str) -> dict:
    """Strictly load the startup-only file-pull allowlist. Returns
    {id: {alias, path, max_bytes}} with canonical absolute paths. Exits on any
    problem; messages name the entry id at most, never a path. Reuses the
    shared path validator (_resolve_allowlist_path) so the file-safety rules
    are identical to B9's."""
    try:
        cfg_path = Path(path)
        st = cfg_path.stat()
        if not cfg_path.is_file():
            sys.exit("ERROR: --file-pull-config is not a regular file")
        if st.st_size > FILE_PULL_MAX_CONFIG:
            sys.exit("ERROR: --file-pull-config too large (max 64 KiB)")
        text = cfg_path.read_bytes().decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        sys.exit("ERROR: --file-pull-config is not valid UTF-8")
    except OSError:
        sys.exit("ERROR: cannot read --file-pull-config")
    try:
        doc = json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_nan_inf)
    except ValueError:
        sys.exit("ERROR: --file-pull-config is not valid JSON")
    if not isinstance(doc, dict) or set(doc) != {"version", "files"} or doc["version"] != 1:
        sys.exit("ERROR: --file-pull-config must be an object with version 1 and files")
    files = doc["files"]
    if not isinstance(files, list) or not (1 <= len(files) <= FILE_PULL_MAX_ENTRIES):
        sys.exit("ERROR: --file-pull-config files must have 1-16 entries")
    web_dir = os.path.realpath(Path(__file__).resolve().parent.parent / "web")
    out = {}
    for idx, e in enumerate(files):
        if not isinstance(e, dict) or not {"id", "alias", "path"} <= set(e) or not set(e) <= {"id", "alias", "path", "max_bytes"}:
            sys.exit(f"ERROR: --file-pull-config entry {idx} keys must be id, alias, path and optional max_bytes")
        fid, alias, raw = e["id"], e["alias"], e["path"]
        if not isinstance(fid, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", fid):
            sys.exit(f"ERROR: --file-pull-config entry {idx} id invalid")
        if fid in out:
            sys.exit(f"ERROR: --file-pull-config duplicate id {fid}")
        if not _file_alias_ok(alias):
            sys.exit(f"ERROR: --file-pull-config {fid}: alias invalid or not a passive file type")
        max_bytes = e.get("max_bytes", FILE_PULL_MAX_BYTES)
        if type(max_bytes) is not int or not (1 <= max_bytes <= FILE_PULL_MAX_BYTES):
            sys.exit(f"ERROR: --file-pull-config {fid}: max_bytes must be 1..{FILE_PULL_MAX_BYTES}")
        fail = f"ERROR: --file-pull-config {fid}: path rejected"
        canon = _resolve_allowlist_path(raw, web_dir, fail)
        # The served file's own extension must be a passive type too, so an
        # active-content file cannot be hidden behind a passive-looking alias.
        if os.path.splitext(canon)[1].lower() not in FILE_PULL_ALLOWED_EXT:
            sys.exit(fail)
        out[fid] = {"alias": alias, "path": canon, "max_bytes": max_bytes}
    cfg_real = os.path.realpath(path)
    try:
        if os.path.commonpath([os.path.normcase(cfg_real), os.path.normcase(web_dir)]) == os.path.normcase(web_dir):
            sys.exit("ERROR: --file-pull-config must not be under web/")
    except ValueError:
        pass
    return out


def _file_pull_clear(state: "State"):
    """Drop the single outstanding capability and close its held fd, if any."""
    slot = state.file_slot
    state.file_slot = None
    if slot is not None:
        with contextlib.suppress(OSError):
            os.close(slot["fd"])


def _content_disposition(alias: str) -> str:
    """RFC 6266 attachment disposition: an ASCII fallback plus a UTF-8
    filename*. The alias is already validated to a safe bare basename."""
    ascii_fallback = alias.encode("ascii", "replace").decode("ascii").replace('"', "_").replace("\\", "_")
    return "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (ascii_fallback, quote(alias, safe=""))


async def send_file_pull_catalog(app: web.Application, client: ClientRecord):
    table = app["state"].file_pull
    if table:
        items = [{"id": k, "alias": v["alias"], "size": None} for k, v in table.items()]
        await safe_send_json(client, {"t": "file_catalog", "items": items})


async def handle_file_pull_request(app: web.Application, client: ClientRecord, msg: dict):
    """Mint a one-use capability for an exact allowlisted file. Unicast only.
    Opens and verifies the file here (B9 opened-handle discipline), then holds
    that fd with the token so GET /file streams the already-verified handle."""
    state: State = app["state"]

    async def fail(code):
        await safe_send_json(client, {"t": "file_pull_result", "ok": False, "code": code})

    fid = msg.get("id")
    if (set(msg) != {"t", "id"} or not isinstance(fid, str)
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", fid)):
        return await fail("invalid_request")
    entry = state.file_pull.get(fid)
    if entry is None:
        return await fail("not_found")
    now = time.monotonic()
    if now - client.last_file_pull < 1.0:
        return await fail("rate_limited")
    # One transfer/outstanding capability globally (memory-tight host). An
    # expired leftover is reclaimed rather than blocking a fresh request.
    if state.file_slot is not None:
        if now >= state.file_slot["expires"]:
            _file_pull_clear(state)
        else:
            return await fail("busy")
    client.last_file_pull = now
    try:
        fd = _open_log_safely(entry["path"])  # shared opened-handle verifier
    except OSError:
        return await fail("unavailable")
    try:
        size = os.fstat(fd).st_size
    except OSError:
        with contextlib.suppress(OSError):
            os.close(fd)
        return await fail("unavailable")
    cap = min(entry["max_bytes"], FILE_PULL_MAX_BYTES)
    if size > cap:
        with contextlib.suppress(OSError):
            os.close(fd)
        return await fail("too_large")
    token = secrets.token_urlsafe(32)  # ~256 bits
    state.file_slot = {
        "token": token,
        "fd": fd,
        "alias": entry["alias"],
        "size": size,
        "cap": cap,
        "peer": _auth_ip_key(client.peer),
        "client": client,
        "expires": now + FILE_PULL_TOKEN_TTL,
        "consumed": False,
    }
    record_usage_insight(app, "file_pull")
    await safe_send_json(client, {"t": "file_pull_token", "id": fid, "token": token,
                                  "alias": entry["alias"], "size": size,
                                  "ttl": int(FILE_PULL_TOKEN_TTL)})


async def handle_file_get(request: web.Request):
    """Redeem a capability once and stream the verified fd. Every failure
    (no/bad/expired/replayed token, wrong peer, forbidden Host) returns one
    fixed non-leaking error and no bytes - a caller cannot tell them apart."""
    app = request.app
    state: State = app["state"]
    forbidden = web.HTTPForbidden(text="forbidden")

    if not state.file_pull:
        raise web.HTTPNotFound(text="not found")
    if _file_route_forbidden(request):
        raise forbidden

    token = request.headers.get("X-File-Token", "")
    slot = state.file_slot
    now = time.monotonic()
    if (slot is None or slot["consumed"] or now >= slot["expires"]
            or not isinstance(token, str) or not token
            or not hmac.compare_digest(token, slot["token"])
            or _file_remote_ip(request) != slot["peer"]):
        raise forbidden
    # Correct, live, single-use token from the minting peer: consume it now so
    # a replay (even mid-stream) and any concurrent mint both see it gone.
    slot["consumed"] = True
    state.file_slot = None
    fd, alias, size, cap = slot["fd"], slot["alias"], slot["size"], slot["cap"]

    resp = web.StreamResponse(status=200, headers={
        "Content-Type": "application/octet-stream",
        "Content-Disposition": _content_disposition(alias),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Referrer-Policy": "no-referrer",
    })
    loop = asyncio.get_event_loop()
    try:
        await resp.prepare(request)
        remaining = min(size, cap)  # authorized length; stop here even if the file grew
        os.lseek(fd, 0, os.SEEK_SET)
        while remaining > 0:
            chunk = await loop.run_in_executor(None, os.read, fd, min(FILE_PULL_CHUNK, remaining))
            if not chunk:
                break
            await resp.write(chunk)
            remaining -= len(chunk)
        await resp.write_eof()
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    return resp


def _file_remote_ip(request: web.Request) -> str:
    peer = request.transport.get_extra_info("peername") if request.transport else None
    if peer:
        return str(peer[0]).split("%")[0]
    return str(request.remote or "?")


def _file_route_forbidden(request: web.Request) -> Optional[str]:
    """Defense in depth for the download route. The capability is the real
    gate; this adds the same DNS-rebinding Host defense /ws has, and applies
    it even when there is no Origin (a top-level download navigation)."""
    reason = origin_rejection(request)  # rejects a mismatched Origin when present
    if reason:
        return reason
    split = _split_hostport(request.headers.get("Host", ""), 80)
    if not split or not split[0]:
        return "missing or malformed Host"
    host = split[0]
    me = socket.gethostname().lower()
    allowed = {"localhost", me, me.split(".")[0]} | set(request.app["cfg"].allow_hosts)
    if not (_is_ip_literal(host) or host in allowed):
        return "Host name is not allowed"
    return None


# ==========================================================================
# Stream parameter updates ({"t":"q", ...})
# ==========================================================================
# ==========================================================================
# B11 event rules - Windows-only, operator-defined, one-shot rules. The phone
# only arms/disarms configured ids; outputs are the operator label + fixed suffix.
# ==========================================================================
EVENT_MAX_RULES = 8
EVENT_BURST = 3            # notification burst, refilled at 1 per 60 s
EVENT_HOURLY = 20          # hard cap per rolling hour
EVENT_PROBE_TIMEOUT = 2.0  # seconds
EVENT_MAX_UNKNOWN = 3      # consecutive unknown polls before everything disarms
EVENT_SUFFIX = {"process": "process exited", "window": "window state changed"}
EVENT_PORT_SUFFIX = {"stops": "service stopped listening", "starts": "service started listening"}
EVENT_KEYS = {"process": {"image"}, "window": {"title_contains", "fire_on"}, "port": {"port", "fire_on"}}
_EVENT_ID_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def _probe_events_unsupported(need_procs: bool, need_titles: bool, need_ports: bool = False) -> dict:
    raise NotImplementedError


def _listen_ports_from_table(raw: bytes, v6: bool) -> set:
    """Local ports from a GetExtendedTcpTable owner-PID listener buffer (at most 4096 rows).
    Reads the local port of each row and nothing else; the PID and addresses are never looked at."""
    stride, off = (56, 20) if v6 else (24, 8)
    if len(raw) < 4:
        raise OSError
    n = int.from_bytes(raw[:4], "little")
    if n > 4096 or len(raw) < 4 + n * stride:
        raise OSError
    return {int.from_bytes(raw[4 + i * stride + off:6 + i * stride + off], "big") for i in range(n)}


def _probe_events_win32(need_procs: bool, need_titles: bool, need_ports: bool = False) -> dict:
    """Stdlib ctypes probe: <=4096 lowercased image names, <=500 visible titles of <=256 chars,
    and the set of locally listening TCP ports read from the system table."""
    import ctypes
    from ctypes import wintypes
    out = {}
    if need_procs:
        class PE32(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]
        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PE32)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        snap = k32.CreateToolhelp32Snapshot(0x2, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            raise OSError
        names = set()
        try:
            pe = PE32()
            pe.dwSize = ctypes.sizeof(PE32)
            ok = k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok and len(names) < 4096:
                names.add(pe.szExeFile.lower())
                ok = k32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            k32.CloseHandle(snap)
        out["procs"] = names
    if need_titles:
        u32 = ctypes.windll.user32
        cb_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        # Explicit prototypes: a 64-bit HWND must not be marshalled as a C int.
        u32.EnumWindows.argtypes = [cb_t, wintypes.LPARAM]
        u32.EnumWindows.restype = wintypes.BOOL
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL
        u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetWindowTextW.restype = ctypes.c_int
        titles = []
        state = {"err": False, "capped": False}
        buf = ctypes.create_unicode_buffer(257)

        def cb(hwnd, _):
            try:
                if u32.IsWindowVisible(hwnd) and u32.GetWindowTextW(hwnd, buf, 257):
                    titles.append(buf.value[:256])
                if len(titles) >= 500:
                    state["capped"] = True
                    return False
                return True
            except Exception:
                # ctypes would swallow this and stop with a partial list.
                state["err"] = True
                return False
        ok = u32.EnumWindows(cb_t(cb), 0)
        if state["err"] or not (ok or state["capped"]):
            raise OSError  # unknown, never a partial list that could fire
        out["titles"] = titles
    if need_ports:
        ip = ctypes.windll.iphlpapi
        ip.GetExtendedTcpTable.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                                           wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
        ip.GetExtendedTcpTable.restype = wintypes.DWORD
        ports = set()
        for fam in (2, 23):  # AF_INET, AF_INET6; class 3 = listeners only
            size = wintypes.DWORD(0)
            ip.GetExtendedTcpTable(None, ctypes.byref(size), False, fam, 3, 0)
            for _ in range(3):  # the table can grow between the size query and the read
                buf = ctypes.create_string_buffer(size.value + 4096)
                size = wintypes.DWORD(len(buf))
                if ip.GetExtendedTcpTable(buf, ctypes.byref(size), False, fam, 3, 0) == 0:
                    ports |= _listen_ports_from_table(buf.raw[:size.value], fam == 23)
                    break
            else:
                raise OSError
        out["ports"] = ports
    return out


_probe_events = _probe_events_win32 if sys.platform == "win32" else _probe_events_unsupported


def _event_fold(s: str) -> str:
    return unicodedata.normalize("NFC", s).casefold()


def load_event_rules_config(path: str, server_port: Optional[int] = None) -> dict:
    """Strict startup-only loader. Exit messages name an index or id, never a value."""
    if _probe_events is _probe_events_unsupported:
        sys.exit("ERROR: --event-rules-config needs a Windows server")
    try:
        cfg_path = Path(path)
        if not cfg_path.is_file() or cfg_path.stat().st_size > LOG_TAIL_MAX_CONFIG:
            sys.exit("ERROR: --event-rules-config must be a regular file of at most 64 KiB")
        doc = json.loads(cfg_path.read_bytes().decode("utf-8"),
                         object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_nan_inf)
    except (OSError, ValueError):  # includes UnicodeDecodeError
        sys.exit("ERROR: --event-rules-config is unreadable, not UTF-8 or not valid JSON")
    opt = {"poll_seconds", "max_armed_minutes"}
    if not isinstance(doc, dict) or doc.get("version") != 1 or not ({"version", "rules"} <= set(doc) <= {"version", "rules"} | opt):
        sys.exit("ERROR: --event-rules-config must be an object with version 1 and rules")
    poll, mins = doc.get("poll_seconds", 5), doc.get("max_armed_minutes", 720)
    if type(poll) is not int or not (2 <= poll <= 60):
        sys.exit("ERROR: --event-rules-config poll_seconds must be 2-60")
    if type(mins) is not int or not (1 <= mins <= 1440):
        sys.exit("ERROR: --event-rules-config max_armed_minutes must be 1-1440")
    rules = doc["rules"]
    if not isinstance(rules, list) or not (1 <= len(rules) <= EVENT_MAX_RULES):
        sys.exit("ERROR: --event-rules-config rules must have 1-8 entries")
    out = {}
    for idx, e in enumerate(rules):
        if not isinstance(e, dict) or not isinstance(e.get("kind"), str) or e["kind"] not in EVENT_KEYS:
            sys.exit(f"ERROR: --event-rules-config entry {idx} kind invalid")
        kind = e["kind"]
        keys = {"id", "label", "kind"} | EVENT_KEYS[kind]
        if set(e) != keys:
            sys.exit(f"ERROR: --event-rules-config entry {idx} has wrong keys")
        rid, label = e["id"], e["label"]
        if not isinstance(rid, str) or not _EVENT_ID_RE.fullmatch(rid):
            sys.exit(f"ERROR: --event-rules-config entry {idx} id invalid")
        if rid in out:
            sys.exit(f"ERROR: --event-rules-config duplicate id {rid}")
        if not isinstance(label, str) or not (1 <= len(label.strip()) <= 40) or not _log_tail_label_ok(label.strip()):
            sys.exit(f"ERROR: --event-rules-config {rid}: label invalid")
        r = {"label": label.strip(), "kind": kind}
        if kind == "process":
            img = e["image"]
            if (not isinstance(img, str) or not re.fullmatch(r"[A-Za-z0-9._ -]{1,64}", img)
                    or not img.lower().endswith((".exe", ".com"))):
                sys.exit(f"ERROR: --event-rules-config {rid}: image invalid")
            r["image"] = img.lower()
        elif kind == "port":
            port, fire = e["port"], e["fire_on"]
            if type(port) is not int or not (1024 <= port <= 65535) or fire not in EVENT_PORT_SUFFIX:
                sys.exit(f"ERROR: --event-rules-config {rid}: port rule invalid")
            if port == server_port:
                sys.exit(f"ERROR: --event-rules-config {rid}: port rule cannot watch the server's own port")
            r["port"], r["fire_on"], r["suffix"] = port, fire, EVENT_PORT_SUFFIX[fire]
        else:
            tc, fire = e["title_contains"], e["fire_on"]
            if (not isinstance(tc, str) or not (3 <= len(tc.strip()) and len(tc) <= 64)
                    or not _log_tail_label_ok(tc) or fire not in ("match_ends", "match_starts")):
                sys.exit(f"ERROR: --event-rules-config {rid}: window rule invalid")
            r["needle"], r["fire_on"] = _event_fold(tc), fire
        out[rid] = r
    if Path(__file__).resolve().parent.parent / "web" in Path(os.path.realpath(path)).parents:
        sys.exit("ERROR: --event-rules-config must not be under web/")
    return {"poll": poll, "ttl": mins * 60, "rules": out}


def _event_catalog(state: "State") -> dict:
    return {"t": "event_rules", "items": [
        {"id": k, "label": v["label"], "kind": v["kind"], "armed": k in state.event_armed}
        for k, v in state.event_rules["rules"].items()]}


async def send_event_rules_catalog(app: web.Application, client: ClientRecord):
    if app["state"].event_rules:
        await safe_send_json(client, _event_catalog(app["state"]))


async def _event_probe(state: "State", rids) -> Optional[dict]:
    """One bounded probe for the kinds needed. None = unknown."""
    kinds = {state.event_rules["rules"][r]["kind"] for r in rids}
    want_p, want_t, want_n = "process" in kinds, "window" in kinds, "port" in kinds
    try:
        args = (want_p, want_t, True) if want_n else (want_p, want_t)  # older two-argument probes keep working
        res = await asyncio.wait_for(asyncio.to_thread(_probe_events, *args), EVENT_PROBE_TIMEOUT)
        if (want_p and not (isinstance(res.get("procs"), set) and res["procs"])) or \
                (want_t and not (isinstance(res.get("titles"), list) and res["titles"])) or \
                (want_n and not (isinstance(res.get("ports"), set) and res["ports"])):
            return None  # empty = locked/disconnected session: unknown, never a flip
        return res
    except Exception as e:
        log.warning("event probe failed: %s", type(e).__name__)  # class only
        return None


def _event_observe(rule: dict, res: dict) -> bool:
    if rule["kind"] == "process":
        return rule["image"] in res["procs"]
    if rule["kind"] == "port":
        return rule["port"] in res["ports"]
    return any(rule["needle"] in _event_fold(t) for t in res["titles"] if isinstance(t, str))


def _event_expects_present(rule: dict) -> bool:
    """Arming baseline: True when the thing must exist now for the rule to fire on its going away."""
    return rule["kind"] == "process" or rule["fire_on"] in ("match_ends", "stops")


async def event_notify(app: web.Application, label: str, suffix: str):
    """Global caps: burst 3 (refill 1/min), 20 per rolling hour."""
    state: State = app["state"]
    now = time.monotonic()
    state.event_tokens = min(EVENT_BURST, state.event_tokens + (now - state.event_stamp) / 60.0)
    state.event_stamp = now
    state.event_hour = [t for t in state.event_hour if now - t < 3600.0]
    if state.event_tokens < 1 or len(state.event_hour) >= EVENT_HOURLY:
        log.warning("event notification dropped (rate cap)")
        return
    state.event_tokens -= 1
    state.event_hour.append(now)
    if app["cfg"].ntfy and state.http:
        await _send_ntfy(app, f"{label}: {suffix}")


async def event_step(app: web.Application, now: float):
    """One poll. `now` is injected so tests drive time."""
    state: State = app["state"]
    changed = False
    for rid in [r for r, a in state.event_armed.items() if now >= a["expires"]]:
        del state.event_armed[rid]
        changed = True
    if state.event_armed:
        res = await _event_probe(state, list(state.event_armed))
        if res is None:
            state.event_unknown += 1
            for a in state.event_armed.values():
                a["strikes"] = 0
            if state.event_unknown >= EVENT_MAX_UNKNOWN:
                state.event_armed.clear()
                state.event_unknown = 0
                changed = True
        else:
            state.event_unknown = 0
            fired = []
            for rid, a in state.event_armed.items():
                a["strikes"] = a["strikes"] + 1 if _event_observe(state.event_rules["rules"][rid], res) != a["base"] else 0
                if a["strikes"] >= 2:
                    fired.append(rid)
            for rid in fired:
                del state.event_armed[rid]
                rule = state.event_rules["rules"][rid]
                await broadcast_json(app, {"t": "event_fired", "id": rid, "label": rule["label"]})
                await event_notify(app, rule["label"], rule.get("suffix") or EVENT_SUFFIX[rule["kind"]])
                changed = True
    if changed:
        await broadcast_json(app, _event_catalog(state))


async def event_watch_loop(app: web.Application):
    state: State = app["state"]
    while not state.stop_event.is_set():
        if not state.event_armed:
            state.event_wake.clear()  # parked: no timers, no probes
            await state.event_wake.wait()
            continue
        try:
            await event_step(app, time.monotonic())
        except Exception as e:
            log.warning("event step failed: %s", type(e).__name__)
            state.event_armed.clear()  # fail closed, no notification
            await broadcast_json(app, _event_catalog(state))  # clients stop showing Armed
            continue  # parks on the wake event; re-arming restarts probing
        await asyncio.sleep(state.event_rules["poll"])


async def handle_event_arm(app: web.Application, client: ClientRecord, msg: dict):
    state: State = app["state"]

    async def reply(ok, code, rid=None):
        r = {"t": "event_arm_result", "ok": ok, "code": code}
        if rid:
            r["id"] = rid  # only ever a configured id, never client input
        await safe_send_json(client, r)

    rid, on = msg.get("id"), msg.get("on")
    if (set(msg) != {"t", "id", "on"} or type(on) is not bool or not isinstance(rid, str)
            or not _EVENT_ID_RE.fullmatch(rid)):
        return await reply(False, "invalid_request")
    now = time.monotonic()
    if now - client.last_event_arm < 1.0:
        return await reply(False, "rate")
    client.last_event_arm = now
    rule = state.event_rules["rules"].get(rid)
    if rule is None:
        return await reply(False, "unknown_id")
    if (rid in state.event_armed) == on:
        return await reply(False, "already")
    if not on:
        del state.event_armed[rid]
    else:
        if state.event_arm_lock.locked():
            return await reply(False, "busy")
        async with state.event_arm_lock:
            res = await _event_probe(state, [rid])
            if res is None or rid in state.event_armed:
                return await reply(False, "not_available")
            seen = _event_observe(rule, res)
            if seen != _event_expects_present(rule):
                return await reply(False, "not_available")  # baseline must be the opposite of fire_on
            state.event_armed[rid] = {"base": seen, "strikes": 0, "expires": time.monotonic() + state.event_rules["ttl"]}
        if state.event_task is None or state.event_task.done():
            state.event_task = asyncio.get_running_loop().create_task(event_watch_loop(app))
        state.event_wake.set()
    record_usage_insight(app, "event_rule_arm" if on else "event_rule_disarm")
    await reply(True, "ok", rid)
    await broadcast_json(app, _event_catalog(state))


def update_stream_params(app: web.Application, msg: dict):
    state: State = app["state"]
    if msg.get("width"):
        state.target_width = max(160, min(3840, int(msg["width"])))
    if msg.get("quality"):
        state.quality = max(1, min(95, int(msg["quality"])))
    if msg.get("fps"):
        state.fps = max(1, min(30, int(msg["fps"])))
    # Force the next capture to re-encode even if the checksum is unchanged,
    # so a quality/width/fps change takes effect immediately on a static screen.
    state.force_encode = True


# ==========================================================================
# WebSocket message handling
# ==========================================================================
def _auth_ip_key(peer: str) -> str:
    """Best-effort strip of a ':<port>' suffix from a peer string for use as
    an auth-throttle bucket key. IPv6 addresses have multiple colons, so only
    strip when there's exactly one (an IPv4 host:port pair) - anything else
    (bare IPv4, IPv6, "?") is used as-is."""
    if peer.count(":") == 1:
        host, _, _ = peer.partition(":")
        return host
    return peer


async def handle_auth(app: web.Application, client: ClientRecord, msg: dict):
    cfg: Config = app["cfg"]
    state: State = app["state"]
    if not cfg.pin:
        # No PIN configured: any auth message is a no-op ok.
        client.authed = True
        await safe_send_json(client, {"t": "auth_ok"})
        # B7: Send capabilities after auth (even in no-PIN mode)
        await send_b7_capabilities(app, client)
        await send_usage_insights_capability(app, client)
        return

    fails: dict = state.auth_fails
    ip = _auth_ip_key(client.peer)
    now = time.monotonic()
    entry = fails.get(ip)
    if entry and now < entry["until"]:
        # Still locked out from too many recent failures - don't even bother
        # checking the PIN.
        await safe_send_json(client, {"t": "auth_fail"})
        await safe_close(client)
        return

    # Constant-time compare: `==` on strings short-circuits on the first
    # mismatched character, which leaks how many leading digits were correct
    # via response timing over enough attempts. hmac.compare_digest doesn't.
    if hmac.compare_digest(str(msg.get("pin", "")), cfg.pin):
        fails.pop(ip, None)
        client.authed = True
        await safe_send_json(client, {"t": "auth_ok"})
        # B7: Send capabilities after successful auth
        await send_b7_capabilities(app, client)
        await send_usage_insights_capability(app, client)
        await send_log_tail_catalog(app, client)  # B9
        await send_file_pull_catalog(app, client)  # B8
        await send_event_rules_catalog(app, client)  # B11
        # B4: Send custom presets list after successful auth
        if state.custom_presets:
            items = [{"id": p["id"], "label": p["label"]} for p in state.custom_presets]
            await safe_send_json(client, {"t": "presets", "items": items})
        if state.stream_info:
            await safe_send_json(client, state.stream_info)
        if state.last_frame:
            await safe_send_bytes(client, state.last_frame)
    else:
        count = entry["count"] + 1 if entry else 1
        until = entry["until"] if entry else 0.0
        if count >= 5:
            # Lock this IP out for 30s after 5 straight failures.
            until = now + 30.0
        fails[ip] = {"count": count, "until": until}
        # Small growing delay before replying - turns a 4-digit PIN brute
        # force from "seconds" into "impractical" even before the lockout
        # kicks in.
        await asyncio.sleep(min(2.0, 0.3 * count))
        await safe_send_json(client, {"t": "auth_fail"})
        await safe_close(client)


async def handle_text_message(app: web.Application, client: ClientRecord, raw: str):
    ctl: InputController = app["ctl"]

    try:
        msg = json.loads(raw)
    except (ValueError, TypeError):
        await safe_send_json(client, {"t": "error", "msg": "invalid json"})
        return

    def preauth_over_cap() -> bool:
        # Cap how many messages an unauthenticated peer gets to send us -
        # otherwise they can stream junk at us indefinitely pre-auth.
        client.preauth_count += 1
        if client.preauth_count > 20:
            log.warning("closing %s: too many pre-auth messages", client.peer)
            return True
        return False

    if not isinstance(msg, dict):
        # Valid JSON that is not an object (list, number, string, null...):
        # fixed reply only, and it counts toward the same pre-auth cap.
        if not client.authed and preauth_over_cap():
            await safe_close(client)
            return
        await safe_send_json(client, {"t": "error", "msg": "invalid message"})
        return

    t = msg.get("t")

    if t == "auth":
        await handle_auth(app, client, msg)
        return

    if not client.authed:
        # Ignore all input until a valid auth message arrives.
        if preauth_over_cap():
            await safe_close(client)
        return

    state: State = app["state"]
    sw, sh = state.screen_dims  # physical screen dims for coordinate mapping
    ox, oy = state.monitor_origin  # captured monitor's origin in virtual-desktop coords

    if t == "move":
        ctl.move(float(msg.get("x", 0)), float(msg.get("y", 0)), sw, sh, ox=ox, oy=oy)
    elif t == "click":
        ctl.click(
            float(msg.get("x", 0)), float(msg.get("y", 0)), sw, sh,
            msg.get("button", "left"), bool(msg.get("double", False)), ox=ox, oy=oy,
        )
    elif t == "down":
        ctl.down(float(msg.get("x", 0)), float(msg.get("y", 0)), sw, sh, msg.get("button", "left"), ox=ox, oy=oy)
    elif t == "up":
        ctl.up(float(msg.get("x", 0)), float(msg.get("y", 0)), sw, sh, msg.get("button", "left"), ox=ox, oy=oy)
    elif t == "scroll":
        ctl.scroll(
            float(msg.get("x", 0.5)), float(msg.get("y", 0.5)), sw, sh,
            int(msg.get("dy", 0)), int(msg.get("dx", 0)), ox=ox, oy=oy,
        )
    elif t == "key":
        ctl.key(str(msg.get("key", "")))
    elif t == "combo":
        ctl.combo(list(msg.get("keys", [])))
    elif t == "text":
        ctl.text(str(msg.get("text", "")))
    elif t == "preset":
        # B4: Run as a background task with strict validation and result reporting
        preset_id = msg.get("id")
        if not isinstance(preset_id, str):
            await safe_send_json(client, {"t": "error", "msg": "preset id must be a string"})
            return
        if not (1 <= len(preset_id) <= 32):
            await safe_send_json(client, {"t": "error", "msg": "preset id invalid length"})
            return
        asyncio.create_task(run_preset_safe(app, preset_id, origin_client=client))
    elif t == "q":
        update_stream_params(app, msg)
    elif t == "ping":
        await safe_send_json(client, {"t": "pong"})
    elif t == "prev_window":
        # B6-Lite: fixed Previous window action, unicast fixed result
        await handle_prev_window(app, ctl, client, msg)
    elif t == "send_text":
        # B7: Unicode text injection without Enter
        await handle_send_text(app, client, msg)
    elif t == "clipboard_get":
        # B7: Clipboard readback
        await handle_clipboard_get(app, client, msg)
    elif t == "log_tail_get" and state.log_tail:
        # B9: bounded manual snapshot, unicast to the requester only
        await handle_log_tail_get(app, client, msg)
    elif t == "file_pull_request" and state.file_pull:
        # B8: mint a one-use download capability, unicast to the requester only
        await handle_file_pull_request(app, client, msg)
    elif t == "event_arm" and state.event_rules:
        # B11: arm/disarm a configured rule id; the only phone-controlled input
        await handle_event_arm(app, client, msg)
    elif t == "usage_insights" and state.usage_insights:
        await handle_usage_insights(app, client, msg)
    elif t == "usage_insights_clear" and state.usage_insights:
        await handle_usage_insights_clear(app, client, msg)
    else:
        await safe_send_json(client, {"t": "error", "msg": f"unknown message type: {t!r}"})


def _split_hostport(netloc: str, default_port: int):
    """(lowercase hostname without IPv6 brackets, port) or None if malformed."""
    try:
        u = urlsplit("//" + netloc)
        return (u.hostname or ""), (u.port or default_port)
    except ValueError:
        return None


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def origin_rejection(request: web.Request) -> Optional[str]:
    """Return a reason string if a browser-origin /ws request must be refused.

    No Origin header means a non-browser client (tools, scripts): allowed.
    With an Origin, its host:port must equal Host's, and Host must be an IP
    literal, localhost, this machine's name, or listed via --allow-host. The
    Host rule is what stops DNS rebinding, where Origin and Host both carry
    the attacker's name and would otherwise match."""
    origin = request.headers.get("Origin")
    if origin is None:
        return None
    try:
        o = urlsplit(origin)
        scheme = o.scheme.lower()
    except ValueError:
        return "malformed Origin"
    if scheme not in ("http", "https") or not o.hostname:
        return "Origin is not an http(s) origin"
    default_port = 443 if scheme == "https" else 80
    try:
        o_hp = (o.hostname, o.port or default_port)
    except ValueError:
        return "malformed Origin"
    h_hp = _split_hostport(request.headers.get("Host", ""), default_port)
    if not h_hp or not h_hp[0]:
        return "missing or malformed Host"
    if o_hp != h_hp:
        return "Origin does not match Host"
    host = h_hp[0]
    me = socket.gethostname().lower()
    allowed = {"localhost", me, me.split(".")[0]} | set(request.app["cfg"].allow_hosts)
    if not (_is_ip_literal(host) or host in allowed):
        return "Host name is not allowed (see --allow-host)"
    return None


async def ws_handler(request: web.Request):
    reason = origin_rejection(request)
    if reason:
        # Refused before the upgrade and before any PIN handling, so it never
        # counts against the auth throttle.
        log.warning(
            "rejected /ws from %s: %s (Origin=%.100r Host=%.100r)",
            request.remote, reason, request.headers.get("Origin"), request.headers.get("Host"),
        )
        raise web.HTTPForbidden(text="forbidden origin")
    # Control messages are tiny JSON; 64KiB is generous headroom while still
    # blocking someone from flooding us with multi-MB "frames" pretending to
    # be control text.
    ws = web.WebSocketResponse(heartbeat=30, max_msg_size=64 * 1024)
    await ws.prepare(request)

    app = request.app
    cfg: Config = app["cfg"]
    state: State = app["state"]
    client = ClientRecord(
        ws=ws,
        lock=asyncio.Lock(),
        authed=not bool(cfg.pin),
        peer=str(request.remote or "?"),
    )
    state.clients.add(client)
    log.info("client connected: %s (auth required: %s)", client.peer, bool(cfg.pin))

    try:
        if cfg.pin:
            await safe_send_json(client, {"t": "auth_required"})
        if client.authed:
            # B7: Send capabilities when no PIN configured
            await send_b7_capabilities(app, client)
            await send_usage_insights_capability(app, client)
            await send_log_tail_catalog(app, client)  # B9 (no-PIN is refused at startup; harmless)
            await send_file_pull_catalog(app, client)  # B8 (no-PIN is refused at startup; harmless)
            # B4: Send custom presets list when no PIN configured
            if state.custom_presets:
                items = [{"id": p["id"], "label": p["label"]} for p in state.custom_presets]
                await safe_send_json(client, {"t": "presets", "items": items})
            if state.stream_info:
                await safe_send_json(client, state.stream_info)
            if state.last_frame:
                await safe_send_bytes(client, state.last_frame)

        async for wmsg in ws:
            if wmsg.type == aiohttp.WSMsgType.TEXT:
                try:
                    await handle_text_message(app, client, wmsg.data)
                except Exception:
                    # Never let one bad message kill the connection.
                    log.exception("error handling message from %s", client.peer)
                    # Fixed text only: never echo exception text to the peer.
                    await safe_send_json(client, {"t": "error", "msg": "bad request"})
            elif wmsg.type == aiohttp.WSMsgType.ERROR:
                log.warning("ws error from %s: %s", client.peer, ws.exception())
            # BINARY frames are not part of the client->server protocol; ignore.
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("ws handler crashed for %s", client.peer)
    finally:
        state.clients.discard(client)
        log.info("client disconnected: %s", client.peer)
        # B8: a capability is bound to the socket that minted it - drop it (and
        # close its held fd) the moment that socket goes away.
        if state.file_slot is not None and state.file_slot["client"] is client:
            _file_pull_clear(state)
        # Reset stream params to config defaults when last authenticated client disconnects,
        # so low-power settings don't leak to the next client.
        if not any(c.authed for c in state.clients):
            state.fps = cfg.fps
            state.quality = cfg.quality
            state.target_width = cfg.width

    return ws


# ==========================================================================
# POST /notify - forward a one-line message to ntfy (push to the owner's phone)
#
# Only for local scripts and hooks on this machine. The ntfy URL is a
# password: it is never logged, printed, or echoed to the caller.
# ==========================================================================
def _peer_is_loopback(request: web.Request) -> bool:
    peer = request.transport.get_extra_info("peername") if request.transport else None
    if not peer:
        return False
    try:
        ip = ipaddress.ip_address(str(peer[0]).split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _notify_forbidden(request: web.Request) -> Optional[str]:
    if not _peer_is_loopback(request):
        return "peer is not loopback"
    if "Origin" in request.headers:
        return "Origin header present"
    for name in request.headers:
        n = name.lower()
        if n.startswith(("x-forwarded-", "tailscale-")) or n in ("forwarded", "x-real-ip"):
            return "proxy header present"
    if request.headers.get("X-Notify") != "1":
        return "missing X-Notify header"
    split = _split_hostport(request.headers.get("Host", ""), 80)
    if not split or not (split[0] == "localhost" or (_is_ip_literal(split[0]) and ipaddress.ip_address(split[0]).is_loopback)):
        return "Host is not a loopback name"
    return None


async def _send_ntfy(app: web.Application, text: str):
    cfg: Config = app["cfg"]
    state: State = app["state"]
    headers = {"Click": cfg.notify_click} if cfg.notify_click else {}
    try:
        async with state.http.post(cfg.ntfy, data=text.encode("utf-8"), headers=headers, allow_redirects=False) as resp:
            if resp.status >= 300:
                log.warning("ntfy upstream returned HTTP %d", resp.status)
    except Exception as e:
        # Exception text from aiohttp embeds the URL (the secret): class name only.
        log.warning("ntfy send failed: %s", type(e).__name__)


async def handle_notify(request: web.Request):
    app = request.app
    cfg: Config = app["cfg"]
    state: State = app["state"]
    if not cfg.ntfy:
        raise web.HTTPNotFound()
    reason = _notify_forbidden(request)
    if reason:
        log.warning("rejected /notify: %s", reason)
        raise web.HTTPForbidden(text="forbidden")

    now = time.monotonic()
    state.notify_tokens = min(NOTIFY_BURST, state.notify_tokens + (now - state.notify_stamp))
    state.notify_stamp = now
    if state.notify_tokens < 1:
        raise web.HTTPTooManyRequests(text="slow down")
    state.notify_tokens -= 1

    if (request.content_length or 0) > NOTIFY_MAX_BODY:
        raise web.HTTPRequestEntityTooLarge(max_size=NOTIFY_MAX_BODY, actual_size=request.content_length)
    body = b""
    while len(body) <= NOTIFY_MAX_BODY:
        chunk = await request.content.read(NOTIFY_MAX_BODY + 1 - len(body))
        if not chunk:
            break
        body += chunk
    if len(body) > NOTIFY_MAX_BODY:
        raise web.HTTPRequestEntityTooLarge(max_size=NOTIFY_MAX_BODY, actual_size=len(body))
    text = " ".join(body.decode("utf-8", errors="replace").split())[:NOTIFY_MAX_CHARS]
    if not text:
        raise web.HTTPBadRequest(text="empty message")

    task = asyncio.get_event_loop().create_task(_send_ntfy(app, text))
    state.notify_tasks.add(task)
    task.add_done_callback(state.notify_tasks.discard)
    return web.Response(status=202, text="queued")


# ==========================================================================
# Static file serving
# ==========================================================================
async def _serve_file(request: web.Request, filename: str, content_type: str):
    web_dir: Path = request.app["web_dir"]
    path = web_dir / filename
    if not path.is_file():
        raise web.HTTPNotFound(text=f"{filename} not found")
    data = path.read_bytes()
    return web.Response(body=data, content_type=content_type)


async def handle_index(request: web.Request):
    return await _serve_file(request, "index.html", "text/html")


async def handle_manifest(request: web.Request):
    return await _serve_file(request, "manifest.webmanifest", "application/manifest+json")


async def handle_sw(request: web.Request):
    return await _serve_file(request, "sw.js", "application/javascript")


async def handle_icon(request: web.Request):
    return await _serve_file(request, "icon.svg", "image/svg+xml")


async def handle_apk(request: web.Request):
    """Serve the built Android APK for on-phone install. May not exist yet
    (app not built) - 404 gracefully like the other explicit routes."""
    web_dir: Path = request.app["web_dir"]
    path = web_dir / "app.apk"
    if not path.is_file():
        raise web.HTTPNotFound(text="app.apk not found")
    data = path.read_bytes()
    return web.Response(
        body=data,
        content_type="application/vnd.android.package-archive",
        headers={"Content-Disposition": 'attachment; filename="LaptopRemote.apk"'},
    )


# ==========================================================================
# App wiring
# ==========================================================================
def _start_capture_task(app: web.Application):
    task = asyncio.get_event_loop().create_task(capture_loop(app))
    task.add_done_callback(lambda t: _on_capture_task_done(app, t))
    app["state"].capture_task = task
    return task


def _on_capture_task_done(app: web.Application, task: "asyncio.Task"):
    """Supervisor: capture_loop should run forever until stop_event is set.
    If it ever exits early with an exception (a bug we didn't anticipate
    slipping past the try/except inside the loop), log it and respawn the
    task rather than leaving the stream permanently frozen. Cancellation
    (normal shutdown) is left alone. The 1s call_later delay guards against
    a tight crash-respawn-crash loop pegging a CPU core."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is None:
        return
    if app["state"].stop_event.is_set():
        return
    log.exception("capture_loop died unexpectedly; restarting in 1s", exc_info=exc)
    asyncio.get_event_loop().call_later(1.0, _start_capture_task, app)


async def on_startup(app: web.Application):
    if app["cfg"].ntfy:
        app["state"].http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=NOTIFY_TIMEOUT))
    _start_capture_task(app)


async def on_cleanup(app: web.Application):
    state: State = app["state"]
    state.stop_event.set()
    for t in list(state.notify_tasks):
        t.cancel()
    if state.http:
        await state.http.close()
    for task in (state.capture_task, state.event_task):
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    store = state.usage_insights
    if store and store.flush_task and not store.flush_task.done():
        store.flush_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await store.flush_task
    await flush_usage_insights(app)


def build_app(cfg: Config, ctl: InputController, custom_presets: list = None,
              log_tail: dict = None, file_pull: dict = None, event_rules: dict = None,
              usage_insights: UsageInsights = None) -> web.Application:
    if usage_insights and not cfg.pin:
        sys.exit("ERROR: --usage-insights requires --pin or ACCESS_PIN to be set")
    if log_tail and not cfg.pin:
        sys.exit("ERROR: --log-tail-config requires --pin or ACCESS_PIN to be set")
    if file_pull and not cfg.pin:
        sys.exit("ERROR: --file-pull-config requires --pin or ACCESS_PIN to be set")
    if event_rules and not cfg.pin:
        sys.exit("ERROR: --event-rules-config requires --pin or ACCESS_PIN to be set")
    app = web.Application()
    app["cfg"] = cfg
    app["ctl"] = ctl
    # All runtime-mutable state lives on this one object (see State), not as
    # individual app[...] keys - reassigning app[...] after the Application
    # has started triggers aiohttp 3.14's deprecation warning, while mutating
    # an object's attributes does not. app["cfg"]/app["ctl"]/app["web_dir"]
    # are set once here before startup and only ever read afterward, so they
    # stay as app keys.
    state = State(cfg)
    state.custom_presets = custom_presets
    state.log_tail = log_tail or None
    state.file_pull = file_pull or None
    state.event_rules = event_rules or None
    state.usage_insights = usage_insights
    app["state"] = state

    web_dir = Path(__file__).resolve().parent.parent / "web"
    app["web_dir"] = web_dir

    app.router.add_get("/", handle_index)
    app.router.add_get("/manifest.webmanifest", handle_manifest)
    app.router.add_get("/sw.js", handle_sw)
    app.router.add_get("/icon.svg", handle_icon)
    app.router.add_get("/app.apk", handle_apk)
    app.router.add_get("/ws", ws_handler)
    app.router.add_post("/notify", handle_notify)
    app.router.add_get("/file", handle_file_get)  # B8: capability-gated file download
    if web_dir.is_dir():
        # Fallback static route for any other assets (css/js/images) the web
        # client ships. Registered last so the explicit routes above win.
        app.router.add_static("/", web_dir, show_index=False)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


# ==========================================================================
# CLI / bootstrap
# ==========================================================================
def parse_args():
    p = argparse.ArgumentParser(description="Mobile Laptop Access - remote desktop server")
    p.add_argument("--host", default="0.0.0.0", help="bind address (default 0.0.0.0)")
    p.add_argument("--port", type=int, default=8765, help="bind port (default 8765)")
    p.add_argument("--pin", default=None, help="require this PIN before streaming (default: env ACCESS_PIN, or none)")
    p.add_argument("--quality", type=int, default=70, help="JPEG quality 1-95 (default 70)")
    p.add_argument("--fps", type=int, default=15, help="target frames per second, 1-30 (default 15)")
    p.add_argument("--width", type=int, default=1280, help="max stream width in px; downscale only, never upscale (default 1280)")
    p.add_argument("--monitor", type=int, default=1, help="mss monitor index to capture (default 1)")
    p.add_argument("--chrome", default="chrome", help="app name typed to launch Chrome via the Start menu")
    p.add_argument("--terminal", default="wt", help="app name typed to launch a terminal via the Start menu")
    p.add_argument("--claude", default="claude", help="command typed inside the terminal to launch Claude")
    p.add_argument("--ntfy", default=None, help="ntfy topic URL to enable POST /notify (default: env NTFY_URL). Treat it as a password.")
    p.add_argument("--notify-click", default=None, help="URL opened when the notification is tapped (default: env NOTIFY_CLICK_URL)")
    p.add_argument("--allow-host", action="append", default=None, metavar="NAME",
                   help="extra Host name accepted for browser /ws connections, e.g. a MagicDNS name; repeatable (default: env ALLOW_HOSTS, comma separated)")
    p.add_argument("--presets", default=None, metavar="PATH",
                   help="B4: load custom presets from JSON file (absolute path); requires --pin")
    p.add_argument("--clipboard-read", action="store_true",
                   help="B7: enable laptop-to-phone clipboard readback; requires --pin")
    p.add_argument("--log-tail-config", default=None, metavar="PATH",
                   help="B9: JSON allowlist of local log files the phone may tail on demand; requires --pin")
    p.add_argument("--file-pull-config", default=None, metavar="PATH",
                   help="B8: JSON allowlist of exact local files the phone may download on demand; requires --pin")
    p.add_argument("--event-rules-config", default=None, metavar="PATH",
                   help="B11: JSON allowlist of one-shot process/window event rules the phone may arm (Windows only); requires --pin")
    p.add_argument("--usage-insights", default=None, metavar="PATH",
                   help="B15: local-only aggregate usage counter file; requires --pin")
    return p.parse_args()


def _http_url_or_exit(value: str, flag: str) -> str:
    """Startup validation. The message never repeats the value (it may be a secret)."""
    try:
        u = urlsplit(value)
        ok = u.scheme in ("http", "https") and bool(u.hostname)
    except ValueError:
        ok = False
    if not ok or any(ord(c) < 32 or ord(c) > 126 for c in value):
        sys.exit(f"{flag} must be an ASCII http:// or https:// URL")
    return value


def get_lan_ip() -> str:
    """Best-effort LAN IP for the "open this on your phone" hint. Doesn't
    actually send any traffic (UDP connect just picks a local route)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def print_banner(cfg: Config):
    lan_ip = get_lan_ip()
    lines = [
        "=" * 62,
        " Mobile Laptop Access - server starting",
        "=" * 62,
        f" Port:          {cfg.port}",
        f" PIN required:  {'yes' if cfg.pin else 'no'}",
        f" Monitor index: {cfg.monitor}    Stream width: {cfg.width}px    "
        f"FPS: {cfg.fps}    Quality: {cfg.quality}",
        f" ntfy:          {'enabled' if cfg.ntfy else 'off'}",
        f" Input control: {'enabled' if PYNPUT_AVAILABLE else 'DISABLED (pynput unavailable)'}",
        "",
        f" Open on your phone:  http://{lan_ip}:{cfg.port}",
        f" Local:               http://127.0.0.1:{cfg.port}",
    ]
    if not cfg.pin:
        lines.append(" !! WARNING: NO PIN SET - anyone on this network can fully control")
        lines.append(" !!          this computer. Restart with --pin <code> to secure it.")
    lines.append("=" * 62)
    print("\n".join(lines))


def main():
    args = parse_args()

    pin = args.pin if args.pin is not None else os.environ.get("ACCESS_PIN")
    pin = pin or None  # normalize "" to None

    # B4: Enforce PIN requirement when presets are enabled
    if args.presets and not pin:
        sys.exit("ERROR: --presets requires --pin or ACCESS_PIN to be set")
        
    # B7: Enforce PIN requirement when clipboard readback is enabled
    if args.clipboard_read and not pin:
        sys.exit("ERROR: --clipboard-read requires --pin or ACCESS_PIN to be set")

    # B9: PIN is mandatory; the loader never echoes configured paths
    log_tail = None
    if args.log_tail_config:
        if not pin:
            sys.exit("ERROR: --log-tail-config requires --pin or ACCESS_PIN to be set")
        log_tail = load_log_tail_config(args.log_tail_config)
        log.info("log tail: %d file(s) enabled", len(log_tail))

    # B8: PIN is mandatory; the loader never echoes configured paths
    file_pull = None
    if args.file_pull_config:
        if not pin:
            sys.exit("ERROR: --file-pull-config requires --pin or ACCESS_PIN to be set")
        file_pull = load_file_pull_config(args.file_pull_config)
        log.info("file pull: %d file(s) enabled", len(file_pull))

    # B11: PIN is mandatory; the loader never echoes configured values
    event_rules = None
    if args.event_rules_config:
        if not pin:
            sys.exit("ERROR: --event-rules-config requires --pin or ACCESS_PIN to be set")
        event_rules = load_event_rules_config(args.event_rules_config, args.port)
        log.info("event rules: %d", len(event_rules["rules"]))

    # B15: PIN is mandatory. State corruption disables only this optional card.
    usage_insights = None
    if args.usage_insights:
        if not pin:
            sys.exit("ERROR: --usage-insights requires --pin or ACCESS_PIN to be set")
        usage_insights = load_usage_insights_state(args.usage_insights)
        log.info("usage insights: %s", "enabled" if usage_insights.available else "unavailable")

    ntfy = args.ntfy or os.environ.get("NTFY_URL") or None
    click = args.notify_click or os.environ.get("NOTIFY_CLICK_URL") or None
    if ntfy:
        ntfy = _http_url_or_exit(ntfy, "--ntfy / NTFY_URL")
    if click:
        click = _http_url_or_exit(click, "--notify-click / NOTIFY_CLICK_URL")
    allow = args.allow_host if args.allow_host is not None else os.environ.get("ALLOW_HOSTS", "").split(",")

    # B4: Load and validate presets before creating config
    custom_presets = None
    if args.presets:
        # Reject if resolved path is under web/
        preset_path = Path(args.presets).resolve()
        web_dir = (Path(__file__).parent.parent / "web").resolve()
        try:
            preset_path.relative_to(web_dir)
            sys.exit(f"ERROR: --presets file must not be under web/ directory: {preset_path}")
        except ValueError:
            pass  # Not under web/, good
        
        custom_presets = load_presets_file(str(preset_path))
        log.info("presets: loaded %d custom preset(s)", len(custom_presets))

    cfg = Config(
        host=args.host,
        port=args.port,
        pin=pin,
        quality=max(1, min(95, args.quality)),
        fps=max(1, min(30, args.fps)),
        width=max(160, args.width),
        monitor=args.monitor,
        chrome=args.chrome,
        terminal=args.terminal,
        claude=args.claude,
        ntfy=ntfy,
        notify_click=click,
        allow_hosts=tuple(h.strip().lower() for h in allow if h.strip()),
        presets_path=args.presets,
        clipboard_read=args.clipboard_read,
        usage_insights_path=args.usage_insights,
    )

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    if not PYNPUT_AVAILABLE:
        log.warning("pynput unavailable - input will be a no-op; video streaming still works")

    ctl = InputController()
    app = build_app(cfg, ctl, custom_presets, log_tail, file_pull, event_rules, usage_insights)

    print_banner(cfg)

    try:
        web.run_app(app, host=cfg.host, port=cfg.port, print=None)
    except KeyboardInterrupt:
        pass
    finally:
        print("\nShutting down. Bye!")


if __name__ == "__main__":
    main()

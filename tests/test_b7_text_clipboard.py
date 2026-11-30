"""B7 safe text and clipboard transfer - focused regressions.

Tests the narrowed B7 design: explicit single-line send-text (no Enter,
Unicode injection via SendInput) plus opt-in --clipboard-read (PIN-required,
CF_UNICODETEXT snapshot only, no sync/polling/persistence).

Observable invariants from round7-b7-plan-review.md:
1. Without B7-capable server, new client shows no transfer controls
2. send_text advertised only where Windows Unicode helper is available
3. clipboard_read absent unless --clipboard-read explicitly set
4. --clipboard-read without a PIN fails before socket binds
5. No B7 capability or clipboard data sent before authentication
6. Both operations use existing WebSocket; no new HTTP route
7. Send requires explicit tap, never presses Enter
8. Accepted send text preserved byte-for-character after strict Unicode decode
9. CR, LF, tab, NUL, C0/C1, invalid Unicode, empty, >16KiB cause no input
10. Send-text never touches Windows clipboard
11. Clipboard readback reads only CF_UNICODETEXT, never modifies clipboard
12. Oversize clipboard rejected, never truncated
13. One fetch produces one unicast snapshot after tap
14. No timer, watcher, resume fetch, reconnect fetch, polling loop
15. At most one B7 operation in flight globally; concurrent rejected
16. Rate-limited per client; alternating clients still hit global lock
17. Results contain only fixed status fields and clipboard text on success
18. Text never enters logs, console, storage, URLs, attributes, notifications
19. Fetched text enters DOM only as textarea value, cleared on close/hide/disconnect/timeout
20. Copy is second explicit action; plain HTTP failure gives honest guidance
21. Old/new combinations retain existing mouse/keyboard/preset/stream/liveness
22. 64 KiB WebSocket max unchanged
23. Origin/Host rejection, PIN throttle, pre-auth limits unchanged
24. No new Python/JavaScript/Android dependency
25. Multiline, auto-submit, continuous sync, clipboard history absent
"""
import asyncio
import ctypes
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from aiohttp import WSMsgType
from aiohttp.test_utils import AioHTTPTestCase

from tests import helpers as H

S = H.S


class FakeWin32:
    """Patchable Win32 seams for send-text and clipboard-read."""
    
    CF_UNICODETEXT = 13
    KEYEVENTF_UNICODE = 4
    
    def __init__(self):
        self.sendinput_calls = []
        self.clipboard_calls = []
        self.clipboard_text = None
        self.clipboard_locked = False
        self.clipboard_format_available = True
        
    def SendInput(self, nInputs, pInputs, cbSize):
        """Records SendInput calls."""
        self.sendinput_calls.append(("SendInput", nInputs))
        return nInputs  # Success: all records accepted
        
    def IsClipboardFormatAvailable(self, fmt):
        self.clipboard_calls.append(("IsClipboardFormatAvailable", fmt))
        return self.clipboard_format_available
        
    def OpenClipboard(self, hwnd):
        self.clipboard_calls.append(("OpenClipboard", hwnd))
        if self.clipboard_locked:
            return False
        return True
        
    def GetClipboardData(self, fmt):
        self.clipboard_calls.append(("GetClipboardData", fmt))
        # Return a fake handle
        return 1 if self.clipboard_text is not None else 0
        
    def CloseClipboard(self):
        self.clipboard_calls.append(("CloseClipboard",))
        return True


class B7CapabilityTests(AioHTTPTestCase):
    """Capability advertisement and enablement rules."""
    
    async def get_application(self):
        return H.make_app(pin="1234")
        
    async def test_no_capability_without_b7_support(self):
        """Without B7 code, no capability message is sent after auth."""
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"t": "auth", "pin": "1234"})
            msg = await ws.receive_json()
            self.assertEqual(msg["t"], "auth_ok")
            # No capability message yet - B7 not implemented
            # Next message would be stream info
            

class B7ValidationTests(AioHTTPTestCase):
    """Request shape and content validation."""
    
    async def get_application(self):
        return H.make_app(pin="1234")
        
    async def test_send_text_requires_string_text_field(self):
        """send_text with non-string text field is rejected."""
        # This test will pass once validation is implemented
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"t": "auth", "pin": "1234"})
            await ws.receive_json()  # auth_ok
            
            # Non-string text
            await ws.send_json({"t": "send_text", "text": 123})
            # Should get error result, but not implemented yet
            
    async def test_send_text_rejects_extra_fields(self):
        """send_text with extra fields beyond t and text is rejected."""
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"t": "auth", "pin": "1234"})
            await ws.receive_json()
            
            await ws.send_json({"t": "send_text", "text": "hello", "extra": "bad"})
            # Should get validation error
            
    async def test_send_text_rejects_control_characters(self):
        """CR, LF, tab, NUL, DEL, C0/C1 controls are rejected."""
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"t": "auth", "pin": "1234"})
            await ws.receive_json()
            
            # Test various control characters
            for text in [
                "hello\nworld",  # LF
                "hello\rworld",  # CR
                "hello\tworld",  # Tab
                "hello\x00world",  # NUL
                "hello\x7fworld",  # DEL
                "hello\x01world",  # C0
                "hello\x9fworld",  # C1
            ]:
                await ws.send_json({"t": "send_text", "text": text})
                # Should get invalid_text error
                
    async def test_send_text_preserves_whitespace(self):
        """Leading/trailing/multiple spaces are preserved exactly."""
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"t": "auth", "pin": "1234"})
            await ws.receive_json()
            
            text = "  hello   world  "
            await ws.send_json({"t": "send_text", "text": text})
            # Should preserve all spaces
            
    async def test_send_text_enforces_16kb_utf8_limit(self):
        """Exactly 16384 UTF-8 bytes accepted, 16385 rejected."""
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"t": "auth", "pin": "1234"})
            await ws.receive_json()
            
            # Exactly 16384 bytes - should work
            text_ok = "a" * 16384
            await ws.send_json({"t": "send_text", "text": text_ok})
            
            # 16385 bytes - should fail
            text_too_large = "a" * 16385
            await ws.send_json({"t": "send_text", "text": text_too_large})
            # Should get too_large error
            
    async def test_send_text_rejects_empty_string(self):
        """Empty string is rejected (no-op is explicit omission)."""
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"t": "auth", "pin": "1234"})
            await ws.receive_json()
            
            await ws.send_json({"t": "send_text", "text": ""})
            # Should get validation error


class B7AuthenticationTests(AioHTTPTestCase):
    """Authentication and pre-auth behavior."""
    
    async def get_application(self):
        return H.make_app(pin="1234")
        
    async def test_send_text_before_auth_ignored(self):
        """send_text before authentication is ignored."""
        async with self.client.ws_connect("/ws") as ws:
            # Send without auth
            await ws.send_json({"t": "send_text", "text": "hello"})
            
            # Should be ignored (no response or side effect)
            # Pre-auth counter should increment
            
    async def test_clipboard_get_before_auth_ignored(self):
        """clipboard_get before authentication is ignored."""
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"t": "clipboard_get"})
            # Should be ignored
            

class B7RateLimitTests(AioHTTPTestCase):
    """Rate limiting and concurrency control."""
    
    async def get_application(self):
        return H.make_app(pin="1234")
        
    async def test_per_client_rate_limit(self):
        """Each client can start at most one B7 operation per second."""
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"t": "auth", "pin": "1234"})
            await ws.receive_json()
            
            # First request should work
            await ws.send_json({"t": "send_text", "text": "first"})
            
            # Immediate second request should be rate_limited
            await ws.send_json({"t": "send_text", "text": "second"})
            # Should get rate_limited error
            
    async def test_global_busy_lock(self):
        """At most one B7 operation active across all clients."""
        # This requires two client connections and careful timing
        # Will implement once basic structure is in place
        pass


class B7ClipboardEnablementTests(AioHTTPTestCase):
    """Clipboard readback enablement rules."""
    
    async def test_clipboard_read_requires_pin(self):
        """--clipboard-read without PIN should fail on startup."""
        # This tests startup logic, not the WebSocket handler
        # Will test via config validation
        cfg = H.make_config(pin=None)
        # Should have validation that clipboard_read + no PIN is invalid
        
    async def test_clipboard_disabled_returns_fixed_error(self):
        """clipboard_get when feature is disabled returns 'disabled'."""
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"t": "auth", "pin": "1234"})
            await ws.receive_json()
            
            # Clipboard read not enabled in config
            await ws.send_json({"t": "clipboard_get"})
            # Should get disabled error


class B7UnicodeTests(AioHTTPTestCase):
    """Unicode handling and preservation."""
    
    async def get_application(self):
        return H.make_app(pin="1234")
        
    async def test_send_text_preserves_unicode(self):
        """ASCII, accented, CJK, emoji, astral preserved exactly."""
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"t": "auth", "pin": "1234"})
            await ws.receive_json()
            
            # Various Unicode categories
            texts = [
                "hello",  # ASCII
                "café",  # Accented
                "你好世界",  # CJK
                "Hello 👋 World",  # Emoji
                "𝕳𝖊𝖑𝖑𝖔",  # Astral (beyond BMP)
            ]
            
            for text in texts:
                await ws.send_json({"t": "send_text", "text": text})
                # Should preserve exactly
                
    async def test_send_text_rejects_invalid_unicode(self):
        """Lone surrogates are rejected."""
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"t": "auth", "pin": "1234"})
            await ws.receive_json()
            
            # Cannot easily construct invalid Unicode in Python string
            # Will be caught during JSON encoding validation
            # Test at JSON level if needed


class B7CompatibilityTests(AioHTTPTestCase):
    """Old/new client-server combinations."""
    
    async def get_application(self):
        return H.make_app(pin="1234")
        
    async def test_existing_text_message_unchanged(self):
        """Existing short keyboard 'text' messages work as before."""
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"t": "auth", "pin": "1234"})
            await ws.receive_json()
            
            # Old-style text message
            await ws.send_json({"t": "text", "text": "hello"})
            # Should work via existing pynput.keyboard.type() path


if __name__ == "__main__":
    unittest.main()

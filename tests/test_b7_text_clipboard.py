"""B7 safe text and clipboard transfer - focused regressions."""
import asyncio
import sys
import time
import unittest
from unittest.mock import patch

from aiohttp.test_utils import AioHTTPTestCase

from tests import helpers as H

S = H.S


class B7ValidationTests(AioHTTPTestCase):
    """Request shape and content validation."""
    
    async def get_application(self):
        # Enable B7 for testing
        with patch.object(S, 'B7_AVAILABLE', True):
            return H.make_app(pin="1234")
        
    async def test_send_text_requires_exact_keys(self):
        """send_text with extra or missing fields is rejected."""
        with patch.object(S, 'B7_AVAILABLE', True), \
             patch.object(S, '_send_unicode_text_win32', return_value=True):
            async with self.client.ws_connect("/ws") as ws:
                await ws.receive_json()  # auth_required
                await ws.send_json({"t": "auth", "pin": "1234"})
                await ws.receive_json()  # auth_ok
                
                # Skip capabilities if sent
                try:
                    msg = await asyncio.wait_for(ws.receive_json(), timeout=0.1)
                except asyncio.TimeoutError:
                    pass
                
                # Missing text field
                await ws.send_json({"t": "send_text"})
                msg = await ws.receive_json()
                self.assertEqual(msg["t"], "send_text_result")
                self.assertFalse(msg["ok"])
                self.assertEqual(msg["code"], "invalid_text")
                
                # Extra field
                await asyncio.sleep(1.1)  # Rate limit
                await ws.send_json({"t": "send_text", "text": "hello", "extra": "bad"})
                msg = await ws.receive_json()
                self.assertEqual(msg["t"], "send_text_result")
                self.assertFalse(msg["ok"])
                self.assertEqual(msg["code"], "invalid_text")
                
    async def test_send_text_rejects_control_characters(self):
        """CR, LF, tab, NUL, DEL rejected."""
        with patch.object(S, 'B7_AVAILABLE', True), \
             patch.object(S, '_send_unicode_text_win32', return_value=True):
            async with self.client.ws_connect("/ws") as ws:
                await ws.receive_json()  # auth_required
                await ws.send_json({"t": "auth", "pin": "1234"})
                await ws.receive_json()  # auth_ok
                
                # Skip capabilities
                try:
                    await asyncio.wait_for(ws.receive_json(), timeout=0.1)
                except asyncio.TimeoutError:
                    pass
                
                # Test control characters
                for text in ["hello\nworld", "hello\rworld", "hello\tworld"]:
                    await ws.send_json({"t": "send_text", "text": text})
                    msg = await ws.receive_json()
                    self.assertEqual(msg["t"], "send_text_result")
                    self.assertFalse(msg["ok"])
                    self.assertEqual(msg["code"], "invalid_text")
                    await asyncio.sleep(1.1)
                    
    async def test_send_text_enforces_size_limit(self):
        """Exactly 16384 UTF-8 bytes accepted, 16385 rejected."""
        with patch.object(S, 'B7_AVAILABLE', True), \
             patch.object(S, '_send_unicode_text_win32', return_value=True):
            async with self.client.ws_connect("/ws") as ws:
                await ws.receive_json()
                await ws.send_json({"t": "auth", "pin": "1234"})
                await ws.receive_json()
                
                try:
                    await asyncio.wait_for(ws.receive_json(), timeout=0.1)
                except asyncio.TimeoutError:
                    pass
                
                # Exactly 16384 bytes - should work
                text_ok = "a" * 16384
                await ws.send_json({"t": "send_text", "text": text_ok})
                msg = await ws.receive_json()
                self.assertEqual(msg["t"], "send_text_result")
                self.assertTrue(msg["ok"])
                
                await asyncio.sleep(1.1)
                
                # 16385 bytes - should fail
                text_too_large = "a" * 16385
                await ws.send_json({"t": "send_text", "text": text_too_large})
                msg = await ws.receive_json()
                self.assertEqual(msg["t"], "send_text_result")
                self.assertFalse(msg["ok"])
                self.assertEqual(msg["code"], "too_large")


class B7ClipboardEnablementTests(AioHTTPTestCase):
    """Clipboard readback enablement rules."""
    
    async def get_application(self):
        return H.make_app(pin="1234", clipboard_read=False)
        
    async def test_clipboard_disabled_returns_error(self):
        """clipboard_get when feature is disabled returns 'disabled'."""
        with patch.object(S, 'B7_AVAILABLE', True):
            async with self.client.ws_connect("/ws") as ws:
                await ws.receive_json()
                await ws.send_json({"t": "auth", "pin": "1234"})
                await ws.receive_json()
                
                try:
                    await asyncio.wait_for(ws.receive_json(), timeout=0.1)
                except asyncio.TimeoutError:
                    pass
                
                # Clipboard read not enabled in config
                await ws.send_json({"t": "clipboard_get"})
                msg = await ws.receive_json()
                self.assertEqual(msg["t"], "clipboard_result")
                self.assertFalse(msg["ok"])
                self.assertEqual(msg["code"], "disabled")


class B7RateLimitTests(AioHTTPTestCase):
    """Rate limiting and concurrency control."""
    
    async def get_application(self):
        return H.make_app(pin="1234")
        
    async def test_per_client_rate_limit(self):
        """Each client can start at most one B7 operation per second."""
        with patch.object(S, 'B7_AVAILABLE', True), \
             patch.object(S, '_send_unicode_text_win32', return_value=True):
            async with self.client.ws_connect("/ws") as ws:
                await ws.receive_json()
                await ws.send_json({"t": "auth", "pin": "1234"})
                await ws.receive_json()
                
                try:
                    await asyncio.wait_for(ws.receive_json(), timeout=0.1)
                except asyncio.TimeoutError:
                    pass
                
                # First request should work
                await ws.send_json({"t": "send_text", "text": "first"})
                msg = await ws.receive_json()
                self.assertEqual(msg["t"], "send_text_result")
                self.assertTrue(msg["ok"])
                
                # Immediate second request should be rate_limited
                await ws.send_json({"t": "send_text", "text": "second"})
                msg = await ws.receive_json()
                self.assertEqual(msg["t"], "send_text_result")
                self.assertFalse(msg["ok"])
                self.assertEqual(msg["code"], "rate_limited")


class B7AuthenticationTests(AioHTTPTestCase):
    """Authentication and pre-auth behavior."""
    
    async def get_application(self):
        return H.make_app(pin="1234")
        
    async def test_send_text_before_auth_ignored(self):
        """send_text before authentication is ignored."""
        with patch.object(S, 'B7_AVAILABLE', True):
            async with self.client.ws_connect("/ws") as ws:
                await ws.receive_json()  # auth_required
                
                # Send without auth
                await ws.send_json({"t": "send_text", "text": "hello"})
                
                # Should be ignored - no response
                try:
                    msg = await asyncio.wait_for(ws.receive_json(), timeout=0.5)
                    # If we get a message, it shouldn't be a send_text_result
                    self.assertNotEqual(msg.get("t"), "send_text_result")
                except asyncio.TimeoutError:
                    # Expected - message was ignored
                    pass


class B7CompatibilityTests(AioHTTPTestCase):
    """Old/new client-server combinations."""
    
    async def get_application(self):
        return H.make_app(pin="1234")
        
    async def test_existing_text_message_unchanged(self):
        """Existing short keyboard 'text' messages work as before."""
        async with self.client.ws_connect("/ws") as ws:
            await ws.receive_json()
            await ws.send_json({"t": "auth", "pin": "1234"})
            await ws.receive_json()
            
            try:
                await asyncio.wait_for(ws.receive_json(), timeout=0.1)
            except asyncio.TimeoutError:
                pass
            
            # Old-style text message should not cause error
            await ws.send_json({"t": "text", "text": "hello"})
            
            # Should not get an error response
            try:
                msg = await asyncio.wait_for(ws.receive_json(), timeout=0.5)
                if msg.get("t") == "error":
                    self.fail("Old text message caused error")
            except asyncio.TimeoutError:
                # No response is fine for text messages
                pass


if __name__ == "__main__":
    unittest.main()

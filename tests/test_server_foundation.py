import asyncio
import unittest

from aiohttp.test_utils import TestClient, TestServer

from tests.helpers import FakeController, make_app


class ServerFoundationTest(unittest.IsolatedAsyncioTestCase):
    async def test_key_message_reaches_controller(self):
        ctl = FakeController()
        async with TestClient(TestServer(make_app(ctl))) as client:
            ws = await client.ws_connect("/ws")
            await ws.send_json({"t": "key", "key": "y"})
            for _ in range(50):
                if ctl.calls:
                    break
                await asyncio.sleep(0.02)
            await ws.close()
        self.assertIn(("key", ("y",)), ctl.calls)

    async def test_notify_stays_404_without_ntfy(self):
        async with TestClient(TestServer(make_app())) as client:
            resp = await client.post("/notify", data="x", headers={"X-Notify": "1"})
            self.assertEqual(resp.status, 404)

    async def test_notify_still_rejects_non_loopback_host(self):
        async with TestClient(TestServer(make_app(ntfy="http://127.0.0.1:9/t"))) as client:
            resp = await client.post("/notify", data="x",
                                     headers={"X-Notify": "1", "Host": "laptop.example"})
            self.assertEqual(resp.status, 403)


if __name__ == "__main__":
    unittest.main()

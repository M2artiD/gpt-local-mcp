import asyncio
import unittest
from starlette.requests import ClientDisconnect
from mcp_http_safety import ExpectedClientDisconnectGuard


class HttpSafetyTests(unittest.TestCase):
    def test_expected_client_disconnect_is_swallowed(self):
        async def app(scope, receive, send):
            raise ClientDisconnect()
        async def receive():
            return {"type": "http.disconnect"}
        async def send(message):
            self.fail("disconnect guard must not send a synthetic response")
        asyncio.run(ExpectedClientDisconnectGuard(app)({"type": "http"}, receive, send))

    def test_unrelated_exception_is_not_swallowed(self):
        async def app(scope, receive, send):
            raise RuntimeError("boom")
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        async def send(message):
            pass
        with self.assertRaisesRegex(RuntimeError, "boom"):
            asyncio.run(ExpectedClientDisconnectGuard(app)({"type": "http"}, receive, send))


if __name__ == "__main__":
    unittest.main()

"""Isolated regressions for the 2026-to-v1 HTTP compatibility bridge."""
import asyncio
import json
import unittest

from mcp_http_compat import LegacyDiscoverCompat


class LegacyAdapterTests(unittest.TestCase):
    @staticmethod
    def scope(headers):
        return {"type": "http", "method": "POST", "path": "/mcp", "headers": headers}

    def test_disconnect_during_body_does_not_forward_incomplete_request(self):
        events = [
            {"type": "http.request", "body": b'{"jsonrpc":', "more_body": True},
            {"type": "http.disconnect"},
        ]
        forwarded = []

        async def receive():
            return events.pop(0)

        async def app(scope, wrapped_receive, send):
            forwarded.append(scope)

        async def send(message):
            pass

        scope = self.scope([(b"mcp-protocol-version", b"2026-07-28")])
        asyncio.run(LegacyDiscoverCompat(app)(scope, receive, send))
        self.assertEqual(forwarded, [])
        self.assertEqual(events, [])

    def test_live_connection_is_not_disconnected_after_body_replay(self):
        events = [
            {"type": "http.request", "body": b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}', "more_body": False},
            {"type": "http.request", "body": b"", "more_body": False},
        ]
        seen = []

        async def receive():
            return events.pop(0)

        async def app(scope, wrapped_receive, send):
            seen.append(await wrapped_receive())
            seen.append(await wrapped_receive())

        async def send(message):
            pass

        scope = self.scope([(b"mcp-protocol-version", b"2026-07-28"), (b"mcp-session-id", b"existing")])
        asyncio.run(LegacyDiscoverCompat(app)(scope, receive, send))
        self.assertEqual([message["type"] for message in seen], ["http.request", "http.request"])
        self.assertEqual(events, [])

    def test_request_body_limit_is_enforced_before_downstream_server(self):
        events = [
            {"type": "http.request", "body": b"1234", "more_body": True},
            {"type": "http.request", "body": b"5678", "more_body": False},
        ]
        forwarded = []
        sent = []

        async def receive():
            return events.pop(0)

        async def app(scope, wrapped_receive, send):
            forwarded.append(scope)

        async def send(message):
            sent.append(message)

        scope = self.scope([(b"mcp-protocol-version", b"2026-07-28")])
        asyncio.run(LegacyDiscoverCompat(app, max_request_body_size=7)(scope, receive, send))
        self.assertEqual(forwarded, [])
        self.assertEqual(sent[0]["status"], 413)

    def test_discover_probe_gets_legacy_fallback_signal(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "server/discover"}).encode()
        events = [{"type": "http.request", "body": body, "more_body": False}]
        sent = []

        async def receive():
            return events.pop(0)

        async def app(scope, wrapped_receive, send):
            self.fail("discover probe must not reach legacy server")

        async def send(message):
            sent.append(message)

        scope = self.scope([(b"mcp-protocol-version", b"2026-07-28")])
        asyncio.run(LegacyDiscoverCompat(app)(scope, receive, send))
        self.assertEqual(sent[0]["status"], 200)
        payload = json.loads(sent[1]["body"])
        self.assertEqual(payload["error"]["code"], -32601)
        self.assertEqual(payload["id"], 7)

    def test_leaked_2026_header_is_always_normalized_to_v1_fallback(self):
        body = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2026-07-28", "capabilities": {}, "clientInfo": {"name": "probe", "version": "1"}},
        }).encode()
        events = [{"type": "http.request", "body": body, "more_body": False}]
        seen_headers = []

        async def receive():
            return events.pop(0)

        async def app(scope, wrapped_receive, send):
            seen_headers.extend(scope["headers"])
            replay = await wrapped_receive()
            self.assertEqual(replay["body"], body)

        async def send(message):
            pass

        scope = self.scope([(b"mcp-protocol-version", b"2026-07-28")])
        asyncio.run(LegacyDiscoverCompat(app)(scope, receive, send))
        self.assertIn((b"mcp-protocol-version", b"2025-11-25"), seen_headers)

    def test_get_with_outer_2026_header_is_normalized_without_body_read(self):
        seen_headers = []
        calls = []

        async def receive():
            self.fail("GET must not be pre-read by the compatibility layer")

        async def app(scope, wrapped_receive, send):
            seen_headers.extend(scope["headers"])
            calls.append(scope["method"])

        async def send(message):
            pass

        scope = {"type": "http", "method": "GET", "path": "/mcp", "headers": [
            (b"mcp-protocol-version", b"2026-07-28"), (b"mcp-session-id", b"existing")
        ]}
        asyncio.run(LegacyDiscoverCompat(app)(scope, receive, send))
        self.assertEqual(calls, ["GET"])
        self.assertIn((b"mcp-protocol-version", b"2025-11-25"), seen_headers)

    def test_delete_with_outer_2026_header_is_normalized(self):
        seen_headers = []
        calls = []

        async def receive():
            self.fail("DELETE must not read a request body")

        async def app(scope, wrapped_receive, send):
            seen_headers.extend(scope["headers"])
            calls.append(scope["method"])

        async def send(message):
            pass

        scope = {"type": "http", "method": "DELETE", "path": "/mcp", "headers": [
            (b"mcp-protocol-version", b"2026-07-28"), (b"mcp-session-id", b"existing")
        ]}
        asyncio.run(LegacyDiscoverCompat(app)(scope, receive, send))
        self.assertEqual(calls, ["DELETE"])
        self.assertIn((b"mcp-protocol-version", b"2025-11-25"), seen_headers)

    def test_legacy_protocol_request_passes_through_without_buffering(self):
        events = [{"type": "http.request", "body": b"x", "more_body": False}]
        seen = []

        async def receive():
            return events.pop(0)

        async def app(scope, wrapped_receive, send):
            seen.append(await wrapped_receive())

        async def send(message):
            pass

        scope = self.scope([(b"mcp-protocol-version", b"2025-11-25")])
        asyncio.run(LegacyDiscoverCompat(app)(scope, receive, send))
        self.assertEqual(seen[0]["body"], b"x")


if __name__ == "__main__":
    unittest.main()

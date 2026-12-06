"""Protocol bridge for a 2026-era outer MCP client talking to the legacy v1 HTTP server.

This module has no server startup side effects so it can be exercised in isolation.
"""
from __future__ import annotations

import json
from starlette.responses import JSONResponse


class LegacyDiscoverCompat:
    def __init__(self, app, *, path: str = "/mcp", max_request_body_size: int = 4 * 1024 * 1024, fallback_protocol: str = "2025-11-25"):
        self.app = app
        self.path = path
        self.max_request_body_size = int(max_request_body_size)
        self.fallback_protocol = fallback_protocol

    async def __call__(self, scope, receive, send):
        if not (scope.get("type") == "http" and scope.get("path") == self.path):
            await self.app(scope, receive, send)
            return

        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope.get("headers", [])}
        if headers.get("mcp-protocol-version") != "2026-07-28":
            await self.app(scope, receive, send)
            return

        method = scope.get("method")
        if method != "POST":
            # Established-session GET/DELETE requests may inherit AgentDock's
            # outer 2026 header too. v1 validates these headers, so normalize
            # them without buffering or otherwise changing the request.
            new_headers = []
            for key, value in scope.get("headers", []):
                if key.decode("latin-1").lower() == "mcp-protocol-version":
                    value = self.fallback_protocol.encode("latin-1")
                new_headers.append((key, value))
            scope = dict(scope)
            scope["headers"] = new_headers
            await self.app(scope, receive, send)
            return

        chunks: list[bytes] = []
        total = 0
        more_body = True
        while more_body:
            message = await receive()
            if message.get("type") != "http.request":
                # A genuine disconnect must never become a synthetic request.
                return
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > self.max_request_body_size:
                response = JSONResponse(
                    {"jsonrpc": "2.0", "id": "server-error", "error": {"code": -32600, "message": "Request body too large"}},
                    status_code=413,
                )
                await response(scope, receive, send)
                return
            chunks.append(chunk)
            more_body = bool(message.get("more_body", False))

        raw_body = b"".join(chunks)
        try:
            payload = json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = None

        if "mcp-session-id" not in headers and isinstance(payload, dict) and payload.get("method") == "server/discover":
            response = JSONResponse(
                {"jsonrpc": "2.0", "id": payload.get("id"), "error": {"code": -32601, "message": "Method not found"}}
            )
            await response(scope, receive, send)
            return

        # The v1 SDK cannot validate the outer 2026 protocol header. The body
        # still carries the client's initialize version; only the leaked outer
        # header is normalized to the newest protocol understood by this v1 server.
        new_headers = []
        for key, value in scope.get("headers", []):
            if key.decode("latin-1").lower() == "mcp-protocol-version":
                value = self.fallback_protocol.encode("latin-1")
            new_headers.append((key, value))
        scope = dict(scope)
        scope["headers"] = new_headers

        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)

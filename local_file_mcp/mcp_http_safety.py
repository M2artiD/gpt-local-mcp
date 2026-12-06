"""Transport-level guards for expected client disconnects."""
from __future__ import annotations

from starlette.requests import ClientDisconnect


class ExpectedClientDisconnectGuard:
    """Treat a peer disconnect during HTTP body/response handling as normal EOF.

    The MCP transport still unwinds its own cleanup/finally blocks. This guard only
    prevents expected client aborts from surfacing as Uvicorn application errors.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        try:
            await self.app(scope, receive, send)
        except ClientDisconnect:
            return

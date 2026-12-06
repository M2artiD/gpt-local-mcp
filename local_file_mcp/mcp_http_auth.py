"""Authentication guard for the loopback MCP HTTP transport.

The tunnel and AgentDock are separate processes.  They receive the same
short-lived-at-rest local token through the process environment and send it
as ``X-Local-MCP-Token`` to the Python MCP upstream.  Health checks stay
unauthenticated so the supervisors can recover a stale process.
"""
from __future__ import annotations

import hmac
import os
from typing import Awaitable, Callable

from starlette.responses import JSONResponse


TOKEN_ENV = "LOCAL_MCP_HTTP_TOKEN"
TOKEN_HEADER = b"x-local-mcp-token"
AUTH_HEADER = b"authorization"


def configured_token() -> str:
    """Return the configured token or fail closed when the service is miswired."""
    token = os.environ.get(TOKEN_ENV, "").strip()
    if len(token) < 32:
        raise RuntimeError(
            f"{TOKEN_ENV} must contain a random token with at least 32 characters"
        )
    return token


def _decode_header(value: bytes) -> str | None:
    try:
        decoded = value.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return decoded or None


def _provided_tokens(scope: dict) -> tuple[list[str], bool]:
    tokens: list[str] = []
    valid = True
    for key, value in scope.get("headers", []):
        key = key.lower()
        if key == TOKEN_HEADER:
            token = _decode_header(value)
            if token is not None:
                tokens.append(token)
            else:
                valid = False
            continue
        if key == AUTH_HEADER:
            authorization = _decode_header(value)
            if authorization is None:
                valid = False
                continue
            scheme, separator, token = authorization.partition(" ")
            if separator and scheme.lower() == "bearer" and token.strip():
                tokens.append(token.strip())
            else:
                valid = False
    return tokens, valid


def is_authorized(scope: dict, expected: str | None = None) -> bool:
    expected = configured_token() if expected is None else expected
    if len(expected.strip()) < 32:
        return False
    provided, valid = _provided_tokens(scope)
    if not valid or not provided:
        return False
    # If a proxy supplies both supported headers, every value must agree.
    return all(hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")) for token in provided)


class LocalMcpAuth:
    """ASGI middleware protecting MCP requests while preserving health probes."""

    def __init__(self, app: Callable[..., Awaitable[None]], token: str | None = None):
        self.app = app
        self.token = configured_token() if token is None else token.strip()
        if len(self.token) < 32:
            raise RuntimeError(
                f"{TOKEN_ENV} must contain a random token with at least 32 characters"
            )

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("path") in {"/healthz", "/readyz"}:
            await self.app(scope, receive, send)
            return
        if is_authorized(scope, self.token):
            await self.app(scope, receive, send)
            return
        response = JSONResponse(
            {"error": "authentication required", "code": "MCP_AUTH_REQUIRED"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
        await response(scope, receive, send)

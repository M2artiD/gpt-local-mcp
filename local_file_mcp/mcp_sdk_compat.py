"""Narrow compatibility guards for known MCP Python SDK v1 lifecycle races."""
from __future__ import annotations

import functools
from importlib.metadata import version


def install_v1_cancellation_response_guard() -> bool:
    """Suppress only the known cancel-vs-respond race in MCP SDK 1.x.

    A genuine second response still reaches the SDK assertion. MCP 2.x is left
    untouched because it uses the rebuilt protocol engine.
    """
    try:
        major = int(version("mcp").split(".", 1)[0])
    except (ValueError, LookupError):
        return False
    if major >= 2:
        return False

    from mcp.shared.session import RequestResponder

    original = RequestResponder.respond
    if getattr(original, "_local_mcp_cancel_guard", False):
        return False

    @functools.wraps(original)
    async def guarded(self, response):
        if getattr(self, "_completed", False):
            try:
                cancelled = bool(self.cancelled)
            except (AttributeError, RuntimeError):
                cancelled = False
            if cancelled:
                return None
        return await original(self, response)

    guarded._local_mcp_cancel_guard = True
    RequestResponder.respond = guarded
    return True

"""Loopback-only Streamable HTTP entry point for the local file MCP."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from importlib.metadata import version as package_version
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parent
LOG_PATH = Path(os.environ.get("LOCAL_MCP_HTTP_EVENT_LOG", str(CONFIG_DIR / "mcp-http.log")))
RUNTIME_LOG_PATH = Path(os.environ.get("LOCAL_MCP_HTTP_RUNTIME_LOG", str(CONFIG_DIR / "mcp-http-runtime.log")))

# pythonw has no stdout/stderr handles. Uvicorn's logging formatter inspects
# those streams during startup, so provide a durable, line-buffered sink.
_runtime_log = RUNTIME_LOG_PATH.open("a", encoding="utf-8", buffering=1)
sys.stdout = _runtime_log
sys.stderr = _runtime_log

from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp_http_compat import LegacyDiscoverCompat
from mcp_http_auth import LocalMcpAuth
from mcp_http_safety import ExpectedClientDisconnectGuard
import server_plus


host = '127.0.0.1'
port = int(os.environ.get("LOCAL_MCP_HTTP_PORT", "18181"))
mcp = server_plus.mcp
SDK_VERSION = package_version("mcp")
SDK_MAJOR = int(SDK_VERSION.split(".", 1)[0])
HTTP_PATH = "/mcp"
HTTP_MAX_REQUEST_BODY_SIZE = 4 * 1024 * 1024
HTTP_MAX_SESSIONS = 128
HTTP_SESSION_IDLE_TIMEOUT = 300.0

# MCP v2 speaks 2026-07-28 natively. Only the legacy v1 server needs the
# AgentDock compatibility bridge and stateful-session tuning.
_native_streamable_http_app = mcp.streamable_http_app

if SDK_MAJOR >= 2:
    def _safe_streamable_http_app(**kwargs):
        authenticated = LocalMcpAuth(_native_streamable_http_app(**kwargs))
        return ExpectedClientDisconnectGuard(authenticated)

    mcp.streamable_http_app = _safe_streamable_http_app
else:
    def _set_legacy_setting(name, value):
        # Older MCP SDK releases use a pydantic settings model and reject
        # newer session-limit fields. Set only fields supported by that SDK.
        if name in getattr(type(mcp.settings), "model_fields", {}):
            setattr(mcp.settings, name, value)

    _set_legacy_setting("host", host)
    _set_legacy_setting("port", port)
    _set_legacy_setting("streamable_http_path", HTTP_PATH)
    _set_legacy_setting("json_response", True)
    _set_legacy_setting("stateless_http", False)
    _set_legacy_setting("max_sessions", HTTP_MAX_SESSIONS)
    _set_legacy_setting("session_idle_timeout", HTTP_SESSION_IDLE_TIMEOUT)
    _set_legacy_setting("log_level", os.environ.get("LOCAL_MCP_HTTP_LOG_LEVEL", "WARNING").lower())

    _original_streamable_http_app = mcp.streamable_http_app

    def _streamable_http_app_with_legacy_discover():
        legacy = LegacyDiscoverCompat(
            _original_streamable_http_app(),
            path=HTTP_PATH,
            max_request_body_size=HTTP_MAX_REQUEST_BODY_SIZE,
        )
        return LocalMcpAuth(legacy)

    mcp.streamable_http_app = _streamable_http_app_with_legacy_discover


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> JSONResponse:
    try:
        current_digest = server_plus.source_digest(server_plus.CONFIG_DIR)
        expected_digest = server_plus.mcp.source_digest
        drift = current_digest != expected_digest
    except OSError as exc:
        current_digest = None
        expected_digest = server_plus.mcp.source_digest
        drift = True
        error = f"{type(exc).__name__}: {exc}"
    body = {
            "status": "live",
            "transport": "streamable-http",
            "instance_id": mcp.instance_id,
            "pid": os.getpid(),
            "mcp_sdk_version": SDK_VERSION,
            "protocol_mode": "native-2026" if SDK_MAJOR >= 2 else "legacy-bridge",
            "source_digest": expected_digest,
            "source_digest_current": current_digest,
            "source_drift": drift,
        }
    if drift:
        body["status"] = "source-drift"
        body["error"] = locals().get("error", "running source differs from disk")
    return JSONResponse(body, status_code=503 if drift else 200)


def _event(kind: str, detail: str = "") -> None:
    record = {
        "at": datetime.now(timezone.utc).isoformat(),
        "event": kind,
        "pid": os.getpid(),
        "instance_id": mcp.instance_id,
        "detail": detail[:400],
    }
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    try:
        _event("start", f"listen={host}:{port} sdk={SDK_VERSION}")
        if SDK_MAJOR >= 2:
            mcp.run(
                transport="streamable-http",
                host=host,
                port=port,
                streamable_http_path=HTTP_PATH,
                json_response=True,
                stateless_http=False,
                max_request_body_size=HTTP_MAX_REQUEST_BODY_SIZE,
                session_idle_timeout=HTTP_SESSION_IDLE_TIMEOUT,
                max_sessions=HTTP_MAX_SESSIONS,
            )
        else:
            mcp.run(transport="streamable-http")
    except BaseException as exc:
        _event("fatal", f"{type(exc).__name__}: {exc}")
        raise
    finally:
        _event("exit")

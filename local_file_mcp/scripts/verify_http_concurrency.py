"""Start a temporary HTTP MCP instance and verify independent concurrent sessions."""
from __future__ import annotations

import asyncio
import json
import os
import secrets
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from protocol_fixture import SDK_MAJOR, build_fixture, unpack

if SDK_MAJOR >= 2:
    import httpx2 as httpx
else:
    import httpx


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def call_one(url: str, index: int, token: str) -> dict[str, object]:
    started = time.monotonic()
    session_ids = set()

    async def capture_session(response):
        session_id = response.headers.get("mcp-session-id")
        if session_id:
            session_ids.add(session_id)

    async with httpx.AsyncClient(
        headers={"X-Local-MCP-Token": token}, trust_env=False,
        event_hooks={"response": [capture_session]},
    ) as http_client:
        async with streamable_http_client(url, http_client=http_client) as streams:
            async with ClientSession(*streams[:2]) as session:
                await session.initialize()
                result = await session.call_tool("list_roots", {})
                payload = unpack(result)
                assert set(payload["roots"]) == {"main"}
                assert len(session_ids) == 1
                return {
                    "index": index,
                    "session_id": next(iter(session_ids)),
                    "instance_id": payload["runtime"]["instance_id"],
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
                }


async def run_batch(url: str, token: str, count: int = 16) -> list[dict[str, object]]:
    return await asyncio.gather(*(call_one(url, index, token) for index in range(count)))


def verify(base: Path) -> None:
    port = free_port()
    bundle, _, env = build_fixture(base)
    env["LOCAL_MCP_HTTP_PORT"] = str(port)
    env["LOCAL_MCP_HTTP_TOKEN"] = secrets.token_urlsafe(48)
    proc = subprocess.Popen(
        [sys.executable, str(bundle / "mcp_http_server.py")],
        cwd=bundle,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=0x08000000 if os.name == "nt" else 0,
    )
    url = f"http://127.0.0.1:{port}/mcp"
    health_url = f"http://127.0.0.1:{port}/healthz"
    try:
        deadline = time.monotonic() + 20
        health: dict[str, object] | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"HTTP MCP exited early with {proc.returncode}")
            try:
                response = httpx.get(health_url, timeout=1, trust_env=False)
                response.raise_for_status()
                health = response.json()
                break
            except (httpx.HTTPError, ValueError):
                time.sleep(0.1)
        if health is None:
            raise TimeoutError("HTTP MCP health endpoint did not become ready")

        unauthenticated = httpx.post(url, json={}, timeout=5, trust_env=False)
        assert unauthenticated.status_code == 401, unauthenticated.text
        wrong_token = httpx.post(
            url,
            headers={"X-Local-MCP-Token": "x" * len(env["LOCAL_MCP_HTTP_TOKEN"])},
            json={},
            timeout=5,
            trust_env=False,
        )
        assert wrong_token.status_code == 401, wrong_token.text

        started = time.monotonic()
        calls = asyncio.run(run_batch(url, env["LOCAL_MCP_HTTP_TOKEN"]))
        elapsed = round(time.monotonic() - started, 3)
        session_ids = {str(item["session_id"]) for item in calls}
        instance_ids = {str(item["instance_id"]) for item in calls}
        assert len(calls) == 16
        assert None not in {item["session_id"] for item in calls}
        assert len(session_ids) == 16
        assert len(instance_ids) == 1 and "None" not in instance_ids
        evidence = {
            "ok": True,
            "transport": "streamable-http",
            "requests": len(calls),
            "unique_sessions": len(session_ids),
            "unique_instances": len(instance_ids),
            "elapsed_seconds": elapsed,
            "max_call_ms": max(float(item["elapsed_ms"]) for item in calls),
            "health_status": health["status"],
            "unauthenticated_mcp_status": unauthenticated.status_code,
            "wrong_token_mcp_status": wrong_token.status_code,
        }
        print(json.dumps(evidence, ensure_ascii=False))
    finally:
        if os.name == "nt" and proc.poll() is None:
            # A Windows venv executable is a launcher that may keep a base-Python
            # child alive after terminating only the launcher PID.
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=0x08000000,
                check=False,
            )
        elif proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mcp-http-check-") as temp:
        verify(Path(temp))

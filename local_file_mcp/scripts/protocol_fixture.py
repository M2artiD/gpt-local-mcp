"""Temporary source tree and environment for isolated protocol checks."""
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil
import sys

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from mcp_runtime import CORE_SOURCE_FILES

SDK_MAJOR = int(version("mcp").split(".", 1)[0])


def build_fixture(base):
    bundle = base / "server"
    workspace = base / "workspace"
    home = base / "home"
    appdata = home / "appdata"
    bundle.mkdir()
    workspace.mkdir()
    appdata.mkdir(parents=True)
    for name in CORE_SOURCE_FILES:
        shutil.copyfile(PROJECT / name, bundle / name)
    (bundle / "roots.txt").write_text(f"main={workspace}\n", encoding="utf-8")
    system_keys = {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
        "TMPDIR", "LANG", "LC_ALL",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in system_keys}
    env.update(
        HOME=str(home), USERPROFILE=str(home), APPDATA=str(appdata),
        LOCALAPPDATA=str(appdata), LOCAL_MCP_AUDIT=str(base / "audit.jsonl"),
        PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
    )
    return bundle, workspace, env


def unpack(result):
    error = result.is_error if SDK_MAJOR >= 2 else result.isError
    if error:
        raise AssertionError(str(result.content))
    payload = result.structured_content if SDK_MAJOR >= 2 else result.structuredContent
    if payload is None:
        text_results = [item.text for item in result.content if item.type == "text"]
        if len(text_results) == 1:
            payload = json.loads(text_results[0])
    if not isinstance(payload, dict):
        raise AssertionError("Tool response omitted its structured payload")
    return payload

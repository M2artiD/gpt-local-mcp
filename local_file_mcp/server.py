"""A local, workspace-scoped filesystem MCP server.

Security model:
- Exposes only LOCAL_MCP_ROOT (or ./workspace by default).
- Rejects absolute paths, parent traversal, and symbolic-link components.
- No shell, arbitrary command execution, or permanent-delete tool.
- File updates are backed up and written atomically where practical.
"""
from __future__ import annotations

import fnmatch
import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any

from mcp_runtime import invalid_windows_component, is_link_or_reparse, reject_link_components

try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP

SERVER_NAME = "local-file-mcp"
MAX_READ_BYTES = int(os.environ.get("LOCAL_MCP_MAX_READ_BYTES", str(1 * 1024 * 1024)))
MAX_SEARCH_FILE_BYTES = int(os.environ.get("LOCAL_MCP_MAX_SEARCH_FILE_BYTES", str(512 * 1024)))
DEFAULT_MAX_ENTRIES = 200
BACKUP_DIR_NAME = ".local-mcp-backups"


def _workspace() -> Path:
    configured = os.environ.get("LOCAL_MCP_ROOT", "").strip()
    root = Path(configured).expanduser() if configured else (Path(__file__).resolve().parent / "workspace")
    reject_link_components(root)
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve(strict=True)


def _safe_relative(relative_path: str | Path) -> Path:
    raw = str(relative_path or ".").strip()
    candidate = Path(raw)
    windows_candidate = PureWindowsPath(raw)
    if (candidate.is_absolute() or candidate.drive or windows_candidate.root
            or windows_candidate.drive or raw.startswith(("\\\\", "//"))):
        raise ValueError("请使用工作区内的相对路径，不允许绝对路径。")
    if any(part == ".." for part in candidate.parts) or any(part == ".." for part in windows_candidate.parts):
        raise ValueError("路径不能包含 ..。")
    if "\x00" in raw:
        raise ValueError("路径包含无效字符。")
    if any(invalid_windows_component(name) for name in candidate.parts):
        raise ValueError("路径包含保留名称或无效字符。")
    return candidate


def _resolve(relative_path: str | Path = ".", *, must_exist: bool = False) -> Path:
    root = _workspace()
    rel = _safe_relative(relative_path)
    current = root / rel
    reject_link_components(current)
    result = current.resolve(strict=must_exist)
    try:
        result.relative_to(root)
    except ValueError as exc:
        raise ValueError("目标路径超出允许的工作区。") from exc
    if must_exist and not result.exists():
        raise FileNotFoundError(f"文件或目录不存在：{relative_path}")
    return result


def _rel_string(path: Path) -> str:
    return path.relative_to(_workspace()).as_posix() or "."


def _backup(path: Path) -> str | None:
    if not path.exists() or not path.is_file():
        return None
    root = _workspace()
    rel = path.relative_to(root)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    backup = root / BACKUP_DIR_NAME / stamp / rel
    reject_link_components(backup)
    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, backup)
    return _rel_string(backup)


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    fd, temp_name = tempfile.mkstemp(prefix=".local-mcp-tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _is_text_file(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size > MAX_SEARCH_FILE_BYTES:
        return False
    try:
        with path.open("rb") as fh:
            sample = fh.read(8192)
        return b"\x00" not in sample
    except OSError:
        return False


def _entries(base: Path, recursive: bool):
    pending = [base]
    while pending:
        try:
            for item in pending.pop().iterdir():
                if item.name == BACKUP_DIR_NAME or item.name.startswith(".local-mcp-tmp-"):
                    continue
                yield item
                if recursive and not is_link_or_reparse(item) and item.is_dir():
                    pending.append(item)
        except OSError:
            continue


mcp = FastMCP(SERVER_NAME)


@mcp.tool()
def workspace_info() -> dict[str, Any]:
    """显示当前允许访问的工作区路径、限制和备份规则。"""
    root = _workspace()
    return {
        "workspace": str(root),
        "max_read_bytes": MAX_READ_BYTES,
        "max_search_file_bytes": MAX_SEARCH_FILE_BYTES,
        "automatic_backups": BACKUP_DIR_NAME,
        "permanent_delete_available": False,
        "note": "只允许访问此目录；写入/编辑前会备份已有文件；不提供永久删除或命令执行。",
    }


@mcp.tool()
def list_files(path: str = ".", recursive: bool = False, max_entries: int = DEFAULT_MAX_ENTRIES) -> dict[str, Any]:
    """列出工作区中的文件和目录。path 为工作区相对路径。默认只列一层。"""
    target = _resolve(path, must_exist=True)
    if not target.is_dir():
        raise ValueError("path 必须是目录。")
    max_entries = max(1, min(int(max_entries), 1000))
    items: list[dict[str, Any]] = []
    for item in _entries(target, recursive):
        rel = _rel_string(item)
        try:
            if is_link_or_reparse(item):
                items.append({"path": rel, "type": "symlink_skipped"})
                continue
            stat = item.stat()
            items.append({
                "path": rel,
                "type": "directory" if item.is_dir() else "file",
                "size_bytes": stat.st_size if item.is_file() else None,
                "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            })
        except OSError as exc:
            items.append({"path": rel, "error": str(exc)})
        if len(items) >= max_entries:
            break
    items.sort(key=lambda row: (row.get("type") != "directory", row["path"].casefold()))
    return {"directory": _rel_string(target), "count": len(items), "items": items, "truncated_or_limited": len(items) >= max_entries}


@mcp.tool()
def read_file(path: str, start_line: int = 1, end_line: int | None = None) -> dict[str, Any]:
    """读取 UTF-8 文本文件；可选指定行范围。单次最多读取 1 MiB（可通过环境变量调整）。"""
    target = _resolve(path, must_exist=True)
    if not target.is_file():
        raise ValueError("path 必须是文件。")
    size = target.stat().st_size
    if size > MAX_READ_BYTES:
        raise ValueError(f"文件大小 {size} 字节，超过单次读取上限 {MAX_READ_BYTES} 字节。请先缩小文件或调整 LOCAL_MCP_MAX_READ_BYTES。")
    try:
        content = target.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("文件不是 UTF-8 文本，未读取。") from exc
    lines = content.splitlines()
    start_line = max(1, int(start_line))
    stop = len(lines) if end_line is None else max(start_line, min(int(end_line), len(lines)))
    selected = lines[start_line - 1:stop]
    return {"path": _rel_string(target), "total_lines": len(lines), "start_line": start_line, "end_line": start_line + len(selected) - 1, "content": "\n".join(selected)}


@mcp.tool()
def search_files(query: str, path: str = ".", file_glob: str = "*", search_contents: bool = True,
                 case_sensitive: bool = False, max_results: int = 50) -> dict[str, Any]:
    """按文件名和/或文本内容搜索。忽略备份目录、隐藏临时文件和过大的文件。"""
    if not query:
        raise ValueError("query 不能为空。")
    base = _resolve(path, must_exist=True)
    if not base.is_dir():
        raise ValueError("path 必须是目录。")
    limit = max(1, min(int(max_results), 200))
    needle = query if case_sensitive else query.casefold()
    results: list[dict[str, Any]] = []
    scanned = 0
    for item in _entries(base, True):
        try:
            rel = _rel_string(item)
            parts = Path(rel).parts
            if BACKUP_DIR_NAME in parts or is_link_or_reparse(item) or item.name.startswith(".local-mcp-tmp-"):
                continue
            if not item.is_file() or not fnmatch.fnmatch(item.name, file_glob):
                continue
            scanned += 1
            name = item.name if case_sensitive else item.name.casefold()
            if needle in name:
                results.append({"path": rel, "match": "filename"})
            if search_contents and _is_text_file(item):
                try:
                    with item.open("r", encoding="utf-8-sig", errors="strict") as fh:
                        for line_no, line in enumerate(fh, start=1):
                            hay = line if case_sensitive else line.casefold()
                            if needle in hay:
                                results.append({"path": rel, "match": "content", "line": line_no, "text": line.rstrip()[:500]})
                                if len(results) >= limit:
                                    return {"query": query, "count": len(results), "results": results, "scanned_files": scanned, "limited": True}
                except (OSError, UnicodeDecodeError):
                    pass
            if len(results) >= limit:
                break
        except (OSError, ValueError):
            continue
    return {"query": query, "count": len(results), "results": results[:limit], "scanned_files": scanned, "limited": len(results) >= limit}


@mcp.tool()
def create_file(path: str, content: str, overwrite: bool = False) -> dict[str, Any]:
    """创建 UTF-8 文本文件。默认拒绝覆盖已有文件；overwrite=true 时会先备份。"""
    target = _resolve(path)
    if target.exists() and not overwrite:
        raise FileExistsError("文件已存在。如确实要覆盖，请显式设置 overwrite=true。")
    if target.exists() and not target.is_file():
        raise ValueError("目标路径不是普通文件。")
    if target.exists() and target.stat().st_size > MAX_READ_BYTES * 10:
        raise ValueError("目标文件过大，拒绝覆盖以降低误操作风险。")
    backup = _backup(target) if target.exists() else None
    _atomic_write(target, content)
    return {"ok": True, "path": _rel_string(target), "bytes_written": len(content.encode('utf-8')), "backup": backup}


@mcp.tool()
def edit_file(path: str, old_text: str, new_text: str, replace_all: bool = False) -> dict[str, Any]:
    """精确替换文本文件中的一段内容。要求原文存在且默认只出现一次；修改前自动备份。"""
    target = _resolve(path, must_exist=True)
    if not target.is_file():
        raise ValueError("path 必须是文件。")
    if target.stat().st_size > MAX_READ_BYTES:
        raise ValueError(f"文件超过读取上限 {MAX_READ_BYTES} 字节，拒绝直接编辑。")
    if not old_text:
        raise ValueError("old_text 不能为空，防止意外整文件替换。")
    try:
        original = target.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("文件不是 UTF-8 文本，未修改。") from exc
    occurrences = original.count(old_text)
    if occurrences == 0:
        raise ValueError("未找到完全匹配的 old_text，文件没有修改。")
    if occurrences > 1 and not replace_all:
        raise ValueError(f"old_text 出现了 {occurrences} 次。请提供更精确的片段，或显式设置 replace_all=true。")
    updated = original.replace(old_text, new_text) if replace_all else original.replace(old_text, new_text, 1)
    backup = _backup(target)
    _atomic_write(target, updated)
    return {"ok": True, "path": _rel_string(target), "replacements": occurrences if replace_all else 1, "backup": backup}


@mcp.tool()
def create_directory(path: str) -> dict[str, Any]:
    """在工作区内创建目录（含必要的父目录）。"""
    target = _resolve(path)
    target.mkdir(parents=True, exist_ok=False)
    return {"ok": True, "path": _rel_string(target)}


@mcp.tool()
def copy_file(source: str, destination: str, overwrite: bool = False) -> dict[str, Any]:
    """复制工作区内的文件。默认不覆盖目标；覆盖前自动备份目标。"""
    src = _resolve(source, must_exist=True)
    dst = _resolve(destination)
    if not src.is_file():
        raise ValueError("source 必须是普通文件。")
    if dst.exists() and not overwrite:
        raise FileExistsError("目标已存在；如确实要覆盖，请显式设置 overwrite=true。")
    if dst.exists() and not dst.is_file():
        raise ValueError("destination 不是普通文件。")
    backup = _backup(dst) if dst.exists() else None
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return {"ok": True, "source": _rel_string(src), "destination": _rel_string(dst), "backup": backup}


@mcp.tool()
def move_file(source: str, destination: str, overwrite: bool = False) -> dict[str, Any]:
    """移动/重命名工作区内的文件。默认不覆盖目标；覆盖前备份目标。"""
    src = _resolve(source, must_exist=True)
    dst = _resolve(destination)
    if not src.is_file():
        raise ValueError("source 必须是普通文件，不支持移动目录。")
    if src == dst:
        raise ValueError("源文件与目标路径相同。")
    if dst.exists() and not overwrite:
        raise FileExistsError("目标已存在；如确实要覆盖，请显式设置 overwrite=true。")
    if dst.exists() and not dst.is_file():
        raise ValueError("destination 不是普通文件。")
    backup = _backup(dst) if dst.exists() else None
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    shutil.move(str(src), str(dst))
    return {"ok": True, "source": _rel_string(src), "destination": _rel_string(dst), "backup": backup}


@mcp.tool()
def file_info(path: str) -> dict[str, Any]:
    """查看工作区内文件/目录的基本信息。"""
    target = _resolve(path, must_exist=True)
    stat = target.stat()
    return {
        "path": _rel_string(target),
        "type": "directory" if target.is_dir() else "file",
        "size_bytes": stat.st_size,
        "modified_utc": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
        "suffix": target.suffix,
    }


if __name__ == "__main__":
    # MCP stdio protocol must use stdout exclusively; avoid print() in this process.
    mcp.run(transport="stdio")

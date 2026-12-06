"""server_plus.py - Local File MCP（扩展版）

在原 server.py 基础上扩展：
  + 通过 LOCAL_MCP_ROOTS 指定专用工作区（别名=绝对路径）
  + 软删除 / 回收区 / 恢复 / 清空回收区
  + SSH 配置发现、本机cmd/PowerShell、持久后台任务与审计日志
  + 受保护路径（写入/删除默认拒绝系统目录）
  + 机密文件读取防护（默认拒绝读私钥/令牌）
  + 审计日志（所有写/删/ssh 操作）

环境变量：
  LOCAL_MCP_ROOTS          多根定义，缺失时回退 LOCAL_MCP_ROOT
  LOCAL_MCP_STRICT         1=启用受保护路径（默认 1）
  LOCAL_MCP_ALLOW_SECRETS  1=允许读取机密文件（默认 0）
  LOCAL_MCP_SSH_HOSTS      允许 ssh 的主机别名，逗号分隔（默认空 = ssh_exec 禁用）
  LOCAL_MCP_SSH_ALLOW_DANGEROUS  1=跳过灾难命令黑名单（默认 0）
  LOCAL_MCP_MAX_READ_BYTES  默认 1 MiB
  LOCAL_MCP_MAX_SEARCH_FILE_BYTES 默认 512 KiB
  LOCAL_MCP_SEARCH_MAX_FILES 搜索扫描文件数上限，默认 20000
  LOCAL_MCP_AUDIT          审计日志路径（默认 <项目目录>/mcp-audit.jsonl）

安全模型：
  - 路径必须是"别名/相对路径"或"盘符绝对路径"（盘符须已配置为根）
  - 拒绝 ..、NUL、UNC
  - 不跟随符号链接与 NTFS 目录联接
  - 删除为软删除：移入 <root>/.local-mcp-trash/<时间戳>/，附 manifest 可恢复
  - trusted-owner 策略开放当前账号shell能力；文件工具护栏只约束直接文件工具
"""
from __future__ import annotations

import base64
import codecs
import errno
import fnmatch
import hashlib
import json
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp.types import ToolAnnotations
from mcp_remote_jobs import launcher as remote_launcher, query as remote_query, parse as remote_parse
from mcp_runtime import (JobStore, TERMINAL, configured_ssh_hosts, make_mcp, policy,
                         source_digest, tail_bytes, warn, atomic_json, spawn_independent,
                         run_bounded, invalid_windows_component, is_link_or_reparse,
                         reject_link_components, CALL_CACHE)

SERVER_NAME = "local-file-mcp-plus"

MAX_READ_BYTES = int(os.environ.get("LOCAL_MCP_MAX_READ_BYTES", str(1 * 1024 * 1024)))
MAX_SEARCH_FILE_BYTES = int(os.environ.get("LOCAL_MCP_MAX_SEARCH_FILE_BYTES", str(512 * 1024)))
MAX_WRITE_BYTES = int(os.environ.get("LOCAL_MCP_MAX_WRITE_BYTES", str(8 * 1024 * 1024)))
SEARCH_MAX_FILES = int(os.environ.get("LOCAL_MCP_SEARCH_MAX_FILES", "20000"))
MAX_SSH_OUTPUT = int(os.environ.get("LOCAL_MCP_MAX_TOOL_TEXT_BYTES", str(16 * 1024)))   # transport-safe interactive stdout/stderr window
DEFAULT_MAX_ENTRIES = 200

# MCP 工具元数据描述操作的读写属性。
_RO_LOCAL = ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                            idempotentHint=True, openWorldHint=False)
_RO_SSH = ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                          idempotentHint=True, openWorldHint=True)
_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                         idempotentHint=False, openWorldHint=True)


def _silent_kwargs(extra_flags: int = 0) -> dict[str, Any]:
    """子进程静默运行：不弹控制台窗口（Windows）。

    Windows 的 CREATE_NO_WINDOW 与 DETACHED_PROCESS 不能同时使用。
    """
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return {"creationflags": 0x08000000 | int(extra_flags),  # CREATE_NO_WINDOW
            "startupinfo": si}

# --- 健壮性参数 ---
# 单次响应内容上限：超过就截断并给续读游标，避免传输层把响应切断
MAX_RESPONSE_BYTES = int(os.environ.get("LOCAL_MCP_MAX_RESPONSE_BYTES", str(32 * 1024)))
# 单次调用墙钟上限：任何工具都必须在此时限内返回结果，避免被隧道/客户端判为超时中断
CALL_DEADLINE = float(os.environ.get("LOCAL_MCP_CALL_DEADLINE_SECONDS", "25"))
# 遍历时的总条目上限，防止在巨大目录树上长时间卡住
WALK_MAX_ENTRIES = int(os.environ.get("LOCAL_MCP_WALK_MAX_ENTRIES", "50000"))
# Windows 锁冲突重试
LOCK_RETRIES = int(os.environ.get("LOCAL_MCP_LOCK_RETRIES", "3"))


def _long(p: Path | str) -> str:
    """Windows 长路径支持：超过 240 字符时加 \\\\?\\ 前缀。"""
    s = str(p)
    if os.name != "nt" or s.startswith("\\\\?\\"):
        return s
    if s.startswith("\\\\"):
        if len(s) >= 240:
            return "\\\\?\\UNC\\" + s.lstrip("\\")
        return s
    return "\\\\?\\" + s if len(s) >= 240 else s


def _io_retry(fn, *args, **kwargs):
    """对 Windows 共享冲突/临时锁做短重试（读为主，幂等）。"""
    last: Exception | None = None
    for attempt in range(max(1, LOCK_RETRIES)):
        try:
            return fn(*args, **kwargs)
        except (PermissionError, BlockingIOError, OSError) as exc:
            last = exc
            if attempt + 1 < LOCK_RETRIES:
                time.sleep(0.25 * (attempt + 1))
    raise last  # type: ignore[misc]


def _read_bytes(path: Path, start: int = 0, length: int | None = None) -> bytes:
    def _do() -> bytes:
        with open(_long(path), "rb") as fh:
            if start:
                fh.seek(start)
            return fh.read(length) if length is not None else fh.read()

    return _io_retry(_do)


MAGIC_SIGS = [
    (b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpeg"), (b"GIF8", "gif"),
    (b"%PDF", "pdf"), (b"PK\x03\x04", "zip/ooxml"), (b"PK\x05\x06", "zip(empty)"),
    (b"\x1f\x8b", "gzip"), (b"\x7fELF", "elf"), (b"MZ", "pe/exe"), (b"RIFF", "riff"),
    (b"OggS", "ogg"), (b"\xfd7zXZ\x00", "xz"), (b"7z\xbc\xaf\x27\x1c", "7z"),
    (b"BZh", "bzip2"), (b"\x00\x00\x01\x00", "ico"), (b"BM", "bmp"),
    (b"\x04\x22\x4d\x18", "lz4"), (b"ftyp", "mp4"), (b"\x1a\x45\xdf\xa3", "matroska"),
]
BOM_UTF16_LE = b"\xff\xfe"
BOM_UTF16_BE = b"\xfe\xff"


def _sniff(raw: bytes) -> tuple[bool, str]:
    """判断是否二进制。返回 (is_binary, kind)。"""
    if not raw:
        return False, "empty"
    if raw.startswith((BOM_UTF16_LE, BOM_UTF16_BE)):
        return False, "utf16-text"
    for sig, kind in MAGIC_SIGS:
        if raw.startswith(sig):
            return True, kind
    if b"\x00" in raw[:8192]:
        return True, "binary(nul)"
    sample = raw[:8192]
    weird = sum(1 for b in sample if b < 9 or (13 < b < 32) or b == 127)
    if len(sample) and weird / len(sample) > 0.10:
        return True, "binary(nonprintable)"
    return False, "text"


ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "big5", "cp1252", "latin-1")


def _decode_best(raw: bytes, preferred: str | None = None) -> tuple[str, str, bool]:
    """多编码回退解码。返回 (text, encoding_used, had_errors)。

    顺序：优先指定编码 → utf-8 系 → gb18030（覆盖 gbk/cp936）→ big5 → cp1252 → latin-1。
    绝不抛异常。
    """
    if raw.startswith(BOM_UTF16_LE) or raw.startswith(BOM_UTF16_BE):
        try:
            return raw.decode("utf-16"), "utf-16", False
        except UnicodeDecodeError:
            pass
    order: list[str] = []
    if preferred:
        order.append(preferred)
    order.extend(e for e in ENCODINGS if e != preferred)
    for enc in order:
        try:
            return raw.decode(enc), enc, False
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace"), "utf-8/replace", True


def _iter_entries(root: Path, recursive: bool, max_depth: int, deadline: float, stats=None):
    """迭代目录项，剪枝（备份/回收/依赖目录），带深度与时限保护。"""
    stack: list[tuple[Path, int]] = [(root, 0)]
    stats = stats if stats is not None else {}
    scanned = 0
    while stack:
        cur, depth = stack.pop()
        if time.time() > deadline or scanned > WALK_MAX_ENTRIES:
            stats['limited'] = True
            return
        try:
            with os.scandir(_long(cur)) as it:
                for entry in it:
                    scanned += 1
                    if scanned > WALK_MAX_ENTRIES:
                        stats['limited'] = True
                        return
                    if time.time() > deadline:
                        stats['limited'] = True
                        return
                    if _skip_dir(entry.name) or entry.name.startswith(".local-mcp-tmp-"):
                        continue
                    p = Path(entry.path)
                    yield p
                    if recursive:
                        try:
                            if entry.is_dir(follow_symlinks=False) and not is_link_or_reparse(p):
                                if depth + 1 <= max_depth:stack.append((p, depth + 1))
                                else:stats['limited'] = True
                        except OSError:
                            stats['limited'] = True
                            continue
        except OSError:
            stats['limited'] = True
            continue


BACKUP_DIR_NAME = ".local-mcp-backups"
TRASH_DIR_NAME = ".local-mcp-trash"
STRICT = os.environ.get("LOCAL_MCP_STRICT", "1") != "0"
ALLOW_SECRETS = os.environ.get("LOCAL_MCP_ALLOW_SECRETS", "0") == "1"

AUDIT_PATH = os.environ.get(
    "LOCAL_MCP_AUDIT",
    str(Path(__file__).resolve().parent / "mcp-audit.jsonl"),
)

# ---------------------------------------------------------------- 根目录

CONFIG_DIR = Path(__file__).resolve().parent


def _control_plane_paths() -> tuple[set[Path], tuple[Path, ...]]:
    """Return mutable-control files and directories excluded from file mutations.

    The MCP roots intentionally remain broad for trusted-owner shell work.  The
    file tools must still be unable to rewrite the policy, startup, supervisor,
    or credential material that controls that trust boundary.
    """
    files = {
        CONFIG_DIR / name for name in (
            'access-policy.json', 'roots.txt', 'ssh-hosts.txt', 'local-workdirs.txt',
            'mcp-backend-runtime.txt', 'mcp_http_server.py', 'server_plus.py',
            'mcp_runtime.py', 'mcp_http_auth.py', 'mcp_http_compat.py',
            'mcp_http_safety.py', 'mcp_sdk_compat.py', 'mcp_session_trace.py',
            'mcp_search_worker.py', 'mcp_bg_tools_addon.py', 'local_job_runner.py',
            'mcp_remote_jobs.py', 'backend_service.ps1',
            'tunnel_service.ps1', 'tunnel_watch.ps1', 'service_restart_helper.ps1',
            'mcp_silent_launch.py', 'tunnel-key.dpapi', 'server.py', 'restart_request.json',
            'mcp_service_process.ps1', 'tunnel_accounts.ps1', 'tunnel_peers.ps1', 'tunnel_console.ps1',
            'tunnel_console.xaml', 'setup_profile.ps1', 'install_windows.ps1', 'set_workspace.ps1',
            'start_chatgpt_tunnel.ps1', 'inspect_tunnel.ps1', 'mcpctl.cmd', 'run_hidden.vbs',
        )
    }
    files.update({
        CONFIG_DIR.parent / name for name in (
            '启动MCP.bat', '停止MCP.bat', '检查MCP状态.bat', '查看MCP日志.bat',
            '换号-切换ChatGPT账号.bat', '多账号隧道.bat', '多账号隧道.vbs',
        )
    })
    directories = [
        CONFIG_DIR / 'agentdock',
        CONFIG_DIR / 'tunnel-accounts',
        CONFIG_DIR / 'tools' / 'tunnel-client',
        CONFIG_DIR / 'config',
    ]
    appdata = os.environ.get('APPDATA', '').strip()
    if appdata:
        directories.append(Path(appdata) / 'tunnel-client')
    return files, tuple(directories)


def _is_control_plane_path(path: Path) -> bool:
    target = Path(os.path.abspath(str(path)))
    files, directories = _control_plane_paths()
    if any(os.path.normcase(str(target)) == os.path.normcase(str(candidate)) for candidate in files):
        return True
    if any(_is_under(target, directory) for directory in directories):
        return True
    # A hard link can give a protected file an apparently harmless path under
    # an allowed root. samefile detects that alias on Windows and POSIX.
    if target.exists():
        for candidate in files:
            if not candidate.exists():
                continue
            try:
                if os.path.samefile(target, candidate):
                    return True
            except OSError:
                continue
    return False


def _assert_not_control_plane(path: Path, action: str) -> None:
    if _is_control_plane_path(path):
        raise ValueError(
            f'[控制面保护] 拒绝对服务策略、启动脚本、凭据或注册表执行{action}：{path}'
        )


def _config_lines(filename: str) -> list[str]:
    """热读配置目录下的文本配置（支持 # 注释/空行，兼容 BOM）。

    每次调用都重新读文件，因此修改 roots.txt / ssh-hosts.txt 后无需重启 daemon。
    """
    path = CONFIG_DIR / filename
    cache=CALL_CACHE.get();key=('config_lines',str(path))
    if cache is not None and key in cache:return list(cache[key])
    if not path.is_file():
        return []
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f'Cannot read authoritative config {filename}; no environment fallback') from exc
    out: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        out.append(s)
    if cache is not None:cache[key]=list(out)
    return out


def _normalize(p: str) -> Path:
    raw = p.strip().strip('"').strip("'")
    raw = raw.replace("/", os.sep)
    return Path(os.path.abspath(raw))


def _roots() -> dict[str, Path]:
    """解析根定义。优先级：roots.txt（热读）> 环境变量 LOCAL_MCP_ROOTS > LOCAL_MCP_ROOT。"""
    out: dict[str, Path] = {}
    file_lines = _config_lines("roots.txt")
    if (CONFIG_DIR/'roots.txt').exists() and not file_lines:
        raise ValueError('roots.txt is empty; no environment fallback')
    raw = ";".join(file_lines) if file_lines else os.environ.get("LOCAL_MCP_ROOTS", "").strip()
    if raw:
        for chunk in re.split(r"[;\n]+", raw):
            chunk = chunk.strip()
            if not chunk or "=" not in chunk:
                raise ValueError('Malformed root definition')
            alias, path = chunk.split("=", 1)
            alias = alias.strip().lower().rstrip(":")
            if not alias or not path.strip():
                raise ValueError('Malformed root alias or path')
            out[alias] = _normalize(path)
            reject_link_components(out[alias])
    if not out:
        single = os.environ.get("LOCAL_MCP_ROOT", "").strip()
        base = _normalize(single) if single else (CONFIG_DIR / "workspace")
        out["main"] = base
        reject_link_components(base)
        if not single:
            base.mkdir(exist_ok=True)
    return out


# ---------------------------------------------------------------- 路径防护

def _protected_roots() -> list[Path]:
    cands = [
        os.environ.get("SystemRoot", r"C:\Windows"),
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("ProgramData", r"C:\ProgramData"),
        os.environ.get("windir", r"C:\Windows"),
    ]
    for r in _roots().values():
        drive = r.drive + os.sep if r.drive else None
        if drive:
            cands.append(os.path.join(drive, "System Volume Information"))
            cands.append(os.path.join(drive, "$Recycle.Bin"))
            cands.append(os.path.join(drive, "$WinREAgent"))
            cands.append(os.path.join(drive, "Recovery"))
    out = []
    for c in cands:
        if c:
            try:
                out.append(_normalize(c))
            except Exception:
                pass
    return out


SECRET_PATTERNS = [
    # 账号配置和常见凭据格式统一排除在直接文件操作之外。
    re.compile(r"(?:^|[\\/])\.ssh(?:[\\/]|$)", re.I),
    re.compile(r"(?:^|[\\/])\.workbuddy(?:[\\/]|$)", re.I),
    re.compile(r"(?:^|[\\/])\.ssh[\\/]id_[^\\/]*$", re.I),
    re.compile(r"(?:^|[\\/])id_(?:rsa|dsa|ecdsa|ed25519)[^\\/]*$", re.I),
    re.compile(r"\.(?:pem|key|pfx|p12|jks|ppk|kdbx|dpapi)$", re.I),
    re.compile(r"(?:^|[\\/])\.env(?:\..*)?$", re.I),
    re.compile(r"credentials?[^\\/]*\.(?:json|ini|txt|yaml|yml)$", re.I),
    re.compile(r"(?:^|[\\/])\.aws[\\/]", re.I),
    re.compile(r"(?:^|[\\/])\.docker[\\/]config\.json$", re.I),
    re.compile(r"recovery[_-]?codes?", re.I),
    re.compile(r"\.token$", re.I),
    re.compile(r"^oauth2?\b.*\.txt$", re.I),
    re.compile(r"(?:^|[\\/])known_hosts", re.I),
]


def _is_secret(path: Path) -> bool:
    if ALLOW_SECRETS:
        return False
    s = str(path)
    return any(p.search(s) for p in SECRET_PATTERNS)


def _assert_not_secret(path: Path, action: str) -> None:
    """统一检查直接文件操作涉及的凭据路径。"""
    if _is_secret(path):
        raise ValueError(f"[机密防护] {action}被拒绝：该路径被判定为凭据/私钥类。"
                         f"如确需，设 LOCAL_MCP_ALLOW_SECRETS=1。")


def _is_protected(path: Path) -> bool:
    if not STRICT:
        return False
    try:
        target = Path(os.path.abspath(str(path)))
    except Exception:
        return True
    for prot in _protected_roots():
        try:
            target.relative_to(prot)
            return True
        except ValueError:
            continue
    return False


def _assert_writable(path: Path, action: str) -> None:
    _assert_not_control_plane(path, action)
    if _is_protected(path):
        raise ValueError(f"[受保护路径] 拒绝对系统目录执行{action}：{path}（如需关闭，设 LOCAL_MCP_STRICT=0）")


# ---------------------------------------------------------------- 审计

def _audit(tool: str, detail: dict[str, Any]) -> None:
    try:
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "tool": tool,
            **detail,
        }
        line = json.dumps(rec, ensure_ascii=False)
        with open(AUDIT_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception as exc:
        warn('Audit write failed: ' + type(exc).__name__)


# ---------------------------------------------------------------- 路径解析

def _split(raw: str) -> tuple[str, str]:
    """把用户给的路径拆成 (别名, 相对路径)。"""
    s = str(raw or ".").strip().strip('"')
    if "\x00" in s:
        raise ValueError("路径包含无效字符。")
    if s.startswith(("\\\\", "//")):
        raise ValueError("不支持 UNC 网络路径。")
    s = s.replace("/", os.sep)
    if any(part == ".." for part in Path(s).parts):
        raise ValueError("路径不能包含 ..。")

    roots = _roots()
    m = re.match(r"^([A-Za-z]):(?:[\\/]+(.*))?$", s)
    if m:
        alias = m.group(1).lower()
        rest = (m.group(2) or "").strip("\\/")
        if alias not in roots:
            raise ValueError(f"盘符 {alias.upper()}: 不是已配置的根。已配置：{sorted(roots)}")
        return alias, rest

    parts = [p for p in s.split(os.sep) if p not in ("", ".")]
    if not parts:
        if len(roots) == 1:
            return next(iter(roots)), ""
        raise ValueError(f"需要指定根别名：{sorted(roots)}")
    head = parts[0].lower().rstrip(":")
    if head in roots:
        return head, os.sep.join(parts[1:])
    if len(roots) == 1:
        return next(iter(roots)), os.sep.join(parts)
    raise ValueError(f"路径必须以根别名开头（例如 {sorted(roots)[0]}/...）。当前可用：{sorted(roots)}")


def _resolve(raw: str = ".", *, must_exist: bool = False) -> Path:
    alias, rel = _split(raw)
    root = _roots()[alias]
    reject_link_components(root)
    current = root
    for part in [p for p in rel.split(os.sep) if p not in ("", ".")]:
        current = current / part
        if invalid_windows_component(part):
            raise ValueError("路径包含保留名称或无效字符。")
        if is_link_or_reparse(current):
            raise ValueError("路径不能包含符号链接或 NTFS 目录联接。")
    result = Path(os.path.abspath(str(current)))
    try:
        result.relative_to(root)
    except ValueError as exc:
        raise ValueError("目标路径超出允许的根目录。") from exc
    if must_exist and not result.exists():
        raise FileNotFoundError(f"文件或目录不存在：{raw}")
    return result


def _label(path: Path) -> str:
    """把绝对路径转回 'alias/rel' 形式。"""
    for alias, root in _roots().items():
        try:
            rel = path.relative_to(root)
            return f"{alias}/" + rel.as_posix()
        except ValueError:
            continue
    return str(path)


def _trash_root(path: Path) -> Path:
    """找到该路径所在根的回收区。"""
    root = _owning_root(path)
    if root is None or path == root:
        raise ValueError("只能将工作区内的文件或子目录移入回收区。")
    trash = root / TRASH_DIR_NAME
    reject_link_components(trash)
    return trash


def _owning_root(path: Path) -> Path | None:
    """找到包含该路径的根（按最长前缀匹配，避免 C:\\Foo 误匹配 C:\\Foo2）。"""
    best: Path | None = None
    for root in _roots().values():
        try:
            path.relative_to(root)
        except ValueError:
            continue
        if best is None or len(str(root)) > len(str(best)):
            best = root
    return best


def _backup(path: Path) -> str | None:
    if not path.exists() or not path.is_file():
        return None
    root = _owning_root(path)
    if root is None:
        return None
    try:
        rel = path.relative_to(root)
    except ValueError:
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    backup = root / BACKUP_DIR_NAME / stamp / rel
    reject_link_components(backup)
    try:
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_long(path), _long(backup))
    except OSError as exc:
        raise OSError('Backup failed; original file was not overwritten') from exc
    return _label(backup)


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    fd, temp_name = tempfile.mkstemp(prefix=".local-mcp-tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_name, _long(path))
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _is_text_file(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size > MAX_SEARCH_FILE_BYTES:
            return False
        is_bin, _ = _sniff(_read_bytes(path, 0, 8192))
        return not is_bin
    except OSError:
        return False


def _skip_dir(name: str) -> bool:
    return name in {
        BACKUP_DIR_NAME, TRASH_DIR_NAME, "$Recycle.Bin", "System Volume Information",
        "node_modules", ".git", "__pycache__", ".venv", "venv", "WinSxS",
    }


mcp = make_mcp(SERVER_NAME, lambda: CONFIG_DIR)

def _runtime_info():
    cache=CALL_CACHE.get()
    if cache is not None and 'runtime_info' in cache:return cache['runtime_info']
    current_source_digest = source_digest(CONFIG_DIR)
    effective={'roots':{a:str(p) for a,p in _roots().items()},'ssh_hosts':_ssh_allowlist(),
               'policy':policy(CONFIG_DIR),'local_workdirs':[str(p) for p in _local_workdirs()]}
    info={'instance_id':mcp.instance_id,'pid':os.getpid(),'started_at':mcp.started_at,
          'source_digest':mcp.source_digest,'source_digest_current':current_source_digest,
          'source_drift':current_source_digest != mcp.source_digest,
          'config_dir':str(CONFIG_DIR),
          'config_digest':hashlib.sha256(json.dumps(effective,sort_keys=True).encode()).hexdigest(),
          'roots_source':'roots.txt' if (CONFIG_DIR/'roots.txt').exists() else 'environment/default',
          'ssh_host_count':len(effective['ssh_hosts'])}
    if cache is not None:cache['runtime_info']=info
    return info

mcp.runtime_info=_runtime_info

# --- 后台任务/日志/内容搜索 addon（致命缺失补齐）---
try:
    from mcp_bg_tools_addon import register_bg_tools
    _bg = register_bg_tools(mcp, resolve_path=_resolve, jobs_dir=Path.home() / ".mcp-jobs",
        execute=lambda *a, **kw: local_exec(*a, **kw),
        store_getter=lambda: JobStore(LOCAL_JOBS_DIR), secret_guard=_assert_not_secret)
    globals().update(_bg or {})
except Exception as _e:
    print(f"[addon] register_bg_tools failed: {_e}", file=sys.stderr, flush=True)
    raise


# ---------------------------------------------------------------- 只读工具

@mcp.tool(annotations=_RO_LOCAL)
def workspace_info() -> dict[str, Any]:
    """显示所有可访问的根、限制、护栏状态与备份/回收规则。"""
    return {
        "access_policy":policy(CONFIG_DIR),
        "local_command_workdirs":[str(p) for p in _local_workdirs()],
        "execution":{"silent":True,"durable_local_jobs":True,"reuse_completed":True,
                     "worker_lanes":8,"control_lanes":4,
                     "job_states":["STARTING","RUNNING","SUCCEEDED","FAILED","UNKNOWN"]},
        "roots": {a: str(p) for a, p in _roots().items()},
        "path_forms": ["<alias>/相对路径", "盘符绝对路径（盘符须为已配置的根）"],
        "max_read_bytes": MAX_READ_BYTES,
        "max_write_bytes": MAX_WRITE_BYTES,
        "max_response_bytes": MAX_RESPONSE_BYTES,
        "call_deadline_seconds": CALL_DEADLINE,
        "walk_max_entries": WALK_MAX_ENTRIES,
        "max_search_file_bytes": MAX_SEARCH_FILE_BYTES,
        "search_max_files": SEARCH_MAX_FILES,
        "backups_dir": BACKUP_DIR_NAME,
        "trash_dir": TRASH_DIR_NAME,
        "soft_delete": True,
        "protected_paths_enforced": STRICT,
        "secrets_read_allowed": ALLOW_SECRETS,
        "ssh_hosts": _ssh_allowlist(),
        "audit_log": AUDIT_PATH,
        "self_service": {
            "status_tool": "service_status",
            "restart_tool": "service_restart",
            "tunnel_log": _label(CONFIG_DIR / "tunnel.log"),
            "watch_log": _label(CONFIG_DIR / "tunnel_watch.log"),
            "restart_log": _label(CONFIG_DIR / "service_restart.log"),
            "watchdog": "计划任务 LocalFileMCP-Watch 每 3 分钟探活并自动拉起；service_restart 用于受控重启。",
            "deadline_note": "隧道对单次调用约有 120 秒响应截止（不可改）；长任务用 ssh_exec(background=True)"
                             "后台执行，并用 read_remote_log(wait_seconds=…) 分块等待（总等待时长不受限）。",
        },
        "secret_policy": {
            "拒绝": "SSH 账户目录、私钥、环境文件和已知凭据文件。",
            "作用范围": "直接文件工具的读/写/复制/移动/编辑/删除/搜索；trusted-owner的shell与SSH按当前账号权限运行，不受这些文件工具护栏约束。",
            "总开关": "环境变量 LOCAL_MCP_ALLOW_SECRETS=1 可整体放开（需重启隧道）。",
        },
        "note": "写入/编辑前自动备份；删除为软删除可恢复；受保护路径拒绝写删；"
                "私钥/令牌默认不可读写（详见 secret_policy）。",
    }


@mcp.tool(annotations=_RO_LOCAL)
def list_roots() -> dict[str, Any]:
    """列出所有根别名及其绝对路径。"""
    return {"roots": {a: str(p) for a, p in _roots().items()}}


@mcp.tool(annotations=_RO_LOCAL)
def list_files(path: str = ".", recursive: bool = False, max_entries: int = DEFAULT_MAX_ENTRIES,
               max_depth: int = 8) -> dict[str, Any]:
    """列出目录内容。path 例如 main/documents。

    带深度上限、条目上限与墙钟时限保护：目录再大也会返回结果而不是卡住。
    """
    target = _resolve(path, must_exist=True)
    if not target.is_dir():
        raise ValueError("path 必须是目录。")
    cap = max(1, min(int(max_entries), 2000))
    depth = max(0, min(int(max_depth), 32))
    deadline = time.time() + CALL_DEADLINE
    items: list[dict[str, Any]] = []
    hit_deadline = False
    walk_stats = {}
    for item in _iter_entries(target, recursive, depth, deadline, walk_stats):
        if time.time() > deadline:
            hit_deadline = True
            break
        try:
            if is_link_or_reparse(item):
                items.append({"path": _label(item), "type": "link_skipped"})
                continue
            st = item.stat()
            items.append({
                "path": _label(item),
                "type": "directory" if item.is_dir() else "file",
                "size_bytes": st.st_size if item.is_file() else None,
                "modified": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(),
            })
        except OSError as exc:
            items.append({"path": _label(item), "error": str(exc)})
        if len(items) >= cap:
            break
    items.sort(key=lambda r: (r.get("type") != "directory", r["path"].casefold()))
    limited = len(items) >= cap or bool(walk_stats.get('limited'))
    return {"directory": _label(target), "count": len(items), "items": items,
            "truncated_or_limited": limited, "deadline_hit": hit_deadline,
            "note": ("已达到条目上限，可用 max_entries 提高或缩小 path。" if limited else None)}


@mcp.tool(annotations=_RO_LOCAL)
def read_file(path: str, start_line: int = 1, end_line: int | None = None,
              start_byte: int = 0, max_bytes: int | None = None,
              encoding: str | None = None, allow_binary: bool = False) -> dict[str, Any]:
    """无损分页读文件。next_byte指向实际返回文本对应的源字节边界。
    默认固定用文件头样本检测编码；显式encoding解码失败会报错。文本保留换行。
    二进制allow_binary=true返回base64。行范围只筛选本页，续读按字节游标。
    """
    target = _resolve(path,must_exist=True)
    if not target.is_file():raise ValueError('path must be a file')
    _assert_not_secret(target,'read')
    stat = target.stat();size=stat.st_size;start=max(0,int(start_byte))
    cap=max(1,int(MAX_RESPONSE_BYTES));requested=max(1,min(int(max_bytes or MAX_READ_BYTES),cap))
    base={'path':_label(target),'size_bytes':size,'file_version':str(size)+':'+str(stat.st_mtime_ns),'start_byte':start}
    if start>=size:return {**base,'binary':False,'encoding':'n/a','content':'','next_byte':size,'eof':True,'truncated':False,'total_lines_in_chunk':0}
    sample=_read_bytes(target,0,min(size,65536));binary,kind=_sniff(sample)
    if binary:
        if allow_binary and cap<4:raise ValueError('Response byte cap is too small for base64')
        count=min(requested,max(1,(cap//4)*3)) if allow_binary else requested
        raw=_read_bytes(target,start,count);next_byte=start+len(raw)
        return {**base,'binary':True,'kind':kind,'encoding':'base64' if allow_binary else 'n/a',
                'content':base64.b64encode(raw).decode('ascii') if allow_binary else '',
                'next_byte':next_byte,'eof':next_byte>=size,'truncated':next_byte<size,'total_lines_in_chunk':0}
    if encoding:
        enc=codecs.lookup(encoding).name
    elif sample.startswith((BOM_UTF16_LE,BOM_UTF16_BE)):enc='utf-16'
    else:
        enc=None
        for candidate in ('utf-8','gb18030','big5','cp1252','latin-1'):
            try:codecs.getincrementaldecoder(candidate)('strict').decode(sample,final=len(sample)==size);enc=candidate;break
            except UnicodeDecodeError:continue
    bom=0
    if enc in ('utf-16','utf-16-le','utf-16-be'):
        if sample.startswith(BOM_UTF16_LE):enc='utf-16-le';bom=2 if start==0 else 0
        elif sample.startswith(BOM_UTF16_BE):enc='utf-16-be';bom=2 if start==0 else 0
        elif enc=='utf-16':raise ValueError('UTF16 requires BOM or explicit byte order')
    elif enc in ('utf-8','utf-8-sig'):
        enc='utf-8';bom=3 if start==0 and sample.startswith(codecs.BOM_UTF8) else 0
    raw=_read_bytes(target,start+bom,requested+4)
    take=min(requested,len(raw));decoder=codecs.getincrementaldecoder(enc)('strict')
    while True:
        decoder.reset();text=decoder.decode(raw[:take],final=start+bom+take>=size)
        if text or take>=len(raw):break
        take+=1
    returned=[];used=0
    for char in text:
        n=len(char.encode('utf-8'))
        if used+n>cap:break
        returned.append(char);used+=n
    body=''.join(returned)
    if not body and text:raise ValueError('Response byte cap is smaller than one Unicode character')
    consumed=len(body.encode(enc));next_byte=start+bom+consumed
    if next_byte<=start:raise ValueError('Cannot decode at this byte boundary; use the returned cursor and encoding')
    lines=body.splitlines(keepends=True);sl=max(1,int(start_line));stop=len(lines) if end_line is None else max(sl,min(int(end_line),len(lines)))
    selected=body if sl==1 and end_line is None else ''.join(lines[sl-1:stop])
    return {**base,'binary':False,'kind':kind,'encoding':enc,'decode_had_errors':False,'content':selected,
            'next_byte':next_byte,'eof':next_byte>=size,'truncated':next_byte<size,'total_lines_in_chunk':len(lines),
            'line_window':{'start_line':sl,'end_line':stop},'note':'Continue using next_byte and returned encoding' if next_byte<size else None}


@mcp.tool(annotations=_RO_LOCAL)
def search_files(query: str, path: str = ".", file_glob: str = "*", search_contents: bool = True,
                 case_sensitive: bool = False, max_results: int = 50,
                 max_depth: int = 16) -> dict[str, Any]:
    """按文件名/内容搜索。自动剪枝并受扫描数、深度与墙钟三重上限保护。

    内容匹配使用多编码回退解码，因此 GBK 等非 UTF-8 中文文件也能被搜到。
    """
    if not query:
        raise ValueError("query 不能为空。")
    base = _resolve(path, must_exist=True)
    if not base.is_dir():
        raise ValueError("path 必须是目录。")
    limit = max(1, min(int(max_results), 200))
    depth = max(0, min(int(max_depth), 32))
    needle = query if case_sensitive else query.casefold()
    results: list[dict[str, Any]] = []
    scanned = 0
    skipped_binary = 0
    deadline = time.time() + CALL_DEADLINE
    walk_stats = {}
    scan_limited = False

    for item in _iter_entries(base, True, depth, deadline, walk_stats):
        if scanned >= SEARCH_MAX_FILES or time.time() > deadline:
            scan_limited = True
            break
        try:
            if not item.is_file() or not fnmatch.fnmatch(item.name, file_glob):
                continue
            if is_link_or_reparse(item):
                scan_limited = True
                continue
            if _is_protected(item) or _is_secret(item):
                continue
            scanned += 1
            name = item.name if case_sensitive else item.name.casefold()
            if needle in name:
                results.append({"path": _label(item), "match": "filename"})
            if search_contents:
                try:
                    if item.stat().st_size > MAX_SEARCH_FILE_BYTES:
                        scan_limited = True
                        continue
                    raw = _read_bytes(item, 0, MAX_SEARCH_FILE_BYTES)
                except OSError:
                    scan_limited = True
                    continue
                is_bin, _ = _sniff(raw)
                if is_bin:
                    skipped_binary += 1
                    continue
                text, enc_used, _ = _decode_best(raw)
                for line_no, line in enumerate(text.splitlines(), start=1):
                    hay = line if case_sensitive else line.casefold()
                    if needle in hay:
                        results.append({"path": _label(item), "match": "content", "encoding": enc_used,
                                        "line": line_no, "text": line.rstrip()[:500]})
                        if len(results) >= limit:
                            return {"query": query, "count": len(results), "results": results,
                                    "scanned_files": scanned, "limited": True,
                                    "skipped_binary": skipped_binary}
            if len(results) >= limit:
                break
        except (OSError, ValueError):
            scan_limited = True
            continue

    return {"query": query, "count": len(results), "results": results[:limit],
            "scanned_files": scanned, "limited": len(results) >= limit or scan_limited or bool(walk_stats.get('limited')),
            "skipped_binary": skipped_binary,
            "deadline_hit": time.time() > deadline}


@mcp.tool(annotations=_RO_LOCAL)
def file_info(path: str) -> dict[str, Any]:
    """查看文件/目录基本信息（不会因占用或权限问题直接失败）。"""
    target = _resolve(path, must_exist=True)
    try:
        st = target.stat()
    except OSError as exc:
        return {"path": _label(target), "error": str(exc)}
    info: dict[str, Any] = {"path": _label(target),
                            "type": "directory" if target.is_dir() else "file",
                            "size_bytes": st.st_size,
                            "modified_utc": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(),
                            "suffix": target.suffix}
    if target.is_file():
        try:
            is_bin, kind = _sniff(_read_bytes(target, 0, 8192))
            info["binary"] = is_bin
            info["kind"] = kind
        except OSError:
            info["binary"] = None
    return info


# ---------------------------------------------------------------- 写入工具

@mcp.tool(annotations=_WRITE)
def create_file(path: str, content: str, overwrite: bool = False) -> dict[str, Any]:
    """创建/覆盖 UTF-8 文本文件。覆盖前自动备份。受保护路径拒绝写入。"""
    target = _resolve(path)
    _assert_writable(target, "写入")
    _assert_not_secret(target, "写入/覆盖")
    if len(content.encode("utf-8")) > MAX_WRITE_BYTES:
        raise ValueError(f"内容超过写入上限 {MAX_WRITE_BYTES} 字节。")
    if target.exists() and not overwrite:
        raise FileExistsError("文件已存在。如确要覆盖，请设 overwrite=true。")
    if target.exists() and not target.is_file():
        raise ValueError("目标路径不是普通文件。")
    backup = _backup(target) if target.exists() else None
    _atomic_write(target, content)
    _audit("create_file", {"path": _label(target), "overwrite": overwrite, "backup": backup,
                           "bytes": len(content.encode('utf-8'))})
    return {"ok": True, "path": _label(target), "bytes_written": len(content.encode('utf-8')), "backup": backup}


@mcp.tool(annotations=_WRITE)
def edit_file(path: str, old_text: str, new_text: str, replace_all: bool = False,
              expected_sha256: str | None = None) -> dict[str, Any]:
    """精确文本替换。修改前自动备份。"""
    target = _resolve(path, must_exist=True)
    _assert_writable(target, "编辑")
    _assert_not_secret(target, "编辑")
    if not target.is_file():
        raise ValueError("path 必须是文件。")
    if target.stat().st_size > MAX_READ_BYTES:
        raise ValueError(f"文件超过读取上限 {MAX_READ_BYTES} 字节，拒绝直接编辑。")
    if not old_text:
        raise ValueError("old_text 不能为空。")
    try:
        original_bytes = target.read_bytes()
        if expected_sha256 and hashlib.sha256(original_bytes).hexdigest() != expected_sha256:
            raise ValueError('File changed since it was read; expected_sha256 mismatch')
        original = original_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("文件不是 UTF-8 文本，未修改。") from exc
    occurrences = original.count(old_text)
    if occurrences == 0:
        raise ValueError("未找到完全匹配的 old_text，文件没有修改。")
    if occurrences > 1 and not replace_all:
        raise ValueError(f"old_text 出现 {occurrences} 次。请提供更精确片段，或设 replace_all=true。")
    updated = original.replace(old_text, new_text) if replace_all else original.replace(old_text, new_text, 1)
    if original_bytes.startswith(codecs.BOM_UTF8):
        updated = '\ufeff' + updated
    if len(updated.encode('utf-8')) > MAX_WRITE_BYTES:
        raise ValueError('Edited content exceeds MAX_WRITE_BYTES')
    backup = _backup(target)
    _atomic_write(target, updated)
    _audit("edit_file", {"path": _label(target), "replacements": occurrences if replace_all else 1, "backup": backup})
    return {"ok": True, "path": _label(target), "replacements": occurrences if replace_all else 1, "backup": backup}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                 idempotentHint=True, openWorldHint=False))
def create_directory(path: str) -> dict[str, Any]:
    """创建目录（含父目录）。"""
    target = _resolve(path)
    _assert_writable(target, "创建目录")
    target.mkdir(parents=True, exist_ok=True)
    _audit("create_directory", {"path": _label(target)})
    return {"ok": True, "path": _label(target)}


def _atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(prefix='.local-mcp-tmp-',dir=str(dst.parent));os.close(fd)
    try:
        shutil.copy2(_long(src),name)
        with open(name,'rb') as f:os.fsync(f.fileno())
        os.replace(name,_long(dst))
    finally:
        if os.path.exists(name):os.unlink(name)


@mcp.tool(annotations=_WRITE)
def copy_file(source: str, destination: str, overwrite: bool = False) -> dict[str, Any]:
    """复制文件（可跨根）。覆盖前备份目标。"""
    src = _resolve(source, must_exist=True)
    dst = _resolve(destination)
    _assert_writable(dst, "写入")
    _assert_not_secret(src, "复制源")
    _assert_not_secret(dst, "复制目标")
    if not src.is_file():
        raise ValueError("source 必须是普通文件。")
    if dst.exists() and not overwrite:
        raise FileExistsError("目标已存在；如确要覆盖，请设 overwrite=true。")
    backup = _backup(dst) if dst.exists() else None
    dst.parent.mkdir(parents=True, exist_ok=True)
    _atomic_copy(src, dst)
    _audit("copy_file", {"source": _label(src), "destination": _label(dst), "backup": backup})
    return {"ok": True, "source": _label(src), "destination": _label(dst), "backup": backup}


@mcp.tool(annotations=_WRITE)
def move_file(source: str, destination: str, overwrite: bool = False) -> dict[str, Any]:
    """移动/重命名文件（可跨根）。覆盖前备份目标。"""
    src = _resolve(source, must_exist=True)
    dst = _resolve(destination)
    _assert_writable(src, "移动")
    _assert_writable(dst, "写入")
    _assert_not_secret(src, "移动源")
    _assert_not_secret(dst, "移动目标")
    if not src.is_file():
        raise ValueError("source 必须是普通文件，不支持移动目录。")
    if src == dst:
        raise ValueError("源与目标相同。")
    if dst.exists() and not overwrite:
        raise FileExistsError("目标已存在；如确要覆盖，请设 overwrite=true。")
    backup = _backup(dst) if dst.exists() else None
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(_long(src), _long(dst))
    except OSError as exc:
        if exc.errno!=errno.EXDEV and getattr(exc,'winerror',None)!=17:raise
        _atomic_copy(src, dst)
        src.unlink()
    _audit("move_file", {"source": _label(src), "destination": _label(dst), "backup": backup})
    return {"ok": True, "source": _label(src), "destination": _label(dst), "backup": backup}


# ---------------------------------------------------------------- 软删除

@mcp.tool(annotations=_WRITE)
def delete_path(path: str, recursive: bool = False) -> dict[str, Any]:
    """软删除：移入所在根的回收区，可用 restore_path 恢复。目录需 recursive=true。"""
    target = _resolve(path, must_exist=True)
    _assert_writable(target, "删除")
    _assert_not_secret(target, "删除")
    if target.is_dir() and not recursive:
        if any(target.iterdir()):
            raise ValueError("目录非空。如确要删除整个目录，请设 recursive=true。")
    trash = _trash_root(target)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    dest_dir = trash / stamp
    dest_dir.mkdir(parents=True)
    dest = dest_dir / "item"
    kind = "directory" if target.is_dir() else "file"
    size = None
    if kind == "file":
        try:
            size = target.stat().st_size
        except OSError:
            pass
    manifest = {
        "id": stamp,
        "original": str(target),
        "original_label": _label(target),
        "type": kind,
        "size_bytes": size,
        "deleted_at": datetime.now(timezone.utc).isoformat(),
        "moved_to": str(dest),
    }
    atomic_json(dest_dir / 'manifest.json', manifest)
    shutil.move(str(target), str(dest))
    _audit("delete_path", {"path": _label(target), "trash_id": stamp, "type": kind})
    return {"ok": True, "trash_id": stamp, "original": _label(target), "type": kind,
            "restore_hint": f"restore_path(trash_id='{stamp}')"}


@mcp.tool(annotations=_RO_LOCAL)
def list_trash(limit: int = 50) -> dict[str, Any]:
    """列出回收区条目。"""
    entries: list[dict[str, Any]] = []
    for alias, root in _roots().items():
        trash = root / TRASH_DIR_NAME
        reject_link_components(trash)
        if not trash.is_dir():
            continue
        for d in trash.iterdir():
            if is_link_or_reparse(d) or not d.is_dir():
                continue
            mf = d / "manifest.json"
            if is_link_or_reparse(mf):
                continue
            if mf.is_file():
                try:
                    item = json.loads(mf.read_text(encoding="utf-8"))
                except Exception:
                    continue
            else:
                item = {"id": d.name, "original_label": str(d), "note": "无 manifest（非本工具所建）"}
            item["root"] = alias
            entries.append(item)
    entries.sort(key=lambda e: str(e.get("deleted_at", "")), reverse=True)
    return {"count": len(entries), "items": entries[:max(1, min(int(limit), 500))]}


@mcp.tool(annotations=_WRITE)
def restore_path(trash_id: str, destination: str | None = None) -> dict[str, Any]:
    """从回收区恢复。destination 为空则恢复到原路径。"""
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}_[0-9]{6}Z", trash_id):
        raise ValueError("无效的回收条目 ID。")
    for alias, root in _roots().items():
        d = root / TRASH_DIR_NAME / str(trash_id)
        reject_link_components(d / "manifest.json")
        if not (d.is_dir() and (d / "manifest.json").is_file()):
            continue
        mf = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        items = [c for c in d.iterdir() if c.name != "manifest.json"]
        if len(items) != 1 or is_link_or_reparse(items[0]):
            raise ValueError("回收区条目无效。")
        item = items[0]
        if destination:
            dest = _resolve(destination)
        else:
            try:
                relative = Path(mf["original"]).relative_to(root)
                dest = _resolve(f"{alias}/{relative.as_posix()}")
            except ValueError:
                raise ValueError("原路径已不在当前根范围内。请显式指定 destination。")
        _assert_writable(dest, "恢复写入")
        _assert_not_secret(dest, "恢复写入")
        if dest.exists():
            raise FileExistsError(f"目标已存在，未恢复：{dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(item), str(dest))
        (d / "manifest.json").unlink()
        d.rmdir()
        _audit("restore_path", {"trash_id": str(trash_id), "restored_to": _label(dest)})
        return {"ok": True, "trash_id": str(trash_id), "restored_to": _label(dest)}
    raise FileNotFoundError(f"回收区中找不到条目：{trash_id}")


@mcp.tool(annotations=_WRITE)
def empty_trash(confirm: bool = False) -> dict[str, Any]:
    """永久清空回收区。必须显式 confirm=true。此操作不可恢复。"""
    if not confirm:
        raise ValueError("这是不可恢复操作。请显式传 confirm=true。")
    removed = 0
    for alias, root in _roots().items():
        trash = root / TRASH_DIR_NAME
        reject_link_components(trash)
        if trash.is_dir():
            for d in trash.iterdir():
                try:
                    if is_link_or_reparse(d):
                        continue
                    if d.is_dir():
                        shutil.rmtree(d)
                    else:
                        d.unlink()
                    removed += 1
                except OSError:
                    pass
    _audit("empty_trash", {"removed": removed, "confirm": True})
    return {"ok": True, "removed": removed, "warning": "已永久删除，不可恢复。"}


# ---------------------------------------------------------------- SSH

DANGEROUS_CMD = [
    re.compile(r"\brm\s+-[a-zA-Z]*[rR][a-zA-Z]*f?\s+/(?:\s|$)"),
    re.compile(r"\brm\s+-[a-zA-Z]*[rR][a-zA-Z]*f?\s+/\*"),
    re.compile(r"\bmkfs(\.\w+)?\b"),
    re.compile(r"\bdd\b[^\n]*\bof=/dev/(sd|nvme|vd|hd)"),
    re.compile(r"\b(shutdown|reboot|poweroff|halt)\b"),
    re.compile(r":\(\)\s*\{.*\};\s*:"),
    re.compile(r"\bchmod\s+-R\s+777\s+/(?:\s|$)"),
    re.compile(r">\s*/dev/(sd|nvme|vd|hd)"),
    re.compile(r"\b(iptables|nft)\s+(-F|flush)\b"),
    re.compile(r"\buserdel\b|\bpasswd\s+root\b|\b>\s*/etc/shadow"),
    re.compile(r"\bhistory\s+-c\b|\btruncate\b[^\n]*auth\.log"),
    re.compile(r"\bkillall\s+-9\b|\bpkill\s+-9\s+-u\b"),
    re.compile(r"\bsystemctl\s+(disable|stop)\s+(sshd|ssh)\b"),
]


def _ssh_allowlist() -> list[str]:
    """Hot-read configured SSH aliases and the optional explicit host list."""
    cache=CALL_CACHE.get()
    if cache is not None and 'ssh_hosts' in cache:return list(cache['ssh_hosts'])
    out = []
    for line in _config_lines('ssh-hosts.txt'):
        out.extend(h for h in re.split(r'[,\s]+', line) if h)
    out.extend(h for h in re.split(r'[,\s]+', os.environ.get('LOCAL_MCP_SSH_HOSTS','')) if h)
    if policy(CONFIG_DIR).get('ssh_hosts') == 'configured':
        out.extend(configured_ssh_hosts())
    result=list(dict.fromkeys(out))
    if cache is not None:cache['ssh_hosts']=result
    return result


@mcp.tool(annotations=_RO_SSH)
def ssh_list_hosts() -> dict[str, Any]:
    """列出允许 ssh_exec 使用的主机别名。"""
    hosts = _ssh_allowlist()
    return {"allowed_hosts": hosts, "enabled": bool(hosts),
            "hint": "白名单在项目目录 ssh-hosts.txt（热读，每行一个别名，# 开头为注释）。"}


TRANSIENT_SSH = re.compile(
    r"Connection closed|Connection reset|Connection timed out|Operation timed out|"
    r"kex_exchange_identification|Broken pipe|Connection abandoned|not responding",
    re.I,
)

# 隧道对单次工具调用约有 120 秒硬截止（response_timeout，超出即丢弃响应）。
# 同步 ssh 默认/上限 110 秒，留 ~10 秒送达余量；需要更久请用 background=True
# + read_remote_log(wait_seconds=...) 分块等待（总时长不受限）。
SSH_SYNC_TIMEOUT_CAP = 90
SSH_PROBE_TIMEOUT = 25
# 慢失败（预检超时=链路挂死/拥塞）的容忍次数：挂死很贵，连续几次就放弃并如实上报
SSH_PROBE_SLOW_MAX = max(1, min(int(os.environ.get("LOCAL_MCP_SSH_PROBE_SLOW", "2")), 6))
SSH_BG_LAUNCH_TIMEOUT = 72
SSH_BG_RECOVER_TIMEOUT = 40
# 同步命令的"命令阶段"重试上限：仅对"连接建立阶段即被关闭"（远端必然未执行）生效，
# 远端已执行但报错的情况绝不重试，因此对任何命令都是安全的。
SSH_CMD_RUN_RETRIES = max(1, min(int(os.environ.get("LOCAL_MCP_SSH_CMD_RETRIES", "3")), 5))


def _ssh_argv(host: str, command: str) -> list[str]:
    if not host or host.startswith('-') or any(c.isspace() or c=='\x00' for c in host):
        raise ValueError('Invalid SSH host alias')
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=accept-new", host, command]


_LINK_EARLY_ERR = re.compile(
    r"Connection closed by|Connection reset by peer|Connection refused|Connection timed out|"
    r"kex_exchange_identification|No route to host|Network is unreachable|"
    r"Operation timed out|closed by remote host", re.I)


def _link_closed_early(res: dict[str, Any]) -> bool:
    """No receipt proves non-execution; arbitrary command replay is disabled."""
    return False


def _ssh_run_checked(host: str, command: str, budget: float, retries: int,
                     run_retries: int = 1, per_attempt_cap: float | None = None,
                     retry_link_errors: bool = True,
                     idempotent: bool = False,
                     probe_timeout: float | None = None,
                     slow_fail_max: int | None = None,
                     skip_probe: bool = False) -> dict[str, Any]:
    """两阶段安全执行：先链路预检（`true`，无副作用、可重试），再执行命令。

    - budget：本次调用总墙钟预算（秒），必须小于隧道 ~120s 硬截止（留送达余量）；
    - retries：链路预检的最大尝试次数；
    - run_retries：命令阶段的尝试次数，默认 1（不重试）。>1 时**只在安全情形**下重跑：
      (a) idempotent=True：命令本身幂等（如后台启动器），任何失败（含超时）都可重跑；
      (b) 否则仅当"连接建立阶段即被关闭"（_link_closed_early：远端必然没执行）时重跑。
      绝不在"远端已执行但返回非零"时重试（防重复副作用）。
    - per_attempt_cap：单次尝试的墙钟上限（秒）。None = 用满剩余预算（长命令别截断）；
      快命令（如后台启动器）传小值，便于在预算内多试几次。
    - 返回：ok / phase(link_probe|run|budget) / attempts / run_attempts /
      attempt_elapsed_s / stdout / stderr / elapsed_s / timed_out。
    """
    t0 = time.monotonic()
    deadline = t0 + max(0.05, float(budget))
    attempts = 0
    last_err = ""
    link_ok = False
    fast_fails = 0
    slow_fails = 0
    pt_max = float(SSH_PROBE_TIMEOUT if probe_timeout is None else probe_timeout)
    slow_max = (SSH_PROBE_SLOW_MAX if slow_fail_max is None
                else max(1, int(slow_fail_max)))
    if skip_probe:
        # 跳过预检：少开一半连接（对跳板机是直接减负）。命令阶段仍受
        # "远端必然未执行才重试" 的安全规则保护，故对只读命令是安全的。
        link_ok = True
    # 自适应预检：隧道侧"瞬时掐断"（0.3 秒级、零成本）多试几次没关系；
    # "挂死"（10s 超时）很贵，连续 SSH_PROBE_SLOW_MAX 次就放弃并如实上报。
    while not link_ok and fast_fails < max(1, int(retries)) and slow_fails < slow_max:
        remaining = deadline - time.monotonic()
        # 首次尝试不做高门槛拦截——否则小预算（如 timeout_s=8）
        # 会因为 remaining 恰好 = max(10,budget)-ε 而立刻 break，出现"0 次尝试"的假失败。
        if attempts == 0:
            if remaining <= 1.0:
                break
        elif remaining < 10:
            break
        attempts += 1
        pt = time.monotonic()
        try:
            pr = run_bounded(_ssh_argv(host, "true"), capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=min(pt_max, remaining),
                                **_silent_kwargs())
        except FileNotFoundError as exc:
            raise ValueError("本机找不到 ssh 客户端（OpenSSH）。") from exc
        except subprocess.TimeoutExpired:
            slow_fails += 1
            last_err = f"预检超时（第 {attempts} 次，{int(pt_max)}s 内无响应）"
            continue
        if pr.returncode == 0:
            link_ok = True
            break
        last_err = (pr.stderr.decode("utf-8", "replace").strip() or f"exit={pr.returncode}")[-500:]
        # 跳板机 sshd 的 MaxStartups 限流（未认证连接队列满）——
        # 此时"重试更多"只会加剧拥堵，必须长冷却并计为挂起类失败。
        if "maxstartups" in last_err.lower():
            slow_fails += 1
            backoff = 6.0
        elif time.monotonic() - pt > 4.0:
            slow_fails += 1
            backoff = min(3.0, 0.7 * (1.6 ** max(0, slow_fails - 1)))
        else:
            fast_fails += 1
            backoff = min(2.0, 0.5 * (1.5 ** max(0, fast_fails - 1)))
        time.sleep(min(max(0,deadline-time.monotonic()), backoff * (0.75 + 0.5 * random.random())))  # jitter to avoid synchronized retries
    probe_elapsed = round(time.monotonic() - t0, 1)
    if not link_ok:
        maxstartups_hint = (
            "; bastion sshd may have reached its MaxStartups limit for unauthenticated "
            "connections; wait 30-60 seconds and avoid concurrent retry storms"
            if "maxstartups" in last_err.lower() else ""
        )
        return {"ok": False, "phase": "link_probe", "attempts": attempts,
                "stdout": "", "stderr": last_err, "timed_out": False,
                "probe_elapsed_s": probe_elapsed,
                "elapsed_s": round(time.monotonic() - t0, 1),
                "error": ((f"Link probe failed after {attempts} attempts "
                           f"(fast failures {fast_fails} / stalls {slow_fails}{maxstartups_hint}): "
                           f"{last_err[:200]}") if attempts else
                          ("Probe budget was exhausted before the first connection attempt. "
                           "This does not prove the link is down; increase timeout_s to at least "
                           "20 seconds or use ssh_ping for a short liveness check."))}
    total_runs = max(1, int(run_retries))
    last: dict[str, Any] = {}
    for ra in range(1, total_runs + 1):
        remaining = deadline - time.monotonic()
        if remaining < 0.2:
            if last:
                last["run_attempts"] = ra - 1
                last["elapsed_s"] = round(time.monotonic() - t0, 1)
                return last
            return {"ok": False, "phase": "budget", "attempts": attempts, "stdout": "", "stderr": "",
                    "timed_out": False, "elapsed_s": round(time.monotonic() - t0, 1),
                    "error": "预检后剩余预算不足，未执行命令；请直接重试。"}
        per_attempt = remaining if per_attempt_cap is None else min(remaining, float(per_attempt_cap))
        ta = time.monotonic()
        try:
            proc = run_bounded(_ssh_argv(host, command), capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=per_attempt, **_silent_kwargs())
        except subprocess.TimeoutExpired as exc:
            tout = (exc.stdout or b"").decode("utf-8", "replace")
            terr = (exc.stderr or b"").decode("utf-8", "replace")
            last = {"ok": False, "phase": "run", "attempts": attempts,
                    "run_attempts": ra, "attempt_elapsed_s": round(time.monotonic() - ta, 2),
                    "stdout": tout[-2000:], "stderr": terr[-2000:], "timed_out": True,
                    "elapsed_s": round(time.monotonic() - t0, 1),
                    "error": f"命令在预算 {int(per_attempt)}s 内未完成（本地已掐断 ssh；远端可能仍在运行）"}
            if idempotent and ra < total_runs:
                time.sleep(0.5)
                continue
            return last
        res = {"ok": proc.returncode == 0 and not proc.capture_partial, "phase": "run", "attempts": attempts,
               "truncated":proc.stdout_truncated or proc.stderr_truncated,
               "partial":proc.capture_partial,
               "run_attempts": ra, "attempt_elapsed_s": round(time.monotonic() - ta, 2),
               "probe_elapsed_s": probe_elapsed,
               "stdout": proc.stdout.decode("utf-8", "replace"),
               "stderr": proc.stderr.decode("utf-8", "replace"),
               "exit_code": proc.returncode, "timed_out": False,
               "elapsed_s": round(time.monotonic() - t0, 1)}
        if res["ok"] or ra >= total_runs:
            return res
        if idempotent:
            last = res  # 幂等：直接重跑
        elif retry_link_errors and _link_closed_early(res):
            last = res  # 远端必然未执行：安全重跑
        else:
            return res  # 其余情况：远端已执行或无法排除，绝不重试
        time.sleep(0.6)
    return last


@mcp.tool(annotations=_RO_SSH)
def ssh_ping(host: str, timeout_s: int = 8) -> dict[str, Any]:
    """【秒级链路判活】单次连接、绝不重试，最多 timeout_s 秒（3~30）给结论。

    专治"长命令把预算耗光、还分不清是链路还是远端环境"的问题：
      - link_ok      ：连上了（附耗时；>3s 表示链路"慢而通"，属隧道拥塞）
      - link_closed  ：连接建立阶段被掐断（0.3s 级，**远端必然没执行任何东西**）
      - link_timeout ：挂起无响应 → 链路/跳板/隧道侧问题，**不是**远端在跑任务
      - link_error   ：其它连接错误（附 stderr）
    用法建议：先 ssh_ping 拿结论（几秒），再决定是否发真正的重命令——两段耗时互不占用。
    """
    allowed = _ssh_allowlist()
    h = str(host).strip()
    if h not in allowed:
        raise ValueError(f"主机 '{h}' 不在允许列表。允许：{allowed}")
    cap = max(3, min(int(timeout_s), 30))
    t0 = time.monotonic()
    try:
        pr = subprocess.run(_ssh_argv(h, "true"), capture_output=True, timeout=cap,
                            **_silent_kwargs())
    except FileNotFoundError as exc:
        raise ValueError("本机找不到 ssh 客户端（OpenSSH）。") from exc
    except subprocess.TimeoutExpired:
        dt = round(time.monotonic() - t0, 2)
        _audit("ssh_ping", {"host": h, "verdict": "link_timeout", "elapsed_s": dt})
        return {"host": h, "verdict": "link_timeout", "elapsed_s": dt,
                "error": f"{cap}s 内无响应",
                "hint": "链路挂起：网络/跳板/隧道侧问题，不是远端在算任务。等一会儿重试，或换一台主机；"
                        "要跑重命令请改用 background=True（远端落盘，抗断）。"}
    dt = round(time.monotonic() - t0, 2)
    if pr.returncode == 0:
        _audit("ssh_ping", {"host": h, "verdict": "link_ok", "elapsed_s": dt})
        return {"host": h, "verdict": "link_ok", "elapsed_s": dt, "slow": dt > 3.0,
                "hint": ("链路正常，可以发命令了。" if dt <= 3.0
                         else "链路正常但偏慢（>3s，隧道拥塞时段）；重命令建议 background=True。")}
    err = (pr.stderr or b"").decode("utf-8", "replace").strip()[-300:]
    verdict = "link_closed" if (_LINK_EARLY_ERR.search(err) and dt < 4.0) else "link_error"
    _audit("ssh_ping", {"host": h, "verdict": verdict, "elapsed_s": dt, "exit_code": pr.returncode})
    return {"host": h, "verdict": verdict, "exit_code": pr.returncode, "elapsed_s": dt,
            "stderr": err,
            "hint": ("远端没执行任何命令（连接建立阶段就被掐断）——直接重试即可，"
                     "或让 MCP 自己重试（ssh_exec 会自适应重试）。" if verdict == "link_closed"
                     else "连接失败：先查网络/跳板/隧道，不要怀疑 GPU 或远端环境。")}


@mcp.tool(annotations=_WRITE)
def ssh_exec(host: str, command: str, timeout_s: int = 110, retries: int | None = None,
             background: bool = False, log_name: str = "",
             wait_seconds: int = 0, fast: bool = False, probe: bool = True) -> dict[str, Any]:
    """在允许列表中的远端主机执行命令（走本机 ssh 客户端）。

    同步命令只执行一次，断线/超时不自动重放；需要可恢复回执请用background=True。
    后台任务采用原子认领和持久退出码，同名同参数复用包括已完成结果；新实验用新log_name。
    状态STARTING/RUNNING/SUCCEEDED/FAILED/UNKNOWN；UNKNOWN需检查原任务，不会自动重跑。
    后台启动加等待共享75秒总预算，wait_seconds上限60秒。远端须支持Linux/bash/nohup。
    """
    allowed = _ssh_allowlist()
    if not allowed:
        raise ValueError("未配置 LOCAL_MCP_SSH_HOSTS，ssh_exec 已禁用。")
    h = str(host).strip()
    if h not in allowed:
        raise ValueError(f"主机 '{h}' 不在允许列表。允许：{allowed}")
    cmd = str(command or "").strip()
    if not cmd:
        raise ValueError("command 不能为空。")
    if os.environ.get("LOCAL_MCP_SSH_ALLOW_DANGEROUS", "0") != "1":
        for pat in DANGEROUS_CMD:
            if pat.search(cmd):
                raise ValueError(f"[安全护栏] 命令命中灾难性模式 {pat.pattern}，已拒绝。如确要执行，"
                                 f"请在启动脚本中设 LOCAL_MCP_SSH_ALLOW_DANGEROUS=1。")

    if background:
        started = time.monotonic()
        deadline = started + 75.0
        name, launcher = remote_launcher(cmd, str(log_name).strip())
        log_ref = f"~/.mcp-jobs/{name}.log"
        res = _ssh_run_checked(h, launcher, budget=30.0, retries=3,
                               run_retries=2, per_attempt_cap=15.0, idempotent=True,
                               skip_probe=not probe)
        response = remote_parse(res, MAX_SSH_OUTPUT)
        response.update(host=h, mode='background', job=name, log=log_ref,
                        done_marker=f"~/.mcp-jobs/{name}.claim/done")
        reused = response['reused']
        remaining = deadline-time.monotonic()
        wait = min(max(0,int(wait_seconds)),60,max(0,int(remaining-8)))
        if wait and response['state']=='RUNNING' and remaining>8:
            check = _ssh_run_checked(h, remote_query(log_ref,wait=wait,cap=MAX_SSH_OUTPUT),
                        budget=remaining,retries=2,run_retries=1,skip_probe=True,idempotent=True)
            response.update(remote_parse(check,MAX_SSH_OUTPUT))
            response['reused']=reused
        response['elapsed_s']=round(time.monotonic()-started,2)
        response['hint']='相同参数复用包括已完成回执；新实验用新log_name。UNKNOWN先核查日志，不自动重跑。'
        _audit('ssh_exec',{'host':h,'job':name,'state':response['state'],'reused':reused})
        return response

    timeout_s = max(5, min(int(timeout_s), SSH_SYNC_TIMEOUT_CAP))
    if retries is None:
        retries = max(1, min(int(os.environ.get("LOCAL_MCP_SSH_RETRIES", "12")), 20))

    probe_to = 6.0 if fast else None
    slow_max = 1 if fast else None
    if fast:
        retries = min(int(retries), 3)   # 快速失败：最多 3 次瞬时失败即放弃
    res = _ssh_run_checked(h, cmd, budget=float(timeout_s), retries=int(retries),
                           run_retries=SSH_CMD_RUN_RETRIES,
                           probe_timeout=probe_to, slow_fail_max=slow_max,
                           skip_probe=not probe)
    if not res.get("ok"):
        _audit("ssh_exec", {"host": h, "phase": res.get("phase"),
                            "attempts": res.get("attempts"), "elapsed_s": res.get("elapsed_s"),
                            "run_attempts": res.get("run_attempts"),
                            "timeout": res.get("timed_out", False)})
        # 超时与预算不足以异常形式返回（与旧行为一致，便于上层区分）；链路预检失败返回结构化结果
        if res.get("timed_out"):
            raise TimeoutError(
                f"命令超时（预算 {timeout_s}s，实际 {res.get('elapsed_s')}s，第 {res.get('attempts')} 次）：{cmd}。"
                f"长任务请改用 background=True 后台执行；若为链路挂起可直接重试。")
        return {"host": h, "ok": False, "phase": res.get("phase"),
                "attempts": res.get("attempts"), "run_attempts": res.get("run_attempts"),
                "probe_elapsed_s": res.get("probe_elapsed_s"),
                "elapsed_s": res.get("elapsed_s"),
                "error": res.get("error"),
                "stdout": res.get("stdout", "")[:MAX_SSH_OUTPUT],
                "stderr": res.get("stderr", "")[:MAX_SSH_OUTPUT]}

    out, err = res["stdout"], res["stderr"]
    _audit("ssh_exec", {"host": h, "exit_code": res.get("exit_code"),
                        "attempts": res.get("attempts"), "elapsed_s": res.get("elapsed_s"),
                        "run_attempts": res.get("run_attempts")})
    return {"host": h, "exit_code": res.get("exit_code"), "ok": True,
            "attempts": res.get("attempts"), "run_attempts": res.get("run_attempts"),
            "probe_elapsed_s": res.get("probe_elapsed_s"),
            "retried_on_link": bool((res.get("run_attempts") or 1) > 1),
            "stdout": out[:MAX_SSH_OUTPUT], "stderr": err[:MAX_SSH_OUTPUT],
            "truncated": bool(res.get('truncated')) or len(out.encode('utf-8')) > MAX_SSH_OUTPUT or len(err.encode('utf-8')) > MAX_SSH_OUTPUT}


@mcp.tool(annotations=_RO_SSH)
def remote_readiness(hosts: list[str] | None = None, paths: list[str] | None = None,
                     include_env: bool = True, timeout_s: int = 100) -> dict[str, Any]:
    """【多机一键体检】一次调用核对多台远端主机的就绪状态（只读，适合"点火前闸门"）。

    对每台主机**并行**返回：主机名/时间、GPU 型号与占用（自动标记空闲卡）、磁盘余量、
    Python/Torch/CUDA 环境、以及指定路径是否存在（含顶层条目数）。
    内部自带链路预检 + 自适应重试（瞬时掐断可重试、慢挂起会如实上报），单机预算受
    timeout_s 约束（上限 60s，因并行执行，总耗时≈单机耗时）。

    - hosts：省略 = 允许列表全部；也可传子集，如 ["worker-1","worker-2"]。
    - paths：远端绝对路径（如 ["/srv/example/data"]），用于核对数据/模型是否就位。
    - 用途示例：正式批次点火前，一条调用拿到"GPU 空闲 + 磁盘够 + 环境可用 + 路径存在"的完整证据。
    """
    allowed = _ssh_allowlist()
    if not allowed:
        raise ValueError("未配置 LOCAL_MCP_SSH_HOSTS，本工具已禁用。")
    want = [str(h).strip() for h in (hosts or allowed) if str(h).strip()][:6]
    bad = [h for h in want if h not in allowed]
    if bad:
        raise ValueError(f"主机不在允许列表：{bad}。允许：{allowed}")
    if not want:
        raise ValueError("hosts 为空。")
    clean_paths: list[str] = []
    for p in (paths or [])[:20]:
        q = re.sub(r"[^0-9A-Za-z_./-]", "", str(p).strip())
        if q.startswith("/"):
            clean_paths.append(q)

    lines = [
        "echo '##HOST##'; hostname; date -Is",
        "echo '##GPU##'; (nvidia-smi --query-gpu=index,name,memory.used,memory.total,utilization.gpu "
        "--format=csv,noheader 2>/dev/null || echo NO_NVIDIA_SMI) | head -8",
        "echo '##DISK##'; df -h 2>/dev/null | grep -E ' /$| /home| /mnt' | head -6",
    ]
    if include_env:
        lines.append("echo '##ENV##'; python3 -c \"import sys;from sys import stdout;"
                     "stdout.write('py='+sys.version.split()[0]+' ')\" 2>/dev/null; "
                     "python3 -c \"import torch;print('torch='+torch.__version__+' cuda='+"
                     "str(torch.cuda.device_count())+' avail='+str(torch.cuda.is_available()))\" 2>&1 | tail -1")
    if clean_paths:
        pj = " ".join(shlex.quote(p) for p in clean_paths)
        lines.append("echo '##PATH##'; for p in " + pj + "; do "
                     "if [ -e \"$p\" ]; then n=$(find \"$p\" -maxdepth 1 2>/dev/null | wc -l); "
                     "echo \"OK $p entries=$n\"; else echo \"MISSING $p\"; fi; done")
    script = "; ".join(lines)

    def _parse(out: str) -> dict[str, Any]:
        secs: dict[str, list[str]] = {}
        cur = ""
        for ln in (out or "").splitlines():
            s = ln.strip()
            if s.startswith("##") and s.endswith("##"):
                cur = s.strip("#")
                secs[cur] = []
            elif cur and s:
                secs.setdefault(cur, []).append(s)
        gpus: list[dict[str, Any]] = []
        for g in secs.get("GPU", []):
            parts = [x.strip() for x in g.split(",")]
            if len(parts) >= 5:
                try:
                    used = int(parts[2].split()[0])
                    total = int(parts[3].split()[0])
                except Exception:
                    used = total = 0
                gpus.append({"index": parts[0], "name": parts[1], "used_mib": used,
                             "total_mib": total, "util": parts[4], "idle": used < 2048})
        path_state: dict[str, str] = {}
        for ln in secs.get("PATH", []):
            if ln.startswith("OK "):
                path_state[ln[3:].split(" entries=")[0]] = "OK(" + ln.split("entries=")[-1] + ")"
            elif ln.startswith("MISSING "):
                path_state[ln[8:]] = "MISSING"
        return {"hostname": (secs.get("HOST") or ["?"])[0],
                "time": (secs.get("HOST") or ["", "?"])[-1] if len(secs.get("HOST") or []) > 1 else None,
                "gpus": gpus,
                "idle_gpus": sum(1 for g in gpus if g["idle"]),
                "disk": secs.get("DISK", []),
                "env": (secs.get("ENV") or [None])[-1] if secs.get("ENV") else None,
                "paths": path_state}

    results: dict[str, Any] = {}
    per_host = max(25.0, min(60.0, float(timeout_s)))

    def _one(h: str) -> tuple[str, dict[str, Any]]:
        res = _ssh_run_checked(h, script, budget=per_host, retries=6,
                               run_retries=SSH_CMD_RUN_RETRIES)  # 只读，可安全重试
        out = res.get("stdout", "")
        item: dict[str, Any] = {"ok": bool(res.get("ok")), "phase": res.get("phase"),
                                "attempts": res.get("attempts"),
                                "run_attempts": res.get("run_attempts"),
                                "elapsed_s": res.get("elapsed_s")}
        if res.get("ok"):
            item.update(_parse(out))
        else:
            item["error"] = res.get("error")
            item.update(_parse(out))
        return h, item

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, min(4, len(want)))) as ex:
        for h, item in ex.map(_one, want):
            results[h] = item
    _audit("remote_readiness", {"hosts": want, "paths": clean_paths,
                                "ok": [h for h, v in results.items() if v.get("ok")]})
    ok_hosts = [h for h, v in results.items() if v.get("ok")]
    return {"ok": len(ok_hosts) == len(want), "hosts_ok": ok_hosts,
            "hosts_failed": [h for h in want if h not in ok_hosts],
            "total_idle_gpus": sum(v.get("idle_gpus") or 0 for v in results.values()),
            "hosts": results}


LOCAL_JOBS_DIR = CONFIG_DIR / ".local-jobs"

# 本机专用的灾难命令（远端黑名单之外）：默认禁止"杀进程/改系统"
LOCAL_DANGEROUS = [
    re.compile(r"\b(format|diskpart|bcdedit)\b", re.I),
    re.compile(r"\b(shutdown|Stop-Computer|Restart-Computer)\b", re.I),
    re.compile(r"\btaskkill\b|\bStop-Process\b|\bkillall\b", re.I),
    re.compile(r"\breg\s+delete\b[^\n]*HKLM", re.I),
    re.compile(r"\bcipher\s+/w\b", re.I),
    re.compile(r"\bnet\s+user\b[^\n]*/add\b", re.I),
    re.compile(r"\bsc\s+(delete|stop|config)\b", re.I),
    re.compile(r"\bSet-ExecutionPolicy\b", re.I),
]


def _local_workdirs() -> list[Path]:
    """Use explicitly configured working directories or the configured file roots."""
    rules = policy(CONFIG_DIR)
    if rules.get("local_commands") not in ("restricted", "unrestricted"):
        return []
    if rules.get("local_workdirs") == "all_roots":
        return list(_roots().values())
    configured = _config_lines("local-workdirs.txt")
    if not configured:
        return list(_roots().values())
    result = []
    for line in configured:
        path = Path(os.path.expandvars(line))
        if not path.is_absolute() or not path.is_dir():
            raise ValueError("local-workdirs.txt contains an invalid directory")
        reject_link_components(path)
        result.append(path)
    return result


def _is_under(child: Path, parent: Path) -> bool:
    try:
        Path(os.path.abspath(str(child))).relative_to(Path(os.path.abspath(str(parent))))
        return True
    except ValueError:
        return False


def _decode_local(b: bytes) -> str:
    for enc in ("utf-8", "gbk", "cp936"):
        try:
            return b.decode(enc)
        except Exception:
            continue
    return b.decode("utf-8", "replace")


def _pid_alive(pid: int) -> bool:
    """Windows 上安全判活（不能用 os.kill：Windows 的 os.kill 会 TerminateProcess）。"""
    if os.name != "nt":
        try:
            os.kill(int(pid), 0)
            return True
        except Exception:
            return False
    try:
        r = subprocess.run(["tasklist", "/FI", f"PID eq {int(pid)}", "/NH"],
                           capture_output=True, text=True, timeout=8, **_silent_kwargs())
        return str(int(pid)) in (r.stdout or "")
    except Exception:
        return False


def _local_argv(shell: str, command: str) -> list[str]:
    if shell == "cmd":
        return ["cmd", "/c", command]
    if shell in ("bash", "sh", "gitbash"):
        return [os.environ.get("LOCAL_MCP_BASH") or "bash", "-lc", command]
    return ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-Command", command]


@mcp.tool(annotations=_WRITE)
def local_exec(command: str, cwd: str = '', shell: str = 'powershell', timeout_s: int = 75,
               background: bool = False, job_name: str = '', wait_seconds: int = 0) -> dict[str, Any]:
    """静默执行本机 PowerShell/cmd/bash。任务身份、状态和终态持久保存。

    同名同参数重试返回原任务（包含已完成任务）；同名异参数拒绝。
    重新实验请用新的 job_name。后台立即返回，用 job_status/job_log 查询；
    超时仅结束本次等待，任务继续运行。trusted-owner策略允许所有开放根作为cwd。
    """
    mode = policy(CONFIG_DIR).get("local_commands")
    if mode not in ("restricted", "unrestricted"):
        raise ValueError("Local command execution is disabled in access-policy.json")
    shell = str(shell or 'powershell').strip().lower()
    if shell not in ('powershell','cmd','bash','sh','gitbash'):raise ValueError('Unsupported shell')
    cmd = str(command or '').strip()
    if not cmd:raise ValueError('command is required')
    if mode == "restricted":
        for pattern in DANGEROUS_CMD + LOCAL_DANGEROUS:
            if pattern.search(cmd):raise ValueError('Command denied by configured command policy')
    allowed = _local_workdirs()
    if not allowed:
        raise ValueError("No command working directory is configured")
    default_work = allowed[0]
    work = _resolve(cwd, must_exist=True) if cwd.strip() else default_work
    if not work.is_dir():raise ValueError('cwd must be a directory')
    if not allowed or not any(_is_under(work,r) for r in allowed):raise ValueError('cwd is outside allowed command roots')
    store = JobStore(LOCAL_JOBS_DIR)
    runner = CONFIG_DIR / 'local_job_runner.py'
    if not runner.is_file():raise FileNotFoundError('Missing local_job_runner.py')
    row,reused = store.submit(cmd,work,shell,str(job_name).strip(),runner)
    budget = max(0,min(int(wait_seconds),75)) if background else max(1,min(int(timeout_s),75))
    deadline = time.monotonic()+budget
    while row['state'] not in TERMINAL and time.monotonic()<deadline:
        time.sleep(min(.1,max(0,deadline-time.monotonic())))
        row = store.get(row['id'])
    response = store.response(store.get(row['id']),MAX_SSH_OUTPUT)
    response.update(reused=reused,mode='background' if background else 'sync')
    response['hint'] = 'Use job_status(job_id) / job_log(job_id). Use a NEW job_name only for an intentional new attempt.'
    _audit('local_exec', {'job':row['id'],'name':row['request_key'],'state':response['state'],'reused':reused})
    return response


@mcp.tool(annotations=_WRITE)
def ssh_fanout(hosts: list[str], command: str, timeout_s: int = 60,
               retries: int = 6) -> dict[str, Any]:
    """【多机并行】把同一条命令同时下发到多台远端主机（并行执行），逐台返回结果。

    面向"多 agent / 集群盘点"：一次调用完成跨机核对（查 GPU、查进程、查路径、比配置），
    比逐台串行快 N 倍。命令应为只读类（写操作请逐台用 ssh_exec 以便确认副作用）。
    - hosts：主机别名列表，须在白名单内（见 ssh_list_hosts）。
    - 每台主机独立预检+重试；单机预算 = timeout_s（上限 110s），并行执行故总耗时≈单机耗时。
    """
    allowed = _ssh_allowlist()
    if not allowed:
        raise ValueError("未配置 LOCAL_MCP_SSH_HOSTS，本工具已禁用。")
    want = [str(h).strip() for h in (hosts or []) if str(h).strip()][:8]
    if not want:
        raise ValueError("hosts 不能为空。")
    bad = [h for h in want if h not in allowed]
    if bad:
        raise ValueError(f"主机不在允许列表：{bad}。允许：{allowed}")
    cmd = str(command or "").strip()
    if not cmd:
        raise ValueError("command 不能为空。")
    if os.environ.get("LOCAL_MCP_SSH_ALLOW_DANGEROUS", "0") != "1":
        for pat in DANGEROUS_CMD:
            if pat.search(cmd):
                raise ValueError(f"[安全护栏] 命令命中灾难性模式 {pat.pattern}，已拒绝。")
    per_host = max(20.0, min(float(timeout_s), float(SSH_SYNC_TIMEOUT_CAP)))

    def _one(h: str) -> tuple[str, dict[str, Any]]:
        res = _ssh_run_checked(h, cmd, budget=per_host,
                               retries=max(1, min(int(retries), 20)),
                               run_retries=SSH_CMD_RUN_RETRIES)
        item: dict[str, Any] = {"ok": bool(res.get("ok")), "attempts": res.get("attempts"),
                                "run_attempts": res.get("run_attempts"),
                                "elapsed_s": res.get("elapsed_s"),
                                "stdout": (res.get("stdout") or "")[:MAX_SSH_OUTPUT],
                                "stderr": (res.get("stderr") or "")[:4000]}
        if not res.get("ok"):
            item["phase"] = res.get("phase")
            item["error"] = res.get("error")
        return h, item

    from concurrent.futures import ThreadPoolExecutor
    results: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(6, len(want)))) as ex:
        for h, item in ex.map(_one, want):
            results[h] = item
    ok_hosts = [h for h, v in results.items() if v.get("ok")]
    _audit("ssh_fanout", {"hosts": want, "ok": ok_hosts})
    return {"ok": len(ok_hosts) == len(want), "hosts_ok": ok_hosts,
            "hosts_failed": [h for h in want if h not in ok_hosts], "results": results}


@mcp.tool(annotations=_RO_SSH)
def read_remote_log(host: str, path: str = "", lines: int = 80, grep: str = "",
                    wait_seconds: int = 0) -> dict[str, Any]:
    """只读查询远端日志及持久退出回执。等待上限60秒；无回执且进程丢失为UNKNOWN。
    输出限额内的尾部窗口；partial表示传输不完整。路径支持空格，grep为字面字符串。
    """
    h=str(host).strip()
    if h not in _ssh_allowlist():raise ValueError('SSH host is not allowed')
    started=time.monotonic();deadline=started+85.0
    target=str(path).strip()
    if not target:
        selected=_ssh_run_checked(h,'ls -t "$HOME"/.mcp-jobs/*.log 2>/dev/null | head -n 1',
                    budget=15,retries=2,run_retries=1,idempotent=True,skip_probe=True)
        candidates=selected.get('stdout','').strip().splitlines()
        if not selected.get('ok') or not candidates:
            return {'ok':False,'host':h,'state':'UNKNOWN','partial':not selected.get('ok'),
                    'error':'No remote job log found or SSH read failed'}
        target=candidates[-1]
    remaining=deadline-time.monotonic()
    wait=min(max(0,int(wait_seconds)),60,max(0,int(remaining-8)))
    result=_ssh_run_checked(h,remote_query(target,lines,grep,wait,MAX_SSH_OUTPUT),
                budget=max(.1,remaining),retries=2,run_retries=1,idempotent=True,skip_probe=True)
    response=remote_parse(result,MAX_SSH_OUTPUT)
    response.update(host=h,path=target,elapsed_s=round(time.monotonic()-started,2),
                    scope='bounded tail window; grep applies to last requested lines')
    _audit('read_remote_log',{'host':h,'state':response['state'],'partial':response['partial']})
    return response


# ---------------------------------------------------------------- 自检 / 受控重启

class _LocalHealthRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_get(url: str, timeout: float = 4.0) -> dict[str, Any]:
    try:
        if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/(?:healthz|readyz|api/status|metrics)", url):
            raise ValueError("Expected a local tunnel health endpoint")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _LocalHealthRedirects())
        with opener.open(url, timeout=timeout) as resp:
            body = resp.read(65536).decode("utf-8", "replace")
            return {"ok": True, "status": resp.status, "body": body}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _tail_lines(path: Path, n: int = 8, max_bytes: int = 262144) -> list[str]:
    try:raw,_,_ = tail_bytes(path,max_bytes)
    except OSError:return []
    return raw.decode('utf-8','replace').splitlines()[-n:]


def _poll_freshness_seconds() -> int:
    try:
        configured = int(os.environ.get("LOCAL_MCP_POLL_FRESHNESS_SECONDS", "120"))
    except (TypeError, ValueError):
        configured = 120
    return max(30, min(configured, 600))


POLL_FRESHNESS_SECONDS = _poll_freshness_seconds()


def _poll_snapshot(url: str) -> dict[str, Any]:
    """Read the tunnel client's last successful control-plane poll."""
    metrics = _http_get(url.rstrip("/") + "/metrics", timeout=2.0)
    if not metrics.get("ok"):
        return {"fresh": False, "available": False, "reason": "metrics_unavailable"}
    match = re.search(
        r"(?m)^commands_poll_last_successful_timestamp_seconds(?:\{[^}]*\})?\s+([0-9.eE+-]+)\s*$",
        metrics.get("body", ""),
    )
    if not match:
        return {"fresh": False, "available": False, "reason": "poll_metric_missing"}
    try:
        timestamp = float(match.group(1))
    except ValueError:
        return {"fresh": False, "available": False, "reason": "poll_metric_invalid"}
    age = max(0.0, datetime.now(timezone.utc).timestamp() - timestamp)
    return {
        "fresh": age <= POLL_FRESHNESS_SECONDS,
        "available": True,
        "age_seconds": round(age, 1),
        "threshold_seconds": POLL_FRESHNESS_SECONDS,
    }


def _account_health(tunnel_id: str, url: str, enabled: bool = True) -> dict[str, Any]:
    result: dict[str, Any] = {"tunnel_suffix": tunnel_id[-4:]}
    if not enabled:
        result.update(state="paused", enabled=False, poll_fresh=False)
        return result
    result["enabled"] = True
    if not url:
        result.update(state="waiting", poll_fresh=False)
        return result
    health = _http_get(url.rstrip("/") + "/healthz", timeout=3.0)
    ready = _http_get(url.rstrip("/") + "/readyz", timeout=3.0)
    status = _http_get(url.rstrip("/") + "/api/status", timeout=3.0)
    if not health.get("ok") or not ready.get("ok"):
        result.update(state="offline", poll_fresh=False)
        return result
    try:
        payload = json.loads(status.get("body", "{}")) if status.get("ok") else {}
    except ValueError:
        payload = {}
    result["identity_matches"] = payload.get("control_plane_tunnel_id") == tunnel_id
    channels = payload.get("channels") or []
    main = next((item for item in channels if item.get("name") == "main"), {})
    result["main_probe"] = main.get("probe_status")
    poll = _poll_snapshot(url)
    result.update({f"poll_{key}": value for key, value in poll.items()})
    if not result["identity_matches"]:
        result["state"] = "identity_mismatch"
    elif main.get("probe_status") != "ok":
        result["state"] = "channel_not_ready"
    elif poll.get("available") and not poll.get("fresh"):
        result["state"] = "stale"
    elif not poll.get("available"):
        result["state"] = "poll_unknown"
    else:
        result["state"] = "online"
    return result


def _tunnel_profile() -> tuple[str, str, str]:
    appdata = os.environ.get("APPDATA", "").strip()
    if not appdata:
        return "", "", ""
    profile = Path(appdata) / "tunnel-client" / "local-file-mcp.yaml"
    try:
        body = profile.read_text(encoding="utf-8-sig")
    except OSError:
        return "", "", ""
    tunnel = re.search(r'tunnel_id:\s*"(tunnel_[0-9a-fA-F]{16,64})"', body)
    listen = re.search(r'listen_addr:\s*"127\.0\.0\.1:(\d+)"', body)
    ref = re.search(r'local-mcp-account=([0-9a-f]{32})', body)
    url = f"http://127.0.0.1:{listen.group(1)}" if listen else "http://127.0.0.1:18080"
    return (tunnel.group(1) if tunnel else "", url, ref.group(1) if ref else "")


def _account_records() -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    account_dir = CONFIG_DIR / "tunnel-accounts"
    if not account_dir.is_dir():
        return records
    for path in sorted(account_dir.glob("credential-*.json")):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
            if (
                isinstance(item, dict)
                and re.fullmatch(r"[0-9a-f]{32}", str(item.get("ref", "")))
                and re.fullmatch(r"tunnel_[0-9a-fA-F]{16,64}", str(item.get("tunnel", "")))
                and item.get("name")
            ):
                records.append(item)
        except (OSError, ValueError, TypeError):
            continue
    return records


@mcp.tool(annotations=_RO_LOCAL)
def accounts_status() -> dict[str, Any]:
    """显示所有隧道账号的连接、main 通道和轮询新鲜度。"""
    if policy(CONFIG_DIR).get("tunnel_management") is not True:
        return {"enabled": False, "accounts": [], "total": 0, "online": 0}
    primary_id, primary_url, primary_ref = _tunnel_profile()
    records = _account_records()
    rows: list[dict[str, Any]] = []
    primary_record = next(
        (item for item in records if item.get("ref") == primary_ref or item.get("tunnel") == primary_id),
        None,
    )
    if primary_id:
        primary_name = primary_record.get("name", "主账号") if primary_record else "主账号"
        paused = (CONFIG_DIR / "tunnel-accounts" / "primary.paused").is_file()
        rows.append({
            "ref": "primary",
            "name": primary_name,
            **_account_health(primary_id, primary_url, enabled=not paused),
        })
    for record in records:
        if record.get("tunnel") == primary_id:
            continue
        enabled = record.get("parallel") is not False
        health_file = CONFIG_DIR / "tunnel-accounts" / f"health-{record['ref']}.url"
        try:
            url = health_file.read_text(encoding="utf-8").strip().rstrip("/")
        except OSError:
            url = ""
        row = {"ref": record["ref"], "name": record["name"], **_account_health(record["tunnel"], url, enabled)}
        rows.append(row)
    return {
        "enabled": True,
        "accounts": rows,
        "online": sum(row.get("state") == "online" for row in rows),
        "total": len(rows),
        "poll_freshness_seconds": POLL_FRESHNESS_SECONDS,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


@mcp.tool(annotations=_RO_SSH)
def service_status() -> dict[str, Any]:
    """读取本机 MCP 服务自身的健康状态（backend + AgentDock + tunnel + 看护）。

    在本地 access-policy.json 中启用 tunnel_management 后可查看进程、日志和通道诊断。
    """
    if policy(CONFIG_DIR).get("tunnel_management") is not True:
        return {"enabled": False, "message": "Tunnel management is disabled in access-policy.json"}
    out: dict[str, Any] = {
        "server": {"pid": os.getpid(), "project_dir": str(CONFIG_DIR),
                   "audit_log": AUDIT_PATH, "roots": {a: str(p) for a, p in _roots().items()},
                   "ssh_hosts": _ssh_allowlist()},
    }
    # 隧道健康端点（端口从 profile 读，默认 18080）
    port = 18080
    try:
        prof = Path(os.environ.get("APPDATA", "")) / "tunnel-client" / "local-file-mcp.yaml"
        if prof.is_file():
            m = re.search(r'listen_addr:\s*"127\.0\.0\.1:(\d+)"', prof.read_text(encoding="utf-8-sig"))
            if m:
                port = int(m.group(1))
    except (OSError, ValueError):
        pass
    out["tunnel_health"] = {"port": port,
                            "healthz": _http_get(f"http://127.0.0.1:{port}/healthz"),
                            "readyz": _http_get(f"http://127.0.0.1:{port}/readyz")}
    out["backend_health"] = {
        "legacy_mcp": _http_get("http://127.0.0.1:18181/healthz"),
        "agentdock_port": 18765,
    }
    out["accounts"] = accounts_status()
    # 隧道通道状态（/api/status 摘要）
    st = _http_get(f"http://127.0.0.1:{port}/api/status")
    if st.get("ok"):
        try:
            d = json.loads(st["body"])
            chans = []
            for c in d.get("channels", []):
                chans.append({"name": c.get("name"), "enabled": c.get("enabled"),
                              "server_kind": c.get("server_kind"),
                              "probe_status": c.get("probe_status"),
                              "reason": c.get("reason")})
            out["tunnel_status"] = {"version": d.get("version"), "uptime_seconds": d.get("uptime_seconds"),
                                    "tunnel_id": d.get("control_plane_tunnel_id"),
                                    "tunnel_name": (d.get("tunnel_metadata") or {}).get("Name"),
                                    "channels": chans}
        except ValueError:
            out["tunnel_status"] = {"raw": st["body"][:1000]}
    else:
        out["tunnel_status"] = st
    # 本机进程/任务（只读；单次 PowerShell 查询返回 JSON，避免区域化文本解析）
    probe = (
        "$r=@{processes=@();tasks=@{}};"
        "Get-Process tunnel-client -ErrorAction SilentlyContinue | ForEach-Object "
        "{ $r.processes += @{Id=$_.Id; StartTime=$_.StartTime.ToString('s')} };"
        "foreach($n in @('LocalFileMCP-Backend','LocalFileMCP-Tunnel','LocalFileMCP-Watch')){"
        "$t=Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue;"
        "if($t){$i=Get-ScheduledTaskInfo -TaskName $n;"
        "$r.tasks[$n]=@{State=[string]$t.State; LastRun=([string]$i.LastRunTime); "
        "LastResult=$i.LastTaskResult; NextRun=([string]$i.NextRunTime)}}"
        "else{$r.tasks[$n]=$null}};"
        "$r | ConvertTo-Json -Depth 5 -Compress"
    )
    try:
        ps = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", probe],
                            **_silent_kwargs(),
                            capture_output=True, timeout=25)
        txt = ps.stdout.decode("utf-8", "replace").strip()
        out["host_state"] = json.loads(txt) if txt else {"error": ps.stderr.decode("gbk", "replace")[:400]}
    except Exception as exc:  # noqa: BLE001
        out["host_state"] = f"probe failed: {exc}"
    # 日志尾部
    out["watch_log_tail"] = _tail_lines(CONFIG_DIR / "tunnel_watch.log", 6)
    out["backend_log_tail"] = _tail_lines(CONFIG_DIR / "backend.log", 6)
    out["service_events_tail"] = [ln[:220] for ln in _tail_lines(CONFIG_DIR / "tunnel.log", 8)]
    errs: list[str] = []
    try:
        lg = tail_bytes(CONFIG_DIR / "tunnel.log", 800000)[0].decode("utf-8", "replace")
        for ln in lg.splitlines():
            if '"level":"error"' in ln or "FATAL" in ln:
                errs.append(ln[:220])
    except OSError:
        pass
    out["recent_errors"] = errs[-5:]
    return out


@mcp.tool(annotations=_WRITE)
def service_restart(delay_seconds: int = 6, reason: str = "") -> dict[str, Any]:
    """请求受控重启本机隧道服务（LocalFileMCP-Tunnel 计划任务）。

    实现：写一个标记请求，由独立子进程在 delay_seconds 秒后执行
    “结束 tunnel-client → 重新运行计划任务”，全程落盘到 service_restart.log。
    调用会先返回，重启随后发生（连接会短暂断开，属预期）。
    18181 legacy MCP 与 18765 AgentDock 属于独立 backend，不会被本操作停止；
    tunnel wrapper 本身会秒级退避重连，1 分钟 watchdog 仅作为兜底。
    """
    if policy(CONFIG_DIR).get("tunnel_management") is not True:
        raise ValueError("Tunnel management is disabled in access-policy.json")
    delay = max(2, min(int(delay_seconds), 120))
    flag = CONFIG_DIR / "restart_request.json"
    req = {"requested_at": datetime.now(timezone.utc).isoformat(),
           "delay_seconds": delay, "reason": str(reason)[:200]}
    try:
        atomic_json(flag,req)
    except OSError as exc:
        raise ValueError(f"无法写入重启请求：{exc}") from exc
    helper = CONFIG_DIR / "service_restart_helper.ps1"
    if not helper.is_file():
        flag.unlink(missing_ok=True)
        raise ValueError(f"缺少重启助手脚本：{helper}")
    try:
        spawn_independent(
            [sys.executable, str(CONFIG_DIR/'mcp_silent_launch.py'),
             "powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(helper), "-DelaySeconds", str(delay)],
            cwd=CONFIG_DIR)
    except OSError as exc:
        flag.unlink(missing_ok=True)
        raise ValueError(f"无法启动重启助手：{exc}") from exc
    _audit("service_restart", {"delay_seconds": delay, "reason": req["reason"]})
    return {"ok": True, "scheduled": True,
            "note": f"{delay} 秒后由独立进程执行重启（停 tunnel-client → 重启计划任务）。"
                    f"隧道会断开数十秒；恢复情况见 service_restart.log 与 tunnel_watch.log。",
            "log": str(CONFIG_DIR / "service_restart.log")}


if __name__ == "__main__":
    # 生命周期取证：隧道在本进程退出时会自行 shutdown（日志 "stdio MCP command failed;
    # requesting tunnel-client shutdown"），而此前查不出退出原因。这里把启动/退出/未捕获异常
    # 都写进审计日志，下次故障可直接定位。
    import atexit as _atexit
    import sys as _sys
    import threading as _threading

    def _lifecycle(kind: str, detail: str = "") -> None:
        try:
            _audit(f"process_{kind}", {"pid": os.getpid(), "ppid": os.getppid(),
                                       "detail": str(detail)[:400]})
        except Exception:
            pass

    def _excepthook(exc_type, exc, tb):
        import traceback as _tb
        _lifecycle("unhandled_exception",
                   f"{exc_type.__name__}: {exc}\n" + "".join(_tb.format_tb(tb))[-300:])
        _sys.__excepthook__(exc_type, exc, tb)

    _sys.excepthook = _excepthook
    _threading.excepthook = lambda a: _lifecycle("thread_exception", f"{a.exc_type.__name__}: {a.exc}")
    _atexit.register(lambda: _lifecycle("exit", "stdin_closed_or_normal_exit"))
    _lifecycle("start")
    mcp.run(transport="stdio")

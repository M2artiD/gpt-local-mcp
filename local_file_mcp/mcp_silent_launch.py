#!/usr/bin/env python3
"""零窗口启动器（供计划任务调用，由 pythonw.exe 运行）。

用法:
    pythonw.exe mcp_silent_launch.py <目标：.ps1 或 exe 路径> [args...]

通过 pythonw 与 CREATE_NO_WINDOW 运行计划任务，避免创建交互式控制台。
"""
import datetime
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "silent_launch.log")
LOG_MAX = 256 * 1024  # 超过 256KB 截断重写，防无限增长


def _log(line: str) -> None:
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > LOG_MAX:
            with open(LOG, "w", encoding="utf-8", errors="replace") as lf:
                lf.write("[log rotated]\n")
        with open(LOG, "a", encoding="utf-8", errors="replace") as lf:
            lf.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {line}\n")
    except OSError:
        pass


def main(argv: list[str]) -> int:
    if not argv:
        _log("no target given")
        return 2
    target, rest = argv[0], argv[1:]
    if target.lower().endswith(".ps1"):
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive",
               "-ExecutionPolicy", "Bypass", "-File", target] + rest
    else:
        cmd = [target] + rest

    flags = 0x08000000  # CREATE_NO_WINDOW only

    _log("run: " + os.path.basename(target))
    try:
        with open(LOG, "a", encoding="utf-8", errors="replace") as lf:
            p = subprocess.run(cmd, stdin=subprocess.DEVNULL,
                               stdout=lf, stderr=subprocess.STDOUT,
                               creationflags=flags)
        _log(f"exit={p.returncode}")
        return p.returncode
    except Exception as exc:  # noqa: BLE001
        _log(f"launcher error: {exc!r}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

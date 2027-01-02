"""终端会话背后的伪终端:挑平台实现、登记和回收。

一个 WebSocket 对应一个会话,连接断开就结束进程:不在后台留看不见的 shell
(刷新页面等于关掉终端窗口)。
"""

import contextlib
import logging
import os
import shutil
import sys
import threading
from pathlib import Path
from typing import Protocol

from graphcode.settings import TERMINAL_MAX

logger = logging.getLogger(__name__)


class Terminal(Protocol):
    pid: int

    async def read(self) -> bytes | None:
        """下一段输出;None 表示终端结束。"""
        ...

    def write(self, data: bytes) -> bool: ...

    def resize(self, cols: int, rows: int) -> None: ...

    def busy(self) -> bool: ...

    def detach(self) -> None:
        """在事件循环里摘掉回调,之后才能在线程里 close。"""
        ...

    def wait(self) -> int | None: ...

    def close(self) -> None: ...


class TerminalLimit(RuntimeError):
    pass


def default_shell() -> list[str]:
    """用户平时用的 shell。macOS 的终端默认开登录 shell,PATH 才和系统终端一致。"""
    if sys.platform == "win32":
        for name in ("pwsh.exe", "powershell.exe"):
            if path := shutil.which(name):
                return [path, "-NoLogo"]
        return [os.environ.get("COMSPEC", "cmd.exe")]
    import pwd

    candidates = [os.environ.get("SHELL", "")]
    with contextlib.suppress(KeyError):
        candidates.append(pwd.getpwuid(os.getuid()).pw_shell)
    shell = next((c for c in [*candidates, "/bin/bash"] if c and os.access(c, os.X_OK)), "/bin/sh")
    return [shell, "-l"] if sys.platform == "darwin" else [shell]


_live: set[Terminal] = set()
_live_lock = threading.Lock()


def _spawn(argv: list[str], cwd: str, env: dict[str, str], cols: int, rows: int) -> Terminal:
    if sys.platform == "win32":
        from graphcode.terminal.windows import WindowsTerminal

        return WindowsTerminal(argv, cwd, env, cols, rows)
    from graphcode.terminal.posix import PosixTerminal

    return PosixTerminal(argv, cwd, env, cols, rows)


def open_terminal(argv: list[str], cwd: str, env: dict[str, str], cols: int, rows: int) -> Terminal:
    with _live_lock:
        if len(_live) >= TERMINAL_MAX:
            raise TerminalLimit(f"终端数量已达上限({TERMINAL_MAX} 个),先关掉一些")
        terminal = _spawn(argv, cwd, env, cols, rows)
        _live.add(terminal)
    logger.info("打开终端: %s pid=%d(共 %d 个)", Path(argv[0]).name, terminal.pid, len(_live))
    return terminal


def close_terminal(terminal: Terminal) -> None:
    terminal.close()
    with _live_lock:
        _live.discard(terminal)


def shutdown_all() -> None:
    with _live_lock:
        terminals = list(_live)
    for terminal in terminals:
        close_terminal(terminal)

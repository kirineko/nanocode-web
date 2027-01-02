"""网页终端:一个 WebSocket 对应一个 shell。来源和 token 在握手时由 SecurityMiddleware 校验。

客户端发 JSON 文本帧 input / resize / ack / run;服务端发二进制帧(终端原始输出,
拆开的 UTF-8 由 xterm 拼回)和 JSON 控制帧 ready / busy / exit / error。
"""

import asyncio
import contextlib
import logging
import os
import secrets
import shlex
import sys
from pathlib import Path

import anyio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from graphcode import envs, terminal
from graphcode.common.runtime import resolve_workspace
from graphcode.settings import (
    DEFAULT_CWD,
    TERMINAL_INPUT_MAX,
    TERMINAL_OUTPUT_HIGH,
    TERMINAL_OUTPUT_LOW,
    TERMINAL_READY_QUIET,
    TERMINAL_READY_TIMEOUT,
)

logger = logging.getLogger(__name__)

router = APIRouter()

WINDOWS = sys.platform == "win32"


def _variables(base: dict[str, str]) -> dict[str, str]:
    variables = {**base, "TERM": "xterm-256color", "COLORTERM": "truecolor", "TERM_PROGRAM": "graphcode"}
    # 从图形界面启动时常常没有任何 locale,中文会显示成问号或乱码
    if not WINDOWS and not any(variables.get(key) for key in ("LC_ALL", "LC_CTYPE", "LANG")):
        variables["LC_CTYPE"] = "UTF-8" if sys.platform == "darwin" else "C.UTF-8"
    return variables


def _run_command(shell: str, root: str, file: Path) -> str:
    """用所选环境解释器的绝对路径运行,不指望 shell 里的 `python` 指向它(VSCode 同样做法)。"""
    base = Path(root)
    choice = envs.resolve(base, base)
    python = choice.env.executable if choice.env else ("python" if WINDOWS else "python3")
    name = Path(shell).stem.lower()
    if name in ("pwsh", "powershell"):
        quoted = ["'" + part.replace("'", "''") + "'" for part in (python, str(file))]
        return f"& {quoted[0]} {quoted[1]}"
    if WINDOWS:
        return f'"{python}" "{file}"'
    return shlex.join([python, str(file)])


class _Session:
    def __init__(self, websocket: WebSocket, term: terminal.Terminal, shell: str, root: str):
        self.websocket = websocket
        self.term = term
        self.shell = shell
        self.root = root
        self.unacked = 0
        self.drained = asyncio.Event()
        self.last_output = 0.0
        # shell 就绪(启动脚本跑完、激活命令已发)之前,用户敲的字先排队,免得插到命令中间;
        # 这段时间启动脚本里的子进程也不能当成「有程序在跑」
        self.ready = False
        self.queued = bytearray()
        self.running = False
        self.marker = b""
        self.tail = b""

    async def output(self) -> None:
        loop = asyncio.get_running_loop()
        while (data := await self.term.read()) is not None:
            if self.marker:
                # 完成标记可能跨两次读取。保留足够识别它的后缀,不延迟正常输出。
                chunk = self.tail + data
                if self.marker in chunk:
                    self.running = False
                    self.marker = self.tail = b""
                else:
                    self.tail = chunk[1 - len(self.marker):]
            await self.websocket.send_bytes(data)
            self.last_output = loop.time()
            self.unacked += len(data)
            if self.unacked > TERMINAL_OUTPUT_HIGH:
                self.drained.clear()
                await self.drained.wait()
        code = await asyncio.to_thread(self.term.wait)
        await self.websocket.send_json({"type": "exit", "code": code})
        await self.websocket.close()

    async def activate(self, command: str) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TERMINAL_READY_TIMEOUT
        while loop.time() < deadline:
            if self.last_output and loop.time() - self.last_output >= TERMINAL_READY_QUIET:
                break
            await asyncio.sleep(0.05)
        if command:
            # 长长的激活命令执行完就清屏;环境名在面板右上角和提示符里看得到。
            # 开头的空格让开了 HIST_IGNORE_SPACE / ignorespace 的 shell 不把它记进历史
            self.term.write(f" {command}; clear\r".encode())
        self.ready = True
        accepted = self.term.write(bytes(self.queued))
        self.queued.clear()
        if not accepted:
            self.running = False
            self.marker = b""
            await self.warn("无法写入启动期间的终端输入")

    def type(self, data: bytes) -> bool:
        # 启动脚本里的主题会向终端查询光标等信息,应答(ESC 开头)压着不给会让它干等
        if self.ready or data.startswith(b"\x1b"):
            return self.term.write(data)
        if len(self.queued) + len(data) > TERMINAL_INPUT_MAX:
            return False
        self.queued += data
        return True

    async def warn(self, message: str) -> None:
        await self.websocket.send_json({"type": "error", "recoverable": True, "message": message})

    async def run(self, path: str) -> None:
        file = Path(self.root) / path
        if not file.is_file():
            await self.warn(f"文件不存在:{path}")
            return
        if self.running or self.queued or (self.ready and self.term.busy()):
            await self.websocket.send_json({"type": "busy", "path": path})
            return
        # 发出命令到前台进程组切换之间也算忙。Windows 无法确认返回提示符,只用一次。
        self.running = True
        command = await asyncio.to_thread(_run_command, self.shell, self.root, file)
        if not WINDOWS:
            # 用 xterm 忽略的 OSC 标记。命令回显只有转义文本,不会被当成执行完成。
            token = secrets.token_hex(8)
            self.marker = f"\x1b]777;{token}\x07".encode()
            command += rf"; printf '\033]777;{token}\007'"
        # 提示符上可能还留着敲了一半的命令,先用 Ctrl+U 清掉
        prefix = "" if WINDOWS or not self.ready else "\x15"
        if not self.type(f"{prefix}{command}\r".encode()):
            self.running = False
            self.marker = b""
            await self.warn("终端输入积压超过上限,未运行文件")

    async def input(self) -> None:
        while True:
            message = await self.websocket.receive_json()
            kind = message.get("type")
            if kind == "input":
                if not self.type(str(message.get("data", "")).encode()):
                    await self.warn("终端输入积压超过上限,已忽略本次输入")
            elif kind == "ack":
                self.unacked = max(0, self.unacked - int(message.get("bytes", 0)))
                if self.unacked < TERMINAL_OUTPUT_LOW:
                    self.drained.set()
            elif kind == "resize":
                self.term.resize(_size(message.get("cols")), _size(message.get("rows")))
            elif kind == "run":
                await self.run(str(message.get("path", "")))


def _size(value: object) -> int:
    return min(max(int(value), 1), 1000) if isinstance(value, int) else 80


@router.websocket("/api/terminal/ws")
async def terminal_socket(websocket: WebSocket, workspace: str = "", cols: int = 80, rows: int = 24):
    offered = websocket.scope.get("subprotocols") or []
    await websocket.accept(subprotocol="graphcode" if "graphcode" in offered else None)
    root, error = resolve_workspace(workspace.strip() or DEFAULT_CWD)
    if error:
        await websocket.send_json({"type": "error", "message": error})
        await websocket.close()
        return
    argv = terminal.default_shell()
    try:
        variables, choice = await asyncio.to_thread(envs.terminal_env, root)
        # 线程已经开始创建进程时,先拿到句柄再响应断开,否则无法回收。
        with anyio.CancelScope(shield=True):
            term = await asyncio.to_thread(
                terminal.open_terminal, argv, root, _variables(variables), _size(cols), _size(rows),
            )
    except (OSError, ImportError, terminal.TerminalLimit) as failure:
        logger.warning("打开终端失败: %s", failure)
        await websocket.send_json({"type": "error", "message": f"打开终端失败:{failure}"})
        await websocket.close()
        return

    session = _Session(websocket, term, argv[0], root)
    command = envs.activation_command(argv[0], choice)
    tasks: list[asyncio.Task] = []
    try:
        await websocket.send_json({
            "type": "ready",
            "shell": Path(argv[0]).stem,
            "env": choice.env.name if choice.env and choice.source in envs.APPLIED_SOURCES else "",
            "windows": os.name == "nt",
        })
        tasks = [
            asyncio.create_task(session.output()),
            asyncio.create_task(session.input()),
            asyncio.create_task(session.activate(command)),
        ]
        # 输出结束(shell 退出)或连接断开,任一发生就收尾
        done, _ = await asyncio.wait(tasks[:2], return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            failure = task.exception()
            if failure and not isinstance(failure, (WebSocketDisconnect, RuntimeError)):
                logger.warning("终端连接出错", exc_info=failure)
    finally:
        # ASGI 连接的取消会反复打断等待,甚至取消还没在线程池里开始的关闭操作。
        with anyio.CancelScope(shield=True):
            for task in tasks:
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(*tasks, return_exceptions=True)
            term.detach()
            await asyncio.to_thread(terminal.close_terminal, term)
            logger.info("终端关闭 pid=%d", term.pid)

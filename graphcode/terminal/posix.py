"""POSIX 伪终端(openpty)。"""

import asyncio
import contextlib
import logging
import os
import signal
import subprocess
import sys
import termios
import threading
import time
from collections.abc import Iterable

from graphcode.settings import TERMINAL_INPUT_MAX, TERMINAL_STOP_TIMEOUT

assert sys.platform != "win32"

logger = logging.getLogger(__name__)

READ_CHUNK = 64 * 1024
# shell 退出后后台任务可能还占着终端,读不到 EOF,要定时看一眼进程还在不在
POLL_SECONDS = 0.3

# 不用 preexec_fn(多线程进程里不安全),改由一个极小的中间解释器接管控制终端再 exec shell。
# 忽略的信号会穿过 exec 继承下去:Python 自己忽略 SIGPIPE(`yes | head` 会报 Broken pipe),
# 后台启动的服务忽略 SIGINT(Ctrl+C 失效),都要复位。
_LAUNCHER = (
    "import os,signal,sys\n"
    "for s in (signal.SIGINT, signal.SIGQUIT, signal.SIGPIPE, signal.SIGXFSZ):\n"
    "    signal.signal(s, signal.SIG_DFL)\n"
    "os.login_tty(0)\n"
    "os.execv(sys.argv[1], sys.argv[1:])\n"
)


def _resolve(future: asyncio.Future) -> None:
    if not future.done():
        future.set_result(None)


def _alive(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _signal(groups: Iterable[int], signum: int) -> None:
    for group in groups:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(group, signum)


class PosixTerminal:
    def __init__(self, argv: list[str], cwd: str, env: dict[str, str], cols: int, rows: int):
        master, slave = os.openpty()
        try:
            termios.tcsetwinsize(slave, (rows, cols))
            self.proc = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _LAUNCHER, *argv],
                stdin=slave, stdout=slave, stderr=slave, cwd=cwd, env=env,
            )
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        os.set_blocking(master, False)
        self.fd = master
        self.pid = self.proc.pid
        self._pending = bytearray()
        self._closed = False
        self._lock = threading.Lock()

    def _drain(self) -> bytes | None:
        """读走当前已到的输出;b"" 是暂时没有,None 是终端结束。"""
        chunks: list[bytes] = []
        size = 0
        # macOS 的 pty 一次只给约 1KB,攒在一起发,免得刷屏时每 KB 一个消息
        while size < READ_CHUNK:
            try:
                data = os.read(self.fd, READ_CHUNK - size)
            except BlockingIOError:
                break
            except OSError:  # Linux 上 shell 退出后读到 EIO
                data = b""
            if not data:
                return b"".join(chunks) or None
            chunks.append(data)
            size += len(data)
        return b"".join(chunks)

    async def read(self) -> bytes | None:
        loop = asyncio.get_running_loop()
        while not self._closed:
            data = self._drain()
            if data != b"":
                return data
            if self.proc.poll() is not None:
                # 退出前最后一段输出可能刚到
                return self._drain() or None
            readable = loop.create_future()
            loop.add_reader(self.fd, _resolve, readable)
            try:
                await asyncio.wait_for(readable, POLL_SECONDS)
            except TimeoutError:
                pass
            finally:
                if not self._closed:
                    loop.remove_reader(self.fd)
        return None

    def write(self, data: bytes) -> bool:
        if self._closed:
            return False
        if len(self._pending) + len(data) > TERMINAL_INPUT_MAX:
            logger.warning("终端输入积压超过上限,丢弃 %d 字节", len(data))
            return False
        self._pending += data
        self._flush()
        return True

    def _flush(self) -> None:
        # 不能 await 写完:程序不读输入时会连带卡住接收输出确认,两边互相等
        loop = asyncio.get_running_loop()
        try:
            while self._pending:
                del self._pending[: os.write(self.fd, self._pending)]
        except BlockingIOError:
            loop.add_writer(self.fd, self._flush)
            return
        except OSError:
            self._pending.clear()
        loop.remove_writer(self.fd)

    def resize(self, cols: int, rows: int) -> None:
        if not self._closed:
            with contextlib.suppress(OSError):
                termios.tcsetwinsize(self.fd, (rows, cols))

    def _foreground(self) -> int:
        """终端的前台进程组,没有时返回 0。

        macOS 上 shell 还没接管终端或已经退出时 tcgetpgrp 返回 0,而 killpg(0, …) 的意思是
        「发给自己这一组」,关一个已退出的终端会把服务进程一起带走(测试里踩过)。
        """
        try:
            group = os.tcgetpgrp(self.fd)
        except OSError:
            return 0
        return group if group > 1 and group != os.getpgrp() else 0

    def busy(self) -> bool:
        """shell 上是否有前台程序在跑(提示符处前台进程组就是 shell 自己)。"""
        return self._foreground() not in (0, self.proc.pid)

    def detach(self) -> None:
        """在事件循环里摘掉回调;close 会在线程里关文件描述符,之后不能再碰它。"""
        loop = asyncio.get_running_loop()
        loop.remove_reader(self.fd)
        loop.remove_writer(self.fd)
        self._pending.clear()

    def wait(self) -> int | None:
        try:
            return self.proc.wait(TERMINAL_STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            return None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        groups = {self.proc.pid}
        if foreground := self._foreground():
            groups.add(foreground)
        # 和关掉终端窗口一致:shell 会把 SIGHUP 转给它的任务,nohup 过的除外
        _signal(groups, signal.SIGHUP)
        # 刚起来还没建立自己的进程组时按组发是空发,再对进程本身发一次
        self.proc.send_signal(signal.SIGHUP)
        # 先关主端:卡在写满缓冲上的程序会拿到 EIO,不会拖到超时
        os.close(self.fd)
        deadline = time.monotonic() + TERMINAL_STOP_TIMEOUT
        while time.monotonic() < deadline:
            self.proc.poll()
            if not any(_alive(group) for group in groups):
                break
            time.sleep(0.02)
        else:
            _signal(groups, signal.SIGKILL)
        self.proc.kill()  # 已经结束的进程上是空操作
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.proc.wait(TERMINAL_STOP_TIMEOUT)

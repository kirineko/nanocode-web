"""Windows 伪终端(ConPTY,经 pywinpty)。"""

import asyncio
import contextlib
import os
import subprocess
import sys
import threading
from pathlib import Path

from graphcode.settings import TERMINAL_INPUT_MAX, TERMINAL_STOP_TIMEOUT

READ_CHUNK = 64 * 1024
POLL_SECONDS = 0.3


def _spawn(argv: list[str], cwd: str, env: dict[str, str], cols: int, rows: int):
    assert sys.platform == "win32"
    from winpty import PtyProcess

    return PtyProcess.spawn(argv, cwd=cwd, env=env, dimensions=(rows, cols))


class WindowsTerminal:
    def __init__(self, argv: list[str], cwd: str, env: dict[str, str], cols: int, rows: int):
        self.proc = _spawn(argv, cwd, env, cols, rows)
        self.pid = self.proc.pid
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=8)
        self._reader: threading.Thread | None = None
        self._closed = False
        self._input = threading.Condition()
        self._pending = bytearray()
        self._writing = 0
        self._used = False
        self._writer = threading.Thread(target=self._write_loop, daemon=True)
        self._writer.start()

    def _pump(self, loop: asyncio.AbstractEventLoop) -> None:
        # pywinpty 的读取会阻塞,放独立线程;有界队列让暂停读取能反压到程序
        while not self._closed:
            try:
                text = self.proc.read(READ_CHUNK)
            except EOFError, OSError:
                break
            if not text:
                continue
            future = asyncio.run_coroutine_threadsafe(self._queue.put(text.encode()), loop)
            while not self._closed:
                try:
                    future.result(POLL_SECONDS)
                    break
                except TimeoutError:
                    continue
        with contextlib.suppress(RuntimeError):
            asyncio.run_coroutine_threadsafe(self._queue.put(None), loop)

    async def read(self) -> bytes | None:
        if self._reader is None:
            self._reader = threading.Thread(
                target=self._pump, args=(asyncio.get_running_loop(),), daemon=True,
            )
            self._reader.start()
        exited = False
        while not self._closed:
            try:
                return await asyncio.wait_for(self._queue.get(), POLL_SECONDS)
            except TimeoutError:
                # ConPTY 在进程退出后不一定给 EOF:再多等一轮收尾输出就结束
                if exited:
                    return None
                exited = not self.proc.isalive()
        return None

    def write(self, data: bytes) -> bool:
        with self._input:
            if self._closed or not self._writer.is_alive():
                return False
            if len(self._pending) + self._writing + len(data) > TERMINAL_INPUT_MAX:
                return False
            # 启动时的光标查询应答不算用户输入。手动输入过的终端也可能已有前台任务。
            if data and not data.startswith(b"\x1b"):
                self._used = True
            self._pending += data
            self._input.notify()
            return True

    def _write_loop(self) -> None:
        # 同步写可能一直等程序读 stdin。只在取队列时持锁,让确认帧和关闭都能继续。
        while True:
            with self._input:
                self._input.wait_for(lambda: self._closed or self._pending)
                if self._closed:
                    return
                data, self._pending = self._pending, bytearray()
                self._writing = len(data)
            try:
                self.proc.write(data.decode("utf-8", errors="replace"))
            except EOFError, OSError:
                return
            finally:
                with self._input:
                    self._writing = 0

    def resize(self, cols: int, rows: int) -> None:
        with contextlib.suppress(OSError):
            self.proc.setwinsize(rows, cols)

    def busy(self) -> bool:
        return self._used  # ConPTY 拿不到前台进程组,只允许首次运行

    def detach(self) -> None:
        pass

    def wait(self) -> int | None:
        return None if self.proc.isalive() else self.proc.exitstatus

    def close(self) -> None:
        with self._input:
            if self._closed:
                return
            self._closed = True
            self._pending.clear()
            self._input.notify()
        taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "taskkill.exe"
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [str(taskkill), "/T", "/F", "/PID", str(self.proc.pid)],
                capture_output=True, timeout=TERMINAL_STOP_TIMEOUT * 5, check=False,
            )
        with contextlib.suppress(Exception):
            self.proc.close(force=True)

"""Windows 命令树。只在 Windows 加载 pywin32,不依赖 taskkill 或外部终端。"""

import os
import subprocess
import sys
import threading
import uuid
from contextlib import ExitStack
from typing import TextIO, cast

if sys.platform == "win32":
    import msvcrt

    import win32api
    import win32event
    import win32job
    import win32process

# Windows 的可继承标记属于整个进程。限于创建子进程的一小段时间,避免并行命令
# 拿到彼此的管道写端,否则短命令也得等长命令结束才能读到 EOF。
_spawn_lock = threading.Lock()


def _pipe(readers: ExitStack, writers: ExitStack) -> tuple[TextIO, int]:
    read_fd, write_fd = os.pipe()
    writers.callback(os.close, write_fd)
    stream = readers.enter_context(os.fdopen(read_fd, "r", encoding="utf-8", errors="replace"))
    os.set_inheritable(write_fd, True)
    return stream, msvcrt.get_osfhandle(write_fd)


class WindowsProcess:
    """命令在挂起状态加入 Job Object,避免 cmd 已经派生子进程才被接管。"""

    def __init__(self, cmd: str, cwd: str, background: bool, variables: dict[str, str] | None = None):
        self.returncode: int | None = None
        self._lock = threading.Lock()
        self._done = threading.Event()
        # pywin32 要求名字是字符串。每条命令独占一个任务,避免同名时打开已有任务。
        # types-pywin32 312 将返回值标为 None,运行时与 CreateProcess 一样返回 PyHANDLE。
        self._job = cast(int, win32job.CreateJobObject(None, f"graphcode-{uuid.uuid4().hex}"))
        try:
            limits = win32job.QueryInformationJobObject(self._job, win32job.JobObjectExtendedLimitInformation)
            limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self._job, win32job.JobObjectExtendedLimitInformation, limits)
            with ExitStack() as readers:
                self._start(cmd, cwd, background, readers, variables)
                readers.pop_all()
        except BaseException:
            win32api.CloseHandle(self._job)
            raise

    def _start(
        self, cmd: str, cwd: str, background: bool, readers: ExitStack, variables: dict[str, str] | None
    ) -> None:
        shell = os.path.join(win32api.GetSystemDirectory(), "cmd.exe")
        env = dict(os.environ if variables is None else variables, PYTHONUTF8="1")
        if background:
            env["PYTHONUNBUFFERED"] = "1"
        with _spawn_lock, ExitStack() as writers:
            startup = win32process.STARTUPINFO()
            startup.dwFlags = win32process.STARTF_USESTDHANDLES
            stdin = writers.enter_context(open(os.devnull, "rb"))
            os.set_inheritable(stdin.fileno(), True)
            startup.hStdInput = msvcrt.get_osfhandle(stdin.fileno())
            self.stdout, startup.hStdOutput = _pipe(readers, writers)
            self.stderr: TextIO | None = None
            if background:
                startup.hStdError = startup.hStdOutput
            else:
                self.stderr, startup.hStdError = _pipe(readers, writers)
            # /d 禁用注册表 AutoRun,/s 只去掉命令最外层引号,保留带空格路径的引号。
            flags = win32process.CREATE_SUSPENDED | win32process.CREATE_NO_WINDOW
            process, thread, self.pid, _ = win32process.CreateProcess(
                shell, f'"{shell}" /d /s /c "{cmd}"', None, None, True, flags, env, cwd, startup
            )
        try:
            win32job.AssignProcessToJobObject(self._job, process)
            win32process.ResumeThread(thread)
            # 后代可能一直持有 stdout。独立等待根进程,不能先等日志管道 EOF 再清理。
            threading.Thread(target=self._watch, args=(process,), daemon=True).start()
        except BaseException:
            # 加入失败时挂起进程还不受 Job Object 管理,必须单独终止。
            win32api.TerminateProcess(process, 1)
            win32api.CloseHandle(process)
            raise
        finally:
            win32api.CloseHandle(thread)

    def _watch(self, process: int) -> None:
        code = -1
        try:
            win32event.WaitForSingleObject(process, win32event.INFINITE)
            code = win32process.GetExitCodeProcess(process)
        finally:
            win32api.CloseHandle(process)
            with self._lock:
                # 最后一个句柄关闭时系统清理残余后代,包括根进程正常退出的情况。
                win32api.CloseHandle(self._job)
                self.returncode = code
                self._done.set()

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if not self._done.wait(timeout):
            assert timeout is not None
            raise subprocess.TimeoutExpired("cmd.exe", timeout)
        assert self.returncode is not None
        return self.returncode

    def stop_tree(self, timeout: float) -> None:
        with self._lock:
            if not self._done.is_set():
                win32job.TerminateJobObject(self._job, 1)
        self.wait(timeout=timeout)

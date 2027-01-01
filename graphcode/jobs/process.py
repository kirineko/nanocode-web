"""普通命令、脚本内命令和后台服务共用同一套启动与回收逻辑。"""

import os
import signal
import subprocess
import sys
import time

from graphcode.envs import process_env
from graphcode.jobs.windows import WindowsProcess
from graphcode.settings import STOP_TIMEOUT

type Process = subprocess.Popen[str] | WindowsProcess


def start_process(cmd: str, cwd: str, *, background: bool = False) -> Process:
    """后台合并两路日志,前台保持原来的分流读取方式。命令跑在工作区选中的 Python 环境里。"""
    env = process_env(cwd)
    if sys.platform == "win32":
        return WindowsProcess(cmd, cwd, background, env)
    if background:
        env = dict(os.environ if env is None else env, PYTHONUNBUFFERED="1")
    return subprocess.Popen(
        cmd,
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if background else subprocess.PIPE,
        text=True,
        errors="replace",
        bufsize=1 if background else -1,
        cwd=cwd,
        start_new_session=True,
        env=env,
    )


def terminate_process(proc: Process, timeout: float = STOP_TIMEOUT) -> None:
    """终止 proc 所在进程组(先 SIGTERM,超时再 SIGKILL)。

    start_new_session=True 启动时 proc.pid 就是进程组 id。不能因为组长进程已退出就直接
    返回:shell 用 `&` 留下的后台子进程还在同组里,它们可能占着 stdout/stderr 管道,
    不清理的话读管道的线程永远等不到 EOF(实测 `cmd & sleep 4; ...` 把 worker 卡死在
    pipe.close() —— 两次 Ctrl+C 都救不回来,只能 kill -9)。
    """
    if sys.platform == "win32":
        assert isinstance(proc, WindowsProcess)
        try:
            proc.stop_tree(timeout)
        except Exception as err:
            raise OSError(f"无法确认 Windows 命令树已停止: {err}") from err
        return
    assert isinstance(proc, subprocess.Popen)
    pgid = proc.pid

    def group_alive() -> bool:
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except (PermissionError, AttributeError):
            return proc.poll() is None

    def signal_group(sig: signal.Signals) -> None:
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError, AttributeError):
            # 没有独立进程组时退回只杀组长进程
            if proc.poll() is None:
                try:
                    proc.send_signal(sig)
                except ProcessLookupError:
                    pass

    if proc.poll() is not None and not group_alive():
        return
    signal_group(signal.SIGTERM)
    # 上限就是 STOP_TIMEOUT:调用方传更大的值也不会等更久(停止要快,不能拖住接口)
    deadline = time.monotonic() + min(timeout, STOP_TIMEOUT)
    while (proc.poll() is None or group_alive()) and time.monotonic() < deadline:
        if proc.poll() is None:
            try:
                proc.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                pass
        else:
            time.sleep(0.05)
    if proc.poll() is None or group_alive():
        signal_group(signal.SIGKILL)
    try:
        if proc.poll() is None:
            proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass

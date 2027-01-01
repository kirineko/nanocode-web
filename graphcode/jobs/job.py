"""后台任务(常驻进程)的数据模型:Job 本体、端口探测、进程组终止。"""

import logging
import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from itertools import islice
from typing import Any

from graphcode.common.notices import publish
from graphcode.settings import JOB_NOTICE_LOG_CHARS, JOB_NOTICE_LOG_LINES, MAX_LOG_CHARS, STOP_TIMEOUT

logger = logging.getLogger(__name__)

# 端口探测:从命令行里猜服务监听端口,前端据此给一个可点的链接。
# 只是启发式:猜不到就是 None,不影响其他功能。
_PORT_PATTERNS = (
    re.compile(r"--port[=\s]+(\d{2,5})"),
    re.compile(r"(?<![\w-])-p[=\s]+(\d{2,5})"),
    re.compile(r"\bPORT=(\d{2,5})"),
    re.compile(r"localhost:(\d{2,5})"),
    re.compile(r"127\.0\.0\.1:(\d{2,5})"),
    # python -m http.server 8123 / -m http.server 8123 --bind ...
    re.compile(r"http\.server\s+(\d{2,5})"),
)


def detect_port(cmd: str) -> int | None:
    """从命令里猜监听端口(取第一个 1-65535 之间的匹配)。"""
    for pattern in _PORT_PATTERNS:
        for match in pattern.finditer(cmd):
            port = int(match.group(1))
            if 0 < port < 65536:
                return port
    return None


def default_name(cmd: str) -> str:
    """没起名字时用命令的前几个词当标签。"""
    text = " ".join(cmd.split())
    return text if len(text) <= 40 else text[:37] + "..."


def terminate_process(proc: subprocess.Popen, timeout: float = STOP_TIMEOUT) -> None:
    """终止 proc 所在进程组(先 SIGTERM,超时再 SIGKILL)。

    start_new_session=True 启动时 proc.pid 就是进程组 id。不能因为组长进程已退出就直接
    返回:shell 用 `&` 留下的后台子进程还在同组里,它们可能占着 stdout/stderr 管道,
    不清理的话读管道的线程永远等不到 EOF(实测 `cmd & sleep 4; ...` 把 worker 卡死在
    pipe.close() —— 两次 Ctrl+C 都救不回来,只能 kill -9)。
    """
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


@dataclass
class Job:
    """一个后台进程及其日志缓冲。"""

    id: str
    session_id: str
    name: str
    cmd: str
    cwd: str
    started_at: float
    port: int | None = None
    proc: subprocess.Popen | None = None
    # running=在跑, exited=自己结束了, stopped=被我们停掉
    status: str = "running"
    exit_code: int | None = None
    ended_at: float | None = None
    restarts: int = 0
    log: deque[str] = field(default_factory=deque)
    log_chars: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc is not None else None

    def append_log(self, text: str) -> None:
        """往环形缓冲追加日志,超出字符上限就丢最旧的整行。"""
        if not text:
            return
        with self.lock:
            # 单行也可能超过整个缓冲上限,只删旧行无法约束这种输出。
            if self.log and not self.log[-1].endswith("\n"):
                # readline 达到长度上限会分段返回,同一长行只保留末尾且只占一行。
                previous = self.log.pop()
                self.log_chars -= len(previous)
                text = previous + text
            text = text[-MAX_LOG_CHARS:]
            self.log.append(text)
            self.log_chars += len(text)
            while self.log_chars > MAX_LOG_CHARS and len(self.log) > 1:
                self.log_chars -= len(self.log.popleft())

    def tail(self, lines: int = 200) -> str:
        """最近 lines 行日志(行数不足就全给)。"""
        with self.lock:
            # 前端频繁取最后几行,无需每次复制整个缓冲。
            chunk = list(islice(reversed(self.log), min(len(self.log), max(1, lines))))
        return "".join(reversed(chunk))

    def to_dict(self) -> dict[str, Any]:
        """给前端/接口用的 JSON 形态(不含日志正文,Popen 不可序列化)。"""
        ended = self.ended_at or (time.time() if self.status != "running" else None)
        return {
            "id": self.id,
            "session_id": self.session_id,
            "name": self.name,
            "cmd": self.cmd,
            "cwd": self.cwd,
            "pid": self.pid,
            "status": self.status,
            "exit_code": self.exit_code,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "uptime": round((ended or time.time()) - self.started_at, 1),
            "port": self.port,
            "url": (
                f"http://127.0.0.1:{self.port}"
                if self.port and self.status == "running"
                else None
            ),
            "restarts": self.restarts,
            "log_chars": self.log_chars,
        }


def pump_job(job: Job) -> None:
    """读线程:把子进程输出持续收进环形缓冲,并在进程退出时记录状态。"""
    proc = job.proc
    if proc is None or proc.stdout is None:
        return
    try:
        while line := proc.stdout.readline(MAX_LOG_CHARS):
            job.append_log(line)
    except Exception:
        # 进程被 kill 时读管道会抛错,忽略;日志里留痕(job_logs 只有读到的那部分)
        logger.debug("后台任务 %s 读输出失败", job.id, exc_info=True)
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
    code = proc.wait()
    # stop() 会先把状态改成 stopped;只在仍是 running 时才算「自己结束」
    # 只在自然退出时记录 ended_at;stop() 已设置 stopped/ended_at,不能伪装成失败。
    with job.lock:
        if job.status == "running":
            job.status = "exited"
            job.exit_code = code
            job.ended_at = time.time()
        elif job.status == "stopped":
            return
    # 非零退出只带末尾少量日志,帮助模型定位;完整日志仍按需 job_logs,避免通知塞爆上下文。
    from graphcode.common.text import middle_truncate

    event = {
        "type": "job_notice",
        "id": f"{job.id}:exited:{code}",
        "job_id": job.id,
        "name": job.name,
        "status": "failed" if code else "exited",
        "exit_code": code,
        "message": (
            f"后台任务 {job.name} 失败退出(exit={code})。请检查日志。"
            if code
            else f"后台任务 {job.name} 已完成(exit=0)。"
        ),
        "log_tail": (
            middle_truncate(job.tail(JOB_NOTICE_LOG_LINES), JOB_NOTICE_LOG_CHARS)
            if code
            else ""
        ),
    }
    publish(job.session_id, event)

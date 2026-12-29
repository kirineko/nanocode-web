"""后台任务(服务)管理:Agent 用 job_* 工具启动,Web 端在抽屉里管理。

和 `bash` 工具的差别:bash 有 BASH_TIMEOUT(30s)且要等命令结束才返回,因此跑不了
`npm run dev` / `uv run uvicorn ...` 这类常驻服务。这里的 job 是独立进程组的子进程:

- 启动立即返回,进程在后台继续跑;
- stdout+stderr 合并后被读线程持续收进**有界环形缓冲**(只保留最近 MAX_LOG_CHARS
  个字符),既不会塞爆上下文,也不会因为没人读管道而被写满阻塞;
- 可以随时看日志、停止(杀整个进程组)、重启(同 cmd/cwd 再起一个);
- 进程级单例 JOBS:登记表只有内存一份,本进程退出时统一终止所有 job(atexit)。
  子进程用 start_new_session 独立成组,所以 killpg 能连 npm 派生的 node 一起收掉。
"""

import atexit
import contextvars
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

MAX_LOG_CHARS = 200_000  # 每个 job 保留的日志字符上限(环形缓冲,超出丢最旧的)
MAX_JOBS = 32  # 登记表上限,超出时先淘汰最老的已结束 job
STOP_TIMEOUT = 5.0  # SIGTERM 后等多久再 SIGKILL(秒)
STARTUP_PROBE_SECONDS = 1.2  # 启动后观察这么久,用来捕获「秒退」并抓首批日志
STARTUP_LOG_LINES = 20  # 启动时回给模型的首批日志行数

# 当前 job 属于哪个会话:按 worker 线程隔离,web 端每次运行按会话设置;
# 命令行不设置(空串),此时归类到 "cli"。
_session: contextvars.ContextVar[str] = contextvars.ContextVar("jobs_session", default="")
CLI_SESSION = "cli"


def set_session(session_id: str | None):
    """设置本次运行所属会话(job 会记在它名下)。"""
    return _session.set(session_id or "")


def reset_session(token) -> None:
    _session.reset(token)


def current_session() -> str:
    return _session.get() or CLI_SESSION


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
    """终止进程及其整个进程组(先 SIGTERM,超时再 SIGKILL)。"""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, AttributeError):
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=min(timeout, 3.0))
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, AttributeError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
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
            self.log.append(text)
            self.log_chars += len(text)
            while self.log_chars > MAX_LOG_CHARS and len(self.log) > 1:
                self.log_chars -= len(self.log.popleft())

    def tail(self, lines: int = 200) -> str:
        """最近 lines 行日志(行数不足就全给)。"""
        with self.lock:
            chunk = list(self.log)[-max(1, lines) :]
        return "".join(chunk)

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
            "url": f"http://127.0.0.1:{self.port}" if self.port and self.status == "running" else None,
            "restarts": self.restarts,
            "log_chars": self.log_chars,
        }


class JobManager:
    """进程级 job 登记表:启动 / 查日志 / 停止 / 重启。"""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.RLock()

    # --- 查询 ---
    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self, session_id: str = "") -> list[Job]:
        """按启动时间倒序列出 job;session_id 非空时只列该会话的。"""
        with self._lock:
            items = list(self._jobs.values())
        if session_id:
            items = [job for job in items if job.session_id == session_id]
        items.sort(key=lambda job: job.started_at, reverse=True)
        return items

    def logs(self, job_id: str, lines: int = 200) -> str:
        job = self.get(job_id)
        if job is None:
            return ""
        return job.tail(lines)

    # --- 生命周期 ---
    def start(
        self,
        cmd: str,
        *,
        cwd: str,
        session_id: str = "",
        name: str = "",
    ) -> tuple[Job | None, str]:
        """启动一个后台进程,返回 (job, 错误信息)。

        启动后先观察 STARTUP_PROBE_SECONDS:若进程秒退(端口占用、命令不存在等),
        直接把退出码交出去;否则正常返回 job。
        """
        cmd = cmd.strip()
        if not cmd:
            return None, "命令不能为空"
        if not os.path.isdir(cwd):
            return None, f"工作目录不存在: {cwd}"

        job = Job(
            id=uuid.uuid4().hex[:8],
            session_id=session_id or current_session(),
            name=(name or "").strip() or default_name(cmd),
            cmd=cmd,
            cwd=cwd,
            started_at=time.time(),
            port=detect_port(cmd),
        )
        env = dict(os.environ, PYTHONUNBUFFERED="1")
        try:
            job.proc = subprocess.Popen(
                cmd,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                cwd=cwd,
                start_new_session=True,
                env=env,
            )
        except Exception as err:  # 命令本身有问题(比如 shell 找不到)
            return None, f"启动失败: {err}"

        with self._lock:
            self._jobs[job.id] = job
            self._prune_locked()

        threading.Thread(target=self._pump, args=(job,), daemon=True).start()

        # 短暂的启动观察:抓住「秒退」类错误(端口被占、找不到命令)
        deadline = time.monotonic() + STARTUP_PROBE_SECONDS
        while time.monotonic() < deadline:
            if job.proc.poll() is not None:
                break
            time.sleep(0.05)
        return job, ""

    def stop(self, job_id: str) -> tuple[Job | None, str]:
        """停掉 job(杀整个进程组)。"""
        job = self.get(job_id)
        if job is None:
            return None, "job 不存在"
        if job.status != "running" or job.proc is None:
            return job, ""  # 已经结束了,幂等返回
        # 先改状态,避免读线程把它标成「自己结束」
        job.status = "stopped"
        terminate_process(job.proc)
        job.exit_code = job.proc.returncode
        job.ended_at = time.time()
        return job, ""

    def restart(self, job_id: str) -> tuple[Job | None, str]:
        """按原 cmd/cwd 重新启动(先停掉旧的)。"""
        job = self.get(job_id)
        if job is None:
            return None, "job 不存在"
        cmd, cwd, session_id, name = job.cmd, job.cwd, job.session_id, job.name
        restarts = job.restarts + 1
        if job.status == "running":
            self.stop(job_id)
        new_job, error = self.start(cmd, cwd=cwd, session_id=session_id, name=name)
        if error and new_job is None:
            return None, error
        if new_job is not None:
            new_job.restarts = restarts
        return new_job, ""

    def remove(self, job_id: str) -> bool:
        """从登记表里移除(还在跑的会先停掉)。"""
        job = self.get(job_id)
        if job is None:
            return False
        if job.status == "running":
            self.stop(job_id)
        with self._lock:
            self._jobs.pop(job_id, None)
        return True

    def shutdown(self) -> None:
        """进程退出时调用:终止所有还在跑的 job(否则会留下孤儿进程)。"""
        for job in self.list():
            if job.status == "running":
                try:
                    self.stop(job.id)
                except Exception:
                    pass

    # --- 内部 ---
    def _prune_locked(self) -> None:
        """登记表超上限时淘汰最老的已结束 job(在跑的不能丢)。"""
        while len(self._jobs) > MAX_JOBS:
            finished = [job for job in self._jobs.values() if job.status != "running"]
            if not finished:
                return
            oldest = min(finished, key=lambda job: job.started_at)
            self._jobs.pop(oldest.id, None)

    @staticmethod
    def _pump(job: Job) -> None:
        """读线程:把子进程输出持续收进环形缓冲,并在进程退出时记录状态。"""
        proc = job.proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                job.append_log(line)
        except Exception:
            pass  # 进程被 kill 时读管道会抛错,忽略
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass
        code = proc.wait()
        # stop() 会先把状态改成 stopped;只在仍是 running 时才算「自己结束」
        with job.lock:
            if job.status == "running":
                job.status = "exited"
                job.exit_code = code
                job.ended_at = time.time()


# 进程级单例:agent 的 job_* 工具与 web_server 的 /api/jobs 共用同一份
JOBS = JobManager()
atexit.register(JOBS.shutdown)

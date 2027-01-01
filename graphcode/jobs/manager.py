"""进程级 job 登记表:启动 / 查日志 / 停止 / 重启 / 移除,以及「job 属于哪个会话」。

单例 JOBS:Agent 的 job_* 工具与 /api/jobs 接口共用同一份;进程退出时统一终止所有 job
(atexit),不会留下孤儿进程。每个 job 用 start_new_session 独立成进程组,所以
terminate_process 能连 npm 派生的 node 一起收掉。
"""

import contextvars
import os
import subprocess
import threading
import time
import uuid

from graphcode.common.notices import publish
from graphcode.common.runtime import publish_runtime, set_session_id
from graphcode.jobs.job import (
    MAX_JOBS,
    STARTUP_PROBE_SECONDS,
    Job,
    default_name,
    detect_port,
    pump_job,
    terminate_process,
)

_session: contextvars.ContextVar[str] = contextvars.ContextVar("jobs_session", default="")
CLI_SESSION = "cli"


def _notify_in_session(session_id: str, event: dict) -> None:
    """job 的 pump/stop 线程不继承 worker ContextVar,按 job 归属显式绑定后发布。"""
    token = set_session_id(session_id)
    try:
        # 先保存待注入事实,再推实时 UI;worker 不在线时也不会丢掉模型通知。
        publish(session_id, event)
        publish_runtime(event)
    finally:
        from graphcode.common.runtime import reset_session_id

        reset_session_id(token)


def set_session(session_id: str | None):
    """设置本次运行所属会话(job 会记在它名下)。"""
    return _session.set(session_id or "")


def reset_session(token) -> None:
    _session.reset(token)


def current_session() -> str:
    return _session.get() or CLI_SESSION


class JobManager:
    """进程级 job 登记表。"""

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
        return job.tail(lines) if job is not None else ""

    # --- 生命周期 ---
    def start(
        self, cmd: str, *, cwd: str, session_id: str = "", name: str = ""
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
        threading.Thread(target=pump_job, args=(job,), daemon=True).start()

        # 短暂的启动观察:抓住「秒退」类错误(端口被占、找不到命令)
        deadline = time.monotonic() + STARTUP_PROBE_SECONDS
        while time.monotonic() < deadline:
            if job.proc.poll() is not None:
                break
            time.sleep(0.05)
        # 启动探针存活 + 有端口 = 服务可能已就绪。只是信号,不替代 HTTP 健康检查;
        # 模型仍需按需 curl/读日志,不能把「端口猜到了」说成已验证可用。
        if job.port and job.proc.poll() is None:
            _notify_in_session(
                session_id,
                {
                    "type": "job_notice",
                    "id": f"{job.id}:ready:{job.restarts}",
                    "job_id": job.id,
                    "name": job.name,
                    "status": "ready",
                    "port": job.port,
                    "message": f"后台服务 {job.name} 仍在运行,检测到端口 {job.port};请按需验证 HTTP 健康。",
                },
            )
        return job, ""

    def stop(self, job_id: str) -> tuple[Job | None, str]:
        """停掉 job(杀整个进程组)。"""
        job = self.get(job_id)
        if job is None:
            return None, "job 不存在"
        # 状态的读-改必须在 job.lock 里:pump_job 的收尾也是在锁里判 status 再改写。
        # 之前这里不持锁,两边一交错就能把已经停掉的 job 又标回「自己结束」并写进
        # 被 kill 的退出码。terminate_process 会等几秒,pump_job 还要拿这把锁写日志,
        # 所以不能全程持有 —— 只在改状态的那两小段持锁。
        with job.lock:
            if job.status != "running" or job.proc is None:
                return job, ""  # 已经结束了,幂等返回
            job.status = "stopped"
        terminate_process(job.proc)
        with job.lock:
            job.exit_code = job.proc.returncode
            job.ended_at = time.time()
        _notify_in_session(
            job.session_id,
            {
                "type": "job_notice",
                "id": f"{job.id}:stopped",
                "job_id": job.id,
                "name": job.name,
                "status": "stopped",
                "exit_code": job.exit_code,
                "message": f"后台任务 {job.name} 已按请求停止(exit={job.exit_code})。",
            },
        )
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

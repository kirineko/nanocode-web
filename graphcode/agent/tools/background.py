"""后台任务工具:job_start / job_list / job_logs / job_stop。

npm run dev / uvicorn 之类不会自己退出的命令用这些,而不是 bash(它有 30s 超时且要等
命令结束)。管理界面在 Web 端右侧抽屉。
"""

import time

from langchain.tools import tool

from graphcode import jobs
from graphcode.common.runtime import is_cancelled, workspace
from graphcode.common.text import truncate_output
from graphcode.settings import CANCELLED_TOOL_RESULT


def _job_summary(job: jobs.Job) -> str:
    """一行式的 job 描述(给模型看的列表项)"""
    parts = [f"{job.id}", f"[{job.status}]", job.name]
    if job.pid:
        parts.append(f"pid={job.pid}")
    if job.port:
        parts.append(f"port={job.port}")
    if job.status != "running" and job.exit_code is not None:
        parts.append(f"exit={job.exit_code}")
    parts.append(f"uptime={int((job.ended_at or time.time()) - job.started_at)}s")
    return " ".join(parts) + f"\n    cmd: {job.cmd}"


@tool
def job_start(cmd: str, name: str = "") -> str:
    """Start a long-running background process (dev server, watcher, ...) and return at once.

    The process keeps running after this tool returns, and its output is captured (use
    job_logs to read it). Use this instead of `bash` for commands that never exit on their
    own — npm run dev, vite, uvicorn, watch, a database server, etc.: `bash` waits for the
    command and times out after 30s. The user can also see and control jobs in the web UI.

    Args:
        cmd: Shell command to run in the background, e.g. "npm run dev"
        name: Optional short label for the job (defaults to the command itself)
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    job, error = jobs.JOBS.start(
        cmd, cwd=workspace(), session_id=jobs.current_session(), name=name
    )
    if job is None:
        return f"error: {error or 'failed to start job'}"
    deadline = time.monotonic() + jobs.STARTUP_PROBE_SECONDS
    while time.monotonic() < deadline and job.status == "running":
        time.sleep(0.05)

    head = f"job {job.id} started: {job.name}"
    if job.port:
        head += f" (port {job.port})"
    first = job.tail(jobs.STARTUP_LOG_LINES).strip()
    if job.status != "running":
        return truncate_output(
            f"error: {head} but it exited immediately with code {job.exit_code}\n{first}",
            "job_start",
        )
    body = f"{head}\npid={job.pid}"
    if first:
        body += f"\n--- first output ---\n{first}"
    body += (
        f"\n\nIt keeps running in the background. "
        f"Use job_logs('{job.id}') / job_stop('{job.id}') / job_list() to manage it."
    )
    return truncate_output(body, "job_start")


@tool
def job_list() -> str:
    """List background jobs of this session (status, pid, port, uptime, command)."""
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    items = jobs.JOBS.list(jobs.current_session())
    if not items:
        return "no background jobs"
    return truncate_output("\n".join(_job_summary(job) for job in items), "job_list")


@tool
def job_logs(job_id: str, lines: int = 50) -> str:
    """Read the recent output of a background job.

    Args:
        job_id: Job id returned by job_start (see job_list)
        lines: Number of trailing lines to return
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    job = jobs.JOBS.get(job_id.strip())
    if job is None:
        return f"error: job not found: {job_id}"
    if job.session_id != jobs.current_session():
        return f"error: job {job_id} belongs to another session"
    text = job.tail(max(1, min(2000, lines))).strip()
    status = (
        f"[{job.status}"
        + (f" exit={job.exit_code}" if job.exit_code is not None else "")
        + "]"
    )
    return truncate_output(
        f"job {job.id} {status} {job.name}\n{text or '(no output yet)'}", "job_logs"
    )


@tool
def job_stop(job_id: str) -> str:
    """Stop a background job (terminates the whole process group).

    Args:
        job_id: Job id returned by job_start (see job_list)
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    job = jobs.JOBS.get(job_id.strip())
    if job is None:
        return f"error: job not found: {job_id}"
    if job.session_id != jobs.current_session():
        return f"error: job {job_id} belongs to another session"
    stopped, error = jobs.JOBS.stop(job.id)
    if stopped is None:
        return f"error: {error or 'failed to stop job'}"
    return f"job {job.id} stopped ({job.name})"

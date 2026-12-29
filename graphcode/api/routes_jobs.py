"""后台任务(服务)接口:列表 / 启动 / 停止 / 重启 / 日志 / 移除。

job 本身由 jobs.JobManager 维护(进程级单例,Agent 的 job_* 工具与这里共用)。
"""

from fastapi import APIRouter

from graphcode import jobs, storage
from graphcode.api.runtime import session_workspace
from graphcode.api.schemas import JobStartRequest
from graphcode.settings import DEFAULT_CWD

router = APIRouter()


@router.get("/api/jobs")
def jobs_list(session_id: str = ""):
    """列出后台任务;给 session_id 时只列该会话的(否则列全部)"""
    items = jobs.JOBS.list(session_id.strip())
    return {"jobs": [job.to_dict() for job in items]}


@router.post("/api/jobs")
def jobs_start(req: JobStartRequest):
    """手动启动一个后台任务(与 Agent 的 job_start 工具等价)"""
    session_id = req.session_id.strip()
    if session_id and storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    cwd = session_workspace(session_id) if session_id else DEFAULT_CWD
    job, error = jobs.JOBS.start(req.cmd, cwd=cwd, session_id=session_id, name=req.name)
    if job is None:
        return {"ok": False, "error": error or "启动失败"}
    return {"ok": True, "job": job.to_dict()}


@router.post("/api/jobs/{job_id}/stop")
def jobs_stop(job_id: str):
    job, error = jobs.JOBS.stop(job_id)
    if job is None:
        return {"ok": False, "error": error or "job 不存在"}
    return {"ok": True, "job": job.to_dict()}


@router.post("/api/jobs/{job_id}/restart")
def jobs_restart(job_id: str):
    job, error = jobs.JOBS.restart(job_id)
    if job is None:
        return {"ok": False, "error": error or "job 不存在"}
    return {"ok": True, "job": job.to_dict()}


@router.get("/api/jobs/{job_id}/logs")
def jobs_logs(job_id: str, lines: int = 200):
    """读取某个 job 最近的输出(抽屉展开日志时轮询这个)"""
    job = jobs.JOBS.get(job_id)
    if job is None:
        return {"ok": False, "error": "job 不存在"}
    return {
        "ok": True,
        "job": job.to_dict(),
        "logs": jobs.JOBS.logs(job_id, max(1, min(2000, lines))),
    }


@router.delete("/api/jobs/{job_id}")
def jobs_remove(job_id: str):
    """从列表里移除(还在跑的会先停掉)"""
    return {"ok": jobs.JOBS.remove(job_id)}

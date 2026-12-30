"""会话运行相关接口:发消息、停止、恢复、压缩、人工审批。"""

import threading

from fastapi import APIRouter
from fastapi.responses import JSONResponse, StreamingResponse

from graphcode import storage
from graphcode.api.runtime import (
    SESSIONS,
    SESSIONS_LOCK,
    EventQueue,
    Session,
    get_session,
)
from graphcode.api.schemas import (
    ApproveRequest,
    ChatRequest,
    CompactRequest,
    SessionRequest,
    validate_images,
)
from graphcode.api.snapshot import has_pending_work, pending_approval
from graphcode.api.stream import conflict_response, error_stream, stream_response
from graphcode.api.worker import agent_worker
from graphcode.common.runtime import resolve_workspace
from graphcode.settings import DEFAULT_CWD, REASONING_EFFORTS

router = APIRouter()


# -------------------------------------------------------- 启动 worker 的公共流程
def spawn_worker_locked(
    session: Session,
    events: EventQueue,
    user_message: str | None,
    message: str | None = None,
    compact_request: dict | None = None,
    approval: str | None = None,
    images: list[str] | None = None,
) -> None:
    """在已持有 session.lock 的前提下启动 worker;启动失败会释放锁。"""
    session.stop_event.clear()
    storage.touch_session(
        session.session_id, message=message, status=storage.STATUS_RUNNING
    )
    thread = threading.Thread(
        target=agent_worker,
        args=(session, events, user_message, compact_request, approval, images),
        daemon=True,
    )
    try:
        thread.start()
    except Exception:
        storage.touch_session(session.session_id, status=storage.STATUS_IDLE)
        session.lock.release()
        raise


def start_run(
    session: Session,
    session_id: str,
    *,
    user_message: str | None = None,
    compact_request: dict | None = None,
    approval: str | None = None,
    images: list[str] | None = None,
    message: str | None = None,
    precondition=None,
    workspace: str | None = None,
) -> StreamingResponse | JSONResponse:
    """拿到会话锁后启动一次运行并返回流式响应;拿不到锁/前置检查失败时返回错误响应。

    precondition 是一个返回错误文案(或 None)的函数,在拿到锁之后、起线程之前调用
    (例如「没有可恢复的中断点」「有未完成的任务不能压缩」这类要对锁内状态判断的检查)。
    """
    if not session.lock.acquire(blocking=False):
        return conflict_response()
    events: EventQueue = EventQueue()
    try:
        if precondition is not None:
            problem = precondition()
            if problem:
                session.lock.release()
                return error_stream(problem)
        spawn_worker_locked(
            session,
            events,
            user_message,
            message=message,
            compact_request=compact_request,
            approval=approval,
            images=images,
        )
    except Exception as err:
        if session.lock.locked():
            session.lock.release()
        return error_stream(f"{type(err).__name__}: {err}")
    return stream_response(session_id, events, workspace)


# -------------------------------------------------------- 路由
@router.post("/api/chat")
def chat(req: ChatRequest):
    """发一条用户消息(可带图片/工作区/审批开关/思考强度),流式返回本轮事件"""
    session_id, session = get_session(req.session_id.strip())
    message = req.message.strip()
    images = [url for url in req.images if url]
    if not message and not images:
        return error_stream("消息不能为空")
    image_error = validate_images(images)
    if image_error:
        return error_stream(image_error)
    # 工作区:前端选好的目录随消息一起带上来;校验放在拿锁之前,失败直接返回
    workspace = session.workspace
    if req.workspace is not None:
        workspace, workspace_error = resolve_workspace(req.workspace)
        if workspace_error:
            return error_stream(workspace_error)

    if not session.lock.acquire(blocking=False):
        return conflict_response()
    events: EventQueue = EventQueue()
    try:
        # 人工审批开关 / 思考强度 / 工作区:请求里带了就以它为准,没有就沿用会话当前值
        if req.approval_required is not None:
            session.approval_switch.enabled = bool(req.approval_required)
        if req.reasoning_effort:
            session.reasoning_effort = (
                req.reasoning_effort
                if req.reasoning_effort in REASONING_EFFORTS
                else storage.DEFAULT_REASONING_EFFORT
            )
        session.workspace = workspace
        # 落库:不存在则新建(标题取首条消息),存在则刷新 updated_at
        spawn_worker_locked(
            session, events, message, message=message, images=images or None
        )
        # 新会话的默认值在建库时写入,这里把最终状态同步到库里(新建/更新都生效)
        storage.set_approval_required(session_id, session.approval_switch.enabled)
        storage.set_reasoning_effort(session_id, session.reasoning_effort)
        storage.set_workspace(session_id, session.workspace)
    except Exception as err:
        if session.lock.locked():
            session.lock.release()
        return error_stream(f"{type(err).__name__}: {err}")
    # meta 事件里带上该会话实际使用的工作区
    return stream_response(session_id, events, session.workspace or DEFAULT_CWD)


@router.post("/api/stop")
def stop(req: SessionRequest):
    """停止当前运行:置位 stop_event,工具会尽快中止并由 worker 收尾"""
    with SESSIONS_LOCK:
        session = SESSIONS.get(req.session_id.strip())
    if session:
        session.stop_event.set()
    return {"ok": True}


@router.post("/api/resume")
def resume(req: SessionRequest):
    """从最后一个 checkpoint 继续被停止的运行(进程重启后仍可用)"""
    session_id = req.session_id.strip()
    if not session_id or not storage.has_thread(session_id):
        return error_stream("会话不存在")
    session_id, session = get_session(session_id)
    return start_run(
        session,
        session_id,
        precondition=lambda: (
            None if has_pending_work(session_id) else "没有可恢复的中断点"
        ),
    )


@router.post("/api/compact")
def compact(req: CompactRequest):
    """主动压缩上下文:把旧消息换成摘要,只保留最近几条原文(流式返回进度)"""
    session_id = req.session_id.strip()
    if not session_id or not storage.has_thread(session_id):
        return error_stream("会话不存在")
    session_id, session = get_session(session_id)
    return start_run(
        session,
        session_id,
        compact_request={"focus": req.focus},
        precondition=lambda: (
            # 有挂起任务时压缩会与 checkpoint 里的中断点交错,先让用户恢复或停止
            "该会话有未完成的任务,请先继续运行或停止后再压缩"
            if has_pending_work(session_id)
            else None
        ),
    )


@router.post("/api/approve")
def approve(req: ApproveRequest):
    """人工审批:批准或拒绝 bash/write/edit 的工具调用,批准后继续运行"""
    session_id = req.session_id.strip()
    if not session_id or not storage.has_thread(session_id):
        return error_stream("会话不存在")
    session_id, session = get_session(session_id)

    def check() -> str | None:
        pending = pending_approval(session_id)
        if pending is None:
            return "没有待审批的工具调用"
        if req.tool_call_id and pending["id"] != req.tool_call_id:
            # 前端点的是旧的弹窗(会话已被别的窗口处理过),不要误批当前这一个
            return "待审批的工具调用已变化,请刷新会话后重试"
        return None

    return start_run(
        session,
        session_id,
        approval="approve" if req.decision == "approve" else "reject",
        precondition=check,
    )

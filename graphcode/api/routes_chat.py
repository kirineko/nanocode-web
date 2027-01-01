"""会话运行相关接口:发消息、停止、恢复、压缩、人工审批。"""

import logging
import threading
import uuid
from collections.abc import Callable

from fastapi import APIRouter
from fastapi.responses import JSONResponse, StreamingResponse

from graphcode import config, storage
from graphcode.api.runtime import (
    SESSIONS,
    SESSIONS_LOCK,
    EventQueue,
    Session,
    get_session,
    publish_queue,
    queue_snapshot,
)
from graphcode.api.schemas import (
    ApproveRequest,
    ChatRequest,
    CompactRequest,
    QueuedMessageRequest,
    ResumeRequest,
    SessionRequest,
    validate_images,
)
from graphcode.api.snapshot import has_pending_work, pending_approval, pending_budget_limit
from graphcode.api.stream import conflict_response, error_stream, stream_response
from graphcode.api.worker import agent_worker
from graphcode.common.runtime import resolve_workspace
from graphcode.common.skills import strip_command
from graphcode.common.text import user_content
from graphcode.providers import MODEL_PROVIDERS
from graphcode.settings import DEFAULT_CWD, REASONING_EFFORTS

logger = logging.getLogger(__name__)

router = APIRouter()


# -------------------------------------------------------- 启动 worker 的公共流程
def spawn_worker_locked(
    session: Session,
    events: EventQueue,
    user_message: str | None,
    compact_request: dict | None = None,
    resume_value: str | None = None,
    images: list[str] | None = None,
    max_segments: int = 1,
) -> None:
    """在已持有 session.lock 的前提下启动 worker。

    锁的契约(踩过的坑):**正常返回 = 锁已交给 worker**,之后只有 worker 收尾
    (`finish_session`)能释放它;抛异常 = 线程没起来,锁仍在调用方手里,由调用方释放。
    所以本函数绝不自己 `release()` —— 以前这里和调用方各放一次,调用方那次的
    `if session.lock.locked()` 判不出「锁是不是我拿着的」,把正在跑的 worker 的锁
    放掉了:同一个会话能同时起两个 worker 写同一份 checkpoint,原 worker 收尾时还会
    在 `release()` 上抛 `release unlocked lock`,连 `done` 事件都发不出去。
    """
    # 新消息的设置与 running 一起提交。恢复/审批只改状态,不能覆盖运行中变更的设置。
    if user_message is None:
        storage.touch_session(session.session_id, status=storage.STATUS_RUNNING)
    else:
        storage.touch_session(
            session.session_id,
            message=strip_command(user_message, session.workspace or None),
            status=storage.STATUS_RUNNING,
            approval_required=session.approval_switch.enabled,
            reasoning_effort=session.reasoning_effort,
            workspace=session.workspace,
            provider=session.provider,
            code_mode=session.code_mode,
        )
    thread = threading.Thread(
        target=agent_worker,
        args=(session, events, user_message, compact_request, resume_value, images, max_segments),
        daemon=True,
    )
    try:
        session.run_events = events
        thread.start()
    except Exception:
        # 线程没起来:状态回滚成空闲,锁还给调用方(它负责释放);日志留异常类型和调用位置
        logger.exception("启动 worker 线程失败")
        session.run_events = None
        storage.touch_session(session.session_id, status=storage.STATUS_IDLE)
        raise


def start_run(
    session: Session,
    *,
    precondition: Callable[[], str | None],
    compact_request: dict | None = None,
    resume_value: str | None = None,
) -> StreamingResponse | JSONResponse:
    """恢复、审批和压缩都在锁内判断挂起状态,校验失败时不能留下无人消费的队列。"""
    events = EventQueue()
    with session.queued_lock:
        if not session.lock.acquire(blocking=False):
            return conflict_response()
        try:
            session.stop_signal.clear()
            problem = precondition()
            if problem:
                response = error_stream(problem)
                session.lock.release()
                return response
            spawn_worker_locked(
                session, events, None, compact_request=compact_request, resume_value=resume_value
            )
        except Exception as err:
            session.lock.release()
            return error_stream(f"{type(err).__name__}: {err}")
    return stream_response(session.session_id, events)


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
    # 模型服务:会话绑定的那家;请求里带了就以它为准(新会话绑它 / 老会话切过去)。
    # 谁都没指定(新建的会话还没选过)就用全局默认那家。
    provider = session.provider
    if req.provider is not None:
        if req.provider not in MODEL_PROVIDERS:
            return error_stream(f"未知的模型服务:{req.provider}")
        provider = req.provider
    provider = provider or config.active_name()

    with session.queued_lock:
        acquired = session.lock.acquire(blocking=False)
        if not acquired:
            # 判断忙闲和入队共用 worker 收尾的锁,避免消息进入已经结束的批次。
            if req.mode not in ("interrupt", "enqueue"):
                return error_stream(f"不支持的运行中消息模式: {req.mode}")
            queued_id = uuid.uuid4().hex
            session.queued.append(
                {
                    "id": queued_id,
                    "content": user_content(message, images or None),
                    "mode": req.mode,
                }
            )
            items = queue_snapshot(session)
            queued_count = len(session.queued)
            if req.mode == "interrupt":
                session.stop_signal.request("queue_interrupt")
        else:
            session.stop_signal.clear()
            events = EventQueue()
            try:
                # 人工审批开关 / 思考强度 / 工作区:请求里带了就以它为准,没有就沿用会话当前值
                if req.approval_required is not None:
                    session.approval_switch.enabled = bool(req.approval_required)
                if req.code_mode is not None:
                    session.code_mode = bool(req.code_mode)
                if req.reasoning_effort:
                    session.reasoning_effort = (
                        req.reasoning_effort
                        if req.reasoning_effort in REASONING_EFFORTS
                        else storage.DEFAULT_REASONING_EFFORT
                    )
                if req.auto_title is not None:
                    session.auto_title = bool(req.auto_title)
                session.workspace = workspace
                session.provider = provider
                spawn_worker_locked(session, events, message, images=images or None, max_segments=req.max_segments)
            except Exception as err:
                session.lock.release()
                return error_stream(f"{type(err).__name__}: {err}")
    if not acquired:
        publish_queue(session)
        return JSONResponse(
            status_code=202,
            content={
                "queued": True,
                "mode": req.mode,
                "id": queued_id,
                "session_id": session_id,
                "position": queued_count,
                "items": items,
            },
        )
    # meta 事件里带上该会话实际使用的工作区
    return stream_response(session_id, events, session.workspace or DEFAULT_CWD)


@router.post("/api/chat/queued/cancel")
def cancel_queued(req: QueuedMessageRequest):
    """撤销一条仍在等待的消息;已交接的批次明确拒绝,不伪造撤销成功。"""
    session_id = req.session_id.strip()
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if session is None:
        return JSONResponse(status_code=404, content={"error": "会话不存在或已结束"})
    with session.queued_lock:
        index = next(
            (i for i, item in enumerate(session.queued) if item["id"] == req.queued_id),
            None,
        )
        if index is None:
            return JSONResponse(
                status_code=409,
                content={"error": "消息已开始处理或已被撤销，无法撤回", "items": queue_snapshot(session)},
            )
        removed = session.queued.pop(index)
        items = queue_snapshot(session)
        has_interrupt = any(item["mode"] == "interrupt" for item in session.queued)
        if removed["mode"] == "interrupt" and not has_interrupt:
            # 和入队共用锁,不能误清刚进来的下一条插队请求。
            session.stop_signal.cancel_queue_interrupt()
    publish_queue(session)
    return {"ok": True, "cancelled_id": req.queued_id, "items": items}


@router.post("/api/stop")
def stop(req: SessionRequest):
    """停止当前运行:置位 stop_event,工具会尽快中止并由 worker 收尾"""
    with SESSIONS_LOCK:
        session = SESSIONS.get(req.session_id.strip())
    if session:
        session.stop_signal.request("manual")
    return {"ok": True}


@router.post("/api/resume")
def resume(req: ResumeRequest):
    """恢复停止/预算暂停;action=stop 时合法收尾未执行工具,不丢失消息配对。"""
    session_id = req.session_id.strip()
    if not session_id or not storage.has_thread(session_id):
        return error_stream("会话不存在")
    session_id, session = get_session(session_id)
    return start_run(
        session,
        resume_value=f"extend:{req.additional_segments}" if req.additional_segments else req.action,
        precondition=lambda: (
            "没有可恢复的中断点"
            if not has_pending_work(session_id)
            else "有工具调用等待人工审批，请先批准或拒绝"
            if pending_approval(session_id) is not None
            else "只能在预算暂停时追加段数"
            if req.additional_segments and (req.action != "continue" or pending_budget_limit(session_id) is None)
            else "当前挂起不能按阶段预算停止，请刷新后重试"
            if req.action == "stop" and pending_budget_limit(session_id) is None
            else None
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
        resume_value="approve" if req.decision == "approve" else "reject",
        precondition=check,
    )

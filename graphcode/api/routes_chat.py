"""会话运行相关接口:发消息、停止、恢复、压缩、人工审批。"""

import threading
import uuid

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
from graphcode.providers import MODEL_PROVIDERS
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
from graphcode.common.notices import subscribe, unsubscribe
from graphcode.common.runtime import resolve_workspace
from graphcode.common.skills import strip_command
from graphcode.common.text import user_content
from graphcode.settings import DEFAULT_CWD, REASONING_EFFORTS

router = APIRouter()


# -------------------------------------------------------- 启动 worker 的公共流程
def spawn_worker_locked(
    session: Session,
    events: EventQueue,
    user_message: str | None,
    message: str | None = None,
    compact_request: dict | None = None,
    resume_value: str | None = None,
    images: list[str] | None = None,
) -> None:
    """在已持有 session.lock 的前提下启动 worker。

    锁的契约(踩过的坑):**正常返回 = 锁已交给 worker**,之后只有 worker 收尾
    (`finish_session`)能释放它;抛异常 = 线程没起来,锁仍在调用方手里,由调用方释放。
    所以本函数绝不自己 `release()` —— 以前这里和调用方各放一次,调用方那次的
    `if session.lock.locked()` 判不出「锁是不是我拿着的」,把正在跑的 worker 的锁
    放掉了:同一个会话能同时起两个 worker 写同一份 checkpoint,原 worker 收尾时还会
    在 `release()` 上抛 `release unlocked lock`,连 `done` 事件都发不出去。
    """
    session.stop_signal.clear()
    storage.touch_session(
        session.session_id, message=message, status=storage.STATUS_RUNNING
    )
    thread = threading.Thread(
        target=agent_worker,
        args=(session, events, user_message, compact_request, resume_value, images),
        daemon=True,
    )
    try:
        thread.start()
    except Exception:
        # 线程没起来:状态回滚成空闲,锁还给调用方(它负责释放)
        storage.touch_session(session.session_id, status=storage.STATUS_IDLE)
        raise


def start_run(
    session: Session,
    session_id: str,
    *,
    user_message: str | None = None,
    compact_request: dict | None = None,
    resume_value: str | None = None,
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
    handed_off = False  # 锁是否已交给 worker(交给它之后本函数绝不能再释放)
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
            resume_value=resume_value,
            images=images,
        )
        handed_off = True
    except Exception as err:
        if not handed_off:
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
    # 模型服务:会话绑定的那家;请求里带了就以它为准(新会话绑它 / 老会话切过去)。
    # 谁都没指定(新建的会话还没选过)就用全局默认那家。
    provider = session.provider
    if req.provider is not None:
        if req.provider not in MODEL_PROVIDERS:
            return error_stream(f"未知的模型服务:{req.provider}")
        provider = req.provider
    provider = provider or config.active_name()

    if not session.lock.acquire(blocking=False):
        # 会话正在运行:不再像以前那样 409 拒收,而是把消息收下 ——
        # interrupt = 插队(请求停下当前执行,worker 收尾时消费),enqueue = 排队
        # (等这轮自然跑完再处理)。两种都由 worker 收尾写进 checkpoint 的 user_input
        # 自动续跑(见 api/worker.py 的 enqueue_queued)。
        if req.mode not in ("interrupt", "enqueue"):
            return error_stream(f"不支持的运行中消息模式: {req.mode}")
        queued_id = uuid.uuid4().hex
        with session.queued_lock:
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
    events: EventQueue = EventQueue()
    # job pump 是独立线程,靠会话订阅找到活流;worker 的 ContextVar 不会传过去。
    notice_subscription = subscribe(session.session_id, events.put)
    handed_off = False  # 锁是否已交给 worker(交给它之后本函数绝不能再释放)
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
        if req.auto_title is not None:
            session.auto_title = bool(req.auto_title)
        session.workspace = workspace
        session.provider = provider
        # 落库要在起线程**之前**做完(见 spawn_worker_locked 的锁契约):起线程之后锁
        # 就归 worker 了,那里再抛异常没法安全收尾。touch_session 先建记录(标题取首条
        # 消息),后面那几个 set_* 才有行可更新。
        # 标题取「用户真正说的话」:`/web-research 帮我调研 …` 不该让标题以斜杠命令开头
        title = strip_command(message, session.workspace or None)
        storage.touch_session(
            session_id,
            message=title,
            approval_required=session.approval_switch.enabled,
            provider=session.provider,
        )
        storage.set_approval_required(session_id, session.approval_switch.enabled)
        storage.set_reasoning_effort(session_id, session.reasoning_effort)
        storage.set_workspace(session_id, session.workspace)
        storage.set_provider(session_id, session.provider)
        # 记下这条 NDJSON 流的队列:worker 收尾时若有插队/排队消息,续跑的一轮
        # 复用同一条流推事件(前端无感衔接),见 worker.enqueue_queued。
        # 必须在起线程**之前**设好:线程里读不到会退化成「只落 checkpoint 不续跑」
        session.run_events = events
        spawn_worker_locked(session, events, message, message=title, images=images or None)
        handed_off = True
    except Exception as err:
        if not handed_off:
            session.lock.release()
        return error_stream(f"{type(err).__name__}: {err}")
    # meta 事件里带上该会话实际使用的工作区
    response = stream_response(session_id, events, session.workspace or DEFAULT_CWD)

    # 流真正结束(前端收到 None / 断开)时把 run_events 摘掉:run_events 只用来告诉
    # 续跑逻辑「有没有活着的流可以复用」。摘掉之后 worker 收尾发现有排队消息但没流,
    # 就只落 checkpoint 不续跑(用户点「继续」走 /api/resume,同一条恢复路径)。
    # 不放在上面 chat() 的 finally 里:那里在响应刚开始推时就执行了,摘早了。
    inner = response.body_iterator

    async def watched():
        try:
            async for chunk in inner:
                yield chunk
        finally:
            if session.run_events is events:
                session.run_events = None
            unsubscribe(session.session_id, notice_subscription)

    return StreamingResponse(watched(), media_type=response.media_type)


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
        # 只撤销队列请求的加速,绝不能把用户另外点的「停止」清掉。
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
        session_id,
        resume_value=req.action,
        precondition=lambda: (
            "没有可恢复的中断点"
            if not has_pending_work(session_id)
            else "有工具调用等待人工审批，请先批准或拒绝"
            if pending_approval(session_id) is not None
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
        resume_value="approve" if req.decision == "approve" else "reject",
        precondition=check,
    )

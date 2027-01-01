"""会话接口:列表、详情(分页还原历史 turns)、删除,以及会话级设置(工作区、思考强度、审批开关)。"""

import logging
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse

from graphcode import config, jobs, storage
from graphcode.api.runtime import SESSIONS, SESSIONS_LOCK, get_session, queue_snapshot
from graphcode.api.schemas import (
    ApprovalModeRequest,
    CodeModeRequest,
    ReasoningEffortRequest,
    SessionProviderRequest,
    WorkspaceRequest,
)
from graphcode.api.snapshot import (
    load_context,
    pending_approval,
    records_to_turns,
    session_state,
)
from graphcode.api.stream import workspace_or_default
from graphcode.common.images import resolve_image
from graphcode.common.runtime import resolve_workspace
from graphcode.providers import MODEL_PROVIDERS
from graphcode.settings import (
    DEFAULT_CWD,
    HISTORY_MAX_MESSAGES,
    HISTORY_PAGE_MESSAGES,
    IGNORE_DIRS,
    REASONING_EFFORTS,
)

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------- 历史分页
def _page_limit(raw: int, turns: int = 0) -> int:
    """分页的条数上限:不传/传 0 用默认值,超过上限截到上限。

    按提问分页(turns > 0)时默认上限是 HISTORY_MAX_MESSAGES(一个提问可能很长,
    HISTORY_PAGE_MESSAGES 的 80 会把提问截断);按条数分页时默认就是它本身。
    """
    if raw <= 0:
        return HISTORY_MAX_MESSAGES if turns > 0 else HISTORY_PAGE_MESSAGES
    return min(raw, HISTORY_MAX_MESSAGES)


def _page_turns(raw: int) -> int:
    """分页的提问数:0 = 按记录条数分页(详细模式);大于 0 才按提问分页。"""
    return max(0, min(raw, HISTORY_MAX_MESSAGES))


def _history_page(
    session_id: str,
    *,
    limit: int = 0,
    turns: int = 0,
    before_seq: int = 0,
    from_seq: int = 0,
    mark_running: bool = False,
    mark_paused: bool = False,
    awaiting_id: str = "",
    script_calls: dict[str, list] | None = None,
) -> dict:
    """读一页界面历史流水并转成 turns(只查 messages 表,不碰 checkpoint)。

    - 默认:最新的一页;
    - before_seq=N:seq < N 里最新的一页(「加载更早的消息」);
    - from_seq=N:seq >= N 到末尾的全部(流结束后对齐已加载的窗口);
    - turns=N:按提问分页(精简模式),一次 N 个提问及其全部内容。
    """
    turns_count = _page_turns(turns)
    records = storage.history.page(
        session_id,
        limit=_page_limit(limit, turns_count),
        turns=turns_count,
        before_seq=before_seq,
        from_seq=from_seq,
    )
    turns_out, _ = records_to_turns(
        records,
        mark_running=mark_running,
        mark_paused=mark_paused,
        awaiting_id=awaiting_id,
        script_calls=script_calls,
    )
    bounds = storage.history.bounds(session_id)
    first_seq = records[0]["seq"] if records else 0
    return {
        "turns": turns_out,
        "history": {
            "total": bounds["total"],
            "first_seq": first_seq,
            "last_seq": records[-1]["seq"] if records else 0,
            # 窗口前面还有多少个提问(「加载更早的消息」按钮显示剩余量)
            "earlier_turns": storage.history.count_turns(session_id, first_seq) if first_seq else 0,
        },
    }


# ---------------------------------------------------------------- 列表 / 详情 / 删除
@router.get("/api/sessions")
def sessions():
    """会话列表:按最近活动时间倒序,数据来自 SQLite sessions 表"""
    return {
        "sessions": [
            {**meta, "provider": meta.get("provider") or config.active_name()}
            for meta in storage.list_sessions()
        ]
    }


def _queued_messages(session_id: str) -> list[dict]:
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if session is None:
        return []
    with session.queued_lock:
        return queue_snapshot(session)


@router.get("/api/sessions/{session_id}")
def session_detail(
    session_id: str, limit: int = 0, turns: int = 0, before_seq: int = 0, from_seq: int = 0
):
    """读取某个会话的元数据 + 一页对话历史(默认最新一页,分页参数见 _history_page)"""
    meta = storage.get_session(session_id)
    if meta is None:
        return {"error": "会话不存在"}
    running = meta["status"] == storage.STATUS_RUNNING
    state = session_state(session_id, running=running)
    approval = state["pending_approval"]
    page = _history_page(
        session_id,
        limit=limit,
        turns=turns,
        before_seq=before_seq,
        from_seq=from_seq,
        mark_running=running,
        mark_paused=bool(state["can_resume"]),
        awaiting_id=(approval or {}).get("id", ""),
        script_calls=state["script_calls"],
    )
    return {
        **meta,
        "can_resume": state["can_resume"],
        "approval_required": bool(meta["approval_required"]),
        # 会话绑定的模型服务:库里没存过(还没发过消息 / 建库前的会话)就报全局默认那家
        "provider": meta.get("provider") or config.active_name(),
        # 实际工作区:库里存的为空时回落到默认工作区
        "workspace": workspace_or_default(str(meta.get("workspace") or "")),
        "pending_approval": approval,
        "pending_budget_limit": state["pending_budget_limit"],
        "task_progress": state["task_progress"],
        "queued_messages": _queued_messages(session_id),
        "turns": page["turns"],
        "history": page["history"],
        "context": state["context"],
        "summary": state["summary"],
        "compaction": state["compaction"],
        # 本会话累计用量(缓存命中率):{calls, input_tokens, cache_hit_tokens, output_tokens, hit_rate}
        "usage": state["usage"],
        "task_list": state["task_list"],
    }


@router.get("/api/sessions/{session_id}/images/{filename}")
def session_image(session_id: str, filename: str):
    """历史图片按登记引用读取,不接受任意路径;图片字节从不进模型消息。"""
    try:
        path, mime = resolve_image(session_id, filename)
    except (ValueError, FileNotFoundError, OSError):
        return JSONResponse(status_code=404, content={"error": "图片不存在"})
    return FileResponse(path, media_type=mime, headers={"Cache-Control": "private, max-age=31536000, immutable", "Vary": "X-Graphcode-Token"})


@router.get("/api/sessions/{session_id}/history")
def session_history(
    session_id: str, limit: int = 0, turns: int = 0, before_seq: int = 0, from_seq: int = 0
):
    """历史分页(「加载更早的消息」用它:只查流水,不读 checkpoint,很轻)"""
    if storage.get_session(session_id) is None:
        return {"error": "会话不存在"}
    return _history_page(
        session_id, limit=limit, turns=turns, before_seq=before_seq, from_seq=from_seq
    )


@router.get("/api/sessions/{session_id}/status")
def session_status(session_id: str, after_seq: int = 0):
    """轻量轮询:运行状态 + 上下文 + after_seq 之后的新消息(不重传整个历史)。

    turns 直接追加到窗口末尾;tool_results 是这批新消息里找不到调用方的工具结果
    (调用在窗口里已有的卡片上,前端按 id 回填)。
    """
    meta = storage.get_session(session_id)
    if meta is None:
        return {"error": "会话不存在"}
    running = meta["status"] == storage.STATUS_RUNNING
    state = session_state(session_id, running=running)
    approval = state["pending_approval"]
    records = storage.history.after(
        session_id, max(0, after_seq), limit=HISTORY_MAX_MESSAGES
    )
    # 积压太多(会话很久没看、after_seq 还是 0)时只回上限内的一批并标出来,
    # 前端据此走一次整体对齐(syncFromServer),别再往下累积增量
    truncated = len(records) >= HISTORY_MAX_MESSAGES
    bounds = storage.history.bounds(session_id)
    turns, tool_results = records_to_turns(
        records,
        mark_running=running,
        mark_paused=bool(state["can_resume"]),
        awaiting_id=(approval or {}).get("id", ""),
        script_calls=state["script_calls"],
    )
    return {
        "session_id": session_id,
        "status": meta["status"],
        "can_resume": state["can_resume"],
        "pending_approval": approval,
        "pending_budget_limit": state["pending_budget_limit"],
        "task_progress": state["task_progress"],
        "queued_messages": _queued_messages(session_id),
        "context": state["context"],
        "summary": state["summary"],
        "compaction": state["compaction"],
        "usage": state["usage"],
        "task_list": state["task_list"],
        "turns": turns,
        "tool_results": tool_results,
        # 增量被上限截断:前端不要用这批增量,改为整体对齐一次已加载窗口
        "truncated": truncated,
        "history": {
            "total": bounds["total"],
            "first_seq": records[0]["seq"] if records else 0,
            "last_seq": bounds["last_seq"],
            # 轮询不改变窗口的起点(这里没有 before_seq),剩余提问数由前端保持
            "earlier_turns": 0,
        },
    }


@router.delete("/api/sessions/{session_id}")
def delete_session(session_id: str):
    """删除会话:先通知正在运行的 worker 停止,再清掉记录与 checkpoint 状态"""
    existed = delete_session_safely(session_id)
    stop_session_jobs(session_id)
    return {"ok": True, "existed": existed}


# ---------------------------------------------------------------- 会话级设置
@router.post("/api/workspace")
def workspace(req: WorkspaceRequest):
    """切换会话的工作区:下一轮生效,持久化到 sessions 表。

    空串表示回到默认工作区(进程启动目录);目录不存在/不是目录时报错。
    """
    session_id = req.session_id.strip()
    if not session_id or storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    if pending_approval(session_id) is not None:
        # 待审批的判定依赖工作区(路径级:「目标在工作区外」),改了工作区以后重新判定的
        # 结果会和挂起时不一样 —— 那笔 resume 的值可能没有 interrupt() 去消费
        return {"ok": False, "error": "有工具调用等待人工审批，请先批准或拒绝"}
    resolved, error = resolve_workspace(req.workspace)
    if error:
        return {"ok": False, "error": error}
    session_id, session = get_session(session_id)
    session.workspace = resolved
    storage.set_workspace(session_id, resolved)
    return {
        "ok": True,
        "session_id": session_id,
        "workspace": resolved or DEFAULT_CWD,
        "is_default": not resolved,
    }


@router.get("/api/fs/dirs")
def fs_dirs(path: str = ""):
    """目录浏览:列出某个目录下的子目录(给前端的「选择工作区」用)。"""
    raw = path.strip() or DEFAULT_CWD
    resolved, error = resolve_workspace(raw)
    if error:
        return {"ok": False, "error": error}
    try:
        entries = sorted(
            (each for each in Path(resolved).iterdir() if each.is_dir()),
            key=lambda each: each.name.lower(),
        )
        dirs = [
            {"name": each.name, "path": str(each)}
            for each in entries
            if each.name not in IGNORE_DIRS and not each.name.startswith(".")
        ]
    except OSError as err:
        return {"ok": False, "error": f"读取目录失败: {err}"}
    parent = str(Path(resolved).parent)
    return {
        "ok": True,
        "path": resolved,
        "parent": "" if parent == resolved else parent,
        "dirs": dirs,
    }


@router.post("/api/reasoning-effort")
def reasoning_effort(req: ReasoningEffortRequest):
    """会话级思考强度:立即生效(下一轮就用新值),持久化到 sessions 表。"""
    session_id = req.session_id.strip()
    if not session_id or storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    if req.effort not in REASONING_EFFORTS:
        return {"ok": False, "error": f"不支持的思考强度: {req.effort}"}
    session_id, session = get_session(session_id)
    session.reasoning_effort = req.effort
    storage.set_reasoning_effort(session_id, req.effort)
    return {"ok": True, "session_id": session_id, "reasoning_effort": req.effort}


@router.post("/api/provider")
def session_provider_switch(req: SessionProviderRequest):
    """会话级模型服务:把这一条会话绑到某家 provider(下一轮生效)。

    只动这一个会话:模型 / 上下文窗口 / 思考强度以外的相关设置都跟着那家走
    (窗口是「provider 配置里的那个模型」报的,用量条与自动压缩阈值也随之变)。
    全局默认那家(`POST /api/config/active`)只影响新会话。
    """
    session_id = req.session_id.strip()
    if not session_id or storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    if req.provider not in MODEL_PROVIDERS:
        return {"ok": False, "error": f"未知的模型服务:{req.provider}"}
    session_id, session = get_session(session_id)
    session.provider = req.provider
    storage.set_provider(session_id, req.provider)
    # 换了一家,上下文窗口跟着变:把最新占用按新 provider 重算一遍回给前端
    context = load_context(session_id)
    return {
        "ok": True,
        "session_id": session_id,
        "provider": req.provider,
        "model": config.model_name(req.provider),
        "context": context,
    }


@router.post("/api/approval-mode")
def approval_mode(req: ApprovalModeRequest):
    """会话级人工审批开关:开启后 bash/write/edit/delete/job_start 执行前需弹窗批准。

    立即生效(本轮也生效):开关对象被正在运行的 worker 共享,翻转后下一个工具调用就走新
    策略。持久化到 sessions 表,重开会话/重启服务后保持。
    """
    session_id = req.session_id.strip()
    if not session_id or storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    session_id, session = get_session(session_id)
    if not req.enabled and pending_approval(session_id) is not None:
        # 已经有挂起的待审批:闸门必须保持开启,否则那个 interrupt 的 resume 值
        # 没地方消费(用户点「拒绝」会被悄悄丢弃) —— 先处理完再关
        return {"ok": False, "error": "有工具调用等待人工审批，请先批准或拒绝"}
    session.approval_switch.enabled = bool(req.enabled)
    storage.set_approval_required(session_id, bool(req.enabled))
    return {
        "ok": True,
        "session_id": session_id,
        "approval_required": bool(session.approval_switch.enabled),
    }


@router.post("/api/code-mode")
def code_mode(req: CodeModeRequest):
    """会话级脚本模式开关:下一轮起生效;已经发起的脚本照常跑完。"""
    session_id = req.session_id.strip()
    if not session_id or storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    session_id, session = get_session(session_id)
    session.code_mode = bool(req.enabled)
    storage.set_code_mode(session_id, session.code_mode)
    return {"ok": True, "session_id": session_id, "code_mode": session.code_mode}


# ---------------------------------------------------------------- 删除会话的细节
def stop_session_jobs(session_id: str) -> None:
    """会话被删除时,把它名下的后台任务一起停掉并移除(不然会留下孤儿进程)。"""
    if not session_id:
        return
    for job in jobs.JOBS.list(session_id):
        try:
            jobs.JOBS.remove(job.id)
        except Exception:
            logger.debug("删除会话时移除后台任务 %s 失败", job.id, exc_info=True)


def delete_session_safely(session_id: str) -> bool:
    """删除会话记录与 checkpoint,避免运行中的 worker 收尾时把记录写回来。

    worker 持有 session.lock 直到收尾完成。正在运行时先标记 deleted 并请求停止,
    等待它退出后由本函数统一清理;若等待超时则先删库,worker 的 finally 会再清一次。
    """
    existed = storage.get_session(session_id) is not None
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if session is not None and session.lock.locked():
        session.deleted = True
        session.stop_signal.request("manual")
        if session.lock.acquire(timeout=5.0):
            try:
                should_cleanup = False
                with SESSIONS_LOCK:
                    # 若 worker 已清理并移除了自己,这里可能已是新会话或不存在,
                    # 不能再删一次,否则会误删同 id 的新会话。
                    if SESSIONS.get(session_id) is session:
                        SESSIONS.pop(session_id, None)
                        should_cleanup = True
                if should_cleanup:
                    storage.delete_session(session_id)
            finally:
                session.lock.release()
            return existed
        # 等待超时:先删库保证列表立刻消失;worker 退出时 finally 会再清 checkpoint
        storage.delete_session(session_id)
        return existed
    with SESSIONS_LOCK:
        if SESSIONS.get(session_id) is session:
            SESSIONS.pop(session_id, None)
    return storage.delete_session(session_id)

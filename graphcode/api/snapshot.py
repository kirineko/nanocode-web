"""从 checkpoint 读会话状态(消息/摘要/压缩记录/挂起任务/审批),并把界面历史流水还原成 turns。"""

from langchain_core.messages import BaseMessage

from graphcode import config, storage
from graphcode.agent import agent as agent_graph, graph
from graphcode.agent.usage import context_usage
from graphcode.api.runtime import config_for, session_provider
from graphcode.common.runtime import reset_code_mode, set_code_mode
from graphcode.settings import CANCELLED_TOOL_RESULT, INTERRUPTED_TOOL_RESULT


# ---------------------------------------------------------------- 读快照
def get_snapshot(session_id: str):
    """checkpoint 里该会话的最新快照(没有则 None)。"""
    if not storage.has_thread(session_id):
        return None
    return agent_graph.get_state(config_for(session_id))


def state_values(session_id: str) -> dict:
    """checkpoint 里的 state(消息、摘要、压缩记录都在这里)"""
    snapshot = get_snapshot(session_id)
    return (snapshot.values if snapshot and snapshot.values else {}) or {}


def has_pending_work(session_id: str) -> bool:
    """checkpoint 里是否还有未完成的挂起任务(可被 /api/resume 继续)。"""
    return _pending_work(get_snapshot(session_id))


def pending_approval(session_id: str) -> dict | None:
    """当前挂起的「人工审批」请求(来自 bash/write/edit 的 interrupt),没有则 None。"""
    return _pending_approval(get_snapshot(session_id))


def pending_budget_limit(session_id: str) -> dict | None:
    """当前挂起的阶段预算暂停;恢复必须显式传 continue/stop,不能空跑。"""
    return _pending_budget_limit(get_snapshot(session_id))


def _pending_budget_limit(snapshot) -> dict | None:
    if snapshot is None:
        return None
    interrupts = getattr(snapshot, "interrupts", ()) or ()
    if len(interrupts) != 1:
        return None
    value = getattr(interrupts[0], "value", None)
    if not isinstance(value, dict) or value.get("reason") != "budget_limit":
        return None
    return {
        "task_budget": value.get("task_budget"),
        "calls": int(value.get("calls") or 0),
        "budget": int(value.get("budget") or 0),
    }


def _pending_work(snapshot) -> bool:
    """(已读出的快照)是否还有未完成的挂起任务。"""
    if snapshot is None:
        return False
    tasks = tuple(getattr(snapshot, "tasks", ()) or ())
    return bool(snapshot.next or snapshot.interrupts or tasks)


def approval_payload(value: dict) -> dict:
    """interrupt 的 value → 给前端的审批请求。

    **白名单**:只放前端认识的字段(多带的无害,少带的就渲染不出来)。`rule` 说明是
    哪条规则触发的(工具名级开关 / 路径级守卫),"path" 时还带 `target`(工作区外的绝对路径)
    —— 漏掉这两个,弹窗就又只剩一片空白、用户看不出为什么被拦。
    """
    data: dict = {
        "id": str(value.get("tool_call_id") or ""),
        "name": str(value.get("name") or ""),
        "args": value.get("args") or {},
    }
    rule = value.get("rule")
    if rule:
        data["rule"] = str(rule)
    target = value.get("target")
    if target:
        data["target"] = str(target)
    # 脚本里的调用:parent_id 是对话里那张 code_mode 卡片。
    parent_id = value.get("parent_id")
    if parent_id:
        data["parent_id"] = str(parent_id)
    return data


def _pending_approval(snapshot) -> dict | None:
    """(已读出的快照)里挂起的审批请求。"""
    if snapshot is None:
        return None
    for intr in getattr(snapshot, "interrupts", ()) or ():
        value = getattr(intr, "value", None)
        if isinstance(value, dict) and value.get("reason") == "approval":
            return approval_payload(value)
    return None


def task_progress(values: dict) -> dict | None:
    """实时事件与重连后的展示使用同一份检查点字段。"""
    budget = values.get("task_budget")
    if not budget:
        return None
    return {**budget, "calls": values.get("llm_calls", 0), "budget": graph.MAX_LLM_CALLS}


def session_state(session_id: str, running: bool = False) -> dict:
    """一次 checkpoint 读取算出的会话状态:能否恢复 / 待审批 / 上下文 / 摘要 / 压缩记录 / 用量。

    详情接口与轮询接口都用它——轮询很频繁,别为每个字段各读一遍 checkpoint。
    """
    snapshot = get_snapshot(session_id)
    values = (snapshot.values if snapshot and snapshot.values else {}) or {}
    compaction = values.get("compaction")
    context = _context_of(session_id, values)
    script = values.get("pending_script")
    return {
        # 脚本跑到一半(等审批/已暂停)时历史流水里还没有回执,调用记录从 checkpoint 取。
        "script_calls": {script["id"]: script["trace"]} if script else {},
        "can_resume": not running and _pending_work(snapshot),
        "pending_approval": _pending_approval(snapshot),
        "pending_budget_limit": None if running else _pending_budget_limit(snapshot),
        "task_progress": task_progress(values),
        "context": context,
        "summary": str(values.get("summary") or ""),
        "compaction": compaction if isinstance(compaction, dict) else None,
        # 本会话累计用量(缓存命中率用它):每次模型调用在 llm_call / summarize 里累加
        "usage": storage.usage.get(session_id),
        "task_list": values.get("task_list") or {"items": [], "done": 0, "total": 0},
    }


def load_messages(session_id: str) -> list[BaseMessage]:
    """从 checkpoint 读取该会话的消息历史(重启后依然可用)。"""
    snapshot = get_snapshot(session_id)
    return list(snapshot.values.get("messages", [])) if snapshot and snapshot.values else []


def load_context(session_id: str) -> dict:
    """该会话的上下文占用(供 /api/sessions/{id} 与 meta 事件使用)"""
    return _context_of(session_id, state_values(session_id))


def _context_of(session_id: str, values: dict) -> dict:
    meta = storage.get_session(session_id) or {}
    # 工具 schema 和系统提示词都随脚本模式变,估算要按这个会话的开关算。
    token = set_code_mode(bool(meta.get("code_mode")))
    try:
        with config.bound_provider(session_provider(session_id)):
            return context_usage(
                list(values.get("messages", [])),
                str(values.get("summary") or ""),
                values.get("compaction"),
            )
    finally:
        reset_code_mode(token)


def context_brief(context: dict) -> dict:
    """精简版上下文信息,放进流式事件里(避免每个事件都带一长串字段)"""
    return {
        "tokens": context["tokens"],
        "percent": context["percent"],
        "messages": context["messages"],
        "has_summary": context["has_summary"],
        "window": context["window"],
        "auto_compact_percent": context["auto_compact_percent"],
    }


# ---------------------------------------------------------------- 还原成 turns
def records_to_turns(
    records: list[dict],
    mark_running: bool = False,
    mark_paused: bool = False,
    awaiting_id: str = "",
    script_calls: dict[str, list] | None = None,
) -> tuple[list[dict], list[dict]]:
    """界面历史流水(记录)→ 前端 turns。

    human 记录 → 用户回合(文本 + 图片);ai 记录 → 助手回合(思考 + 文本 + 工具卡片);
    images 记录 → 助手回合里的图片块;notice 记录 → 独立系统提示,不计入提问分页;tool 记录 → 回填对应 tool 卡片。

    返回 (turns, tool_results):tool_results 是这一批里找不到调用方的工具结果
    (增量拉取时调用在更早的页里,前端按 id 回填已有卡片)。

    mark_running=True 时未完成工具保持运行中;mark_paused=True 时标为已暂停(可续跑);
    awaiting_id 是等待人工审批的 tool_call_id,该卡片标为待审批。
    """
    turns: list[dict] = []
    # tool_call_id -> 已放入 turns 的 tool part,便于回填结果
    tool_parts: dict[str, dict] = {}
    tool_results: list[dict] = []

    for record in records:
        kind = record.get("kind")
        if kind == storage.history.NOTICE:
            notice = record.get("notice") or {}
            # 持久化的是模型已消费的事实;实时事件只负责提前提示,两者文案保持一致。
            message = str(notice.get("message") or record.get("text") or "后台任务状态已更新")
            turns.append(
                {
                    "role": "system",
                    "parts": [
                        {
                            "kind": "notice",
                            "id": str(record.get("id") or ""),
                            "text": f"后台任务 · {message}",
                        }
                    ],
                    "seq": record.get("seq", 0),
                }
            )
        elif kind == storage.history.IMAGES:
            part = {
                "kind": "images",
                "images": record.get("images") or [],
                "skipped": int(record.get("skipped") or 0),
            }
            # 和实时事件一致:挂在当前助手回合末尾;增量里没有对应回合时单独成一个。
            if turns and turns[-1]["role"] == "assistant":
                turns[-1]["parts"].append(part)
            else:
                turns.append({"role": "assistant", "parts": [part], "seq": record.get("seq", 0)})
        elif kind == storage.history.HUMAN:
            user_parts: list[dict] = []
            text = str(record.get("text") or "")
            if text:
                user_parts.append({"kind": "text", "text": text})
            for url in record.get("images") or []:
                user_parts.append({"kind": "image", "url": url})
            turns.append(
                {
                    "role": "user",
                    "parts": user_parts or [{"kind": "text", "text": ""}],
                    "seq": record.get("seq", 0),
                }
            )
        elif kind == storage.history.AI:
            parts: list[dict] = []
            # 思考模式的思维链
            reasoning = str(record.get("reasoning") or "")
            if reasoning:
                parts.append({"kind": "reasoning", "text": reasoning})
            text = str(record.get("text") or "")
            if text:
                parts.append({"kind": "text", "text": text})
            for call in record.get("tool_calls") or []:
                part = {
                    "kind": "tool",
                    "id": call.get("id") or "",
                    "name": call.get("name") or "",
                    # 参数原样透传(复制一份,别让 mark_* 改动污染流水里的记录)
                    "args": dict(call.get("args") or {}),
                    "running": False,
                }
                if part["id"]:
                    tool_parts[part["id"]] = part
                parts.append(part)
            if parts:
                turns.append(
                    {
                        "role": "assistant",
                        "parts": parts,
                        "seq": record.get("seq", 0),
                    }
                )
        elif kind == storage.history.TOOL:
            result = str(record.get("result") or "")
            call_id = str(record.get("tool_call_id") or "")
            part = tool_parts.get(call_id)
            if part is not None:
                part["result"] = result
                if calls := record.get("calls"):
                    part["calls"] = calls
                if result == CANCELLED_TOOL_RESULT:
                    part["cancelled"] = True
            else:
                tool_results.append(
                    {
                        "id": call_id,
                        "result": result,
                        "cancelled": result == CANCELLED_TOOL_RESULT,
                        **({"calls": record["calls"]} if record.get("calls") else {}),
                    }
                )
    for part in tool_parts.values():
        if "result" in part:
            continue
        if calls := (script_calls or {}).get(part["id"]):
            part["calls"] = calls
        # 脚本内调用的审批 id 是 "<脚本 id>:<序号>",挂到脚本那张卡片上。
        if awaiting_id and (awaiting_id == part.get("id") or awaiting_id.startswith(f"{part.get('id')}:")):
            part["awaiting"] = True
        elif mark_running:
            part["running"] = True
        elif mark_paused:
            part["paused"] = True
        else:
            # 会话已空闲但没有结果(例如暂停后放弃任务直接发新消息)
            part["cancelled"] = True
            part["result"] = INTERRUPTED_TOOL_RESULT
    return turns, tool_results

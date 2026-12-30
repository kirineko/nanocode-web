"""从 checkpoint 读会话状态(消息/摘要/压缩记录/挂起任务/审批),并把界面历史流水还原成 turns。"""

from langchain_core.messages import BaseMessage

from graphcode import storage
from graphcode.agent import agent as agent_graph
from graphcode.agent.usage import context_usage
from graphcode.api.runtime import config_for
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


def session_state(session_id: str, running: bool = False) -> dict:
    """一次 checkpoint 读取算出的会话状态:能否恢复 / 待审批 / 上下文 / 摘要 / 压缩记录 / 用量。

    详情接口与轮询接口都用它——轮询很频繁,别为每个字段各读一遍 checkpoint。
    """
    snapshot = get_snapshot(session_id)
    values = (snapshot.values if snapshot and snapshot.values else {}) or {}
    compaction = values.get("compaction")
    messages = list(values.get("messages", []))
    # 升级前就存在的会话没有用量累计记录:用 checkpoint 里还在的消息 usage 补一份
    # (只有在库里一行都没有时才写,已经累计过的会话什么都不做)
    storage.usage.seed(session_id, messages)
    return {
        "can_resume": not running and _pending_work(snapshot),
        "pending_approval": _pending_approval(snapshot),
        "context": context_usage(
            messages,
            str(values.get("summary") or ""),
            compaction,
        ),
        "summary": str(values.get("summary") or ""),
        "compaction": compaction if isinstance(compaction, dict) else None,
        # 本会话累计用量(缓存命中率用它):每次模型调用在 llm_call / summarize 里累加
        "usage": storage.usage.get(session_id),
    }


def load_messages(session_id: str) -> list[BaseMessage]:
    """从 checkpoint 读取该会话的消息历史(重启后依然可用)。"""
    snapshot = get_snapshot(session_id)
    return list(snapshot.values.get("messages", [])) if snapshot and snapshot.values else []


def ensure_history(session_id: str) -> None:
    """保证该会话有界面历史流水:升级前就存在的会话(只有 checkpoint)第一次被读写时补齐。

    补的是 checkpoint 里的消息——如果它已被压缩过,补出来的就是压缩后剩下的那些
    (更早的消息在被压缩时就真的删掉了,补不回来)。
    """
    if storage.history.has_records(session_id):
        return
    storage.history.backfill(session_id, load_messages(session_id))


def load_context(session_id: str) -> dict:
    """该会话的上下文占用(供 /api/sessions/{id} 与 meta 事件使用)"""
    values = state_values(session_id)
    return context_usage(
        list(values.get("messages", [])),
        str(values.get("summary") or ""),
        values.get("compaction"),
    )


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
) -> tuple[list[dict], list[dict]]:
    """界面历史流水(记录)→ 前端 turns。

    human 记录 → 用户回合(文本 + 图片);ai 记录 → 助手回合(思考 + 文本 + 工具卡片);
    tool 记录 → 回填到同批里对应 tool 卡片的 result 字段。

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
        if kind == storage.history.HUMAN:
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
                if result == CANCELLED_TOOL_RESULT:
                    part["cancelled"] = True
            else:
                tool_results.append(
                    {
                        "id": call_id,
                        "result": result,
                        "cancelled": result == CANCELLED_TOOL_RESULT,
                    }
                )
    for part in tool_parts.values():
        if "result" in part:
            continue
        if awaiting_id and part.get("id") == awaiting_id:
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

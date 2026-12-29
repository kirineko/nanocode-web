"""从 checkpoint 读会话状态(消息/摘要/压缩记录/挂起任务/审批)并还原成前端的 turns。"""

from langchain.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.messages import BaseMessage

from graphcode import storage
from graphcode.agent import agent as agent_graph
from graphcode.agent.usage import context_usage
from graphcode.api.runtime import config_for
from graphcode.common.text import image_urls, message_text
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
    snapshot = get_snapshot(session_id)
    if snapshot is None:
        return False
    tasks = tuple(getattr(snapshot, "tasks", ()) or ())
    return bool(snapshot.next or snapshot.interrupts or tasks)


def pending_approval(session_id: str) -> dict | None:
    """当前挂起的「人工审批」请求(来自 bash/write/edit 的 interrupt),没有则 None。"""
    snapshot = get_snapshot(session_id)
    if snapshot is None:
        return None
    for intr in getattr(snapshot, "interrupts", ()) or ():
        value = getattr(intr, "value", None)
        if isinstance(value, dict) and value.get("reason") == "approval":
            return {
                "id": str(value.get("tool_call_id") or ""),
                "name": str(value.get("name") or ""),
                "args": value.get("args") or {},
            }
    return None


def load_messages(session_id: str) -> list[BaseMessage]:
    """从 checkpoint 读取该会话的消息历史(重启后依然可用)。"""
    snapshot = get_snapshot(session_id)
    return list(snapshot.values.get("messages", [])) if snapshot and snapshot.values else []


def load_context(session_id: str) -> dict:
    """该会话的上下文占用(供 /api/sessions/{id} 与 meta 事件使用)"""
    values = state_values(session_id)
    return context_usage(
        list(values.get("messages", [])),
        str(values.get("summary") or ""),
        values.get("compaction"),
    )


def snapshot_summary(session_id: str) -> str:
    """压缩后的历史摘要(空串 = 还没压缩过)"""
    return str(state_values(session_id).get("summary") or "")


def snapshot_compaction(session_id: str) -> dict | None:
    """最近一次压缩的信息(tokens 前后、保留条数、是否手动)"""
    compaction = state_values(session_id).get("compaction")
    return compaction if isinstance(compaction, dict) else None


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
def messages_to_turns(
    messages: list[BaseMessage],
    mark_running: bool = False,
    mark_paused: bool = False,
    awaiting_id: str = "",
) -> list[dict]:
    """HumanMessage → 用户回合(文本 + 图片);AIMessage → 助手回合(思考 + 文本 + 工具卡片);
    ToolMessage → 回填到对应 tool 卡片的 result 字段。

    mark_running=True 时未完成工具保持运行中;mark_paused=True 时标为已暂停(可续跑);
    awaiting_id 是等待人工审批的 tool_call_id,该卡片标为待审批。
    """
    turns: list[dict] = []
    # tool_call_id -> 已放入 turns 的 tool part,便于回填结果
    tool_parts: dict[str, dict] = {}

    for msg in messages:
        if isinstance(msg, HumanMessage):
            user_parts: list[dict] = []
            text = message_text(msg.content)
            if text:
                user_parts.append({"kind": "text", "text": text})
            for url in image_urls(msg.content):
                user_parts.append({"kind": "image", "url": url})
            turns.append(
                {"role": "user", "parts": user_parts or [{"kind": "text", "text": ""}]}
            )
        elif isinstance(msg, AIMessage):
            parts: list[dict] = []
            # 思考模式的思维链(存在 additional_kwargs.reasoning_content)
            reasoning = (msg.additional_kwargs or {}).get("reasoning_content")
            if reasoning:
                parts.append({"kind": "reasoning", "text": str(reasoning)})
            text = message_text(msg.content)
            if text:
                parts.append({"kind": "text", "text": text})
            for call in msg.tool_calls:
                part = {
                    "kind": "tool",
                    "id": call["id"],
                    "name": call["name"],
                    "args": call["args"],
                    "running": False,
                }
                if call["id"]:
                    tool_parts[call["id"]] = part
                parts.append(part)
            if parts:
                turns.append({"role": "assistant", "parts": parts})
        elif isinstance(msg, ToolMessage):
            part = tool_parts.get(msg.tool_call_id)
            if part is not None:
                result = str(msg.content)
                part["result"] = result
                if result == CANCELLED_TOOL_RESULT:
                    part["cancelled"] = True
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
    return turns

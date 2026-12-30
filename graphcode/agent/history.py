"""消息历史的切分与修复:压缩边界、工具配对、挂起调用查找。"""

from langchain.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage

from graphcode.common.text import estimate_message_tokens
from graphcode.settings import (
    INTERRUPTED_TOOL_RESULT,
    KEEP_RECENT_MESSAGES,
    KEEP_RECENT_TOKENS,
    KEEP_RECENT_TURN_EXTRA_TOKENS,
)


def ensure_tool_results(messages: list[AnyMessage]) -> list[AnyMessage]:
    """修复不完整的历史:每个带 tool_calls 的 AIMessage 后面必须紧跟对应的 ToolMessage。

    运行在 tool_node 执行中途被停止或抛错时,checkpoint 里可能只留下
    AIMessage(tool_calls) 而没有对应的 ToolMessage;下一次请求若直接追加
    HumanMessage,模型 API 会返回 400。这里为缺失的调用补上中断结果,并丢弃
    没有对应调用的孤立 ToolMessage。返回新列表,不修改原消息对象。
    """
    repaired: list[AnyMessage] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        if isinstance(msg, AIMessage) and msg.tool_calls:
            repaired.append(msg)
            # 收集紧跟其后的工具结果(正常情况下每个 tool_call 恰好一个)
            tool_results: dict[str, ToolMessage] = {}
            j = i + 1
            while j < len(messages):
                candidate = messages[j]
                if not isinstance(candidate, ToolMessage):
                    break
                if candidate.tool_call_id not in tool_results:
                    tool_results[candidate.tool_call_id] = candidate
                j += 1
            for call in msg.tool_calls:
                result = tool_results.get(call["id"])
                if result is None:
                    result = ToolMessage(
                        content=INTERRUPTED_TOOL_RESULT, tool_call_id=call["id"]
                    )
                repaired.append(result)
            i = j
            continue
        if isinstance(msg, ToolMessage):
            # 孤立的工具结果,没有对应的 tool_call,同样会触发 400
            i += 1
            continue
        repaired.append(msg)
        i += 1
    return repaired


def pending_tool_call(messages: list[AnyMessage]):
    """返回最近一条 AI 消息中尚未有 ToolMessage 结果的第一个 tool_call。"""
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        if isinstance(msg, HumanMessage):
            return None
        if isinstance(msg, AIMessage) and msg.tool_calls:
            answered: set[str] = set()
            j = idx + 1
            while j < len(messages):
                nxt = messages[j]
                if not isinstance(nxt, ToolMessage):
                    break
                answered.add(nxt.tool_call_id)
                j += 1
            for call in msg.tool_calls:
                if call["id"] not in answered:
                    return call
            return None
    return None


def group_messages(messages: list[AnyMessage]) -> list[list[AnyMessage]]:
    """把消息切成不可拆分的最小单元。

    带 tool_calls 的 AIMessage 与其全部 ToolMessage 结果必须在一起:压缩时在组边界
    切分,才不会出现「有 tool_call 没有结果」的历史(模型 API 会返回 400)。
    """
    groups: list[list[AnyMessage]] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        group = [msg]
        if isinstance(msg, AIMessage) and msg.tool_calls:
            while i + 1 < len(messages) and isinstance(messages[i + 1], ToolMessage):
                i += 1
                group.append(messages[i])
        groups.append(group)
        i += 1
    return groups


def split_history(
    messages: list[AnyMessage],
    keep_messages: int | None = None,
    keep_tokens: int | None = None,
) -> tuple[list[AnyMessage], list[AnyMessage]]:
    """返回 (待压缩的旧消息, 原样保留的最近消息)。

    从后往前保留最近的若干组,直到同时满足「至少 keep_messages 条」和
    「至少 keep_tokens 个 token 的近期上下文」——两个条件都要满足,所以保留段
    取两者中较长的那一段。只在完整组边界上切;若整段历史都落在保留窗口内,
    则没有可压缩的内容(返回空列表)。
    """
    keep_messages = KEEP_RECENT_MESSAGES if keep_messages is None else keep_messages
    keep_tokens = KEEP_RECENT_TOKENS if keep_tokens is None else keep_tokens
    groups = group_messages(messages)
    keep_from = len(groups)
    kept_count = 0
    kept_tokens = 0
    while keep_from > 0 and (kept_count < keep_messages or kept_tokens < keep_tokens):
        keep_from -= 1
        group = groups[keep_from]
        kept_count += len(group)
        kept_tokens += sum(estimate_message_tokens(msg) for msg in group)
    if keep_from == 0:
        return [], messages
    # 让保留段从一条用户消息开始(别把某一轮从中间劈开),必要时往前多留几条;
    # 但多留的 token 有预算上限:长 agent loop 的一个用户回合可能有十几万 token,
    # 一路往前找用户消息会让保留段失控,而保留段多大,压缩后第一次请求就要重读多少
    # (压缩换掉了整个前缀,DeepSeek 的前缀缓存必然冷掉)。超预算就从组边界切。
    boundary = keep_from
    extra = 0
    while keep_from > 0 and not isinstance(groups[keep_from][0], HumanMessage):
        keep_from -= 1
        extra += sum(estimate_message_tokens(msg) for msg in groups[keep_from])
        if extra > KEEP_RECENT_TURN_EXTRA_TOKENS:
            keep_from = boundary
            break
    if keep_from == 0:
        keep_from = boundary
    cut = sum(len(group) for group in groups[:keep_from])
    return messages[:cut], messages[cut:]

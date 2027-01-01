"""消息历史的切分与修复:压缩边界、工具配对、挂起调用查找、旧工具结果替身。"""

from typing import cast

from langchain.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage

from graphcode import config
from graphcode.common.runtime import current_session_id
from graphcode.common.text import (
    estimate_message_tokens,
    estimate_text_tokens,
    message_text,
)
from graphcode.settings import (
    EMPTY_REPLY_PLACEHOLDER,
    EVICT_ARG_MAX_CHARS,
    EVICT_PREVIEW_CHARS,
    EVICT_TOOL_ARG_KEEP_TOKENS,
    EVICT_TOOL_ARG_TOKENS,
    EVICT_TOOL_RESULT_KEEP_TOKENS,
    EVICT_TOOL_RESULT_TOKENS,
    INTERRUPTED_TOOL_RESULT,
    KEEP_RECENT_MESSAGES,
    KEEP_RECENT_TOKENS,
    KEEP_RECENT_TURN_EXTRA_TOKENS,
    KEEP_RECENT_WINDOW_RATIO,
    MALFORMED_TOOL_RESULT,
)


def ensure_tool_results(messages: list[AnyMessage]) -> list[AnyMessage]:
    """修复不完整的历史:每个带 tool_calls 的 AIMessage 后面必须紧跟对应的 ToolMessage。

    运行在 tool_node 执行中途被停止或抛错时,checkpoint 里可能只留下
    AIMessage(tool_calls) 而没有对应的 ToolMessage;下一次请求若直接追加
    HumanMessage,模型 API 会返回 400。这里为缺失的调用补上中断结果,并丢弃
    没有对应调用的孤立 ToolMessage。返回新列表,不修改原消息对象。

    `invalid_tool_calls`(模型把 arguments 写成坏 JSON)同样要补结果:
    `_convert_message_to_dict` 会把它们混在 `tool_calls` 里发给模型,所以**它们也必须有
    配对的 ToolMessage**,否则下一轮请求必然 400。文案与「被中断」分开,免得模型以为工具
    跑过一半。

    两个例外:
    - 已经有结果的就原样保留(上一次修过 / 真跑过),不能丢;
    - 没有 `id` 的 invalid_tool_calls 没法造配对的 ToolMessage(只有 `None` 可填),
      这种只能原样留着 —— langchain 解析流式 chunk 时通常会给 id,真遇到没 id 的
      属于上游丢了信息,这里不做编造。
    """
    repaired: list[AnyMessage] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        if isinstance(msg, AIMessage) and (msg.tool_calls or msg.invalid_tool_calls):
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
                        content=INTERRUPTED_TOOL_RESULT,
                        tool_call_id=call["id"],
                        name=call.get("name"),
                    )
                repaired.append(result)
            for bad in msg.invalid_tool_calls:
                bad_id = bad.get("id")
                if not bad_id:
                    continue  # 没有 id 就无从配对(langchain 正常会给);原样不动
                # 已经有结果的必须**原样保留**:以前这里写的是 `continue`,而下方
                # `i = j` 会把 j 之前收集到的 ToolMessage 整段跳过 —— 等于把一个
                # 合法配对删掉了(下次请求必然 400),和上面 tool_calls 那条路的写法
                # 也不一致。
                existing = tool_results.get(bad_id)
                if existing is not None:
                    repaired.append(existing)
                    continue
                repaired.append(
                    ToolMessage(
                        content=MALFORMED_TOOL_RESULT,
                        tool_call_id=bad_id,
                        name=bad.get("name"),
                    )
                )
            i = j
            continue
        if isinstance(msg, ToolMessage):
            # 孤立的工具结果,没有对应的 tool_call,同样会触发 400
            i += 1
            continue
        repaired.append(msg)
        i += 1
    return repaired


def repair_empty_assistant(messages: list[AnyMessage]) -> tuple[list[AnyMessage], list[AnyMessage]]:
    """把「空正文、又没有工具调用」的 AIMessage 换成占位文案(保留原 id)。

    为什么必须修:Kimi 的 API 直接 400「the message at position N with role 'assistant' must
    not be empty」—— 一条空 assistant 消息进了 checkpoint,整条会话就永久卡死(每次请求都带
    着它,点「继续运行」也只是再报一次同样 400)。它是怎么来的:模型只写思考、正文和
    tool_calls 都空(实测 Kimi 把自家聊天模板的工具调用标记写进了 reasoning_content,
    报文里 content 是空串;DeepSeek 容忍空 content,所以只在 Kimi 上炸)。

    只动「文本为空 & tool_calls 与 invalid_tool_calls 都空」的 AIMessage:带调用的消息由
    `ensure_tool_results` 管配对,不能碰;内容非空的正常消息当然也不动。
    返回 (新消息列表, 被改动的消息列表);改动保留原 id,写回状态时是原位替换。
    """
    updated: dict[int, AIMessage] = {}
    for i, msg in enumerate(messages):
        if not isinstance(msg, AIMessage):
            continue
        if msg.tool_calls or msg.invalid_tool_calls:
            continue
        if message_text(msg.content).strip():
            continue
        updated[i] = msg.model_copy(update={"content": EMPTY_REPLY_PLACEHOLDER})
    if not updated:
        return messages, []
    new_messages = [updated.get(i, msg) for i, msg in enumerate(messages)]
    return new_messages, list(updated.values())


def _evict_stub(text: str, label: str) -> str:
    """一条工具结果的替身:头尾预览 + 完整内容的落盘路径。落盘失败就只留预览。"""
    try:
        from graphcode.common import artifacts

        path = artifacts.save(text, label, current_session_id())
        where = (
            f"full output saved to {path} — "
            f"use read(path, offset, limit) or grep to inspect it"
        )
    except Exception:
        where = "the full output is no longer available"
    omitted = len(text) - EVICT_PREVIEW_CHARS * 2
    return (
        f"... [earlier {label} output elided to save context: {len(text)} chars total, "
        f"{omitted} chars omitted; {where}] ...\n"
        f"{text[:EVICT_PREVIEW_CHARS]}\n"
        f"... [elided] ...\n"
        f"{text[-EVICT_PREVIEW_CHARS:]}"
    )


def evict_old_tool_results(
    messages: list[AnyMessage],
    *,
    budget: int = EVICT_TOOL_RESULT_TOKENS,
    keep_budget: int = EVICT_TOOL_RESULT_KEEP_TOKENS,
) -> tuple[list[AnyMessage], list[AnyMessage]]:
    """把较早的、过大的工具结果换成头尾预览(完整内容落盘)。

    为什么要有这一层:整段摘要(compact)代价大 —— 要调模型生成摘要,而且会把整个
    前缀换掉(DeepSeek 的前缀缓存直接冷掉)。工具结果才是上下文增长的大头,先做一层
    廉价的裁剪:只把「较早的」结果缩成预览,最近的结果原样保留。

    预算带滞后:所有工具结果合计超过 `budget` 才动手,一动就把总量砍到 `keep_budget`
    以下 —— 一次替换一整批,而不是每轮都动一点:每动一次就换掉一次前缀,缓存就冷一次。

    返回 (新消息列表, 被替换的消息列表)。被替换的消息保留原 id,所以用 add_messages
    写回状态时是原位替换(不会挪到末尾),模型看到的顺序不变。
    """
    tool_indices = [i for i, msg in enumerate(messages) if isinstance(msg, ToolMessage)]
    total = sum(estimate_message_tokens(messages[i]) for i in tool_indices)
    if total <= budget:
        return messages, []

    remaining = total
    updated: dict[int, ToolMessage] = {}
    for i in tool_indices:  # 从最旧往新替换,直到总量降到 keep_budget 以下
        if remaining <= keep_budget:
            break
        msg = messages[i]
        if not msg.id:
            continue  # 没有 id 就没法原位替换(写回时会被当成新消息追加),跳过
        text = message_text(msg.content)
        if len(text) <= EVICT_PREVIEW_CHARS * 2:
            continue  # 本来就没多少内容,换成预览没有意义
        stub = _evict_stub(text, msg.name or "tool")
        if len(stub) >= len(text):
            continue  # 替身没比原文短,不值得换
        replaced = cast(ToolMessage, msg.model_copy(update={"content": stub}))
        remaining -= estimate_message_tokens(msg)
        remaining += estimate_message_tokens(replaced)
        updated[i] = replaced

    if not updated:
        return messages, []
    new_messages = [updated.get(i, msg) for i, msg in enumerate(messages)]
    return new_messages, list(updated.values())


def _shrink_arg(text: str, max_chars: int) -> str:
    """把一个过大的工具参数字符串截短(保留开头 + 一句说明)。"""
    omitted = len(text) - max_chars
    return (
        f"{text[:max_chars]}\n"
        f"... [argument elided: {len(text)} chars total, {omitted} omitted — "
        f"this is an old tool call; re-read the file or re-run the tool if you need it again]"
    )


def shrink_old_tool_args(
    messages: list[AnyMessage],
    *,
    budget: int = EVICT_TOOL_ARG_TOKENS,
    keep_budget: int = EVICT_TOOL_ARG_KEEP_TOKENS,
    max_chars: int = EVICT_ARG_MAX_CHARS,
) -> tuple[list[AnyMessage], list[AnyMessage]]:
    """把较早的超大工具**参数**截短(只截字符串参数,如 write 的 content、edit 的 old_text)。

    为什么:工具结果有 `evict_old_tool_results` 削,但参数在 `AIMessage.tool_calls` 里,一直
    全量留在上下文中。实测三个真实会话(压缩前的上下文):工具参数占 21% / 44% / 26%,
    大头是 `write.content`(单次上万字符)与 `edit.new_text`。截断后模型需要时重读文件即可
    (写进去的内容本来就在磁盘上)。

    两条约束:
    - **只截已经有 ToolMessage 结果的调用**:还没执行的调用把参数截了,工具就会收到残缺参数;
    - 和工具结果一样带滞后预算:合计超过 `budget` 才动手,一动砍到 `keep_budget` 以下
      (每改一次前缀,DeepSeek 的前缀缓存就冷一次,小步频改比不划算)。

    返回 (新消息列表, 被改动的消息列表);被改动的消息保留原 id,写回状态时是原位替换。
    """
    answered = {msg.tool_call_id for msg in messages if isinstance(msg, ToolMessage)}

    def has_oversized_arg(msg: AnyMessage) -> bool:
        """这条消息里有超过 max_chars 的字符串参数吗(只看已经有结果的调用)。"""
        if not isinstance(msg, AIMessage):
            return False
        return any(
            isinstance(value, str) and len(value) > max_chars
            for call in msg.tool_calls
            if call.get("id") in answered
            for value in (call.get("args") or {}).values()
        )

    total = 0
    for msg in messages:
        if not isinstance(msg, AIMessage):
            continue
        for call in msg.tool_calls:
            if call.get("id") not in answered:
                continue
            for value in (call.get("args") or {}).values():
                if isinstance(value, str):
                    total += estimate_text_tokens(value)
    if total <= budget:
        return messages, []

    remaining = total
    updated: dict[int, AnyMessage] = {}
    for i, msg in enumerate(messages):  # 从最旧往新截,直到总量降到 keep_budget 以下
        if remaining <= keep_budget:
            break
        if not msg.id or not has_oversized_arg(msg) or not isinstance(msg, AIMessage):
            continue
        new_calls = []
        for call in msg.tool_calls:
            args = call.get("args") or {}
            if call.get("id") in answered:
                args = {
                    key: (
                        _shrink_arg(value, max_chars)
                        if isinstance(value, str) and len(value) > max_chars
                        else value
                    )
                    for key, value in args.items()
                }
            new_calls.append({**call, "args": args})
        replaced = msg.model_copy(update={"tool_calls": new_calls})
        remaining -= estimate_message_tokens(msg)
        remaining += estimate_message_tokens(replaced)
        updated[i] = replaced

    if not updated:
        return messages, []
    new_messages = [updated.get(i, msg) for i, msg in enumerate(messages)]
    return new_messages, list(updated.values())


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
    `invalid_tool_calls` 也算:它们同样要有配对的 ToolMessage(`ensure_tool_results`
    会补),所以同样是「带调用」的消息,不能把结果切到另一组去。
    """
    groups: list[list[AnyMessage]] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        group = [msg]
        if isinstance(msg, AIMessage) and (msg.tool_calls or msg.invalid_tool_calls):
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
    # 小窗口模型(本机 export 32K)按窗口的 1/4 截断保留段,否则保留段比整个窗口还大
    # (split_history 会把全部历史都当成保留段,压缩永远「没有可压缩的内容」)
    keep_tokens = min(keep_tokens, max(1_000, int(config.context_window() * KEEP_RECENT_WINDOW_RATIO)))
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
        if extra > min(KEEP_RECENT_TURN_EXTRA_TOKENS, keep_tokens):
            keep_from = boundary
            break
    if keep_from == 0:
        keep_from = boundary
    cut = sum(len(group) for group in groups[:keep_from])
    return messages[:cut], messages[cut:]

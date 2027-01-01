"""上下文压缩:判断是否该压、调模型把旧消息压成摘要、把历史换成摘要 + 最近原文。

摘要提示词也放在这个文件里(纯文本常量),免得代码被长文本淹没。
"""

import json
import time
from typing import Any, Mapping

from langchain.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.runnables import RunnableConfig
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import interrupt

from graphcode import config
from graphcode.agent.history import ensure_tool_results, split_history
from graphcode.agent.llm import build_system_prompt, record_usage, summary_model
from graphcode.agent.usage import context_usage
from graphcode.common.runtime import is_cancelled, set_loaded_tool_groups
from graphcode.common.text import image_blocks, message_text, middle_truncate
from graphcode.settings import (
    AUTO_COMPACT_RATIO,
    CACHE_WARM_RATIO,
    KEEP_RECENT_MANUAL_MESSAGES,
    KEEP_RECENT_MANUAL_TOKENS,
    KEEP_RECENT_MESSAGES,
    KEEP_RECENT_TOKENS,
    SUMMARY_INPUT_MAX_CHARS,
    SUMMARY_MSG_MAX_CHARS,
)

# ---------------------------------------------------------------- 摘要提示词
SUMMARY_PROMPT = """You are compacting the context of a long coding-agent session.

The messages below will be REPLACED by the summary you write. After compaction you will
only have this summary and the most recent messages, so the summary must carry everything
needed to continue the work without the original messages. Be specific: exact file paths,
command lines, symbol names, error messages, and decisions with their reasons. Do not
invent anything that is not in the conversation.

Write the summary in the same language the user writes in. Use exactly these sections:

## SESSION INTENT
What the user is trying to accomplish overall, plus any constraints or preferences stated.

## DECISIONS & FINDINGS
Choices made and why; root causes found; approaches rejected and why.

## FILES & ARTIFACTS
Files read/written/edited and what was done to each; commands run and their key output.

## CURRENT STATE
Where things stand right now: what works, what is broken, what was in progress.

## NEXT STEPS
Concrete remaining steps to finish the task.

Output only the summary, with no preamble or closing remarks."""

# 已有摘要时的合并要求(增量压缩:旧摘要的信息要保留)
MERGE_NOTE = (
    "## Earlier summary (history already compacted before this)\n\n"
    "{summary}\n\n"
    "Write one updated summary that covers BOTH the earlier summary above and\n"
    "the new messages below. The earlier summary is the only record of that part\n"
    "of the session, so carry over every still-relevant detail from it — file\n"
    "paths, decisions, commands, findings — instead of shortening or dropping it.\n"
    "Only remove something when the new messages clearly make it obsolete."
)

# 用户指定压缩重点时的追加要求
FOCUS_NOTE = (
    "## Focus requested by the user\n\n"
    "{focus}\n\n"
    "Pay particular attention to this when writing the summary (but do not drop\n"
    "other important facts just because they are not in the focus)."
)

# 「分叉摘要」末尾那条指令(前面的消息原样复用主请求的前缀,只在这里追加一段)
FORK_NOTE = (
    "## Task: compact the conversation above\n\n"
    "The messages above are the history that will be REPLACED by the summary you write.\n"
    "After compaction only this summary and the most recent messages remain, so it must\n"
    "carry everything needed to continue the work without the original messages.\n\n"
    "Reply with the summary text only. Do not call any tool, do not ask questions,\n"
    "and do not add a preamble or closing remarks."
)


# ---------------------------------------------------------------- 调模型写摘要
def render_for_summary(messages: list[AnyMessage]) -> str:
    """把要压缩的消息渲染成给摘要模型看的文本(每条按 SUMMARY_MSG_MAX_CHARS 截断)"""
    chunks: list[str] = []
    for msg in messages:
        text = message_text(msg.content)
        images = len(image_blocks(msg.content))
        if images:
            # 图片本身进不了摘要文本,留个占位让摘要知道这里有过图
            note = f"[{images} 张图片]"
            text = f"{text} {note}".strip() if text else note
        if isinstance(msg, HumanMessage):
            role = "User"
        elif isinstance(msg, AIMessage):
            role = "Assistant"
            if msg.tool_calls:
                calls = "\n".join(
                    f"- {call['name']}({json.dumps(call['args'], ensure_ascii=False)})"
                    for call in msg.tool_calls
                )
                text = f"{text}\n[tool calls]\n{calls}" if text else f"[tool calls]\n{calls}"
        elif isinstance(msg, ToolMessage):
            role = f"Tool result ({msg.name or 'tool'})"
        else:
            role = "Message"
        body = middle_truncate(text.strip(), SUMMARY_MSG_MAX_CHARS) or "(empty)"
        chunks.append(f"### {role}\n{body}")
    return middle_truncate("\n\n".join(chunks), SUMMARY_INPUT_MAX_CHARS)


def render_history(messages: list[AnyMessage], summary: str) -> str:
    """把被压缩掉的消息渲染成 markdown 段落(写进 conversation_history.md)。

    和 `render_for_summary` 的区别:**这里不截断** —— 落盘就是让人/模型以后能翻回原文,
    再截一遍就白存了(工具参数与结果在落盘前已经被前面那两层缩过一次,体积可控)。
    """
    parts: list[str] = []
    for msg in messages:
        text = message_text(msg.content)
        images = len(image_blocks(msg.content))
        if images:
            note = f"[{images} 张图片]"
            text = f"{text} {note}".strip() if text else note
        if isinstance(msg, HumanMessage):
            role = "User"
        elif isinstance(msg, AIMessage):
            role = "Assistant"
            if msg.tool_calls:
                calls = "\n".join(
                    f"- {call['name']}({json.dumps(call['args'], ensure_ascii=False)})"
                    for call in msg.tool_calls
                )
                text = f"{text}\n[tool calls]\n{calls}" if text else f"[tool calls]\n{calls}"
        elif isinstance(msg, ToolMessage):
            role = f"Tool result ({msg.name or 'tool'})"
        else:
            role = "Message"
        parts.append(f"### {role}\n{text.strip() or '(empty)'}")
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    header = f"## Compacted at {stamp} — {len(messages)} messages"
    if summary:
        header += " (merged into the summary; the previous summary is kept below)"
    return f"{header}\n\n" + "\n\n".join(parts) + "\n\n"


def _offload_history(messages: list[AnyMessage], summary: str) -> str:
    """把这次被压缩掉的消息追加到会话的历史文件,返回路径。失败返回空串(不影响压缩)。"""
    try:
        from graphcode.common import artifacts
        from graphcode.jobs import current_session

        return artifacts.append_history(
            current_session(), render_history(messages, summary)
        )
    except Exception:
        return ""


def summarize(
    messages: list[AnyMessage],
    existing_summary: str,
    focus: str,
    *,
    fork: bool = False,
    config: RunnableConfig | None = None,
    history_path: str = "",
) -> str:
    """调用模型把旧消息压成摘要;已有的摘要会被合并进来(增量压缩)。

    fork=True 走「分叉摘要」:请求 = 主请求的前缀(system + 这些原始消息) + 末尾一条
    摘要指令。DeepSeek 的硬盘缓存按前缀匹配(从第 0 个 token 起完全相同才算命中),
    这样整段历史直接吃上一轮写进缓存的前缀,按「命中价」计费(0.02 元/M,是未命中价
    1 元/M 的 1/50),而不是像独立提示词那样 100% 未命中重读一遍。
    实测(真实接口):同样的消息不绑 tools 命中率直接 0%,绑上 tools + 换 max_tokens
    仍命中 95.8%;分叉请求(前缀原样 + 末尾追加一条)命中 95.5%,未命中的只有那条指令。

    fork=False 退回原来的「截断渲染」:换了 system 提示词,前缀完全不同,一定 100%
    未命中 —— 但缓存本来就冷的时候(比如隔天回来手动压缩),它送的 token 少得多
    (SUMMARY_INPUT_MAX_CHARS 截断),更划算。

    history_path 是**上一次**压缩留下的历史文件路径 —— 主请求的 system 提示词里就带着它,
    分叉摘要要复用同一前缀,所以这里必须传同一个值。
    """
    prompt: list[AnyMessage]
    if fork:
        # 系统提示词必须与主请求一致(哪怕内容换成摘要专用的就会从第 0 个 token 起对不上),
        # 所以摘要的格式要求(SUMMARY_PROMPT)挪到末尾那条指令里
        prompt = [
            SystemMessage(content=build_system_prompt(existing_summary, history_path))
        ]
        prompt += ensure_tool_results(messages)
        prompt.append(HumanMessage(content="\n\n".join(filter(None, [
            SUMMARY_PROMPT,
            _notes(existing_summary, focus),
            FORK_NOTE,
        ]))))
    else:
        prompt = [
            SystemMessage(content=SUMMARY_PROMPT),
            HumanMessage(content="\n\n".join(filter(None, [
                _notes(existing_summary, focus),
                "## Messages to summarize\n\n" + render_for_summary(messages),
            ]))),
        ]

    # 摘要是一次较长的模型调用:自己消费流式 chunk 以便随时响应停止
    from graphcode.agent.retry import stream_with_retry

    stream = stream_with_retry(lambda: summary_model().stream(prompt))
    full: Any = None
    try:
        for chunk in stream:
            full = chunk if full is None else full + chunk
            if is_cancelled():
                interrupt({"reason": "stopped by user", "node": "compact_node"})
    finally:
        close = getattr(stream, "close", None)
        if close:
            close()
    if is_cancelled():
        interrupt({"reason": "stopped by user", "node": "compact_node"})
    # 摘要本身也是一次模型调用,同样算进「本会话用量」(分叉摘要的那次大多是缓存命中)
    record_usage(config, getattr(full, "usage_metadata", None) if full is not None else None)
    return message_text(full.content if full is not None else "").strip()


def _notes(existing_summary: str, focus: str) -> str:
    """摘要要求里与具体消息无关的部分(旧摘要合并 + 用户指定重点)"""
    parts: list[str] = []
    if existing_summary:
        parts.append(MERGE_NOTE.format(summary=existing_summary))
    if focus:
        parts.append(FOCUS_NOTE.format(focus=focus))
    return "\n\n".join(parts)


def cache_hit_ratio(messages: list[AnyMessage]) -> float:
    """最近一次模型调用的缓存命中率(没有 usage 记录时为 0)。

    用它判断「前缀还热不热」:命中率高说明上一轮刚把前缀写进 DeepSeek 的硬盘缓存,
    分叉摘要能复用;命中率低(新会话 / 很久没动过)就别分叉了,走截断渲染更省。
    """
    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and msg.usage_metadata:
            usage = msg.usage_metadata
            total = int(usage.get("input_tokens", 0))
            if total <= 0:
                return 0.0
            details = usage.get("input_token_details") or {}
            hit = int(details.get("cache_read") or 0)
            return hit / total
    return 0.0


# ---------------------------------------------------------------- 压缩节点
def needs_compaction(state: Mapping[str, Any]) -> bool:
    """是否需要压缩:手动请求一定有;自动压缩要求有可压缩的历史且用量超过阈值"""
    if state.get("compact_request") is not None:
        return True
    messages = state["messages"]
    to_summarize, _ = split_history(messages)
    if not to_summarize:
        return False
    usage = context_usage(messages, state.get("summary") or "", state.get("compaction"))
    # 窗口按当前 provider/模型来(本地 128K 的模型用 1M 的阈值就等于不压缩了)
    return usage["tokens"] >= config.context_window() * AUTO_COMPACT_RATIO


def compact_node(state: dict, config: RunnableConfig | None = None) -> dict:
    """压缩历史:旧消息交给模型生成摘要,只保留最近若干条原文。

    - 自动压缩:用量达到 AUTO_COMPACT_RATIO 时由路由进入,压缩完继续本轮(llm_call)
    - 手动压缩:compact_request 来自 /api/compact(可带 focus),压缩完直接结束
    """
    if is_cancelled():
        interrupt({"reason": "stopped by user", "node": "compact_node"})

    # 压缩可能与主模型分属不同节点/恢复路径,必须沿用同一组工具 schema。
    set_loaded_tool_groups(tuple(state.get("tool_groups") or ()))
    request = state.get("compact_request")
    manual = request is not None
    focus = str((request or {}).get("focus") or "").strip()
    messages = state["messages"]
    summary = state.get("summary") or ""
    before = context_usage(messages, summary, state.get("compaction"))

    to_summarize, kept = split_history(
        messages,
        keep_messages=KEEP_RECENT_MANUAL_MESSAGES if manual else KEEP_RECENT_MESSAGES,
        keep_tokens=KEEP_RECENT_MANUAL_TOKENS if manual else KEEP_RECENT_TOKENS,
    )
    if not to_summarize:
        # 历史还太短,全部都在保留窗口里:不改消息,只记一笔供 UI 提示
        return {
            "compact_request": None,
            "compaction": {
                **(state.get("compaction") or {}),
                "manual": manual,
                "skipped": True,
                "at": time.time(),
            },
            "task_list": state.get("task_list") or {"items": [], "done": 0, "total": 0},
        }

    # 上一轮压缩留下的历史文件路径(主请求的 system 提示词里就带着它,分叉摘要要复用同一前缀)
    prev_history = str((state.get("compaction") or {}).get("history_path") or "")

    # 前缀还热就走分叉摘要(复用 DeepSeek 的硬盘缓存),否则退回截断渲染
    fork = cache_hit_ratio(messages) >= CACHE_WARM_RATIO
    new_summary = summarize(
        to_summarize, summary, focus, fork=fork, config=config, history_path=prev_history
    )
    if not new_summary and fork:
        # 分叉那条路模型有时会去调工具、不写正文:退回截断渲染再要一次
        new_summary = summarize(
            to_summarize, summary, focus, fork=False, config=config, history_path=prev_history
        )
    if not new_summary:
        raise RuntimeError("摘要生成失败:模型返回空内容")

    # 被摘要替换掉的原文追加落盘:压缩原本是**彻底丢弃**(界面流水还在,但模型看不到),
    # 有了这个文件,模型想找回被压掉的细节可以用 read/grep 翻。必须在 summarize **之后**写:
    # 分叉摘要要求请求前缀与主请求一致,若提前写出来,system 提示词里就会多一段路径说明,
    # 前缀对不上、缓存白费。
    # 落盘失败会返回空串:这时保留上一次的路径,否则 system 提示词里那条「原文在
    # 这个文件」的指路就没了,之前压掉的细节彻底失联。
    history_path = _offload_history(to_summarize, summary) or prev_history

    after = context_usage(
        kept, new_summary, {"messages_after": len(kept), "history_path": history_path}
    )
    compaction = {
        "manual": manual,
        "skipped": False,
        "summarized": len(to_summarize),
        "kept": len(kept),
        "tokens_before": before["tokens"],
        "tokens_after": after["tokens"],
        "messages_after": len(kept),  # 压缩后保留的消息数:更早的 usage 锚点作废
        "focus": focus,
        "history_path": history_path,
        "at": time.time(),
    }
    return {
        "messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *kept],
        "summary": new_summary,
        "compact_request": None,
        "compaction": compaction,
        # 清单是独立状态快照,不随被压缩的消息一起删除。
        "task_list": state.get("task_list") or {"items": [], "done": 0, "total": 0},
    }

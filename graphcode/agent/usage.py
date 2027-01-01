"""上下文占用计量:给界面展示、也给自动压缩判断用。"""

import json

from langchain.messages import AIMessage, AnyMessage

from graphcode import config
from graphcode.agent.llm import build_system_prompt
from graphcode.agent.tools import active_tools
from graphcode.common.text import estimate_message_tokens, estimate_text_tokens
from graphcode.settings import AUTO_COMPACT_RATIO

# 按工具名组合缓存:工具集不再是常量了 —— 开了 DeepSeek Search 才有 web_search / web_fetch
# (没开时 schema 少那两条,估算也该少算它们)
_TOOL_SCHEMA_TOKENS: dict[tuple[tuple[str, int], ...], int] = {}


def tool_schema_tokens() -> int:
    """工具 schema 固定占用的 token(每次请求都会带上,算进上下文占用)"""
    # 带上描述长度:code_mode 开关联网时同名但描述不同。
    names = tuple((each.name, len(each.description)) for each in active_tools())
    if names not in _TOOL_SCHEMA_TOKENS:
        from langchain_core.utils.function_calling import convert_to_openai_tool

        schemas = [convert_to_openai_tool(each) for each in active_tools()]
        _TOOL_SCHEMA_TOKENS[names] = estimate_text_tokens(
            json.dumps(schemas, ensure_ascii=False)
        )
    return _TOOL_SCHEMA_TOKENS[names]


def context_usage(
    messages: list[AnyMessage], summary: str = "", compaction: dict | None = None
) -> dict:
    """当前上下文的 token 占用,用于展示与自动压缩判断。

    最近一次模型调用返回的 usage 是最准的锚点:input_tokens 就是当时的完整提示词
    (system + 工具 schema + 摘要 + 历史),加上它自己的输出就是调用后的上下文,
    再补上之后新增消息(工具结果等)的估算即可。拿不到锚点(如刚压缩完)时退回纯估算。
    """
    compaction = compaction or {}
    # 压缩只看 messages_after 之后的消息,更早的锚点已经不对应当前的上下文了
    min_anchor = int(compaction.get("messages_after") or 0)
    anchor: AIMessage | None = None
    anchor_idx = -1
    for i in range(len(messages) - 1, -1, -1):
        if i < min_anchor:
            break
        msg = messages[i]
        if isinstance(msg, AIMessage) and msg.usage_metadata:
            anchor, anchor_idx = msg, i
            break

    if anchor is not None:
        usage = anchor.usage_metadata or {}
        input_tokens = int(usage.get("input_tokens", 0))
        output_tokens = int(usage.get("output_tokens", 0))
        details = usage.get("input_token_details") or {}
        cache_read = int(details.get("cache_read") or 0)
        tokens = input_tokens + output_tokens
        for msg in messages[anchor_idx + 1 :]:
            tokens += estimate_message_tokens(msg)
        exact = True
    else:
        tokens = (
            estimate_text_tokens(
                build_system_prompt(summary, str(compaction.get("history_path") or ""))
            )
            + tool_schema_tokens()
        )
        tokens += sum(estimate_message_tokens(msg) for msg in messages)
        input_tokens = tokens
        output_tokens = 0
        cache_read = 0
        exact = False

    # 窗口大小按「本会话绑定的 provider + 选中的模型」来(见 config.context_window);
    # 不能写死 1M —— 换 provider 窗口就跟着换,自动压缩阈值同理
    window = config.context_window()
    return {
        "tokens": tokens,
        "window": window,
        "percent": round(tokens / window * 100, 1),
        "auto_compact_percent": round(AUTO_COMPACT_RATIO * 100, 1),
        "messages": len(messages),
        "has_summary": bool(summary),
        "exact": exact,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read": cache_read,
    }

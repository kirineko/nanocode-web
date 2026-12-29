"""模型客户端、系统提示词与 llm_call 节点。"""

import threading
from typing import Any, cast

from langchain.chat_models import init_chat_model
from langchain.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.messages import AIMessageChunk
from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from graphcode import config, storage
from graphcode.agent.history import ensure_tool_results
from graphcode.agent.tools import tools
from graphcode.common.runtime import current_reasoning_effort, is_cancelled, workspace
from graphcode.settings import (
    BASH_TIMEOUT,
    DEFAULT_REASONING_EFFORT,
    MODEL,
    REASONING_EFFORTS,
    SUMMARY_MAX_TOKENS,
)

# 模型客户端按「当前生效的 API Key」延迟构造并缓存:key 来自 config.effective_api_key()
# (网页端配置面板保存的值优先,其次环境变量 DEEPSEEK_API_KEY)。这样在网页端换 key
# 立刻生效,不用重启服务;同一个 key 仍然复用同一个客户端实例。
_models: dict[tuple[str, str, int | None], Any] = {}
_models_lock = threading.Lock()


def chat_model(max_tokens: int | None = None):
    """按当前生效的 API Key 取聊天模型(同 key/base 复用缓存)"""
    key = config.effective_api_key()
    if not key:
        raise RuntimeError(
            "未配置 DeepSeek API Key:请在左侧「配置」面板填写,"
            f"或设置环境变量 {config.ENV_KEY}"
        )
    cache_key = (key, config.api_base(), max_tokens)
    with _models_lock:
        cached = _models.get(cache_key)
        if cached is None:
            kwargs: dict[str, Any] = {
                "api_key": key,
                "api_base": f"{config.api_base()}/v1",
            }
            if max_tokens is not None:
                kwargs["max_tokens"] = max_tokens
            cached = init_chat_model(MODEL, **kwargs)
            # key 变了以后旧实例不会被命中,这里顺手清掉,免得缓存无限增长
            for stale in [k for k in _models if k[0] != key]:
                _models.pop(stale, None)
            _models[cache_key] = cached
        return cached


def model_with_tools():
    """当前生效 key 对应的、已绑定工具集的模型(每次运行取一次,换 key 即可生效)"""
    return chat_model().bind_tools(tools)


def model_for_effort(effort: str):
    """按思考强度取要用的模型。

    默认强度直接用 model_with_tools(不传 reasoning_effort 就是 DeepSeek 的默认行为,
    和显式传 high 等价);其余强度临时绑定 reasoning_effort 参数。
    """
    bound = model_with_tools()
    if effort in REASONING_EFFORTS and effort != DEFAULT_REASONING_EFFORT:
        return bound.bind(reasoning_effort=effort)
    return bound


def summary_model():
    """摘要用的模型(独立 max_tokens;同样跟随当前生效的 API Key)"""
    return chat_model(max_tokens=SUMMARY_MAX_TOKENS)


def prune_own_checkpoints(run_config: RunnableConfig | None) -> None:
    """顺手清掉本会话较早的 checkpoint(每步都存整份状态,一轮 200 步能写出几百 MB)。

    放在 llm_call 里做:一轮里每一步都会经过这里,所以运行中途也不会堆起来。
    只保留最近若干个,当前正在用的那个是最新的,不会被删掉。
    """
    try:
        thread_id = ((run_config or {}).get("configurable") or {}).get("thread_id")
        if thread_id:
            storage.prune_checkpoints(str(thread_id))
    except Exception:
        pass  # 清理只是省空间,失败不影响对话


def llm_call(state: dict, config: RunnableConfig | None = None):
    """LLM decides whether to call a tool or not"""

    last = state["messages"][-1]
    llm_calls = 1 if isinstance(last, HumanMessage) else state.get("llm_calls", 0) + 1
    prune_own_checkpoints(config)

    # 已请求暂停:在此 interrupt,当前节点不产生结果;resume 时从这里重新调用模型
    if is_cancelled():
        interrupt({"reason": "stopped by user", "node": "llm_call"})

    prompt = [
        SystemMessage(content=build_system_prompt(state.get("summary") or ""))
    ] + ensure_tool_results(state["messages"])

    # 自己消费流式 chunk:每个 chunk 之间检查停止信号,用户暂停时立即关闭流并 interrupt,
    # 不会继续跑完整个模型输出;累积出的消息保留流式 chunk 的 id,避免重复发送 token。
    # 思考强度按本次运行设置取(默认不传 reasoning_effort,即 DeepSeek 的默认 high)。
    stream = model_for_effort(current_reasoning_effort()).stream(prompt)
    full: Any = None
    try:
        for chunk in stream:
            full = chunk if full is None else full + chunk
            if is_cancelled():
                interrupt({"reason": "stopped by user", "node": "llm_call"})
    finally:
        close = getattr(stream, "close", None)
        if close:
            close()

    if is_cancelled():
        interrupt({"reason": "stopped by user", "node": "llm_call"})

    if full is None:
        response = AIMessage(content="")
    else:
        acc = cast(AIMessageChunk, full)
        response = AIMessage(
            content=acc.content,
            tool_calls=acc.tool_calls,
            invalid_tool_calls=acc.invalid_tool_calls,
            id=acc.id,
            additional_kwargs=acc.additional_kwargs,
            response_metadata=acc.response_metadata,
            # usage 必须带上:上下文占用用它作锚点(真实的提示词 token 数)
            usage_metadata=acc.usage_metadata,
        )

    return {"messages": [response], "llm_calls": llm_calls}


def build_system_prompt(summary: str = "") -> str:
    """系统提示词。有压缩摘要时附在末尾,让模型拿到被压缩掉的历史要点。"""
    prompt = (
        "You are a coding agent. You help the user read, write and refactor code.\n"
        f"Working directory: {workspace()}\n"
        "Prefer read/grep/glob to understand code before editing.\n"
        "Use edit for precise changes; verify with bash (e.g. run tests) when useful.\n"
        "Use web_search for up-to-date or external information (library docs, releases, error\n"
        "messages, API references) and web_fetch to read a specific page in full. Cite the\n"
        "URLs you used. Do not use web tools when local files already answer the question.\n"
        "For long-running processes (dev servers, watchers: npm run dev, vite, uvicorn, ...)\n"
        "use job_start instead of bash — bash waits for the command and times out after\n"
        f"{BASH_TIMEOUT}s. Manage them with job_list / job_logs / job_stop."
    )
    if summary:
        prompt += (
            "\n\n## Summary of earlier conversation\n"
            "The messages below are the recent part of the session. Earlier history was\n"
            "compacted into this summary — treat it as established context:\n\n"
            f"{summary}"
        )
    return prompt

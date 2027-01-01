"""联网工具:web_search(搜索) 与 web_fetch(抓取单页),打的是**搜索服务**的工具 API。

「搜索服务」是独立于模型服务的一份配置(见 config.json 的 search 段、providers.py 的
SearchProvider):现在只有 DeepSeek(它的 `/v1/tools/search`、`/v1/tools/fetch`),
所以聊天模型就算切到本机 omlx,联网工具照样能用 —— 只要搜索那边有 key。

请求放在后台线程里执行,主线程轮询停止信号,这样用户点停止时能立刻返回,不用等整次
HTTP 请求超时;408/429/5xx 按文档建议退避重试(接口只读,重试安全)。
"""

import json
import re
import threading
from typing import Any

import httpx
from langchain.tools import tool

from graphcode import config
from graphcode.common.runtime import is_cancelled, wait_for_cancel
from graphcode.common.text import truncate_output
from graphcode.settings import (
    CANCELLED_TOOL_RESULT,
    RETRYABLE_HTTP_STATUS,
    USER_AGENT,
    WEB_RETRIES,
    WEB_RETRY_BACKOFF,
    WEB_TIMEOUT,
)


# ---------------------------------------------------------------- 工具 API 调用
def api_error_message(text: str) -> str:
    """从 OpenAI 兼容的错误响应里提取可读消息;不是 JSON 时退回原始文本。"""
    try:
        data = json.loads(text)
    except ValueError:
        return text.strip()[:500] or "(empty response)"
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        message = str(error.get("message") or "").strip()
        code = str(error.get("code") or error.get("type") or "").strip()
        if message and code and code not in message:
            return f"{message} ({code})"
        return message or code or text.strip()[:500]
    return text.strip()[:500] or "(empty response)"


def tool_api_post(
    path: str, payload: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    """POST 到搜索服务的工具 API,返回 (解析后的 JSON, 错误字符串)。

    key / 地址取自**搜索服务**(config.search_api_key / search_base_url)—— 就是 DeepSeek
    那家的凭据(保存的 > DEEPSEEK_API_KEY),跟当前聊天模型用哪家无关。

    这两个工具平时只在「开了联网」时才绑给模型(见 agent/tools/__init__.py 的
    active_tools),这里是兜底:老会话里还留着 web_search 的调用、或模型自己硬编一个
    工具名时,给个说得清的结果,别去发一次注定失败的请求。
    """
    api_key = config.search_api_key()
    if not api_key:
        return None, (
            "error: web tools need a DeepSeek API key. Add one under「配置」→ DeepSeek"
            " (the search reuses the same key)."
        )
    if not config.search_enabled():
        return None, (
            "error: web tools are off — DeepSeek Search is disabled."
            " Turn it on under「配置」→「搜索」."
        )
    url = f"{config.search_base_url()}{path}"
    # 出站请求统一带 User-Agent(见 settings.USER_AGENT);不写就是 python-httpx/…
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }

    def run(result: list[httpx.Response | Exception]) -> None:
        try:
            result.append(httpx.post(url, headers=headers, json=payload, timeout=WEB_TIMEOUT))
        except Exception as err:
            result.append(err)

    for attempt in range(WEB_RETRIES + 1):
        if is_cancelled():
            return None, CANCELLED_TOOL_RESULT

        result: list[httpx.Response | Exception] = []
        # 后台线程 + 轮询:请求进行中也能响应停止;放弃时线程随进程/超时自行收尾(daemon)
        worker = threading.Thread(target=run, args=(result,), daemon=True)
        worker.start()
        while worker.is_alive():
            if is_cancelled():
                return None, CANCELLED_TOOL_RESULT
            worker.join(timeout=0.05)

        response = result[0]
        if isinstance(response, Exception):
            return None, f"error: request failed: {response}"
        status, text = response.status_code, response.text
        if status == 200:
            try:
                data = json.loads(text)
            except ValueError as err:
                return None, f"error: invalid JSON response: {err}"
            if not isinstance(data, dict):
                return None, "error: expected a JSON object"
            return data, None

        message = api_error_message(text)
        if status in RETRYABLE_HTTP_STATUS and attempt < WEB_RETRIES:
            if wait_for_cancel(WEB_RETRY_BACKOFF * (2**attempt)):
                return None, CANCELLED_TOOL_RESULT
            continue
        if status == 402:
            return None, f"error: HTTP 402 余额不足: {message}"
        return None, f"error: HTTP {status}: {message}"

    return None, "error: request failed after retries"


# ---------------------------------------------------------------- 工具
@tool
def web_search(
    query: str,
    count: int = 10,
    need_content: bool = False,
    ori_question: str = "",
) -> str:
    """Search the web and return ranked results (title, url, site, date, snippet, summary).

    Supports search operators written directly in `query`, e.g.
    `site:github.com`, `-site:example.com`, `lang:zh`, `after:2025-01-01`,
    `before:2026-06-01`, `"exact phrase"`, `-excluded term`.

    Args:
        query: Search query, 1-10000 chars, supports the operators listed above
        count: Number of results to return, 1-50
        need_content: Include the full page text of each result (much larger output)
        ori_question: The user's original question, helps the engine infer intent (optional)
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    count = max(1, min(50, count))
    payload: dict[str, Any] = {
        "type": "text",
        "query": query,
        "count": count,
        "need_content": bool(need_content),
    }
    if ori_question:
        payload["ori_question"] = ori_question

    data, error = tool_api_post("/v1/tools/search", payload)
    if error is not None or data is None:
        return error or "error: empty response"
    results = data.get("results", [])
    if not isinstance(results, list) or not all(isinstance(item, dict) for item in results):
        return "error: invalid search results"
    if not results:
        return f"no results for {query!r}"

    lines: list[str] = []
    for index, item in enumerate(results, 1):
        lines.append(f"{index}. {item.get('title') or '(untitled)'}")
        lines.append(f"   {item.get('url') or ''}")
        meta = _item_meta(item)
        if meta:
            lines.append("   " + " | ".join(meta))
        if item.get("snippet"):
            lines.append(f"   snippet: {item['snippet']}")
        if item.get("summary"):
            lines.append(f"   summary: {item['summary']}")
        if need_content and item.get("content"):
            lines.append(f"   content: {item['content']}")
    return truncate_output("\n".join(lines), "web_search")


def _item_meta(item: dict) -> list[str]:
    """一条搜索结果的附加信息行(site / date / authority / score)。"""
    meta: list[str] = []
    if item.get("site_name"):
        meta.append(f"site: {item['site_name']}")
    if item.get("date"):
        meta.append(f"date: {item['date']}")
    authority = item.get("authority")
    if isinstance(authority, int) and authority >= 0:
        meta.append(f"authority: {authority}")
    if item.get("rerank_score") is not None:
        try:
            meta.append(f"score: {float(item['rerank_score']):.2f}")
        except (TypeError, ValueError, OverflowError):
            pass  # 排名分数只是附注,不能让一个坏值吞掉整页搜索结果
    return meta


@tool
def web_fetch(url: str) -> str:
    """Fetch a single web page and return its title and main content as Markdown.

    Args:
        url: HTTP/HTTPS URL to fetch (max 8192 chars, must not contain credentials)
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    url = url.strip()
    if not re.match(r"^https?://", url, re.IGNORECASE):
        return f"error: url must be an HTTP/HTTPS URL: {url}"

    data, error = tool_api_post("/v1/tools/fetch", {"url": url})
    if error is not None or data is None:
        return error or "error: empty response"
    content = data.get("content") or ""
    title = data.get("title") or ""
    if not isinstance(content, str) or not isinstance(title, str):
        return "error: invalid page content"
    content = content.strip()
    if not content:
        return f"error: no content could be extracted from {url}"
    title = title.strip()
    header = f"# {title}\n{url}" if title else url
    return truncate_output(f"{header}\n\n{content}", "web_fetch")

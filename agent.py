import contextvars
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal, Mapping, TypedDict, cast

import httpx

from langchain.chat_models import init_chat_model
from langchain_core.runnables import RunnableConfig
from langchain.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langchain.tools import tool
from langchain_core.messages import AIMessageChunk
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import REMOVE_ALL_MESSAGES, add_messages
from langgraph.types import Command, interrupt

import config
import jobs
import storage
from storage import checkpointer

MODEL = "deepseek-flash"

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

# 思考强度(DeepSeek reasoning_effort):none 关闭思考,low/high/max 打开思考并控制力度
REASONING_EFFORTS = ("none", "low", "high", "max")
DEFAULT_REASONING_EFFORT = "high"  # 与 DeepSeek 的默认一致

# 全局约束
DEFAULT_CWD = os.getcwd()  # 默认工作区:进程启动目录;web 端可按会话指定别的目录
MAX_OUTPUT = 30_000  # 工具输出最大字符数，防止撑爆上下文
BASH_TIMEOUT = 30  # bash 命令超时（秒）
IGNORE_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build"}

# 上下文管理:窗口大小、自动压缩阈值、压缩策略
CONTEXT_WINDOW = 1_000_000  # deepseek-flash 上下文窗口(官方文档 1M tokens)
AUTO_COMPACT_RATIO = 0.4  # 上下文用到窗口的 40%(400K)时自动压缩历史
KEEP_RECENT_MESSAGES = 10  # 自动压缩后原样保留的最近消息条数(按完整分组切,不会切断工具配对)
KEEP_RECENT_TOKENS = 150_000  # 自动压缩后原样保留的近期上下文 token 下限(约窗口的 15%)
KEEP_RECENT_MANUAL_MESSAGES = 4  # 手动压缩保留得更少,否则刚聊几轮时点压缩等于没压
KEEP_RECENT_MANUAL_TOKENS = 0  # 手动压缩不看 token 下限:用户点了压缩就压,能压多少压多少
SUMMARY_MAX_TOKENS = 4000  # 摘要本身的最大输出
SUMMARY_MSG_MAX_CHARS = 8_000  # 送进摘要的单条消息最大字符数(头尾保留)
SUMMARY_INPUT_MAX_CHARS = 240_000  # 送进摘要的消息总字符上限

# 联网工具(DeepSeek 工具 API):搜索与抓取都是只读接口,与模型共用同一个 API Key
WEB_TIMEOUT = 60  # 单次请求超时(秒)
WEB_RETRIES = 2  # 408/429/5xx 的重试次数,按文档建议退避后重试
WEB_RETRY_BACKOFF = 1.5  # 重试退避基数(秒),第 n 次重试等 WEB_RETRY_BACKOFF * 2**n

# 当前 worker 的停止信号。ContextVar 按线程隔离,web 端每次运行设置,
# 工具执行期间轮询它,从而实现真正的取消;CLI 不设置(始终为 None)。
_stop_event: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "graphcode_stop_event", default=None
)
CANCELLED_TOOL_RESULT = "error: cancelled by user"

# 人工审计:这些工具会修改文件或执行任意命令,可以要求用户在前端批准后才执行。
# (只读工具 read/grep/glob/web_search/web_fetch 不审批,避免打扰)
APPROVAL_TOOLS = {"bash", "write", "edit", "job_start"}
REJECTED_TOOL_RESULT = "error: tool call rejected by user (未通过人工审批)"


class ApprovalSwitch:
    """人工审批开关。

    作为 ContextVar 的值按 worker 线程共享,而且是个可变对象——所以运行中途翻转
    也会立即生效(下一次工具调用走新策略),即「本轮生效」。
    """

    def __init__(self, enabled: bool = True):
        self.enabled = enabled

    def __repr__(self) -> str:  # 便于调试/日志
        return f"ApprovalSwitch(enabled={self.enabled})"


# None = 没有显式设置开关(CLI 场景),此时默认需要审批
_approval_switch: contextvars.ContextVar[ApprovalSwitch | None] = (
    contextvars.ContextVar("graphcode_approval_switch", default=None)
)


def set_stop_event(event: threading.Event | None):
    return _stop_event.set(event)


def reset_stop_event(token) -> None:
    _stop_event.reset(token)


def is_cancelled() -> bool:
    event = _stop_event.get()
    return event is not None and event.is_set()


# 本次运行的思考强度,按 worker 线程隔离(CLI 不设置,用默认值)
_reasoning_effort: contextvars.ContextVar[str] = contextvars.ContextVar(
    "graphcode_reasoning_effort", default=DEFAULT_REASONING_EFFORT
)


def set_reasoning_effort(effort: str | None):
    """设置本次运行的思考强度;不认识的值按默认处理。"""
    value = effort if effort in REASONING_EFFORTS else DEFAULT_REASONING_EFFORT
    return _reasoning_effort.set(value)


def reset_reasoning_effort(token) -> None:
    _reasoning_effort.reset(token)


def current_reasoning_effort() -> str:
    return _reasoning_effort.get()


def set_approval_switch(switch: ApprovalSwitch | None):
    return _approval_switch.set(switch)


def reset_approval_switch(token) -> None:
    _approval_switch.reset(token)


def is_approval_required() -> bool:
    """当前运行是否需要对 bash/write/edit 做人工审批。"""
    switch = _approval_switch.get()
    # 没设置开关(命令行)时保持询问;web 端会显式设置开关对象
    return True if switch is None else switch.enabled


# 当前工作区:按 worker 线程隔离,web 端每次运行按会话设置;CLI 不设置,用默认工作区
_workspace: contextvars.ContextVar[str] = contextvars.ContextVar(
    "graphcode_workspace", default=""
)


def set_workspace(path: str | None):
    """设置本次运行的工作区(绝对路径);空值表示用默认工作区。"""
    return _workspace.set(path or "")


def reset_workspace(token) -> None:
    _workspace.reset(token)


def workspace() -> str:
    """当前工具/提示词使用的目录,没设置时回落到进程启动目录。"""
    return _workspace.get() or DEFAULT_CWD


def resolve_workspace(path: str | None) -> tuple[str, str]:
    """校验并规范化工作区路径,返回 (绝对路径, 错误信息)。

    空值表示"用默认工作区"(返回空串);路径不存在、不是目录时报错。
    """
    raw = (path or "").strip()
    if not raw:
        return "", ""
    try:
        resolved = Path(raw).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return "", f"工作区不存在: {raw}"
    if not resolved.is_dir():
        return "", f"不是目录: {raw}"
    return str(resolved), ""


def middle_truncate(text: str, limit: int) -> str:
    """截断到 limit 字符以内，保留头尾关键信息"""
    if len(text) <= limit:
        return text
    head = text[: limit // 2]
    tail = text[-(limit - limit // 2) :]
    return f"{head}\n... [truncated {len(text) - limit} chars] ...\n{tail}"


def truncate(text: str) -> str:
    """截断过长的输出，保留头尾"""
    return middle_truncate(text, MAX_OUTPUT)


def should_ignore(parts) -> bool:
    """路径各段中是否包含应忽略的目录"""
    return any(part in IGNORE_DIRS for part in parts)


def _rel(path: Path, root: str) -> str:
    """相对工作区的路径;路径在工作区之外(模型给了绝对路径)时原样返回。"""
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def message_text(content: Any) -> str:
    """提取消息 content 里的文本(LangChain content 可能是 str 或 content-block 列表)"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "") for block in content if isinstance(block, dict)
        )
    return ""


def image_blocks(content: Any) -> list[dict]:
    """取出 content 里的图片块(image_url / image 类型)。"""
    if not isinstance(content, list):
        return []
    return [
        block
        for block in content
        if isinstance(block, dict) and block.get("type") in ("image_url", "image")
    ]


def image_urls(content: Any) -> list[str]:
    """取出 content 里图片的 URL/data URL(发给模型的就是这个字符串)。"""
    urls: list[str] = []
    for block in image_blocks(content):
        if block.get("type") == "image_url":
            value = block.get("image_url")
            url = value.get("url") if isinstance(value, dict) else value
        else:  # {"type": "image", "url": ...}
            url = block.get("url")
        if isinstance(url, str) and url:
            urls.append(url)
    return urls


def user_content(text: str, images: list[str] | None = None) -> Any:
    """把用户文本 + 图片 data URL 组装成 HumanMessage 的 content。

    没有图片时仍然是纯字符串(历史里绝大多数消息都是这样);有图片时用
    OpenAI 兼容的 content-block 数组,DeepSeek 的图片输入就是这个格式。
    """
    urls = [url for url in (images or []) if url]
    if not urls:
        return text
    blocks: list[dict] = []
    if text:
        blocks.append({"type": "text", "text": text})
    for url in urls:
        blocks.append({"type": "image_url", "image_url": {"url": url}})
    return blocks


# 上下文计量:估算 token 数。实测 deepseek-flash 的分词比(每 1k 字符的 token 数):
# 中文 523、英文 156、代码 253、JSON 344、纯数字 454。这里按字符类别取偏保守(偏高)
# 的权重——宁可早一点触发压缩，也别贴着窗口上限才发现超了。
_CJK_RE = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]")
_DIGIT_RE = re.compile(r"[0-9]")
IMAGE_TOKEN_ESTIMATE = 1100  # 一张图片的粗略 token 估计(真实值由 API 的 usage 给出)


def estimate_text_tokens(text: str) -> int:
    """估算一段文本的 token 数(拿不到真实 usage 时的兜底)"""
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    digits = len(_DIGIT_RE.findall(text))
    other = max(len(text) - cjk - digits, 0)
    return int(cjk * 0.55 + digits * 0.45 + other * 0.28) + 1


def estimate_message_tokens(msg: AnyMessage) -> int:
    """估算单条消息占用的 token(含工具调用参数/工具结果/图片/角色开销)"""
    text = message_text(msg.content)
    if isinstance(msg, AIMessage) and msg.tool_calls:
        text += json.dumps(
            [{"name": call["name"], "args": call["args"]} for call in msg.tool_calls],
            ensure_ascii=False,
        )
    # 图片按每张一个粗略常数估(真实值以模型返回的 usage 为准,那才是锚点)
    images = len(image_blocks(msg.content))
    return estimate_text_tokens(text) + IMAGE_TOKEN_ESTIMATE * images + 4


# 1. 工具定义
def _terminate_process(proc: subprocess.Popen) -> None:
    """终止 bash 及其整个进程组(先 SIGTERM,超时再 SIGKILL)。

    实现与 jobs.terminate_process 共用一份,免得两处杀进程的逻辑走样。
    """
    jobs.terminate_process(proc, timeout=0.5)


@tool
def bash(cmd: str) -> str:
    """Run a shell command and return its combined stdout/stderr.

    Args:
        cmd: The shell command to execute
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    try:
        # start_new_session:让命令及子进程处于独立进程组,停止时可以整组杀掉
        proc = subprocess.Popen(
            cmd,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=workspace(),
            start_new_session=True,
        )
    except Exception as err:
        return f"error: {err}"

    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def drain(pipe, chunks: list[str]) -> None:
        try:
            data = pipe.read() if pipe is not None else ""
            if data:
                chunks.append(data)
        except Exception:
            pass

    out_thread = threading.Thread(target=drain, args=(proc.stdout, out_chunks), daemon=True)
    err_thread = threading.Thread(target=drain, args=(proc.stderr, err_chunks), daemon=True)
    out_thread.start()
    err_thread.start()

    deadline = time.monotonic() + BASH_TIMEOUT
    cancelled = False
    timed_out = False
    while proc.poll() is None:
        if is_cancelled():
            cancelled = True
            _terminate_process(proc)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            _terminate_process(proc)
            break
        time.sleep(0.05)

    out_thread.join(timeout=1.0)
    err_thread.join(timeout=1.0)
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass

    if cancelled:
        return CANCELLED_TOOL_RESULT
    if timed_out:
        return f"error: command timed out after {BASH_TIMEOUT}s"

    output = "".join(out_chunks) + "".join(err_chunks)
    if proc.returncode != 0:
        output = f"[exit code {proc.returncode}]\n{output}"
    return truncate(output.strip() or "(empty)")


@tool
def read(path: str, offset: int = 1, limit: int = 2000) -> str:
    """Read a text file and return line-numbered content.

    Args:
        path: File path relative to cwd
        offset: 1-based line number to start from
        limit: Maximum number of lines to return
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    try:
        file = Path(workspace(), path).expanduser()
        lines = file.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return f"error: file not found: {path}"
    except IsADirectoryError:
        return f"error: {path} is a directory"

    selected = lines[offset - 1 : offset - 1 + limit]
    if not selected:
        return "(empty)"
    numbered = [f"{offset + i}: {line}" for i, line in enumerate(selected)]
    if offset - 1 + limit < len(lines):
        numbered.append(f"... [{len(lines) - (offset - 1 + limit)} more lines]")
    return truncate("\n".join(numbered))


@tool
def write(path: str, content: str) -> str:
    """Write content to a file, creating parent directories and overwriting if it exists.

    Args:
        path: File path relative to cwd
        content: Full file content to write
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    try:
        file = Path(workspace(), path)
        file.parent.mkdir(parents=True, exist_ok=True)
        if is_cancelled():
            return CANCELLED_TOOL_RESULT
        file.write_text(content, encoding="utf-8")
        return f"wrote {len(content)} chars to {path}"
    except Exception as err:
        return f"error: {err}"


@tool
def edit(path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
    """Replace an exact string in a file. `old_text` must match the file content exactly.

    Fails if `old_text` is not found, or matches multiple times (use replace_all to allow that).

    Args:
        path: File path relative to cwd
        old_text: Exact text to replace (must be unique unless replace_all=True)
        new_text: Replacement text
        replace_all: If True, replace every occurrence
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    try:
        file = Path(workspace(), path)
        content = file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return f"error: file not found: {path}"
    except IsADirectoryError:
        return f"error: {path} is a directory"

    count = content.count(old_text)
    if count == 0:
        return f"error: old_text not found in {path}"
    if count > 1 and not replace_all:
        return f"error: old_text matches {count} times in {path}; make it unique or set replace_all=True"

    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    updated = (
        content.replace(old_text, new_text)
        if replace_all
        else content.replace(old_text, new_text, 1)
    )
    file.write_text(updated, encoding="utf-8")
    return f"edited {path} ({count if replace_all else 1} replacement{'s' if (count if replace_all else 1) > 1 else ''})"


@tool
def grep(pattern: str, path: str = ".", include: str = "*") -> str:
    """Search file contents with a regex pattern and return matching lines.

    Args:
        pattern: RE2/Python-compatible regular expression
        path: Directory or file to search in, relative to cwd
        include: Glob to filter file names, e.g. "*.py"
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    cwd = workspace()
    root = Path(cwd, path)
    if not root.exists():
        return f"error: path not found: {path}"

    try:
        regex = re.compile(pattern)
    except re.error as err:
        return f"error: invalid regex: {err}"

    files = (
        [root]
        if root.is_file()
        else [
            f
            for f in root.rglob("*")
            if f.is_file()
            and f.match(include)
            and not should_ignore(Path(_rel(f, cwd)).parts)
        ]
    )

    results = []
    for file in files:
        if is_cancelled():
            return CANCELLED_TOOL_RESULT
        try:
            for lineno, line in enumerate(
                file.read_text(encoding="utf-8", errors="replace").splitlines(), 1
            ):
                if regex.search(line):
                    results.append(f"{_rel(file, cwd)}:{lineno}: {line.strip()}")
        except Exception:
            continue  # 跳过二进制/不可读文件

    if not results:
        return f"no matches for /{pattern}/"
    return truncate("\n".join(results))


@tool
def glob(pattern: str, path: str = ".") -> str:
    """List file paths matching a glob pattern, sorted by modification time (newest first).

    Args:
        pattern: Glob pattern, e.g. "*.py" or "src/**/*.ts"
        path: Directory to search in, relative to cwd
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    cwd = workspace()
    root = Path(cwd, path)
    if not root.is_dir():
        return f"error: directory not found: {path}"

    matches = [
        f
        for f in root.glob(pattern)
        if f.is_file() and not should_ignore(Path(_rel(f, cwd)).parts)
    ]
    if not matches:
        return f"no files match {pattern}"

    matches.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return truncate("\n".join(_rel(f, cwd) for f in matches))


# 联网工具(web_search / web_fetch):走 DeepSeek 工具 API
def _api_base() -> str:
    """DeepSeek API 根地址(与模型客户端同源,见 config.api_base)"""
    return config.api_base()


def _sleep_interruptible(seconds: float) -> bool:
    """等待指定秒数,期间轮询停止信号。返回 True 表示已被取消。"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if is_cancelled():
            return True
        time.sleep(0.05)
    return is_cancelled()


def _api_error_message(text: str) -> str:
    """从 OpenAI 兼容的错误响应里提取可读消息;不是 JSON 时退回原始文本。"""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return text.strip()[:500] or "(empty response)"
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        message = str(error.get("message") or "").strip()
        code = str(error.get("code") or error.get("type") or "").strip()
        if message and code and code not in message:
            return f"{message} ({code})"
        return message or code or text.strip()[:500]
    return text.strip()[:500] or "(empty response)"


def _tool_api_post(path: str, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """POST 到 DeepSeek 工具 API,返回 (解析后的 JSON, 错误字符串)。

    请求放在后台线程里执行,主线程轮询停止信号,这样用户点停止时能立刻返回,
    不用等整次 HTTP 请求超时;408/429/5xx 按文档建议退避重试(接口只读,重试安全)。
    """
    api_key = config.effective_api_key()
    if not api_key:
        return None, "error: DeepSeek API Key is not configured"
    url = f"{_api_base()}{path}"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    for attempt in range(WEB_RETRIES + 1):
        if is_cancelled():
            return None, CANCELLED_TOOL_RESULT

        result: dict[str, Any] = {}

        def run() -> None:
            try:
                response = httpx.post(url, headers=headers, json=payload, timeout=WEB_TIMEOUT)
                result["status"] = response.status_code
                result["text"] = response.text
            except Exception as err:  # 网络错误/超时
                result["exception"] = err

        # 后台线程 + 轮询:请求进行中也能响应停止;放弃时线程随进程/超时自行收尾(daemon)
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        while worker.is_alive():
            if is_cancelled():
                return None, CANCELLED_TOOL_RESULT
            worker.join(timeout=0.05)

        if "exception" in result:
            return None, f"error: request failed: {result['exception']}"

        status = cast(int, result["status"])
        text = cast(str, result["text"])
        if status == 200:
            try:
                return json.loads(text), None
            except json.JSONDecodeError as err:
                return None, f"error: invalid JSON response: {err}"

        message = _api_error_message(text)
        if status in (408, 429, 500, 502, 503, 504) and attempt < WEB_RETRIES:
            if _sleep_interruptible(WEB_RETRY_BACKOFF * (2**attempt)):
                return None, CANCELLED_TOOL_RESULT
            continue
        if status == 402:
            return None, f"error: HTTP 402 余额不足: {message}"
        return None, f"error: HTTP {status}: {message}"

    return None, "error: request failed after retries"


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

    data, error = _tool_api_post("/v1/tools/search", payload)
    if error is not None or data is None:
        return error or "error: empty response"
    results = data.get("results") or []
    if not results:
        return f"no results for {query!r}"

    lines: list[str] = []
    for index, item in enumerate(results, 1):
        lines.append(f"{index}. {item.get('title') or '(untitled)'}")
        lines.append(f"   {item.get('url') or ''}")
        meta = []
        if item.get("site_name"):
            meta.append(f"site: {item['site_name']}")
        if item.get("date"):
            meta.append(f"date: {item['date']}")
        authority = item.get("authority")
        if isinstance(authority, int) and authority >= 0:
            meta.append(f"authority: {authority}")
        if item.get("rerank_score") is not None:
            meta.append(f"score: {float(item['rerank_score']):.2f}")
        if meta:
            lines.append("   " + " | ".join(meta))
        if item.get("snippet"):
            lines.append(f"   snippet: {item['snippet']}")
        if item.get("summary"):
            lines.append(f"   summary: {item['summary']}")
        if need_content and item.get("content"):
            lines.append(f"   content: {item['content']}")
    return truncate("\n".join(lines))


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

    data, error = _tool_api_post("/v1/tools/fetch", {"url": url})
    if error is not None or data is None:
        return error or "error: empty response"
    content = (data.get("content") or "").strip()
    if not content:
        return f"error: no content could be extracted from {url}"
    title = (data.get("title") or "").strip()
    header = f"# {title}\n{url}" if title else url
    return truncate(f"{header}\n\n{content}")


# 后台任务(服务):npm run dev / uvicorn 之类不会自己退出的命令用这些工具,
# 而不是 bash(它有 30s 超时且要等命令结束)。管理界面在 Web 端右侧抽屉。
def _job_summary(job: jobs.Job) -> str:
    """一行式的 job 描述(给模型看的列表项)"""
    parts = [f"{job.id}", f"[{job.status}]", job.name]
    if job.pid:
        parts.append(f"pid={job.pid}")
    if job.port:
        parts.append(f"port={job.port}")
    if job.status != "running" and job.exit_code is not None:
        parts.append(f"exit={job.exit_code}")
    parts.append(f"uptime={int((job.ended_at or time.time()) - job.started_at)}s")
    return " ".join(parts) + f"\n    cmd: {job.cmd}"


@tool
def job_start(cmd: str, name: str = "") -> str:
    """Start a long-running background process (dev server, watcher, ...) and return at once.

    The process keeps running after this tool returns, and its output is captured (use
    job_logs to read it). Use this instead of `bash` for commands that never exit on their
    own — npm run dev, vite, uvicorn, watch, a database server, etc.: `bash` waits for the
    command and times out after 30s. The user can also see and control jobs in the web UI.

    Args:
        cmd: Shell command to run in the background, e.g. "npm run dev"
        name: Optional short label for the job (defaults to the command itself)
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    job, error = jobs.JOBS.start(
        cmd, cwd=workspace(), session_id=jobs.current_session(), name=name
    )
    if job is None:
        return f"error: {error or 'failed to start job'}"
    deadline = time.monotonic() + jobs.STARTUP_PROBE_SECONDS
    while time.monotonic() < deadline and job.status == "running":
        time.sleep(0.05)

    head = f"job {job.id} started: {job.name}"
    if job.port:
        head += f" (port {job.port})"
    if job.status != "running":
        tail = job.tail(jobs.STARTUP_LOG_LINES).strip()
        return truncate(
            f"error: {head} but it exited immediately with code {job.exit_code}\n{tail}"
        )
    first = job.tail(jobs.STARTUP_LOG_LINES).strip()
    body = f"{head}\npid={job.pid}"
    if first:
        body += f"\n--- first output ---\n{first}"
    body += (
        f"\n\nIt keeps running in the background. "
        f"Use job_logs('{job.id}') / job_stop('{job.id}') / job_list() to manage it."
    )
    return truncate(body)


@tool
def job_list() -> str:
    """List background jobs of this session (status, pid, port, uptime, command)."""
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    items = jobs.JOBS.list(jobs.current_session())
    if not items:
        return "no background jobs"
    return truncate("\n".join(_job_summary(job) for job in items))


@tool
def job_logs(job_id: str, lines: int = 50) -> str:
    """Read the recent output of a background job.

    Args:
        job_id: Job id returned by job_start (see job_list)
        lines: Number of trailing lines to return
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    job = jobs.JOBS.get(job_id.strip())
    if job is None:
        return f"error: job not found: {job_id}"
    if job.session_id != jobs.current_session():
        return f"error: job {job_id} belongs to another session"
    text = job.tail(max(1, min(2000, lines))).strip()
    status = f"[{job.status}" + (f" exit={job.exit_code}" if job.exit_code is not None else "") + "]"
    return truncate(f"job {job.id} {status} {job.name}\n{text or '(no output yet)'}")


@tool
def job_stop(job_id: str) -> str:
    """Stop a background job (terminates the whole process group).

    Args:
        job_id: Job id returned by job_start (see job_list)
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    job = jobs.JOBS.get(job_id.strip())
    if job is None:
        return f"error: job not found: {job_id}"
    if job.session_id != jobs.current_session():
        return f"error: job {job_id} belongs to another session"
    stopped, error = jobs.JOBS.stop(job.id)
    if stopped is None:
        return f"error: {error or 'failed to stop job'}"
    return f"job {job.id} stopped ({job.name})"


# 工具列表
tools = [
    bash,
    read,
    write,
    edit,
    grep,
    glob,
    web_search,
    web_fetch,
    job_start,
    job_list,
    job_logs,
    job_stop,
]
tools_by_name = {tool.name: tool for tool in tools}


def model_with_tools():
    """当前生效 key 对应的、已绑定工具集的模型(每次运行取一次,换 key 即可生效)"""
    return chat_model().bind_tools(tools)


def model_for_effort(effort: str):
    """按思考强度取要用的模型。

    默认强度直接用 model_with_tools(不传 reasoning_effort 就是 DeepSeek 的默认
    行为,和显式传 high 等价);其余强度临时绑定 reasoning_effort 参数。
    """
    bound = model_with_tools()
    if effort in REASONING_EFFORTS and effort != DEFAULT_REASONING_EFFORT:
        return bound.bind(reasoning_effort=effort)
    return bound


# 2. State定义
class MessagesState(TypedDict):
    # 用 add_messages 而不是 operator.add:它支持 RemoveMessage(压缩历史时删消息),
    # 并给缺少 id 的消息(如 tool_node 产出的 ToolMessage)补上 id,便于精确替换/删除
    messages: Annotated[list[AnyMessage], add_messages]
    llm_calls: int
    summary: str  # 压缩后的历史摘要(空串 = 还没压缩过)
    compact_request: dict | None  # 手动压缩请求,{"focus": str};None 表示没有
    compaction: dict | None  # 最近一次压缩的信息(tokens/条数/是否手动),给 UI 用


INTERRUPTED_TOOL_RESULT = "error: tool call was interrupted before returning a result"

# 工具循环步数上限(按 LLM 调用次数计)。不用 LangGraph 的 recursion_limit 兜底:
# 后者按节点计步,llm_call ⇄ tool_node 一来一回消耗 2 步,数值直观性差且报错难以解释。
MAX_LLM_CALLS = 200
SKIPPED_TOOL_RESULT = "error: tool call skipped (step limit reached)"
STEP_LIMIT_NOTICE = (
    f"已达到工具调用步数上限({MAX_LLM_CALLS} 次),本轮自动执行已停止。"
    "请把任务拆小一些,或发送新消息继续处理。"
)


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


_TOOL_SCHEMA_TOKENS: int | None = None


def tool_schema_tokens() -> int:
    """工具 schema 固定占用的 token(每次请求都会带上,算进上下文占用)"""
    global _TOOL_SCHEMA_TOKENS
    if _TOOL_SCHEMA_TOKENS is None:
        from langchain_core.utils.function_calling import convert_to_openai_tool

        schemas = [convert_to_openai_tool(t) for t in tools]
        _TOOL_SCHEMA_TOKENS = estimate_text_tokens(json.dumps(schemas, ensure_ascii=False))
    return _TOOL_SCHEMA_TOKENS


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
        tokens = estimate_text_tokens(build_system_prompt(summary)) + tool_schema_tokens()
        tokens += sum(estimate_message_tokens(msg) for msg in messages)
        input_tokens = tokens
        output_tokens = 0
        cache_read = 0
        exact = False

    return {
        "tokens": tokens,
        "window": CONTEXT_WINDOW,
        "percent": round(tokens / CONTEXT_WINDOW * 100, 1),
        "auto_compact_percent": round(AUTO_COMPACT_RATIO * 100, 1),
        "messages": len(messages),
        "has_summary": bool(summary),
        "exact": exact,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read": cache_read,
    }


# 3. 上下文压缩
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
    keep_* 传 None 时取模块级默认值(即上方的常量)。
    """
    if keep_messages is None:
        keep_messages = KEEP_RECENT_MESSAGES
    if keep_tokens is None:
        keep_tokens = KEEP_RECENT_TOKENS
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
    # 若整个历史就是同一个用户回合(长 agent loop),退回原边界——否则永远压不动
    boundary = keep_from
    while keep_from > 0 and not isinstance(groups[keep_from][0], HumanMessage):
        keep_from -= 1
    if keep_from == 0:
        keep_from = boundary
    cut = sum(len(group) for group in groups[:keep_from])
    return messages[:cut], messages[cut:]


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

def summary_model():
    """摘要用的模型(独立 max_tokens;同样跟随当前生效的 API Key)"""
    return chat_model(max_tokens=SUMMARY_MAX_TOKENS)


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


def summarize(
    messages: list[AnyMessage], existing_summary: str, focus: str
) -> str:
    """调用模型把旧消息压成摘要;已有的摘要会被合并进来(增量压缩)"""
    parts: list[str] = []
    if existing_summary:
        parts.append(
            "## Earlier summary (history already compacted before this)\n\n"
            f"{existing_summary}\n\n"
            "Write one updated summary that covers BOTH the earlier summary above and\n"
            "the new messages below. The earlier summary is the only record of that part\n"
            "of the session, so carry over every still-relevant detail from it — file\n"
            "paths, decisions, commands, findings — instead of shortening or dropping it.\n"
            "Only remove something when the new messages clearly make it obsolete."
        )
    if focus:
        parts.append(
            "## Focus requested by the user\n\n"
            f"{focus}\n\n"
            "Pay particular attention to this when writing the summary (but do not drop\n"
            "other important facts just because they are not in the focus)."
        )
    parts.append("## Messages to summarize\n\n" + render_for_summary(messages))
    prompt = [SystemMessage(content=SUMMARY_PROMPT), HumanMessage(content="\n\n".join(parts))]

    # 摘要是一次较长的模型调用:自己消费流式 chunk 以便随时响应停止
    stream = summary_model().stream(prompt)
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
    return message_text(full.content if full is not None else "").strip()


def needs_compaction(state: Mapping[str, Any]) -> bool:
    """是否需要压缩:手动请求一定有;自动压缩要求有可压缩的历史且用量超过阈值"""
    if state.get("compact_request") is not None:
        return True
    messages = state["messages"]
    to_summarize, _ = split_history(messages)
    if not to_summarize:
        return False
    usage = context_usage(messages, state.get("summary") or "", state.get("compaction"))
    return usage["tokens"] >= CONTEXT_WINDOW * AUTO_COMPACT_RATIO


def compact_node(state: dict) -> dict:
    """压缩历史:旧消息交给模型生成摘要,只保留最近若干条原文。

    - 自动压缩:用量达到 AUTO_COMPACT_RATIO 时由路由进入,压缩完继续本轮(llm_call)
    - 手动压缩:compact_request 来自 /api/compact(可带 focus),压缩完直接结束
    """
    if is_cancelled():
        interrupt({"reason": "stopped by user", "node": "compact_node"})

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
        }

    new_summary = summarize(to_summarize, summary, focus)
    if not new_summary:
        raise RuntimeError("摘要生成失败:模型返回空内容")

    after = context_usage(kept, new_summary, {"messages_after": len(kept)})
    compaction = {
        "manual": manual,
        "skipped": False,
        "summarized": len(to_summarize),
        "kept": len(kept),
        "tokens_before": before["tokens"],
        "tokens_after": after["tokens"],
        "messages_after": len(kept),  # 压缩后保留的消息数:更早的 usage 锚点作废
        "focus": focus,
        "at": time.time(),
    }
    return {
        "messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *kept],
        "summary": new_summary,
        "compact_request": None,
        "compaction": compaction,
    }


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


def prune_own_checkpoints(config: RunnableConfig | None) -> None:
    """顺手清掉本会话较早的 checkpoint(每步都存整份状态,一轮 200 步能写出几百 MB)。

    放在 llm_call 里做:一轮里每一步都会经过这里,所以运行中途也不会堆起来。
    只保留最近若干个,当前正在用的那个是最新的,不会被删掉。
    """
    try:
        thread_id = ((config or {}).get("configurable") or {}).get("thread_id")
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


def tool_node(state: dict):
    """执行下一个尚未完成的工具调用;每个 superstep 只执行一个,便于暂停/续跑不重复已完成项。"""

    # 已请求暂停:在执行工具前 interrupt,保证不会产生副作用,resume 后从这里继续
    if is_cancelled():
        interrupt({"reason": "stopped by user", "node": "tool_node"})

    tool_call = pending_tool_call(state["messages"])
    if tool_call is None:
        return {"messages": []}

    name = tool_call["name"]

    # 人工审批闸门:开关打开时,bash / write / edit 必须经用户批准才执行。
    # 这个 interrupt 调用位置固定,只有「本次运行是否开启审批」决定要不要弹窗
    # (开关在运行期不变时配对稳定——LangGraph 按调用顺序把 resume 值配给
    # interrupt(),恢复时该调用直接拿到 approve/reject,不会重复弹窗)。
    # 注意:如果 checkpoint 里已经有待审批的挂起,恢复运行必须保持闸门开启,
    # 否则那个 resume 值没有 interrupt() 去消费(见 web_server.agent_worker)。
    if name in APPROVAL_TOOLS and is_approval_required():
        decision = interrupt(
            {
                "reason": "approval",
                "node": "tool_node",
                "tool_call_id": tool_call["id"],
                "name": name,
                "args": tool_call["args"],
            }
        )
        if decision != "approve":
            # 拒绝也要回一条 ToolMessage:AI 的每个 tool_call 都必须有配对结果,
            # 否则下一轮请求模型 API 会返回 400
            return {
                "messages": [
                    ToolMessage(
                        content=REJECTED_TOOL_RESULT, tool_call_id=tool_call["id"]
                    )
                ]
            }

    tool = tools_by_name.get(name)
    if tool is None:
        observation = f"error: unknown tool: {name}"
    else:
        try:
            observation = tool.invoke(tool_call["args"])
        except Exception as err:
            # 单个工具失败也必须返回 ToolMessage,否则历史会缺少配对结果
            observation = f"error: tool {name} failed: {type(err).__name__}: {err}"

    # 工具执行期间用户按了暂停(例如 bash 进程组已被中止):结果作废,在这里 interrupt,
    # 恢复时会重新执行同一个 tool_call,而不是把它当成已取消的工具结果。
    # 只在"工具确实被中止"时作废:如果工具已经跑完(暂停信号只是迟到,例如命令刚结束
    # 用户才点停止),就提交这个真实结果,避免恢复后把已经生效的操作再执行一次;
    # 暂停挂起点留到下一个节点入口(tool_node/llm_call 的入口 interrupt)去建立。
    if is_cancelled() and observation == CANCELLED_TOOL_RESULT:
        interrupt(
            {"reason": "stopped by user", "node": "tool_node", "tool_call_id": tool_call["id"]}
        )

    return {"messages": [ToolMessage(content=observation, tool_call_id=tool_call["id"])]}


def should_continue(state: MessagesState) -> Literal["tool_node", "limit_node", "__end__"]:
    """Decide if we should continue the loop or stop based upon whether the LLM made a tool call"""

    messages = state["messages"]
    last_message = messages[-1]

    # If the LLM makes a tool call, then perform an action
    if isinstance(last_message, AIMessage) and last_message.tool_calls:
        # 已请求暂停:交给 tool_node 入口 interrupt,保住这个挂起点
        if is_cancelled():
            return "tool_node"
        # 步数预算按本轮计数(state.llm_calls 在收到 HumanMessage 时重置为 1);
        # 用状态里的计数而不是数消息,压缩历史删掉消息也不会把预算清零
        if state.get("llm_calls", 0) >= MAX_LLM_CALLS:
            return "limit_node"
        return "tool_node"

    # Otherwise, we stop (reply to the user); END 的值即 "__end__"
    return "__end__"


def route_entry(state: MessagesState) -> Literal["compact_node", "llm_call"]:
    """图入口:需要压缩(手动请求或用量超阈值)就先压缩,否则直接调用模型"""
    return "compact_node" if needs_compaction(state) else "llm_call"


def after_compact(state: MessagesState) -> Literal["llm_call", "__end__"]:
    """手动压缩是一次性操作,压完就结束;自动压缩则继续本轮对话"""
    compaction = state.get("compaction") or {}
    return "__end__" if compaction.get("manual") else "llm_call"


def after_tool_node(
    state: MessagesState,
) -> Literal["tool_node", "compact_node", "llm_call"]:
    """还有未执行的 tool_call 就继续下一个;否则视上下文用量决定压缩或回到模型"""
    if pending_tool_call(state["messages"]) is not None:
        return "tool_node"
    # 工具输出往往一次就顶掉几万 token,所以每轮工具执行完都检查一次用量
    if needs_compaction(state):
        return "compact_node"
    return "llm_call"


def limit_node(state: dict):
    """步数预算用尽时收尾:为未执行的工具调用补上结果,再追加一条说明。

    补 ToolMessage 是为了保持历史合法(AIMessage 的每个 tool_call 都必须有配对结果),
    否则下一轮请求模型 API 会返回 400。
    """
    last_message = state["messages"][-1]
    results = [
        ToolMessage(content=SKIPPED_TOOL_RESULT, tool_call_id=call["id"])
        for call in last_message.tool_calls
    ]
    return {"messages": [*results, AIMessage(content=STEP_LIMIT_NOTICE)]}


# Build workflow
# 注：下行 ignore 为 ty 误报——typing.TypedDict 运行时具备 __required_keys__/__optional_keys__，满足 StateGraph 的 StateLike bound
agent_builder = StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]

# Add nodes
agent_builder.add_node("llm_call", llm_call)
agent_builder.add_node("tool_node", tool_node)
agent_builder.add_node("limit_node", limit_node)
agent_builder.add_node("compact_node", compact_node)

# Add edges to connect nodes
agent_builder.add_conditional_edges(
    START, route_entry, ["compact_node", "llm_call"]
)
agent_builder.add_conditional_edges(
    "compact_node", after_compact, ["llm_call", END]
)
agent_builder.add_conditional_edges(
    "llm_call", should_continue, ["tool_node", "limit_node", END]
)
agent_builder.add_conditional_edges(
    "tool_node", after_tool_node, ["tool_node", "compact_node", "llm_call"]
)
agent_builder.add_edge("limit_node", END)

# Compile the agent
# checkpointer 来自 storage.checkpointer: SqliteSaver,按 thread_id 把每步状态写入
# SQLite(~/.graphcode/graphcode.db),进程重启后历史与中断点仍在,支持中断后续跑
agent = agent_builder.compile(checkpointer=checkpointer)


# 3. 命令行交互入口
# 与 web_server.RECURSION_LIMIT 同源的兜底上限:主控制是 MAX_LLM_CALLS,这里只是保险
RECURSION_LIMIT = MAX_LLM_CALLS * (len(tools) + 2) + 100


def cli_config(thread_no: int) -> RunnableConfig:
    return {
        "configurable": {"thread_id": f"cli-{thread_no}"},
        "recursion_limit": RECURSION_LIMIT,
    }


def pending_approval_of(result: Mapping[str, Any]) -> dict | None:
    """从 invoke 的返回结果里取出待审批的请求(没有则返回 None)。"""
    for intr in result.get("__interrupt__") or ():
        value = getattr(intr, "value", None)
        if isinstance(value, dict) and value.get("reason") == "approval":
            return value
    return None


def describe_approval(request: dict) -> str:
    """把待审批的工具调用渲染成终端可读的形式。"""
    name = str(request.get("name") or "")
    args = request.get("args") or {}
    if name == "bash":
        return f"命令: {args.get('cmd', '')}"
    path = args.get("path", "")
    if name == "write":
        content = str(args.get("content", ""))
        preview = (
            content
            if len(content) <= 800
            else content[:800] + f"…(共 {len(content)} 字符)"
        )
        return f"写入文件: {path}\n{preview}"
    if name == "edit":
        return (
            f"编辑文件: {path}\n"
            f"- {args.get('old_text', '')}\n"
            f"+ {args.get('new_text', '')}"
        )
    return f"{name}({args})"


def ask_approval(request: dict) -> str:
    """命令行下询问是否批准;返回 approve / reject。"""
    print(f"\n⏺ 需要人工审批: {request.get('name')}")
    print(f"  {describe_approval(request)}")
    try:
        answer = input("  批准执行? [y/N] ").strip().lower()
    except (KeyboardInterrupt, EOFError):
        return "reject"
    return "approve" if answer in ("y", "yes") else "reject"


def main():
    print(f"graphcode | {MODEL} | {workspace()}")
    # 历史由 checkpointer 管理,每轮只传新增的用户消息;
    # /c 通过切换 thread_id 开启全新会话
    thread_no = 0
    config = cli_config(thread_no)
    while True:
        try:
            user_input = input("\n❯ ").strip()
        except (KeyboardInterrupt, EOFError):
            break
        if not user_input:
            continue
        if user_input in ("/q", "exit"):
            break
        if user_input == "/c":
            thread_no += 1
            config = cli_config(thread_no)
            print("⏺ 已清空会话")
            continue
        if user_input == "/compact" or user_input.startswith("/compact "):
            # 主动压缩:/compact [重点提示],与网页端的「压缩上下文」按钮等价
            result = agent.invoke(
                {"compact_request": {"focus": user_input[len("/compact") :].strip()}},
                config=config,
            )
            compaction = result.get("compaction") or {}
            if compaction.get("skipped"):
                print("⏺ 历史太短,没有可压缩的内容")
            else:
                print(
                    f"⏺ 已压缩 {compaction.get('summarized', 0)} 条旧消息"
                    f",上下文 {compaction.get('tokens_before', 0)} → "
                    f"{compaction.get('tokens_after', 0)} tokens"
                )
            continue

        result = agent.invoke(
            {"messages": [HumanMessage(content=user_input)]}, config=config
        )
        # 人工审批:bash/write/edit 被 interrupt 挂起时,在终端逐个询问,批准后继续跑
        while (request := pending_approval_of(result)) is not None:
            result = agent.invoke(Command(resume=ask_approval(request)), config=config)
        messages = result["messages"]

        # 只回显最终回复（无 tool_calls 的最后一条 AI 消息）
        final = messages[-1]
        if getattr(final, "content", None):
            print(f"\n⏺ {final.content}")


if __name__ == "__main__":
    main()

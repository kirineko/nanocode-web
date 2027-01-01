"""code_mode 的工具定义,以及沙箱脚本能调用的宿主函数。

脚本里的函数返回**结构化数据**(grep 返回列表、bash 返回 dict),脚本才能直接过滤和汇总;
直接工具返回给模型看的文本(行号、状态头、截断提示)对脚本是噪音。出错一律抛异常,脚本
可以 try/except。执行与审批在 agent/codemode.py。

为什么只在开关打开时替换直接工具(而不是并存):实测 DeepSeek 24 个任务,两者并存时
code_mode 只在 6 个任务里用过、输入 token 反而多 8%;只留 code_mode 时输入 token 从 492K
降到 228K、模型调用 112 → 98,成功率都是 24/24。本地 Qwen 并存时一次都没用过。
"""

import inspect
from collections.abc import Callable

from langchain.tools import tool
from langchain_core.tools import BaseTool

from graphcode.agent.tools import files
from graphcode.agent.tools.images import display_image
from graphcode.agent.tools.shell import run_command
from graphcode.agent.tools.web import tool_api_post
from graphcode.common import artifacts
from graphcode.common.paths import target_path
from graphcode.common.runtime import current_session_id, is_cancelled
from graphcode.common.text import middle_truncate
from graphcode.settings import (
    BASH_TIMEOUT,
    BASH_TIMEOUT_MAX,
    CANCELLED_TOOL_RESULT,
    CODE_MODE_FIELD_CHARS,
    CODE_MODE_LIST_LIMIT,
    MONTY_INPUT_BYTES,
)


class ScriptCancelled(Exception):
    """用户停止了运行。不能进沙箱,否则脚本可以 except 掉继续跑。"""


def _check_cancel() -> None:
    if is_cancelled():
        raise ScriptCancelled


# ---------------------------------------------------------------- 只读
def read(path: str, offset: int = 1, limit: int | None = None) -> str:
    file = target_path(path)
    if offset == 1 and limit is None and file.is_file() and file.stat().st_size > MONTY_INPUT_BYTES:
        raise ValueError(f"{path} is {file.stat().st_size} bytes; pass offset/limit or use grep")
    text = file.read_text(encoding="utf-8", errors="replace")
    if offset != 1 or limit is not None:
        start = max(offset, 1) - 1
        end = None if limit is None else start + max(limit, 0)
        text = "".join(text.splitlines(keepends=True)[start:end])
    if len(text) > MONTY_INPUT_BYTES:
        raise ValueError(f"more than {MONTY_INPUT_BYTES} chars; read a smaller range or use grep")
    return text


def ls(path: str = ".") -> list[str]:
    target = target_path(path)
    entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name))
    return [p.name + ("/" if p.is_dir() else "") for p in entries]


def glob(pattern: str, path: str = ".") -> list[str]:
    matches = files.find_files(pattern, path)
    if len(matches) > CODE_MODE_LIST_LIMIT:
        raise ValueError(f"more than {CODE_MODE_LIST_LIMIT} files; narrow the pattern or path")
    return matches


def grep(
    pattern: str,
    path: str = ".",
    include: str = "*",
    ignore_case: bool = False,
    max_count: int | None = None,
) -> list[dict]:
    # 没给 max_count 时超限直接报错:悄悄截断会让脚本里的计数和「没找到」变成假结论。
    limit = CODE_MODE_LIST_LIMIT if max_count is None else min(max_count, CODE_MODE_LIST_LIMIT)
    matches: list[dict] = []
    for shown, hits in files.iter_grep(pattern, path, include, ignore_case):
        for line_number, line in hits:
            if len(matches) >= limit:
                if max_count is None:
                    raise ValueError(
                        f"more than {limit} matches; narrow path/include/pattern or pass max_count"
                    )
                return matches
            matches.append({"path": shown, "line": line_number, "text": line})
    _check_cancel()
    return matches


def read_artifact(artifact_id: str) -> str:
    return artifacts.load_output(artifact_id, current_session_id())


def show_image(path: str, caption: str = "") -> str:
    """按内容去重,脚本从快照重放时不会重复出图,所以归在只读函数里。"""
    _check_cancel()
    return display_image(path, caption)


def _capped(text: str, label: str) -> tuple[str, str]:
    """进沙箱的单条长文本:超限时全文落盘,脚本拿头尾和引用。"""
    if len(text) <= CODE_MODE_FIELD_CHARS:
        return text, ""
    try:
        reference = artifacts.save_ref(text, label, current_session_id())
    except Exception:
        reference = ""
    return middle_truncate(text, CODE_MODE_FIELD_CHARS), reference


def _web(path: str, payload: dict) -> dict:
    data, error = tool_api_post(path, payload)
    if error == CANCELLED_TOOL_RESULT:
        raise ScriptCancelled
    if error is not None or data is None:
        raise RuntimeError(error or "empty response")
    return data


def web_search(query: str, count: int = 5) -> list[dict]:
    data = _web(
        "/v1/tools/search",
        {"type": "text", "query": query, "count": max(1, min(count, 20)), "need_content": False},
    )
    results = data.get("results", [])
    if not isinstance(results, list):
        raise RuntimeError("invalid search results")
    keys = ("title", "url", "snippet", "summary", "date")
    return [
        {key: str(item.get(key) or "") for key in keys}
        for item in results
        if isinstance(item, dict)
    ]


def web_fetch(url: str) -> dict:
    data = _web("/v1/tools/fetch", {"url": url.strip()})
    content, _ = _capped(str(data.get("content") or "").strip(), "web_fetch")
    if not content:
        raise RuntimeError(f"no content could be extracted from {url}")
    return {"title": str(data.get("title") or ""), "url": url, "content": content}


# ---------------------------------------------------------------- 有副作用
def bash(cmd: str, timeout: int = BASH_TIMEOUT) -> dict:
    _check_cancel()
    finished = run_command(cmd, max(1, min(timeout, BASH_TIMEOUT_MAX)))
    if finished is None:
        raise ScriptCancelled
    returncode, output = finished
    output, reference = _capped(output, "bash")
    return {"exit_code": returncode, "output": output, "artifact_id": reference}


def _file_result(result: str | dict[str, str]) -> str:
    if isinstance(result, dict):
        return result["content"]
    if result == CANCELLED_TOOL_RESULT:
        raise ScriptCancelled
    raise ValueError(result.removeprefix("error: "))


def write(path: str, content: str) -> str:
    return _file_result(files.write.invoke({"path": path, "content": content}))


def edit(path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
    return _file_result(
        files.edit.invoke(
            {"path": path, "old_text": old_text, "new_text": new_text, "replace_all": replace_all}
        )
    )


# 会改动磁盘或执行命令:按调用顺序逐个执行,各占一个图步骤,并过审批闸门。
EFFECT_FUNCTIONS: dict[str, Callable] = {"bash": bash, "write": write, "edit": edit}
CHANGES_FILE = frozenset({"write", "edit"})
FUNCTIONS: dict[str, Callable] = {
    "read": read,
    "ls": ls,
    "glob": glob,
    "grep": grep,
    "read_artifact": read_artifact,
    "show_image": show_image,
    "web_search": web_search,
    "web_fetch": web_fetch,
    **EFFECT_FUNCTIONS,
}
SIGNATURES = {name: inspect.signature(function) for name, function in FUNCTIONS.items()}


# ---------------------------------------------------------------- 类型存根与工具定义
_STUBS = '''from typing import TypedDict

class Match(TypedDict):
    path: str
    line: int
    text: str

class BashResult(TypedDict):
    exit_code: int
    output: str
    artifact_id: str

async def read(path: str, offset: int = 1, limit: int | None = None) -> str: ...
async def ls(path: str = ".") -> list[str]: ...
async def glob(pattern: str, path: str = ".") -> list[str]: ...
async def grep(pattern: str, path: str = ".", include: str = "*", ignore_case: bool = False, max_count: int | None = None) -> list[Match]: ...
async def read_artifact(artifact_id: str) -> str: ...
async def show_image(path: str, caption: str = "") -> str: ...
async def bash(cmd: str, timeout: int = 30) -> BashResult: ...
async def write(path: str, content: str) -> str: ...
async def edit(path: str, old_text: str, new_text: str, replace_all: bool = False) -> str: ...
'''

_WEB_STUBS = '''
class SearchResult(TypedDict):
    title: str
    url: str
    snippet: str
    summary: str
    date: str

class Page(TypedDict):
    title: str
    url: str
    content: str

async def web_search(query: str, count: int = 5) -> list[SearchResult]: ...
async def web_fetch(url: str) -> Page: ...
'''

# 类型检查报错里出现这些类型名时,属性错误是确定的误用(如 result.output),直接拒绝。
RECORD_TYPES = ("Match", "BashResult", "SearchResult", "Page")
# 脚本开头固定补上的导入:实测模型经常漏写 import re / asyncio,每漏一次多一轮调用。
PRELUDE = "import asyncio, json, re\n"


def stubs(web: bool) -> str:
    return _STUBS + (_WEB_STUBS if web else "")


def _description(web: bool) -> str:
    signatures = stubs(web).replace("from typing import TypedDict\n\n", "")
    return (
        "Run a Python script that calls tools as async functions. This is how you read, search "
        "and edit files and run commands. Only what the script prints (and the value of its last "
        "expression) comes back to you.\n\n"
        "- Put the steps of one investigation in one script (search, read what matched, then "
        "summarize). Print only what you need, not whole files.\n"
        "- Every function is async: `text = await read('a.py')`. Run independent calls together: "
        "`a, b = await asyncio.gather(read(x), read(y))`.\n"
        "- Each script runs fresh: no variables survive from earlier scripts. asyncio, json and "
        "re are already imported.\n"
        "- Python subset: no yield; no textwrap, difflib, heapq, string or shlex; no third-party "
        "packages. math, collections, itertools, functools, datetime, statistics work.\n"
        "- No direct file, network or environment access (no open() or os): use the functions.\n"
        "- read returns raw text without line numbers. grep returns dicts; use m['path'], "
        "m['line'], m['text']. bash returns a dict: r['exit_code'], r['output']; a non-zero exit "
        "does not raise.\n"
        "- show_image(path, caption='') shows an image file to the user; you cannot see it. Images "
        "created or changed by this turn's commands are shown automatically.\n"
        "- bash, write and edit run one at a time and may ask the user for approval; if the user "
        "rejects one, the script stops.\n\n"
        f"Functions:\n```python\n{signatures}```"
    )


@tool
def code_mode(code: str) -> str:
    """Run a Python script that calls tools."""
    # 图里由 code_node 执行(需要审批与持久化边界);直接调用工具时没有这些保证。
    return "error: code_mode only runs inside the agent loop"


def _variant(web: bool) -> BaseTool:
    return code_mode.model_copy(update={"description": _description(web)})


CODE_MODE = _variant(False)
CODE_MODE_WEB = _variant(True)

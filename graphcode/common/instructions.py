"""AGENTS.md(项目说明书)注入系统提示词。

约定跟 agents.md 规范一致:工作区根目录的 `AGENTS.md` 是「这个项目的几句话说明」——
用什么命令跑测试、代码风格、目录怎么分。模型每轮都读一遍(放进 system 提示词),不用自己
去猜;也是唯一一处能让用户「按项目调教 agent」的地方(不改代码、不加设置项)。

两份文件可以同时存在:

- `~/.graphcode/AGENTS.md`:全局的(所有工作区共用),先写在前面;
- `<工作区>/AGENTS.md`:这个项目自己的,后写(更具体的东西放后面)。两份都注入,各带来源标注。

另外:HTML 注释 `<!-- ... -->` 会被剥掉 —— 写给自己看的备注(比如「这段先别删」)不该占模型
的上下文。**围栏代码块与行内代码里的 `<!--` 保留原样** —— 那多半是文档在讲 HTML。

缓存按 `(路径, mtime, size)` 做:本地文件几乎每次调用都读一遍太浪费,但改完立刻生效
(不用重启服务)。整段最多 `AGENTS_MAX_CHARS` 字符,超了截断并说明 —— 防止一份 100K 的
说明书撑爆上下文。

**注意它属于缓存前缀**:内容变了 => system 提示词变了 => 这个会话的 DeepSeek 前缀缓存
冷一次(跟摘要段、工作区路径一样)。所以没有文件时**一个字都不加**(不然白改前缀)。
"""

from __future__ import annotations

import os
import threading

from graphcode import config
from graphcode.common.runtime import workspace
from graphcode.settings import AGENTS_FILE, AGENTS_MAX_CHARS

# (路径, mtime_ns, size) → 读好的内容。工作区切换后路径不同,自然分桶。
_CACHE: dict[tuple[str, int, int], str] = {}
_LOCK = threading.Lock()


def candidate_paths() -> list[str]:
    """按注入顺序列出可能的 AGENTS.md:全局的在前,工作区的在后。"""
    global_file = os.path.join(config.DATA_DIR, AGENTS_FILE)
    project_file = os.path.join(workspace(), AGENTS_FILE)
    paths: list[str] = []
    for path in (global_file, project_file):
        resolved = os.path.abspath(path)
        if resolved not in paths:
            paths.append(resolved)
    return paths


def _read(path: str) -> str:
    """读一个文件(带 mtime 缓存);不存在或读不了返回空串。"""
    try:
        stat = os.stat(path)
    except OSError:
        return ""
    key = (path, stat.st_mtime_ns, stat.st_size)
    with _LOCK:
        cached = _CACHE.get(key)
    if cached is not None:
        return cached
    try:
        with open(path, encoding="utf-8", errors="replace") as file:
            text = file.read()
    except OSError:
        return ""
    with _LOCK:
        # 同一个文件的新版本进来了就丢掉旧的(不然缓存会随编辑次数无限增长)
        for stale in [k for k in _CACHE if k[0] == path and k != key]:
            _CACHE.pop(stale, None)
        _CACHE[key] = text
    return text


def strip_comments(text: str) -> str:
    """剥掉 HTML 注释 `<!-- ... -->`;代码围栏与行内代码里的不动。"""
    out: list[str] = []
    lines = text.splitlines(keepends=True)
    fence: str | None = None  # 当前所处的围栏(``` 或 ~~~)
    plain: list[str] = []  # 攒着连续的非围栏行,一起处理(注释可以跨行)

    def flush() -> None:
        if plain:
            out.append(_strip_plain("".join(plain)))
            plain.clear()

    for line in lines:
        marker = _fence_marker(line)
        if fence is None and marker is not None:
            flush()
            fence = marker
            out.append(line)
        elif fence is not None:
            out.append(line)
            if marker is not None and marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
        else:
            plain.append(line)
    flush()
    return "".join(out)


def _fence_marker(line: str) -> str | None:
    """这一行是不是代码围栏的开头/结尾;是就返回那串标记(``` 或 ~~~),否则 None。"""
    stripped = line.lstrip()
    if not stripped.startswith(("```", "~~~")):
        return None
    char = stripped[0]
    end = 0
    while end < len(stripped) and stripped[end] == char:
        end += 1
    return stripped[:end] if end >= 3 else None


def _strip_plain(text: str) -> str:
    """在没有代码围栏的文本里剥注释(跳过行内代码 `...`)。"""
    out: list[str] = []
    i = 0
    length = len(text)
    while i < length:
        if text.startswith("<!--", i):
            end = text.find("-->", i + 4)
            if end == -1:
                break  # 没闭合:剩下的都当注释丢掉
            # 保留换行,免得把后面的段落粘在一起
            newlines = text.count("\n", i, end + 3)
            out.append("\n" * newlines)
            i = end + 3
            continue
        if text[i] == "`":
            j = i
            while j < length and text[j] == "`":
                j += 1
            ticks = text[i:j]
            end = text.find(ticks, j)
            if end == -1:
                out.append(text[i:])
                break
            out.append(text[i : end + len(ticks)])
            i = end + len(ticks)
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _clip(text: str) -> str:
    """超过 AGENTS_MAX_CHARS 就截断并说清楚(别悄悄少半截)。"""
    if len(text) <= AGENTS_MAX_CHARS:
        return text
    return (
        text[:AGENTS_MAX_CHARS].rstrip()
        + f"\n... [AGENTS.md truncated: {len(text)} chars total, "
        f"{len(text) - AGENTS_MAX_CHARS} omitted]"
    )


def load_instructions() -> str:
    """把能读到的 AGENTS.md 拼成一段(带来源标注);一个都没有就返回空串。"""
    blocks: list[str] = []
    for path in candidate_paths():
        text = strip_comments(_read(path)).strip()
        if not text:
            continue
        blocks.append(f"### {path}\n\n{text}")
    if not blocks:
        return ""
    return _clip("\n\n".join(blocks))

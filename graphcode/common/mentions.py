"""输入框里的 `@路径`:把被提到的文件内容附在给模型的消息后面。

用户点名了哪个文件,就别让模型再花一次工具调用去读。和 `/技能名` 一样,**界面流水里记的
仍是用户打的那行字**,附件只进给模型的内容。

只认真实存在的文件或目录:邮箱、`@dataclass`、npm 的 `@types/node` 这类文字原样放行。
"""

import os
import re
from pathlib import Path
from typing import Any

from graphcode.common.paths import local_path
from graphcode.common.runtime import workspace
from graphcode.common.text import message_text
from graphcode.settings import (
    IGNORE_DIRS,
    MENTION_DIR_ENTRIES,
    MENTION_FILE_CHARS,
    MENTION_MAX_PATHS,
    MENTION_TOTAL_CHARS,
)

# `@` 前面是 ASCII 字母数字时是邮箱之类,不算;中文后面直接跟 `@` 要认(中文习惯不打空格)。
# 带空格的路径用引号:@"my notes.txt"
_MENTION = re.compile(r'(?<![A-Za-z0-9_.@-])@(?:"([^"\n]+)"|([^\s@"，。；：！？、（）【】「」『』《》]+))')
# 句末的英文标点不属于路径
_TRAILING = ".,;:!?)]}>'`"


def _candidates(token: str):
    """从长到短给出可能的路径:中文常紧跟在路径后面(`@a.py然后解释`)。"""
    # 只能缩短最后一段,否则 @src/不存在.py 会误附整个 src 目录。
    start = max(token.rfind("/"), token.rfind("\\")) + 1
    cuts = [len(token)] + [i for i in range(len(token) - 1, start, -1) if not token[i].isascii()]
    for end in cuts:
        head = token[:end]
        yield head
        stripped = head.rstrip(_TRAILING)
        if stripped and stripped != head:
            yield stripped


def _resolve(raw: str, root: str) -> Path | None:
    try:
        path = local_path(raw, root).resolve(strict=True)
        # 允许用户明确写出的绝对路径和 ~。相对路径即便经过链接也必须留在工作区。
        if not (raw.startswith("~") or Path(raw).is_absolute()) and not path.is_relative_to(Path(root).resolve()):
            return None
        # 只收普通文件和目录:FIFO、设备文件读起来会卡住整轮
        return path if path.is_file() or path.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None  # 名字过长、`~不存在的用户` 之类


def find_mentions(text: str, workspace_dir: str | None = None) -> list[tuple[str, Path]]:
    """按出现顺序返回 (用户写的路径, 实际路径),同一个文件只算一次。"""
    root = workspace_dir or workspace()
    found: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for match in _MENTION.finditer(text):
        quoted, bare = match.groups()
        for raw in [quoted] if quoted else _candidates(bare):
            path = _resolve(raw, root)
            if path is None:
                continue
            if path not in seen:
                seen.add(path)
                found.append((raw, path))
            break
    return found


def _list_dir(name: str, path: Path, budget: int) -> str:
    try:
        entries = sorted(
            (entry for entry in os.scandir(path) if entry.name not in IGNORE_DIRS),
            key=lambda entry: (not entry.is_dir(), entry.name),
        )
    except OSError:
        return f'<directory path="{name}">\n(cannot list)\n</directory>'
    lines = [e.name + ("/" if e.is_dir() else "") for e in entries[:MENTION_DIR_ENTRIES]]
    prefix = f'<directory path="{name}">\n'
    suffix = "\n</directory>"
    # 只省略完整条目,给省略数量和结束标签也留位置。
    size = len(prefix) + len(suffix) + sum(len(line) + 1 for line in lines)
    while True:
        omitted = len(entries) - len(lines)
        note = f"... {omitted} more entries" if omitted else ""
        if not lines or size + len(note) <= budget:
            if note:
                lines.append(note)
            return prefix + ("\n".join(lines) or "(empty)") + suffix
        size -= len(lines.pop()) + 1


def _file_block(name: str, path: Path, budget: int) -> str:
    """只读剩余额度内的正文,截断时保留续读行号。"""
    prefix = f'<file path="{name}"'
    suffix = "\n</file>"
    limit = min(budget - len(prefix + ">\n" + suffix), MENTION_FILE_CHARS)
    if limit < 0:
        return ""
    try:
        with open(path, encoding="utf-8-sig") as file:
            text = file.read(limit + 1)
    except UnicodeDecodeError:
        text = "\0"
    except OSError:
        return prefix + ">\n(cannot read)" + suffix
    if "\0" in text:
        return prefix + ">\n(binary file, content not attached)" + suffix
    if len(text) <= limit:
        return prefix + ">\n" + text + suffix

    prefix += ' truncated="true">\n'
    note = "... [truncated, read the rest with read(path, offset={})]"
    # 行号最多为字符数加一,按这个上界预留位数。
    room = budget - len(prefix + suffix + note.format(limit + 1))
    if room <= 0:
        return ""
    head = text[:min(limit, room)]
    head = head[: head.rfind("\n") + 1] or head
    return prefix + head + note.format(head.count("\n") + 1) + suffix


def with_mentions(content: Any, workspace_dir: str | None = None) -> Any:
    """给一条现成的用户消息 content(字符串或带图片的 block 列表)补上附件。"""
    attachments = mention_attachments(message_text(content), workspace_dir)
    if not attachments:
        return content
    if isinstance(content, str):
        return f"{content}\n\n{attachments}"
    return [*content, {"type": "text", "text": f"\n\n{attachments}"}]


def mention_attachments(text: str, workspace_dir: str | None = None) -> str:
    """消息里 `@` 到的文件和目录拼成一段附件;没有就返回空串。"""
    mentions = find_mentions(text, workspace_dir)
    if not mentions:
        return ""
    header = (
        "<attached_files>\n"
        "The user referenced these paths with `@`; their current content is below, no need to read them again."
    )
    footer = "</attached_files>"
    blocks = [header]
    # 文件、目录、分隔符和省略提示合计不能超限。路径本身已经在用户原话里,放不下时只报数量。
    budget = MENTION_TOTAL_CHARS - len(header) - len(footer) - 1
    skipped = []
    for index, (name, path) in enumerate(mentions):
        remaining = len(mentions) - index - 1
        reserve = len(f"\n... {remaining} paths omitted") if remaining else 0
        room = budget - reserve - 1
        if index >= MENTION_MAX_PATHS or room <= 0:
            skipped.append(name)
            continue
        block = _list_dir(name, path, room) if path.is_dir() else _file_block(name, path, room)
        if not block or len(block) > room:
            skipped.append(name)
            continue
        blocks.append(block)
        budget -= len(block) + 1
    if skipped:
        note = "Not attached (limit reached), read them if needed: " + ", ".join(skipped)
        if len(note) + 1 > budget:
            note = f"... {len(skipped)} paths omitted"
        if len(note) + 1 <= budget:
            blocks.append(note)
    if len(blocks) == 1:
        return ""
    return "\n".join([*blocks, footer])

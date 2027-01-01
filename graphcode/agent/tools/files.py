"""文件类工具:ls / read / grep / glob(只读)与 write / edit / delete(写)。

几个刻意的设计(用真实会话的踩坑数据定下来的):

- read 的第一行是状态头 `@@ lines A-B of TOTAL | next offset N @@`,之后才是「行号 + 内容」;
  给了 next offset 模型就不用自己算下一页从第几行开始。edit 的 old_text 需要**原样**的
  文件内容 —— 行号和状态头都不在文件里,docstring 里说清楚了。
  一页的大小同时受 `limit`(行数)与 `MAX_OUTPUT`(字符数)限制,见 `read_window`:状态头里
  报的行号**必须是真给出来的行**,不能先拼好再截(那样头在撒谎)。
- grep 的 `output_mode` 默认 `content`,但可以先用 `files_with_matches` 看有哪些文件、
  或 `count` 看每个文件几条;`max_count` 默认 200(以前是无上限,一次几千条把上下文吃掉
  几万 token,还会把自动压缩提前触发)。
- glob 的「不含 `/` 就任意深度」语义(wcmatch 的 `**/` 展开):模型写 `*.py` 想的是递归,
  pathlib 的 `root.glob("*.py")` 只匹配顶层,模型只好再补一次 `**/*.py`。
- 输出超过 MAX_OUTPUT 时走 truncate_output:完整内容落盘、返回头尾 + 路径,不再永久丢中段。
"""

import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

from langchain.tools import tool
from wcmatch import glob as wcglob

from graphcode.common.paths import display_path, file_write_lock, target_path
from graphcode.common.runtime import is_cancelled, workspace
from graphcode.common.text import rel_path, should_ignore, truncate_output
from graphcode.settings import (
    CANCELLED_TOOL_RESULT,
    GLOB_MAX_RESULTS,
    GREP_MAX_MATCHES,
    GREP_MAX_MATCHES_LIMIT,
    MAX_OUTPUT,
)

# glob 的标志:GLOBSTAR 让 `**` 跨目录,BRACE 支持 `{a,b}`,NODIR 只返回文件
_GLOB_FLAGS = wcglob.GLOBSTAR | wcglob.BRACE | wcglob.NODIR

# read 的「框架」预留:状态头(约 60 字符)+ 尾部「被字符预算截断」的提示(约 120 字符)
_READ_FRAME_RESERVE = 300


# ---------------------------------------------------------------- 直接工具与 code_mode 共用
def iter_grep(
    pattern: str, path: str, include: str, ignore_case: bool
) -> Iterator[tuple[str, list[tuple[int, str]]]]:
    """逐个文件产出(显示路径, [(行号, 行)])。路径或正则有问题时抛异常。"""
    cwd = workspace()
    root = target_path(path)
    if not root.exists():
        raise FileNotFoundError(f"path not found: {path}")
    try:
        regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as err:
        raise ValueError(f"invalid regex: {err}") from err
    if root.is_file():
        files = [root]
    else:
        files = [
            f
            for f in root.rglob(include)
            if f.is_file() and not should_ignore(Path(rel_path(f, cwd)).parts)
        ]
    for file in files:
        if is_cancelled():
            return
        try:
            text = file.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue  # 跳过二进制/不可读文件
        hits = [
            (lineno, line)
            for lineno, line in enumerate(text.splitlines(), 1)
            if regex.search(line)
        ]
        if hits:
            yield display_path(file, cwd), hits


def find_files(pattern: str, path: str) -> list[str]:
    """按 mtime 倒序返回匹配的显示路径,不截断。目录或模式有问题时抛异常。"""
    cwd = workspace()
    root = target_path(path)
    if not root.is_dir():
        raise FileNotFoundError(f"directory not found: {path}")
    raw = pattern.strip()
    if not raw:
        raise ValueError("empty pattern")
    # /memories/*.md 这类虚拟绝对 pattern:先路由到根,再把模式变为根内相对 pattern。
    for prefix in ("/workspace", "/artifacts", "/memories"):
        if raw == prefix or raw.startswith(prefix + "/"):
            root = target_path(prefix)
            raw = raw[len(prefix) :].lstrip("/")
            break
    if not root.is_dir():
        raise FileNotFoundError(f"directory not found: {path}")
    if "/" not in raw:
        raw = f"**/{raw}"  # 不含 / 的模式:任意深度
    matches: list[Path] = []
    for rel in wcglob.glob(raw, flags=_GLOB_FLAGS, root_dir=str(root)):
        candidate = root / rel
        if not candidate.is_file():
            continue
        if should_ignore(Path(rel_path(candidate, cwd)).parts):
            continue
        matches.append(candidate)
    matches.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return [display_path(f, cwd) for f in matches]


# ---------------------------------------------------------------- 只读
@tool
def ls(path: str = ".") -> str:
    """List the entries in a directory (directories end with `/`).

    Args:
        path: Directory path, relative to cwd or absolute (default: the workspace root)
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    target = target_path(path)
    if not target.exists():
        return f"error: path not found: {path}"
    if target.is_file():
        return f"error: {path} is a file, not a directory"
    try:
        entries = list(target.iterdir())
    except OSError as err:
        return f"error: {err}"
    if not entries:
        return f"(empty directory) {path}"
    entries.sort(key=lambda p: (not p.is_dir(), p.name))
    lines = [p.name + ("/" if p.is_dir() else "") for p in entries]
    return truncate_output("\n".join(lines), "ls")


@tool
def read(path: str, offset: int = 1, limit: int = 2000) -> str:
    """Read a text file and return line-numbered content.

    Usage:
    - The first line is a status header: `@@ lines A-B of TOTAL | next offset N @@`.
      Every line after it is file content prefixed with `N: ` — the line-number
      prefix is not part of the file, and neither is the header: never include
      them in an `edit` old_text.
    - To page: pass the `next offset` from the previous read into `offset`.
    - A page is also capped by output size (~30K chars): the header always reports
      the lines actually shown, so when the cap is hit you get fewer than `limit`
      lines plus a note telling you the offset to continue from. A single line too
      long to fit is shown clipped, marked `truncated mid-line`.
    - Always read a file before editing it.

    Args:
        path: File path, relative to cwd or absolute
        offset: 1-based line number to start from
        limit: Maximum number of lines to return
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    try:
        file = target_path(path)
        text = file.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return f"error: file not found: {path}"
    except IsADirectoryError:
        return f"error: {path} is a directory"
    except OSError as err:
        return f"error: {err}"

    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return f"error: {path} is empty (0 lines)"
    if limit < 1:
        return f"error: limit must be >= 1, got {limit}"
    start = max(1, offset)
    if start > total:
        return f"error: offset {start} is past the end of {path} ({total} lines)"

    return read_window(lines, start, limit)


def read_window(lines: list[str], start: int, limit: int) -> str:
    """拼出一页 `read` 的输出:状态头 + 带行号的内容,总长不超过 MAX_OUTPUT。

    关键不变量:**状态头说的行号必须是真给出来的行**。以前是先取 `limit` 行、拼好再交给
    `truncate_output`,中段被挖掉以后头里仍然写着「lines 1-1200」——头在撒谎,而且那份内容还
    白写一份 artifact(内容是带行号的文本,再 `read` 回来会叠行号)。
    现在按字符预算逐行累加:放不下就在**完整行边界**上停,头里报真实的 `end`,
    `next offset` 指向下一行(没给出来的那行)。单行本身就超预算时只给它开头一段,
    头里写明 `truncated mid-line | N of M chars` —— 因为没有任何 offset 能取到剩下的部分。
    """
    total = len(lines)
    # 预算里先扣掉状态头和尾部提示的位置(两者都不超过 _READ_FRAME_RESERVE 字符)
    budget = max(MAX_OUTPUT - _READ_FRAME_RESERVE, 200)

    selected: list[str] = []
    used = 0  # 已用掉的字符(含行号前缀与换行)
    for i in range(start - 1, min(start - 1 + limit, total)):
        numbered = f"{i + 1}: {lines[i]}"
        cost = len(numbered) + 1  # +1:换行
        if used + cost > budget:
            break
        selected.append(numbered)
        used += cost

    if not selected:
        # 第一行就放不下:只能给这一行的开头,并说清楚「没有 offset 能取到剩下部分」
        raw = lines[start - 1]
        header_prefix = f"@@ line {start} of {total} | truncated mid-line"
        reserved = len(header_prefix) + 40  # 给 `| N of M chars @@` 留位置
        shown = max(1, budget - reserved - len(f"{start}: "))
        shown = min(shown, len(raw))
        header = f"{header_prefix} | {shown} of {len(raw)} chars @@"
        return f"{header}\n{start}: {raw[:shown]}"

    end = start + len(selected) - 1
    header = f"@@ lines {start}-{end} of {total}"
    if end < total:
        header += f" | next offset {end + 1}"
    header += " @@"
    out = header + "\n" + "\n".join(selected)
    if len(selected) < limit and end < total:
        # 提前收尾是被字符预算截的,不是 limit 用完了:说清楚,模型才知道往前翻
        out += (
            f"\n... [stopped at line {end} of {total} (output size limit); "
            f"continue with offset {end + 1} or a smaller limit]"
        )
    return out


@tool
def grep(
    pattern: str,
    path: str = ".",
    include: str = "*",
    output_mode: Literal["content", "files_with_matches", "count"] = "content",
    max_count: int = GREP_MAX_MATCHES,
    ignore_case: bool = False,
) -> str:
    """Search file contents with a regex pattern (Python `re` syntax).

    Usage:
    - `output_mode="files_with_matches"` first when you only need to know WHICH
      files contain the pattern (cheap); `"count"` for per-file counts;
      `"content"` (default) for `path:line: text` matches.
    - Results stop at `max_count` (default 200): narrow `path`/`include`, or raise
      `max_count`, when the result says it stopped early.
    - `include` is a glob for file names, e.g. `*.py` (matched at any depth).

    Args:
        pattern: Regular expression to search for
        path: Directory or file to search in, relative to cwd or absolute
        include: Glob to filter file names, e.g. "*.py"
        output_mode: "content" (matching lines) | "files_with_matches" | "count"
        max_count: Maximum number of results to return (default 200, cap 1000)
        ignore_case: Match case-insensitively
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    limit = max(1, min(int(max_count), GREP_MAX_MATCHES_LIMIT))

    # 三种输出模式共用一个「结果条目」上限:content 按行,另两种按文件
    content: list[str] = []
    with_matches: list[str] = []
    counted: list[str] = []
    stopped_early = False

    try:
        for shown, hits in iter_grep(pattern, path, include, ignore_case):
            if output_mode == "files_with_matches":
                if len(with_matches) >= limit:
                    stopped_early = True
                    break
                with_matches.append(shown)
            elif output_mode == "count":
                if len(counted) >= limit:
                    stopped_early = True
                    break
                counted.append(f"{shown}: {len(hits)}")
            else:
                for lineno, line in hits:
                    if len(content) >= limit:
                        stopped_early = True
                        break
                    content.append(f"{shown}:{lineno}: {line.strip()}")
                if stopped_early:
                    break
    except (FileNotFoundError, ValueError) as err:
        return f"error: {err}"
    if is_cancelled():
        return CANCELLED_TOOL_RESULT

    rows = (
        with_matches
        if output_mode == "files_with_matches"
        else counted
        if output_mode == "count"
        else content
    )
    if not rows:
        return f"no matches for /{pattern}/"
    out = "\n".join(rows)
    if stopped_early:
        out += (
            f"\n... [stopped after {limit} results; narrow `path` or `include`, "
            f"or raise max_count to see the rest]"
        )
    return truncate_output(out, "grep")


@tool
def glob(pattern: str, path: str = ".") -> str:
    """List file paths matching a glob pattern, sorted by modification time (newest first).

    Usage:
    - A pattern WITHOUT `/` matches the file name at any depth under `path`
      (`*.py` matches `src/app/main.py`); a pattern WITH `/` is matched against
      the path relative to `path` (`src/**/*.py`).
    - Supports `*` within a segment, `**` for any depth, `?`, `[abc]`, `{a,b}`.

    Args:
        pattern: Glob pattern, e.g. "*.py" or "src/**/*.{ts,tsx}"
        path: Directory to search in, relative to cwd or absolute
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    try:
        matches = find_files(pattern, path)
    except (FileNotFoundError, ValueError) as err:
        return f"error: {err}"
    if not matches:
        return f"no files match {pattern}"

    extra = len(matches) - GLOB_MAX_RESULTS
    out = "\n".join(matches[:GLOB_MAX_RESULTS])
    if extra > 0:
        out += f"\n... [{extra} more files; narrow the pattern or path]"
    return truncate_output(out, "glob")


# ---------------------------------------------------------------- 写入
@tool
def write(path: str, content: str) -> str | dict[str, str]:
    """Write content to a file, creating parent directories and overwriting if it exists.

    Usage:
    - For a new file or a full rewrite; you do not need to read the file first.
    - Prefer editing an existing file (with `edit`) over rewriting it whole.

    Args:
        path: File path, relative to cwd or absolute
        content: Full file content to write
    """
    with file_write_lock:
        if is_cancelled():
            return CANCELLED_TOOL_RESULT
        try:
            file = target_path(path)
            file.parent.mkdir(parents=True, exist_ok=True)
            if is_cancelled():
                return CANCELLED_TOOL_RESULT
            file.write_text(content, encoding="utf-8")
            return {"content": f"wrote {len(content)} chars to {path}", "changed": path}
        except Exception as err:
            return f"error: {err}"


@tool
def edit(path: str, old_text: str, new_text: str, replace_all: bool = False) -> str | dict[str, str]:
    """Replace an exact string in a file. `old_text` must match the file content exactly.

    Usage:
    - Read the file first. `old_text` is the raw file text — never include read's
      `N: ` line-number prefix or its `@@ ... @@` status header.
    - Fails if `old_text` is not found, or matches more than once (use
      `replace_all=True` to allow that).
    - `new_text` may be an empty string to delete the matched text.

    Args:
        path: File path, relative to cwd or absolute
        old_text: Exact text to replace (must be unique unless replace_all=True)
        new_text: Replacement text
        replace_all: If True, replace every occurrence
    """
    with file_write_lock:
        if is_cancelled():
            return CANCELLED_TOOL_RESULT
        try:
            file = target_path(path)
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
        replaced = count if replace_all else 1
        plural = "s" if replaced > 1 else ""
        return {"content": f"edited {path} ({replaced} replacement{plural})", "changed": path}


@tool
def delete(path: str) -> str:
    """Delete a file, or a directory and everything inside it.

    Usage:
    - This cannot be undone — check the path before calling.
    - Deleting a directory removes it recursively; prefer that over deleting
      files one by one.

    Args:
        path: File or directory path, relative to cwd or absolute
    """
    with file_write_lock:
        if is_cancelled():
            return CANCELLED_TOOL_RESULT
        target = target_path(path)
        if not target.exists():
            return f"error: not found: {path}"
        try:
            if target.is_dir():
                count = sum(1 for item in target.rglob("*") if item.is_file())
                shutil.rmtree(target)
                return f"deleted directory {path} ({count} files)"
            target.unlink()
            return f"deleted file {path}"
        except Exception as err:
            return f"error: {err}"

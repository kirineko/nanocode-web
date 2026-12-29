"""文件类工具:read / grep / glob(只读)与 write / edit(写)。"""

import re
from pathlib import Path

from langchain.tools import tool

from graphcode.common.runtime import is_cancelled, workspace
from graphcode.common.text import rel_path, should_ignore, truncate
from graphcode.settings import CANCELLED_TOOL_RESULT


# ---------------------------------------------------------------- 只读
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
            and not should_ignore(Path(rel_path(f, cwd)).parts)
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
                    results.append(f"{rel_path(file, cwd)}:{lineno}: {line.strip()}")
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
        if f.is_file() and not should_ignore(Path(rel_path(f, cwd)).parts)
    ]
    if not matches:
        return f"no files match {pattern}"

    matches.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return truncate("\n".join(rel_path(f, cwd) for f in matches))


# ---------------------------------------------------------------- 写入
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
    replaced = count if replace_all else 1
    plural = "s" if replaced > 1 else ""
    return f"edited {path} ({replaced} replacement{plural})"

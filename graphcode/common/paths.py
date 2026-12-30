"""路径解析:把工具参数里的 `path` 变成真正的本地路径。

工具(ls/read/write/edit/delete/grep/glob)与路径级审批(`agent/permissions.py`)必须用**同一套**
解析 —— 否则一边判「这是相对路径、落在工作区内」,另一边真的写到外面去了。

踩过的坑:原先写的是 `Path(workspace(), path).expanduser()`,但 `~` 只有在**整个路径开头**
才会被展开;`Path("/ws", "~/.zshrc")` 已经变成 `/ws/~/.zshrc`,`expanduser` 不再生效,
文件被写进一个叫 `~` 的目录(不是逃逸,但把 `~` 变成了怪路径)。所以先展开 `~`、再决定
要不要拼工作区:绝对路径(含 `~` 展开后的)直接用,相对路径才拼工作区。
"""

from pathlib import Path

from graphcode.common.runtime import workspace


def target_path(path: str) -> Path:
    """工具参数 `path` → 本地路径(未 resolve:`..` 与符号链接还留着,真实路径用 .resolve())。"""
    raw = Path(path).expanduser()
    return raw if raw.is_absolute() else Path(workspace(), raw)

"""路径解析:把工具参数里的 `path` 变成真正的本地路径。

工具(ls/read/write/edit/delete/grep/glob)与路径级审批(`agent/permissions.py`)必须用**同一套**
解析 —— 否则一边判「这是相对路径、落在工作区内」,另一边真的写到外面去了。

踩过的坑:原先写的是 `Path(workspace(), path).expanduser()`,但 `~` 只有在**整个路径开头**
才会被展开;`Path("/ws", "~/.zshrc")` 已经变成 `/ws/~/.zshrc`,`expanduser` 不再生效,
文件被写进一个叫 `~` 的目录(不是逃逸,但把 `~` 变成了怪路径)。所以先展开 `~`、再决定
要不要拼工作区:绝对路径(含 `~` 展开后的)直接用,相对路径才拼工作区。
"""

import threading
from pathlib import Path

from graphcode import config
from graphcode.common.artifacts import session_dir
from graphcode.common.runtime import current_session_id, workspace

# 查看器保存和 Agent 的读改写必须互斥,目录删除也会影响子路径,所以共用进程锁。
file_write_lock = threading.Lock()

VIRTUAL_ROOTS = ("/workspace", "/artifacts", "/memories")


def _virtual_target(path: str) -> Path | None:
    """把稳定虚拟路径映射到当前会话真实目录;拒绝 `..` 跨出虚拟根。

    借鉴 DeepAgents CompositeBackend 的「按前缀路由」,但后端仍是本地文件系统。
    /artifacts 必须绑定当前会话,不能把 A 会话的输出默认为 B 会话可见。
    """
    for prefix in VIRTUAL_ROOTS:
        if path != prefix and not path.startswith(prefix + "/"):
            continue
        relative = path[len(prefix) :].lstrip("/")
        # Windows 盘符与反斜杠根路径会替换前面的目录,不能让虚拟根拼接后失效。
        child = Path(relative)
        if child.anchor or any(part in ("..", "~") for part in child.parts):
            raise ValueError(f"虚拟路径不能越出 {prefix}: {path}")
        if prefix == "/workspace":
            root = Path(workspace())
        elif prefix == "/artifacts":
            root = Path(session_dir(current_session_id()))
        else:
            root = Path(config.DATA_DIR) / "memories"
        return root / relative
    return None


def display_path(path: Path, workspace_path: str | None = None) -> str:
    """真实路径 → 稳定虚拟路径;普通工作区文件仍保持相对路径。

    仅用于文件工具的列表/搜索输出,避免模型看见真实 artifacts 路径后下次绕过虚拟根。
    """
    resolved = Path(path).resolve()
    for prefix in VIRTUAL_ROOTS:
        root = _virtual_target(prefix)
        assert root is not None
        if resolved.is_relative_to(root.resolve()):
            relative = resolved.relative_to(root.resolve()).as_posix()
            return prefix + (f"/{relative}" if relative != "." else "")
    from graphcode.common.text import rel_path

    return rel_path(resolved, workspace_path or workspace())


def target_path(path: str) -> Path:
    """工具参数 `path` → 本地路径(未 resolve:`..` 与符号链接还留着,真实路径用 .resolve())。"""
    virtual = _virtual_target(path)
    if virtual is not None:
        return virtual
    return local_path(path, workspace())


def local_path(path: str, root: str) -> Path:
    """普通本地路径的展开规则。排队消息在进入运行上下文前解析,需要显式传工作区。"""
    # Path 会先丢掉 ./,因此必须按原文判断,否则 ./~/demo 也会误指向主目录。
    raw = Path(path).expanduser() if path.startswith("~") else Path(path)
    return raw if raw.is_absolute() else Path(root, raw)

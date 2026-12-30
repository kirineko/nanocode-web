"""工具输出落盘:单次工具结果太大时,把完整内容写进文件,模型只看到头尾 + 路径。

以前 `truncate()` 把中间直接丢掉:模型想看被丢掉的那段只能重跑命令(很多命令还有副作用:
`npm test`、`grep` 还好,写文件/构建就不行)。落盘之后模型用 `read(path, offset, limit)`
或 `grep` 就能把整份输出翻出来 —— 完整内容也不再占上下文。

文件放在 `~/.graphcode/artifacts/<session>/<label>-<hash>.txt`(跟数据库同一个数据目录),
会话删除时一并清掉。写失败(磁盘满/权限)退回中段截断,不让工具因为落盘失败而报错。
"""

from __future__ import annotations

import hashlib
import os
import re

from graphcode import config

ARTIFACT_DIR = os.path.join(config.DATA_DIR, "artifacts")

# 文件名里只允许这些字符:label 来自工具名,但挡一下以防传进奇怪的东西
_SAFE_LABEL = re.compile(r"[^A-Za-z0-9_-]+")


def session_dir(session_id: str) -> str:
    """本次会话的输出目录;会话 id 为空时用 cli 目录。"""
    name = _SAFE_LABEL.sub("_", session_id or "cli")[:64] or "cli"
    return os.path.join(ARTIFACT_DIR, name)


def save(text: str, label: str, session_id: str) -> str:
    """把完整输出写进文件,返回绝对路径。抛 OSError 时调用方自行兜底。"""
    directory = session_dir(session_id)
    os.makedirs(directory, exist_ok=True)
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:10]
    # 内容寻址:同样的输出写进同一个文件(重复落盘是幂等的),不会越攒越多
    name = f"{_SAFE_LABEL.sub('_', label)[:24] or 'output'}-{digest}.txt"
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as file:
        file.write(text)
    return path


def clear_session(session_id: str) -> None:
    """删除一个会话的输出目录(删会话时调用)。失败无所谓,只是占点磁盘。"""
    directory = session_dir(session_id)
    if not os.path.isdir(directory):
        return
    for name in os.listdir(directory):
        try:
            os.remove(os.path.join(directory, name))
        except OSError:
            pass
    try:
        os.rmdir(directory)
    except OSError:
        pass

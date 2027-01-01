"""工具输出落盘 + 压缩历史落盘:写进 `~/.graphcode/artifacts/<session>/`,模型用
`read(path, offset, limit)` / `grep` 就能把它翻回来。

两类文件:

- `<label>-<hash>.txt`:单次工具输出超过 `MAX_OUTPUT` 时写一份完整内容(内容寻址,重复落盘
  幂等),工具结果里只留头尾 + 路径 —— 以前中段是永久丢弃,有副作用的命令还不能重跑。
- `conversation_history.md`:压缩(compact)把旧消息换成摘要时,被换掉的消息原文追加进这里,
  摘要里带路径 —— 否则压缩是**彻底丢弃**,模型想找回被压掉的细节只能问用户。

会话删除时整个目录一并清掉。写失败(磁盘满/权限)不能让工具/压缩因此报错,调用方自行兜底。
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
    # DATA_DIR 可能在测试/嵌入运行时被替换,不能锁死导入时的 ARTIFACT_DIR。
    name = _SAFE_LABEL.sub("_", session_id or "cli")[:64] or "cli"
    return os.path.join(config.DATA_DIR, "artifacts", name)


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


def history_file(session_id: str) -> str:
    """被压缩掉的对话历史落在哪(一个会话一个文件,追加式)。"""
    return os.path.join(session_dir(session_id), "conversation_history.md")


def append_history(session_id: str, section: str) -> str:
    """把一次压缩掉的原文追加到历史文件,返回路径。抛 OSError 时调用方自行兜底。"""
    path = history_file(session_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as file:
        if file.tell() == 0:
            file.write(
                "# Compacted conversation history\n\n"
                "Sections are appended each time the context was compacted. "
                "The summary replaced them; this is the original text.\n\n"
            )
        file.write(section)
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

"""工具输出落盘 + 压缩历史落盘:写进 `~/.graphcode/artifacts/<session>/`,模型用
`read(path, offset, limit)` / `grep` 就能把它翻回来。

两类文件:

- `<label>-<hash>.txt`:超长工具输出或 bash 请求分析时保存完整内容(内容寻址,重复落盘
  幂等),工具结果里只留头尾 + 路径 —— 以前中段是永久丢弃,有副作用的命令还不能重跑。
- `conversation_history.md`:压缩(compact)把旧消息换成摘要时,被换掉的消息原文追加进这里,
  摘要里带路径 —— 否则压缩是**彻底丢弃**,模型想找回被压掉的细节只能问用户。

会话删除时整个目录一并清掉。写失败(磁盘满/权限)不能让工具/压缩因此报错,调用方自行兜底。
"""

import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path

from graphcode import config
from graphcode.settings import MONTY_INPUT_BYTES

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
    from graphcode.storage.db import register_artifact

    directory = Path(session_dir(session_id))
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError("产物目录不可为符号链接")
    directory.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8", "replace")
    digest = hashlib.sha256(data).hexdigest()
    name = f"{_SAFE_LABEL.sub('_', label)[:24] or 'output'}-{digest[:10]}.txt"
    path = directory / name
    # 原子发布,同名软链接不能让保存操作改写链接指向的文件。
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)
    register_artifact(session_id, name, digest)
    return str(path)


def save_ref(text: str, label: str, session_id: str) -> str:
    """模型只需会话内的虚拟引用,无需暴露宿主目录。"""
    return f"/artifacts/{Path(save(text, label, session_id)).name}"


def load_output(artifact_id: str, session_id: str) -> str:
    """只接受当前会话已登记的文件名或虚拟引用。不能把任意路径交给沙箱。"""
    from graphcode.storage.db import artifact_digest

    name = artifact_id.removeprefix("/artifacts/")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,24}-[a-f0-9]{10}\.txt", name):
        raise ValueError("请提供工具返回的 artifact_id")
    digest = artifact_digest(session_id, name)
    if not digest:
        raise ValueError("当前会话没有登记该产物")
    directory = Path(session_dir(session_id))
    path = directory / name
    if directory.parent.is_symlink() or directory.is_symlink() or path.is_symlink():
        raise ValueError("产物不可为符号链接")
    # 打开后再次验证文件类型与内容,防止登记后被替换或修改。
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("产物必须是独立的普通文件")
        data = stream.read(MONTY_INPUT_BYTES + 1)
    if len(data) > MONTY_INPUT_BYTES:
        raise ValueError(f"产物超过 {MONTY_INPUT_BYTES} 字节，请改用 grep 或分段 read")
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("产物已被修改，拒绝分析")
    return data.decode("utf-8")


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
    if Path(directory).is_symlink() or Path(directory).parent.is_symlink() or not os.path.isdir(directory):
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

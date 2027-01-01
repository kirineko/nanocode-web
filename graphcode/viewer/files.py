"""查看器的文件访问:目录树、快速打开的文件清单、读单个文件、保存工作区内的文件。"""

import codecs
import hashlib
import os
import stat
import tempfile
import threading
from contextlib import suppress
from pathlib import Path

from graphcode.common.paths import file_write_lock
from graphcode.settings import CODE_FILE_BYTES, CODE_HIDDEN_NAMES, CODE_LIST_MAX, IGNORE_DIRS

HIDDEN = IGNORE_DIRS | CODE_HIDDEN_NAMES

# 语言服务器跳转到过的工作区外文件(标准库、typeshed)。只有这些允许越出工作区读取,
# 否则这个接口就等于任意文件读取。
_external: set[Path] = set()
_external_lock = threading.Lock()


class ViewerError(ValueError):
    """给用户看的错误(中文,直接回给前端)。"""


class MissingFile(ViewerError):
    """只有确实缺失的文件才允许从编辑器写回。"""


def allow_external(path: Path) -> None:
    with _external_lock:
        _external.add(path.resolve())


def display_path(root: Path, path: Path) -> str:
    """工作区内给相对路径(正斜杠),工作区外给绝对路径。"""
    if path.is_relative_to(root):
        return path.relative_to(root).as_posix()
    return str(path)


def resolve_file(root: Path, raw: str) -> Path:
    """前端传来的路径 → 真实路径。先 resolve 再判归属,`..` 和指向外面的符号链接都绕不过。"""
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        path = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise ViewerError("路径无法解析") from exc
    if not path.is_relative_to(root):
        with _external_lock:
            if path not in _external:
                raise ViewerError("只能查看工作区内的文件,或从代码里跳转到的依赖文件")
    return path


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def _read_bytes(path: Path) -> bytes:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise ViewerError("只能打开普通文件")
        with path.open("rb") as f:
            data = f.read(CODE_FILE_BYTES + 1)
    except FileNotFoundError as exc:
        raise MissingFile("文件不存在或已删除") from exc
    except OSError as exc:
        raise ViewerError(f"读取失败: {exc.strerror or exc}") from exc
    if len(data) > CODE_FILE_BYTES:
        raise ViewerError(f"文件超过 {CODE_FILE_BYTES // 1024 // 1024} MB,不在查看器里打开")
    if b"\0" in data:
        raise ViewerError("二进制文件,无法显示")
    return data


def _own_source(root: Path, path: Path) -> bool:
    return path.is_relative_to(root) and not IGNORE_DIRS.intersection(path.relative_to(root).parts[:-1])


def read_text(root: Path, path: Path) -> tuple[str, str, bool]:
    """内容、版本和可编辑性取自同一次读取,避免文件被替换后用错编码。"""
    with file_write_lock:
        data = _read_bytes(path)
    try:
        return data.decode("utf-8-sig"), _digest(data), _own_source(root, path)
    except UnicodeDecodeError:
        return data.decode("utf-8-sig", errors="replace"), _digest(data), False


def _existing(path: Path) -> bytes | None:
    try:
        return _read_bytes(path)
    except MissingFile:
        return None


def write_text(root: Path, path: Path, content: str, base: str) -> tuple[bool, str]:
    """按版本号保存。返回 (写入成功, 版本号);磁盘版本不是 base 时不写,返回磁盘现在的版本。

    base 为空表示文件本来就不存在(编辑期间被删了,用户选择写回)。
    """
    if not _own_source(root, path):
        raise ViewerError("依赖库和工作区外的文件是只读的")
    with file_write_lock:
        old = _existing(path)
        current = "" if old is None else _digest(old)
        if current != base:
            return False, current
        if old is not None:
            try:
                old.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ViewerError("文件不是 UTF-8 编码,为避免损坏不能在这里保存") from exc
        data = content.encode("utf-8")
        if old is not None and old.startswith(codecs.BOM_UTF8):
            data = codecs.BOM_UTF8 + data
        if len(data) > CODE_FILE_BYTES:
            raise ViewerError(f"内容超过 {CODE_FILE_BYTES // 1024 // 1024} MB,不在查看器里保存")
        # 同目录临时文件 + 原子替换:写到一半出错也不会留下半个源文件
        try:
            mode = stat.S_IMODE(path.stat().st_mode) if old is not None else 0o644
            handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
            try:
                with os.fdopen(handle, "wb") as f:
                    f.write(data)
                os.chmod(temp, mode)
                # 外部编辑器不持有进程锁,临时文件写完后再核对一次。
                latest = _existing(path)
                if latest != old:
                    return False, "" if latest is None else _digest(latest)
                os.replace(temp, path)
            finally:
                with suppress(OSError):
                    os.unlink(temp)
        except OSError as exc:
            raise ViewerError(f"保存失败: {exc.strerror or exc}") from exc
        return True, _digest(data)


def list_dir(root: Path, raw: str) -> list[dict]:
    """列一层目录:目录在前,按名字排序。"""
    directory = resolve_file(root, raw or ".")
    try:
        with os.scandir(directory) as scan:
            entries = [
                {"name": e.name, "path": display_path(root, Path(e.path)), "dir": e.is_dir(follow_symlinks=False)}
                for e in scan
                if e.name not in HIDDEN and (e.is_dir(follow_symlinks=False) or e.is_file())
            ]
    except OSError as exc:
        raise ViewerError(f"读取目录失败: {exc.strerror or exc}") from exc
    return sorted(entries, key=lambda e: (not e["dir"], e["name"].lower()))


def walk_files(root: Path):
    """广度优先列出工作区文件:超过上限时丢掉的是深层文件,不是整棵靠后的子树。"""
    count = 0
    pending = [root]
    for directory in pending:
        try:
            with os.scandir(directory) as scan:
                entries = sorted(scan, key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if entry.name in HIDDEN:
                continue
            # 不跟目录符号链接,避免成环
            if entry.is_dir(follow_symlinks=False):
                pending.append(Path(entry.path))
            elif entry.is_file():
                yield entry
                count += 1
                if count >= CODE_LIST_MAX:
                    return

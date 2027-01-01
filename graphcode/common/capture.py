"""收集一轮对话里产生的图片。

只是界面功能:由 worker 在工具边界和本轮结束时调用,工具返回值、图状态、checkpoint
都不带图片。判定标准是「本段运行开始后改过的图」,候选来自三处:

1. `show_image` 显式指定(不看时间,老图也能展示);
2. 命令与输出里提到的路径(任意目录);
3. 扫描工作区和临时目录(脚本没打印路径也能发现)。

以前的做法是在固定的测试输出目录上做命令前后快照,实测漏掉了 /tmp、工作区根、
首次运行才创建的目录、超时命令和后台任务写出的图。
"""

import logging
import os
import re
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from graphcode import config
from graphcode.common.images import IMAGE_EXTENSIONS, is_complete, read_image, store_image
from graphcode.settings import (
    IGNORE_DIRS,
    IMAGE_CAPTURE_TOOLS,
    IMAGE_EXTRA_ROOTS,
    IMAGE_MAX_BYTES,
    IMAGE_MAX_PER_SWEEP,
    IMAGE_MTIME_SLACK_SECONDS,
    IMAGE_SCAN_DEPTH,
    IMAGE_SCAN_ENTRY_LIMIT,
    IMAGE_SCAN_HIDDEN_DIRS,
    IMAGE_SKIP_DIRS,
)

logger = logging.getLogger(__name__)

_SUFFIXES = tuple(f".{extension}" for extension in IMAGE_EXTENSIONS)
_EXT = "|".join(IMAGE_EXTENSIONS)
# 带引号的写法允许路径里有空格;裸写法在空白、引号和中英文标点处断开。
_QUOTED = re.compile(rf"""(['"])((?:(?!\1)[^\n]){{1,1024}}?\.(?:{_EXT}))\1""", re.IGNORECASE)
_BARE = re.compile(
    rf"""[^\s'"`<>|;=(){{}}\[\],:*?，。：；（）《》「」]+\.(?:{_EXT})(?![A-Za-z0-9_])""", re.IGNORECASE
)
_CD = re.compile(r"""\bcd\s+(['"]?)([^\s;&|'"]+)\1""")


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _changed_at(info: os.stat_result) -> int:
    # mv / cp -p / 解压会保留旧 mtime,ctime 才反映「刚出现在这里」。
    return max(info.st_mtime_ns, info.st_ctime_ns)


class ImageCapture:
    """一轮对话一个实例;审批/停止后续跑复用它,已展示过的内容不重复出现。"""

    def __init__(self, session_id: str, workspace: str):
        self.session_id = session_id
        self.workspace = Path(workspace).resolve()
        # 没跑过命令的轮次不扫描:纯问答不该把别的程序刚写的图算进来。
        self.armed = False
        self._lock = threading.Lock()
        self._queued: list[dict] = []
        self._shown: set[str] = set()  # 内容哈希
        self._checked: dict[Path, tuple[int, int]] = {}  # 路径 → (改动时间, 大小)
        self._mentions: set[str] = set()
        self._bases: set[str] = set()
        self.resume()

    def resume(self) -> None:
        """续跑时重置起点:停止后隔很久才点继续,中间别处改过的图不应算进本轮。"""
        self.since_ns = time.time_ns() - int(IMAGE_MTIME_SLACK_SECONDS * 1e9)

    # ------------------------------------------------------------ 线索
    def note_calls(self, calls: Iterable[dict]) -> None:
        """模型发起的工具调用:能跑命令的工具启用扫描,参数里的路径记作线索。"""
        for call in calls:
            self.note(call.get("name") or "", call.get("args"))

    def note(self, tool_name: str, payload: Any) -> None:
        if tool_name in IMAGE_CAPTURE_TOOLS:
            self.armed = True
        for text in _strings(payload):
            self._bases.update(match[2] for match in _CD.finditer(text))
            self._mentions.update(match[2] for match in _QUOTED.finditer(text))
            self._mentions.update(match[0] for match in _BARE.finditer(text))

    # ------------------------------------------------------------ 收集
    def show(self, path: Path, caption: str = "") -> dict | None:
        """显式展示一张图;本轮已展示过同样内容时返回 None。"""
        image = read_image(path.resolve(strict=True))
        with self._lock:
            if image.digest in self._shown:
                return None
            meta = store_image(self.session_id, image, caption)
            self._shown.add(image.digest)
            self._queued.append(meta)
        return meta

    def collect(self) -> tuple[list[dict], int]:
        """返回 (还没展示过的图片, 超出数量/大小上限而略过的张数)。"""
        with self._lock:
            queued, self._queued = self._queued, []
            if not self.armed:
                return queued, 0
            fresh: dict[Path, os.stat_result] = {}
            for path in (*self._mentioned(), *self._scan()):
                try:
                    info = path.stat()
                except OSError:
                    continue
                if _changed_at(info) < self.since_ns:
                    continue
                if self._checked.get(path) != (_changed_at(info), info.st_size):
                    fresh[path] = info
            found: list[tuple[int, dict]] = []
            skipped = 0
            # 超上限时保留最新的:反复改图、反复截图时最后几张才是结果。
            for path, info in sorted(fresh.items(), key=lambda item: item[1].st_mtime_ns, reverse=True):
                self._checked[path] = (_changed_at(info), info.st_size)
                if info.st_size > IMAGE_MAX_BYTES or len(found) >= IMAGE_MAX_PER_SWEEP:
                    skipped += 1
                    continue
                try:
                    image = read_image(path)
                    # 没写完的不展示;写完后大小或时间会变,下次边界再收。
                    if image.digest in self._shown or not is_complete(image):
                        continue
                    found.append((info.st_mtime_ns, store_image(self.session_id, image)))
                    self._shown.add(image.digest)
                except ValueError:
                    continue  # 扩展名像图片但内容不是
                except Exception:
                    logger.warning("收集图片失败: %s", path, exc_info=True)
            return [*queued, *(meta for _, meta in reversed(found))], skipped

    def _mentioned(self) -> Iterator[Path]:
        bases = [self.workspace]
        for base in self._bases:
            bases.append(self.workspace / os.path.expanduser(base))
        data_dir = Path(config.DATA_DIR).resolve()
        for mention in self._mentions:
            text = mention.removeprefix("file://")
            # 「已保存到/tmp/a.png」这类和路径粘在一起的文字,退到第一个斜杠再试。
            variants = [text]
            cut = min((i for i in (text.find("/"), text.find("~")) if i > 0), default=0)
            if not text[:cut].isascii():
                variants.append(text[cut:])
            for variant in variants:
                expanded = Path(os.path.expanduser(variant))
                for candidate in [expanded] if expanded.is_absolute() else [b / expanded for b in bases]:
                    try:
                        resolved = candidate.resolve(strict=True)
                    except (OSError, RuntimeError, ValueError):
                        continue
                    if resolved.is_file() and not resolved.is_relative_to(data_dir):
                        yield resolved

    def _scan(self) -> Iterator[Path]:
        seen: set[Path] = {Path(config.DATA_DIR).resolve()}
        temporary = (tempfile.gettempdir(), "/tmp") if os.name == "posix" else (tempfile.gettempdir(),)
        roots = [(self.workspace, False)]
        roots += [(Path(root), True) for root in temporary]
        roots += [(Path(os.path.expanduser(root)), False) for root in IMAGE_EXTRA_ROOTS]
        for root, is_temporary in roots:
            yield from _walk(root.resolve(), seen, is_temporary)


def _walk(root: Path, seen: set[Path], is_temporary: bool) -> Iterator[Path]:
    """广度优先:额度用完时丢掉的是深层文件,而不是按字母序排在后面的目录。"""
    queue = deque([(root, 0)])
    budget = IMAGE_SCAN_ENTRY_LIMIT
    while queue and budget > 0:
        directory, depth = queue.popleft()
        if directory in seen:
            continue
        seen.add(directory)
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        # 临时目录里带 .git 的子目录多半是克隆来参考的仓库,里面的图不是本轮产物。
        if is_temporary and depth and any(entry.name == ".git" for entry in entries):
            continue
        for entry in entries[:budget]:
            name = entry.name
            try:
                if entry.is_dir(follow_symlinks=False):
                    hidden = name.startswith(".") and name not in IMAGE_SCAN_HIDDEN_DIRS
                    if not (
                        depth >= IMAGE_SCAN_DEPTH or hidden or name.startswith("com.apple.")
                        or name in IGNORE_DIRS or name in IMAGE_SKIP_DIRS
                    ):
                        queue.append((Path(entry.path), depth + 1))
                elif (
                    name.lower().endswith(_SUFFIXES) and not name.startswith(".")
                    and entry.is_file(follow_symlinks=False)
                ):
                    yield Path(entry.path)
            except OSError:
                continue
        budget -= len(entries)

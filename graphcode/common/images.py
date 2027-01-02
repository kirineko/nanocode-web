"""会话图片的识别与存取:复制到会话产物目录,历史只保存受控引用。

图片从哪来由 common/capture.py 决定。读取接口只认数据库里属于该会话的登记名,
不能借文件名读取任意本地文件。
"""

import hashlib
import struct
import tempfile
from dataclasses import dataclass
from pathlib import Path

from graphcode.common.artifacts import session_dir
from graphcode.settings import IMAGE_MAX_BYTES

# 后缀 → MIME。扫描的扩展名、读取接口的文件名校验都从这张表派生,加格式只改这里和 _probe。
IMAGE_MIMES = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
IMAGE_EXTENSIONS = (*IMAGE_MIMES, "jpeg")


@dataclass(frozen=True)
class ImageFile:
    source: Path
    data: bytes
    suffix: str
    width: int
    height: int
    digest: str


def _probe(data: bytes) -> tuple[str, int, int] | None:
    """读文件头返回 (后缀, 宽, 高)。用标准库解析,不为几张图引入 Pillow。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return "png", width, height
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        width, height = struct.unpack("<HH", data[6:10])
        return "gif", width, height
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP" and len(data) >= 30:
        kind = data[12:16]
        if kind == b"VP8X":
            width = 1 + int.from_bytes(data[24:27], "little")
            height = 1 + int.from_bytes(data[27:30], "little")
            return "webp", width, height
        if kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            width, height = struct.unpack("<HH", data[26:30])
            return "webp", width & 0x3FFF, height & 0x3FFF
        if kind == b"VP8L" and data[20:21] == b"\x2f":
            bits = int.from_bytes(data[21:25], "little")
            return "webp", (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if data.startswith(b"\xff\xd8"):
        index = 2
        while index + 9 < len(data):
            if data[index] != 0xFF:
                index += 1
                continue
            while index < len(data) and data[index] == 0xFF:
                index += 1
            if index >= len(data):
                break
            marker = data[index]
            index += 1
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                continue
            if index + 2 > len(data):
                break
            size = int.from_bytes(data[index:index + 2], "big")
            if size < 2 or index + size > len(data):
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                height = int.from_bytes(data[index + 3:index + 5], "big")
                width = int.from_bytes(data[index + 5:index + 7], "big")
                return "jpg", width, height
            index += size
    return None


def sniff_mime(data: bytes) -> str | None:
    """按文件头认 PNG / JPEG / GIF / WebP,认不出返回 None。"""
    parsed = _probe(data)
    return IMAGE_MIMES[parsed[0]] if parsed else None


def is_complete(image: ImageFile) -> bool:
    """有没有写完。自动收集时后台进程可能正写到一半,只看文件头会收进半张图。"""
    data = image.data
    if image.suffix == "png":
        return b"IEND\xaeB`\x82" in data[-16:]
    if image.suffix == "jpg":
        return b"\xff\xd9" in data[-1024:]  # 有些编码器在结束标记后补零
    if image.suffix == "gif":
        return data.rstrip(b"\x00").endswith(b";")
    return len(data) >= int.from_bytes(data[4:8], "little") + 8


def read_image(source: Path) -> ImageFile:
    """读一张本地图片;不是图片或超限时抛 ValueError。"""
    if not source.is_file():
        raise ValueError("图片路径不是普通文件")
    with source.open("rb") as stream:
        data = stream.read(IMAGE_MAX_BYTES + 1)
    if len(data) > IMAGE_MAX_BYTES:
        raise ValueError(f"图片超过 {IMAGE_MAX_BYTES // 1024 // 1024}MB 上限")
    parsed = _probe(data)
    if parsed is None or parsed[1] < 1 or parsed[2] < 1:
        raise ValueError("只支持有效的 PNG / JPEG / GIF / WebP 图片")
    suffix, width, height = parsed
    return ImageFile(source, data, suffix, width, height, hashlib.sha256(data).hexdigest())


def _image_dir(session_id: str) -> Path:
    directory = Path(session_dir(session_id)) / "images"
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError("图片目录不可为符号链接")
    return directory


def store_image(session_id: str, image: ImageFile, caption: str = "") -> dict:
    """按内容寻址复制并登记,返回给界面的元数据。源文件之后被覆盖不影响这份副本。"""
    from graphcode.storage.db import register_artifact

    directory = _image_dir(session_id)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = f"{image.digest[:32]}.{image.suffix}"
    target = directory / name
    if target.is_symlink() or not target.is_file():
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
            staged = Path(stream.name)
            try:
                stream.write(image.data)
                stream.close()
                staged.replace(target)
            finally:
                staged.unlink(missing_ok=True)
    register_artifact(session_id, name, image.digest)
    return {
        "id": image.digest[:32],
        "src": f"/api/sessions/{session_id}/images/{name}",
        "name": image.source.name,
        "caption": caption.strip()[:200],
        "width": image.width,
        "height": image.height,
    }


def resolve_image(session_id: str, filename: str) -> tuple[Path, str]:
    """读取接口的授权边界:引用已登记 + 路径没有符号链接。"""
    from graphcode.storage.db import artifact_digest

    stem, _, suffix = filename.partition(".")
    digest = artifact_digest(session_id, filename)
    if suffix not in IMAGE_MIMES or digest is None or digest[:32] != stem:
        raise ValueError("图片不存在或不属于当前会话")
    path = _image_dir(session_id) / filename
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(filename)
    return path, IMAGE_MIMES[suffix]

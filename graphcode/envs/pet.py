"""按需下载并调用微软的 pet(python-environment-tools,MIT),列出机器上已有的 Python 环境。

pet 没发 PyPI,GitHub release 也不带二进制;唯一的官方分发渠道是 VS Code 的 Python 扩展,
这里从 Open VSX 取对应平台的包,只解出 pet 和它的许可证。
"""

import hashlib
import io
import json
import logging
import os
import platform
import re
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import httpx

from graphcode import config
from graphcode.common.runtime import is_cancelled, publish_runtime
from graphcode.settings import (
    PET_CONNECT_TIMEOUT,
    PET_DOWNLOAD_BYTES,
    PET_DOWNLOAD_TIMEOUT,
    PET_RETRY_COOLDOWN,
    PET_TIMEOUT,
    USER_AGENT,
)

logger = logging.getLogger(__name__)

# 升级时一起更新:VSIX 的 SHA-256(与 Open VSX 公布的 .sha256 一致)和解出的 pet 的 SHA-256。
VERSION = "2026.14.0"
_HASHES = {
    "darwin-arm64": (
        "54d88c5cc7c49532a06ab2ebb682f0605bb598c4499038767fad2806f1107235",
        "1f7d4842fb1ba7867d6904ad47ff05b6b9c8f0db7fdef066e1ab4e73b844c2fe",
    ),
    "darwin-x64": (
        "ed7616b93818e6b9435f994789eea1a94b53f0ea2903a01e65eb0b6db033bd9c",
        "d626f7e219ec1cf17e0f6a63172ddb93574735e8b79b15a01198a423d6f9f9f2",
    ),
    "linux-x64": (
        "c9ea6c59f87384b8a099b5b775e4447855bff6c9cb17d3f58c67e9d3034c6b20",
        "6aaec64f9f2ee7b36ae07f4b7009ba176203589a6f617be5b793148c8351c8f1",
    ),
    "linux-arm64": (
        "f93bc60ed560702cbb68aa40ed8168179bf64018cdaaaeacae79ddd829eedcf3",
        "676bae5d9819ca7635ab82f6f6260daf5ae4b8aa0f3816d953c3092284bcd243",
    ),
    "win32-x64": (
        "57aa8341ba06c22a731a7f3c9c4762427ca8aee28a96bb67dcaac58c63aa7663",
        "5be151add99326be4e4ae61b7ef553bdf86af3d40ea351815d1d2022cc0169d7",
    ),
    "win32-arm64": (
        "db2e7d6ab6f67f41b7009e0f89ad95056e8afb5d9c6d289f91bcf499c7ed8812",
        "1dacd3111698f7e024c37e19688b59f3efb9011754284794316047fd319fa4d4",
    ),
}
_SECRET = re.compile(r"KEY|TOKEN|SECRET|PASSWORD", re.IGNORECASE)

_install_lock = threading.Lock()
# (失败时刻, 原因)。只存进程内存:修好网络后重启即可立刻重试。
_last_failure: tuple[float, str] | None = None


def platform_key() -> str:
    machine = platform.machine().lower()
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64"}.get(machine, machine)
    key = f"{sys.platform}-{arch}"
    if key not in _HASHES:
        raise OSError(f"pet 暂不支持 {key}")
    return key


def _binary() -> str:
    return "pet.exe" if sys.platform == "win32" else "pet"


def _verified(exe: Path, key: str) -> bool:
    try:
        with exe.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == _HASHES[key][1]
    except OSError:
        return False


def _download(key: str) -> bytes:
    url = (
        f"https://open-vsx.org/api/ms-python/python/{key}/{VERSION}/file/"
        f"ms-python.python-{VERSION}@{key}.vsix"
    )
    deadline = time.monotonic() + PET_DOWNLOAD_TIMEOUT
    timeout = httpx.Timeout(PET_DOWNLOAD_TIMEOUT, connect=PET_CONNECT_TIMEOUT)
    buffer = io.BytesIO()
    with httpx.stream(
        "GET", url, timeout=timeout, follow_redirects=True, headers={"User-Agent": USER_AGENT}
    ) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            if is_cancelled():
                raise InterruptedError("已停止下载")
            if time.monotonic() > deadline:
                raise TimeoutError("下载超时")
            if buffer.tell() + len(chunk) > PET_DOWNLOAD_BYTES:
                raise ValueError("安装包超出大小限制")
            buffer.write(chunk)
    data = buffer.getvalue()
    if hashlib.sha256(data).hexdigest() != _HASHES[key][0]:
        raise ValueError("安装包校验失败")
    return data


def _publish(key: str, directory: Path) -> None:
    data = _download(key)
    directory.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        # 只取这两个成员,名字写死,不存在解压路径穿越
        for member, name in (
            (f"extension/python-env-tools/bin/{_binary()}", _binary()),
            ("extension/python-env-tools/LICENSE", "LICENSE"),
        ):
            content = archive.read(member)
            if name == _binary() and hashlib.sha256(content).hexdigest() != _HASHES[key][1]:
                raise ValueError("pet 程序校验失败")
            handle, temp = tempfile.mkstemp(dir=directory, prefix=".pet-")
            try:
                with os.fdopen(handle, "wb") as stream:
                    stream.write(content)
                os.chmod(temp, 0o755 if name == _binary() else 0o644)
                os.replace(temp, directory / name)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)


def executable() -> Path:
    """缓存里的 pet;没有就下载。下载失败抛 OSError。"""
    global _last_failure
    key = platform_key()
    directory = Path(config.DATA_DIR) / "pet" / f"{VERSION}-{key}"
    exe = directory / _binary()
    if _verified(exe, key):
        return exe
    with _install_lock:
        if _verified(exe, key):
            return exe
        if _last_failure and time.monotonic() - _last_failure[0] < PET_RETRY_COOLDOWN:
            raise OSError(_last_failure[1])
        publish_runtime({"type": "lsp_status", "text": "正在下载 Python 环境发现组件（首次使用，约 10 MB）…"})
        try:
            _publish(key, directory)
        except InterruptedError:
            raise
        except Exception as exc:
            reason = f"环境发现组件下载失败({str(exc) or type(exc).__name__})"
            logger.warning(reason)
            _last_failure = (time.monotonic(), reason)
            raise OSError(reason) from exc
        finally:
            publish_runtime({"type": "lsp_status", "text": ""})
        return exe


def find(search_paths: list[Path]) -> list[dict]:
    """跑一次 `pet find`,返回原始环境条目。search_paths 之外的全局环境 pet 自己会找。"""
    cache = Path(config.DATA_DIR) / "pet" / "cache"
    # pet 靠 CONDA_*、PYENV_ROOT、WORKON_HOME 之类的变量定位环境,不能用白名单;只摘掉凭据
    env = {key: value for key, value in os.environ.items() if not _SECRET.search(key)}
    proc = subprocess.run(
        [str(executable()), "find", "--json", "--cache-directory", str(cache), *map(str, search_paths)],
        capture_output=True,
        env=env,
        timeout=PET_TIMEOUT,
        check=True,
    )
    # 警告有时混在前面,从第一个 { 开始解析
    text = proc.stdout.decode("utf-8", errors="replace")
    return json.loads(text[text.index("{") :])["environments"]

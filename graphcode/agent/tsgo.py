"""按需安装微软原生 TypeScript。包与程序分别校验,不依赖用户的 Node 环境。"""

import asyncio
import base64
import hashlib
import platform
import sys
import tarfile
import tempfile
import threading
from pathlib import Path

import httpx

from graphcode import config
from graphcode.agent.lsp import cancellable
from graphcode.settings import LSP_POLL, TSGO_DOWNLOAD_BYTES, TSGO_DOWNLOAD_TIMEOUT

# 升级时一起更新 npm dist.integrity (SHA-512) 和解包后 lib/tsc 的 SHA-256。
# 校验值随代码分发,不能运行时从下载地址同时信任包和摘要。
VERSION = "7.1.2"
_HASHES = {
    "darwin-arm64": (
        "ROVgh8dtipoZEPF/9iT0KXjmSYYqEvJkE0lZ04hCOXuJM7aaZk/cqorkjTTxTg5flNNmgTkinIMKLso7xsqQAA==",
        "e3da09cd5f0df936cc6d15af4ec891be4cddcfe1787d4657afd576847cf45d29",
    ),
    "darwin-x64": (
        "M6lYqP/RRk/R7qhC1/1w529Ta9j+xPmPC07VVqJffPRDcSeV6gapFu3z6kpjv8pt5D3ukjjonG7OZ+6laa4A9Q==",
        "571539d5aeff88828eb5e83d4918f37415e2554107fbdebc2cb7a831c4a05624",
    ),
    "linux-x64": (
        "LSv/JtN5OWFCbptROBUlqgGaYF1f7oF8jDCvrZiGIUQJZZEfCWI6QPVzV3L/o8at0PavPSzrjVhfUPdpJvg0cg==",
        "f76823e3c40a8aa7536129bb806afdc6d5c4ecde6d59cf5f275940ad5bc9176f",
    ),
    "linux-arm64": (
        "zq0kYEeJC23DfgGqh8muxOJEAhNxbWpsHpjz1iSex7sO7mX5tGZsLPmIGQO7IkJPQYNLxSQRX4FHpvH094uT1w==",
        "0adaee78a80a98212ef25e0d85ebcb73ab94e18384decb7a57a79608006d2502",
    ),
    "win32-x64": (
        "SNVdGaIOq1Ju3DwgbFp6ZgO3mLjR2Glav8VZkTVcfl3yrVVnU5XXKHLHzSNuuQzh/eB72A/+ekqeJ3vr8ofvgQ==",
        "5e5a2810d8a41632244aa5936565eb669f74bd89ac7ebe6e1836267b17681a24",
    ),
    "win32-arm64": (
        "rX04yghyJ/j+MHeTZ4tF+UEGxJd5ou3vN8/MhEP1HyiGwxDx+di6AWv7jfQppBW5L31d9eIraIgkI64SDwYiFA==",
        "914ca76bc15330bcc5034c089d936cce2353ee4ae7f75c26dec0b738848df35a",
    ),
}

_install_lock = threading.Lock()


def platform_key() -> str:
    machine = platform.machine().lower()
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64"}.get(machine, machine)
    key = f"{sys.platform}-{arch}"
    if key not in _HASHES:
        raise OSError(f"原生 TypeScript 暂不支持 {key}")
    return key


def verify(exe: Path, key: str) -> None:
    if exe.is_symlink() or not (exe.parent / "lib.d.ts").is_file():
        raise ValueError(f"TypeScript 缓存不完整: {exe.parent}")
    with exe.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != _HASHES[key][1]:
            raise ValueError(f"TypeScript 程序校验失败: {exe}")


async def download(key: str, archive: Path) -> None:
    package = f"typescript-{key}"
    url = f"https://registry.npmjs.org/@typescript/{package}/-/{package}-{VERSION}.tgz"
    digest = hashlib.sha512()
    async with httpx.AsyncClient(timeout=TSGO_DOWNLOAD_TIMEOUT) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            with archive.open("wb") as stream:
                async for chunk in response.aiter_bytes():
                    if stream.tell() + len(chunk) > TSGO_DOWNLOAD_BYTES:
                        raise ValueError("TypeScript 安装包超出大小限制")
                    stream.write(chunk)
                    digest.update(chunk)
    if digest.digest() != base64.b64decode(_HASHES[key][0]):
        raise ValueError("TypeScript 安装包校验失败")


async def install(key: str, directory: Path, binary: str) -> Path:
    # 多个会话各有自己的事件循环,用进程内锁合并首次下载,等待期间仍可暂停。
    while not _install_lock.acquire(blocking=False):
        await asyncio.sleep(LSP_POLL)
    try:
        exe = directory / "lib" / binary
        if not directory.exists():
            directory.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
                archive = Path(tmp) / "typescript.tgz"
                await download(key, archive)
                stage = Path(tmp) / "package"
                # 只有固定摘要通过才解包。保留相邻的标准库声明、许可证和 NOTICE。
                with tarfile.open(archive, "r:gz") as tar:
                    tar.extractall(tmp, filter="data")
                candidate = stage / "lib" / binary
                verify(candidate, key)
                candidate.chmod(0o755)
                try:
                    stage.rename(directory)
                except OSError:
                    # 其他 graphcode 进程可能抢先发布了同一版本,下面仍要校验。
                    if not directory.is_dir():
                        raise
        verify(exe, key)
        return exe
    finally:
        _install_lock.release()


async def executable() -> Path:
    key = platform_key()
    directory = Path(config.DATA_DIR) / "tsgo" / f"{VERSION}-{key}"
    binary = "tsc.exe" if sys.platform == "win32" else "tsc"
    return await cancellable(install(key, directory, binary), TSGO_DOWNLOAD_TIMEOUT)

"""短生命周期的 stdio LSP 客户端。ty 与原生 TypeScript 每批都从磁盘快照主动拉取。"""

import asyncio
import json
import os
import signal
import tempfile
from collections.abc import Coroutine
from contextlib import suppress
from pathlib import Path
from typing import Any

from graphcode.common.runtime import is_cancelled
from graphcode.settings import LSP_FRAME_BYTES, LSP_POLL

LANGUAGES = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescriptreact",
}


class Client:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self.serial = 0

    async def send(self, **fields):
        body = json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False).encode()
        self.writer.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        await self.writer.drain()

    async def receive(self) -> dict:
        header = await self.reader.readuntil(b"\r\n\r\n")
        size = int(
            next(
                line.split(b":", 1)[1]
                for line in header.lower().splitlines()
                if line.startswith(b"content-length:")
            )
        )
        if not 0 < size <= LSP_FRAME_BYTES:
            raise ValueError("语言服务器消息长度异常")
        msg = json.loads(await self.reader.readexactly(size))
        method = msg.get("method")
        params = msg.get("params") or {}
        if method and "id" in msg:
            # 不能让服务端等配置时双方互等,也不允许它通过 applyEdit 替模型写文件。
            if method == "client/registerCapability" and all(
                r["method"] == "workspace/didChangeConfiguration"
                for r in params["registrations"]
            ):
                # 原生 TS 初始化会注册配置监听。单批快照内配置固定,下一批重新读取。
                await self.send(id=msg["id"], result=None)
            elif method == "workspace/configuration":
                await self.send(id=msg["id"], result=[{} for _ in params["items"]])
            else:
                await self.send(
                    id=msg["id"], error={"code": -32601, "message": "Unsupported"}
                )
        return msg

    async def request(self, method: str, params: dict | None):
        self.serial += 1
        await self.send(
            id=self.serial,
            method=method,
            **({} if params is None else {"params": params}),
        )
        while True:
            msg = await self.receive()
            if "method" not in msg and msg.get("id") == self.serial:
                if "error" in msg:
                    raise ValueError(msg["error"]["message"])
                return msg["result"]

    async def check(self, root: Path, files: dict[Path, str], options: dict | None = None):
        init = await self.request(
            "initialize",
            {
                "processId": os.getpid(),
                "rootUri": root.as_uri(),
                "workspaceFolders": [{"uri": root.as_uri(), "name": root.name}],
                "capabilities": {"textDocument": {"diagnostic": {}}},
                **({"initializationOptions": options} if options else {}),
            },
        )
        await self.send(method="initialized", params={})
        for path, text in files.items():
            uri = path.as_uri()
            await self.send(
                method="textDocument/didOpen",
                params={
                    "textDocument": {
                        "uri": uri,
                        "version": 1,
                        "languageId": LANGUAGES[path.suffix],
                        "text": text,
                    }
                },
            )
        provider = init["capabilities"].get("diagnosticProvider")
        if provider is not True and not isinstance(provider, dict):
            raise ValueError("语言服务器不支持主动拉取诊断")
        results = {}
        for path in files:
            uri = path.as_uri()
            report = await self.request(
                "textDocument/diagnostic", {"textDocument": {"uri": uri}}
            )
            results[uri] = report["items"]
        for path in files:
            await self.send(
                method="textDocument/didClose",
                params={"textDocument": {"uri": path.as_uri()}},
            )
        # 原生 TS 会拒绝显式传 null 的 shutdown,无参消息需要省略 params。
        await self.request("shutdown", None)
        await self.send(method="exit")
        return results


def server_env() -> dict[str, str]:
    """语言服务器只拿白名单环境变量,API Key 之类不传给子进程。"""
    env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "TMPDIR", "LANG", "SystemRoot", "USERPROFILE", "TEMP", "TMP")
        if key in os.environ
    }
    # 检查不应触发 uv 联网安装脚本依赖。
    env["UV_OFFLINE"] = "1"
    return env


def log_tail(log) -> str:
    log.seek(max(0, log.seek(0, os.SEEK_END) - 2000))
    return " ".join(log.read().decode("utf-8", errors="replace").split())[-160:]


async def diagnose(
    cmd: list[str],
    root: Path,
    files: dict[Path, str],
    timeout: float,
    options: dict | None = None,
):
    """读写都受截止时间约束,服务端卡在读入大文件时仍能取消。"""
    env = server_env()
    # stderr 落到临时文件:不用另开协程排空管道,崩溃时还能读到原因。
    with tempfile.TemporaryFile() as log:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=root,
            env=env,
            start_new_session=os.name == "posix",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=log,
        )
        assert proc.stdout and proc.stdin
        client = Client(proc.stdout, proc.stdin)

        async def run():
            results = await client.check(root, files, options)
            await proc.wait()
            return results

        try:
            try:
                return await cancellable(run(), timeout)
            except asyncio.IncompleteReadError, ConnectionError:
                # stdout 先关、stderr 还没写完时立刻杀进程会丢掉崩溃原因。
                with suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), 1)
                raise
            finally:
                # 协议中断时也回收进程组,避免遗留工作区监听。
                with suppress(ProcessLookupError):
                    if os.name == "posix":
                        os.killpg(proc.pid, signal.SIGKILL)
                    elif proc.returncode is None:
                        proc.kill()
                await proc.communicate()
        except (asyncio.IncompleteReadError, ConnectionError) as exc:
            raise RuntimeError(
                f"语言服务器异常退出(退出码 {proc.returncode}): {log_tail(log)}"
            ) from exc


async def cancellable[T](coro: Coroutine[Any, Any, T], timeout: float) -> T:
    """下载与诊断共用停止信号,取消后等协程清理完资源再恢复图。"""
    task = asyncio.create_task(coro)
    try:
        async with asyncio.timeout(timeout):
            while not task.done():
                if is_cancelled():
                    raise InterruptedError
                await asyncio.wait([task], timeout=LSP_POLL)
            return task.result()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

"""查看器用的常驻 ty 语言服务器:每个工作区一个进程。

和 agent/lsp.py 的区别:写后诊断每批起一个短命进程就够;查看器要在鼠标悬停时毫秒级响应,
必须常驻。常驻带来一个问题:ty 不自己监听磁盘(实测改了被引用文件后,跳转仍给旧行号),
要靠客户端发 didChangeWatchedFiles,所以每次查询前扫一遍 mtime(见 `_sync`)。
"""

import atexit
import json
import logging
import os
import signal
import subprocess
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import suppress
from pathlib import Path

from graphcode.agent.lsp import server_env
from graphcode.agent.tools.diagnostics import command, ty_options
from graphcode.envs import package_dirs
from graphcode.settings import (
    CODE_SYNC_INTERVAL,
    CODE_TY_DOCS,
    CODE_TY_FRAME_BYTES,
    CODE_TY_SERVERS,
    CODE_TY_TIMEOUT,
)
from graphcode.viewer.files import walk_files

logger = logging.getLogger(__name__)

WATCHED_SUFFIXES = (".py", ".pyi")
WATCHED_NAMES = ("pyproject.toml", "ty.toml")
CREATED, CHANGED, DELETED = 1, 2, 3


# 函数补全后带上括号并把光标放进去。ty 自己判断上下文:实测装饰器、基类列表、except、
# 类型注解、后面已有 `(` 时都不加。单独放在这里,不进 self._options(那份要用来判断环境是否变了)
SERVER_OPTIONS = {"completions": {"completeFunctionParentheses": True}}


class PyLsError(RuntimeError):
    pass


def _scan(root: Path) -> dict[str, tuple[int, int]]:
    stamps = {}
    for entry in walk_files(root):
        if entry.name.endswith(WATCHED_SUFFIXES) or entry.name in WATCHED_NAMES:
            with suppress(OSError):
                stat = entry.stat()
                stamps[entry.path] = (stat.st_mtime_ns, stat.st_size)
    return stamps


def _packages_stamp(root: Path, options: dict | None) -> tuple:
    """换环境、装卸依赖都要整个重启服务器:记下选中的解释器和它 site-packages 的 mtime。"""
    python = options["configuration"]["environment"]["python"] if options else ""
    # 项目 ty 配置可能另指环境,根目录的 .venv 一并盯着
    watched = [*package_dirs(str(root / ".venv")), *(package_dirs(python) if python else [])]
    stamps = [python]
    for path in dict.fromkeys(watched):
        with suppress(OSError):
            stamps.append((str(path), path.stat().st_mtime_ns))
    return tuple(stamps)


class TyServer:
    def __init__(self, root: Path):
        self.root = root
        self.legend: dict = {}
        self._pending: dict[int, Future] = {}
        self._serial = 0
        self._write_lock = threading.Lock()
        # 保证「同步磁盘 → 打开文档 → 发请求」按顺序进管道;等结果不占这把锁
        self._state_lock = threading.Lock()
        self._docs: OrderedDict[Path, tuple[str, int]] = OrderedDict()
        self._stamps = _scan(root)
        self._options = ty_options(root, root)
        self._packages = _packages_stamp(root, self._options)
        self._synced = time.monotonic()
        self.stale = False
        self._proc = subprocess.Popen(
            command(True),
            cwd=root,
            env=server_env(),
            start_new_session=os.name == "posix",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert self._proc.stdin and self._proc.stdout
        self._stdin, self._stdout = self._proc.stdin, self._proc.stdout
        threading.Thread(target=self._read_loop, name="ty-viewer", daemon=True).start()
        try:
            self._initialize()
        except BaseException:
            self.close()
            raise

    def _initialize(self) -> None:
        result = self._wait(
            self._start(
                "initialize",
                {
                    "processId": os.getpid(),
                    "rootUri": self.root.as_uri(),
                    "workspaceFolders": [{"uri": self.root.as_uri(), "name": self.root.name}],
                    "initializationOptions": {**(self._options or {}), **SERVER_OPTIONS},
                    "capabilities": {
                        "workspace": {"didChangeWatchedFiles": {"dynamicRegistration": True}},
                        "textDocument": {
                            "hover": {"contentFormat": ["markdown"]},
                            "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                            "definition": {"linkSupport": True},
                            "typeDefinition": {"linkSupport": True},
                            "completion": {
                                "completionItem": {
                                    "documentationFormat": ["markdown"],
                                    "labelDetailsSupport": True,
                                    "snippetSupport": True,
                                },
                                "contextSupport": True,
                            },
                            "signatureHelp": {
                                "signatureInformation": {
                                    "documentationFormat": ["markdown"],
                                    "parameterInformation": {"labelOffsetSupport": True},
                                }
                            },
                            "codeAction": {
                                "codeActionLiteralSupport": {"codeActionKind": {"valueSet": ["quickfix"]}},
                                "isPreferredSupport": True,
                            },
                            "inlayHint": {},
                            # 声明拉取诊断后 ty 就不再主动推送
                            "diagnostic": {},
                            "semanticTokens": {
                                "requests": {"full": True},
                                "tokenTypes": [],
                                "tokenModifiers": [],
                                "formats": ["relative"],
                            },
                        },
                    },
                },
            )
        )
        self.legend = result["capabilities"]["semanticTokensProvider"]["legend"]
        self._send(method="initialized", params={})

    @property
    def alive(self) -> bool:
        return not self.stale and self._proc.poll() is None

    # ---------------------------------------------------------------- 协议
    def _send(self, **fields) -> None:
        body = json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False).encode()
        with self._write_lock:
            # 大缓冲区可能填满管道,此时持有状态锁的线程连 _wait 都进不去。
            # 看门狗不能取这两把锁,也不能先关 stdin(会等正在写的缓冲区锁)。
            expired = threading.Event()

            def abort_write() -> None:
                expired.set()
                self._kill()

            watchdog = threading.Timer(CODE_TY_TIMEOUT, abort_write)
            watchdog.daemon = True
            watchdog.start()
            try:
                self._stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
                self._stdin.flush()
            except (OSError, ValueError) as exc:
                if not expired.is_set():
                    raise PyLsError("语言服务器已退出") from exc
            finally:
                watchdog.cancel()
            if expired.is_set():
                raise PyLsError("语言服务器写入超时")

    def _read_loop(self) -> None:
        stream = self._stdout
        try:
            while True:
                size = 0
                while (line := stream.readline()) != b"\r\n":
                    if not line:
                        return
                    if line.lower().startswith(b"content-length:"):
                        size = int(line.split(b":", 1)[1])
                if not 0 < size <= CODE_TY_FRAME_BYTES:
                    raise ValueError("语言服务器消息长度异常")
                self._dispatch(json.loads(stream.read(size)))
        except (OSError, ValueError, PyLsError):
            logger.warning("查看器的语言服务器通信中断", exc_info=True)
        finally:
            self.stale = True
            for future in list(self._pending.values()):
                if not future.done():
                    future.set_exception(PyLsError("语言服务器已退出"))

    def _dispatch(self, msg: dict) -> None:
        method = msg.get("method")
        if method is None:
            future = self._pending.pop(msg.get("id"), None)
            if future is None:
                return
            if "error" in msg:
                future.set_exception(PyLsError(msg["error"].get("message", "语言服务器报错")))
            else:
                future.set_result(msg.get("result"))
        elif "id" in msg:
            # 服务端的请求必须回,否则它会一直等;不接受 applyEdit 之类的写操作
            if method in ("client/registerCapability", "window/workDoneProgress/create"):
                self._send(id=msg["id"], result=None)
            elif method == "workspace/configuration":
                self._send(id=msg["id"], result=[{} for _ in msg["params"]["items"]])
            else:
                self._send(id=msg["id"], error={"code": -32601, "message": "Unsupported"})

    def _start(self, method: str, params: dict) -> Future:
        self._serial += 1
        future: Future = Future()
        self._pending[self._serial] = future
        self._send(id=self._serial, method=method, params=params)
        return future

    def _wait(self, future: Future):
        try:
            return future.result(CODE_TY_TIMEOUT)
        except TimeoutError as exc:
            # 卡住的服务器留着只会让后续请求一起超时
            self.stale = True
            raise PyLsError("语言服务器响应超时") from exc

    # ---------------------------------------------------------------- 文档与磁盘同步
    def _sync(self) -> None:
        now = time.monotonic()
        if now - self._synced < CODE_SYNC_INTERVAL:
            return
        self._synced = now
        if _packages_stamp(self.root, ty_options(self.root, self.root)) != self._packages:
            self.stale = True
            return
        stamps = _scan(self.root)
        changes = [(path, DELETED) for path in self._stamps.keys() - stamps.keys()]
        changes += [
            (path, CREATED if path not in self._stamps else CHANGED)
            for path, stamp in stamps.items()
            if self._stamps.get(path) != stamp
        ]
        self._stamps = stamps
        if not changes:
            return
        for path, kind in changes:
            # 已打开的文档以客户端内容为准,磁盘变了要关掉让服务器重新读盘
            if kind != CREATED:
                self._close_doc(Path(path))
        self._send(
            method="workspace/didChangeWatchedFiles",
            params={"changes": [{"uri": Path(path).as_uri(), "type": kind} for path, kind in changes]},
        )

    def _close_doc(self, path: Path) -> None:
        if self._docs.pop(path, None) is not None:
            self._send(method="textDocument/didClose", params={"textDocument": {"uri": path.as_uri()}})

    def _open_doc(self, path: Path, text: str, version: str) -> None:
        current = self._docs.get(path)
        if current and current[0] == version:
            self._docs.move_to_end(path)
            return
        number = current[1] + 1 if current else 1
        uri = path.as_uri()
        if current:
            self._send(
                method="textDocument/didChange",
                params={"textDocument": {"uri": uri, "version": number}, "contentChanges": [{"text": text}]},
            )
        else:
            self._send(
                method="textDocument/didOpen",
                params={"textDocument": {"uri": uri, "version": number, "languageId": "python", "text": text}},
            )
        self._docs[path] = (version, number)
        self._docs.move_to_end(path)
        while len(self._docs) > CODE_TY_DOCS:
            self._close_doc(next(iter(self._docs)))

    def query(self, method: str, path: Path, text: str, version: str, extra: dict | None = None):
        with self._state_lock:
            self._sync()
            if self.stale:
                raise PyLsError("依赖已变化,语言服务器需要重启")
            self._open_doc(path, text, version)
            future = self._start(method, {"textDocument": {"uri": path.as_uri()}, **(extra or {})})
        return self._wait(future)

    def symbols(self, query: str):
        with self._state_lock:
            self._sync()
            if self.stale:
                raise PyLsError("依赖已变化,语言服务器需要重启")
            future = self._start("workspace/symbol", {"query": query})
        return self._wait(future)

    def release(self, path: Path) -> None:
        """丢掉某个文件的编辑器内容,让服务器改回读磁盘。"""
        with self._state_lock:
            self._close_doc(path)

    def _kill(self) -> None:
        self.stale = True
        if self._proc.poll() is not None:
            return
        with suppress(ProcessLookupError, OSError):
            if os.name == "posix":
                os.killpg(self._proc.pid, signal.SIGKILL)
            else:
                self._proc.kill()

    def close(self) -> None:
        self._kill()
        with suppress(subprocess.TimeoutExpired):
            self._proc.wait(2)
        with suppress(OSError):
            self._stdin.close()


_servers: OrderedDict[Path, TyServer] = OrderedDict()
_servers_lock = threading.Lock()


def server_for(root: Path) -> TyServer:
    # 启动放在锁里:实测 initialize 约 20ms,换来同一工作区绝不会起两个进程
    with _servers_lock:
        server = _servers.get(root)
        if server is not None and not server.alive:
            server.close()
            server = None
        if server is None:
            try:
                server = TyServer(root)
            except OSError as exc:
                raise PyLsError(f"语言服务器启动失败: {exc}") from exc
            _servers[root] = server
        _servers.move_to_end(root)
        while len(_servers) > CODE_TY_SERVERS:
            _servers.popitem(last=False)[1].close()
        return server


def _retry[T](root: Path, call: Callable[[TyServer], T]) -> T:
    """服务器死了或过期了就换一个重试一次。"""
    for attempt in (1, 2):
        server = server_for(root)
        try:
            return call(server)
        except PyLsError:
            if attempt == 2 or server.alive:
                raise
    raise AssertionError("unreachable")


def query(root: Path, method: str, path: Path, text: str, version: str, extra: dict | None = None):
    """向该工作区的服务器发一次查询,返回 (结果, legend)。"""
    return _retry(root, lambda server: (server.query(method, path, text, version, extra), server.legend))


def workspace_symbols(root: Path, text: str):
    return _retry(root, lambda server: server.symbols(text))


def drop(root: Path) -> None:
    """工作区换了环境:关掉它的服务器,下次查询用新环境起一个。"""
    with _servers_lock:
        server = _servers.pop(root, None)
    if server is not None:
        server.close()


def release(root: Path, path: Path) -> None:
    """放弃未保存的修改时用;服务器没起过就什么都不做。"""
    with _servers_lock:
        server = _servers.get(root)
    if server is not None and server.alive:
        with suppress(PyLsError):
            server.release(path)


def shutdown_all() -> None:
    with _servers_lock:
        while _servers:
            _servers.popitem()[1].close()


atexit.register(shutdown_all)

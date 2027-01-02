"""网页终端:握手鉴权、真实 shell 的输入输出与回收、环境激活命令。"""

import base64
import os
import shlex
import sys
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import anyio
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from graphcode import envs, terminal
from graphcode.api import security
from graphcode.api.app import app

WINDOWS = sys.platform == "win32"
URL = "/api/terminal/ws"


@pytest.fixture
def client(isolated, monkeypatch):
    # 不读开发机的 shell 启动脚本,结果才稳定
    if not WINDOWS:
        monkeypatch.setenv("SHELL", "/bin/sh")
        monkeypatch.setenv("HOME", str(isolated["workspace"]))
    security.reset_token()
    with TestClient(app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1") as c:
        yield c
    terminal.shutdown_all()


def connect(client, workspace, **kwargs):
    kwargs.setdefault("subprotocols", ["graphcode"])
    headers = {"host": "127.0.0.1:8001", **kwargs.pop("headers", {})}
    return client.websocket_connect(f"{URL}?workspace={workspace}", headers=headers, **kwargs)


def until(socket, marker: bytes = b"", control: str = "", limit: float = 20.0):
    """读到输出里出现 marker 或收到某种控制帧为止。"""
    output = bytearray()
    deadline = time.monotonic() + limit

    async def receive():
        # 与 Starlette 的 receive 一样在 portal 里读,让超时能取消正在等待的读取。
        with anyio.fail_after(max(0, deadline - time.monotonic())):
            return await socket._send_rx.receive()

    while time.monotonic() < deadline:
        try:
            message = socket.portal.call(receive)
        except TimeoutError:
            break
        if data := message.get("bytes"):
            output += data
            socket.send_json({"type": "ack", "bytes": len(data)})
            if marker and marker in output:
                return bytes(output)
        elif text := message.get("text"):
            if control and f'"type":"{control}"' in text:
                return text
            assert '"type":"error"' not in text, text
        else:
            break
    raise AssertionError(f"没等到 {marker or control}: {bytes(output)[-500:]!r}")


def printing(text: str) -> str:
    """输入回显里不含目标字符串、执行结果里才有的命令。"""
    head, tail = text[:2], text[2:]
    if not WINDOWS:
        return f"printf '%s%s\\n' {head} {tail}\r"
    return f'python -c "print(\'{head}\' + \'{tail}\')"\r'


def protocol(token: str) -> str:
    return "token." + base64.urlsafe_b64encode(token.encode()).decode().rstrip("=")


# ---------------------------------------------------------------- 握手鉴权
@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "http://evil.example.com"},
        {"origin": "http://localhost:3000"},
        {"origin": "null"},
        {"host": "evil.example.com"},
    ],
)
def test_cross_site_handshake_is_rejected(client, isolated, headers):
    with pytest.raises(WebSocketDisconnect), connect(client, isolated["workspace"], headers=headers):
        pass


def test_wrong_token_and_query_token_are_not_accepted(client, isolated):
    with (
        pytest.raises(WebSocketDisconnect),
        connect(client, isolated["workspace"], subprotocols=["graphcode", protocol("nope")]),
    ):
        pass
    # 查询参数会进访问日志,WebSocket 不认它
    url = f"{URL}?token={security.current_token()}"
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(url, headers={"host": "192.168.1.2"}):
        pass


def test_lan_handshake_with_token_protocol(client, isolated):
    host = "192.168.1.2:8001"
    with connect(
        client, isolated["workspace"],
        headers={"host": host, "origin": f"http://{host}"},
        subprotocols=["graphcode", protocol(security.current_token())],
    ) as socket:
        assert socket.accepted_subprotocol == "graphcode"
        until(socket, control="ready")


# ---------------------------------------------------------------- 会话
def test_run_command_resize_and_exit(client, isolated):
    with connect(client, isolated["workspace"], headers={"origin": "http://127.0.0.1:8001"}) as socket:
        until(socket, control="ready")
        socket.send_json({"type": "resize", "cols": 100, "rows": 30})
        socket.send_json({"type": "input", "data": printing("gc中文ok")})
        until(socket, "gc中文ok".encode())
        if not WINDOWS:
            socket.send_json({"type": "input", "data": "stty size\r"})
            until(socket, b"30 100")
        socket.send_json({"type": "input", "data": "exit 3\r"})
        assert '"code":3' in until(socket, control="exit")


def test_run_file_uses_workspace_interpreter(client, isolated):
    script = Path(isolated["workspace"]) / "hello world.py"
    script.write_text("import sys\nprint('ran-' + 'ok', len(sys.argv))\n", encoding="utf-8")
    with connect(client, isolated["workspace"]) as socket:
        until(socket, control="ready")
        socket.send_json({"type": "run", "path": script.name})
        until(socket, b"ran-ok 1")


@pytest.mark.skipif(WINDOWS, reason="ConPTY 拿不到前台进程组")
def test_run_while_busy_is_refused(client, isolated):
    (Path(isolated["workspace"]) / "a.py").write_text("print(1)\n", encoding="utf-8")
    with connect(client, isolated["workspace"]) as socket:
        until(socket, control="ready")
        socket.send_json({"type": "input", "data": printing("start") + "sleep 30\r"})
        until(socket, b"start")
        time.sleep(0.5)
        socket.send_json({"type": "run", "path": "a.py"})
        until(socket, control="busy")


@pytest.mark.skipif(WINDOWS, reason="按 POSIX 进程组断言")
def test_disconnect_kills_shell_and_foreground_job(client, isolated):
    import fcntl

    # Linux 上父进程先退时,已经退出的孤儿可能仍有 PID。用内核释放的文件锁判断,
    # 既不依赖 PID 1 何时回收僵尸,也不会在超时后误杀复用该 PID 的其他进程。
    script = Path(isolated["workspace"]) / "hold.py"
    script.write_text("""
import fcntl, signal, time
signal.signal(signal.SIGHUP, signal.SIG_IGN)
with open(__file__) as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print("lock-held", flush=True)
    time.sleep(30)
""", encoding="utf-8")
    with script.open() as lock:
        with connect(client, isolated["workspace"]) as socket:
            until(socket, control="ready")
            command = shlex.join([sys.executable, str(script)])
            socket.send_json({"type": "input", "data": command + "\r"})
            until(socket, b"lock-held")
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                time.sleep(0.05)
        pytest.fail("前台任务没有随终端结束")


@pytest.mark.skipif(WINDOWS, reason="按 POSIX 进程组断言")
@pytest.mark.parametrize("command", ["exit 0", "sleep 30"])
def test_close_never_signals_own_process_group(isolated, monkeypatch, command):
    from graphcode.terminal.posix import PosixTerminal

    sent: list[int] = []
    real = os.killpg

    def spy(group, signum):
        # 先记录再拦:万一回归,测试失败而不是把 pytest 一起杀掉
        sent.append(group)
        if group > 1 and group != os.getpgrp():
            real(group, signum)

    monkeypatch.setattr(os, "killpg", spy)
    term = PosixTerminal(["/bin/sh", "-c", command], str(isolated["workspace"]), dict(os.environ), 80, 24)
    time.sleep(0.5)
    term.close()
    assert sent and all(group > 1 and group != os.getpgrp() for group in sent)
    assert term.proc.poll() is not None


def test_terminal_limit(client, isolated, monkeypatch):
    monkeypatch.setattr("graphcode.terminal.pty.TERMINAL_MAX", 1)
    # 断开与打开下一条连接相邻时,前一个会话必须已经释放名额。
    close = terminal.close_terminal

    def slow_close(term):
        time.sleep(0.15)
        close(term)

    monkeypatch.setattr(terminal, "close_terminal", slow_close)
    with connect(client, isolated["workspace"]) as first:
        until(first, control="ready")
        with connect(client, isolated["workspace"]) as second:
            assert "上限" in until(second, control="error")
    with connect(client, isolated["workspace"]) as replacement:
        until(replacement, control="ready")


# ---------------------------------------------------------------- 激活命令
@pytest.mark.skipif(WINDOWS, reason="Windows 直接改环境变量")
def test_activation_command(tmp_path):
    prefix = tmp_path / "my env"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin" / "activate").write_text("")
    venv = envs.PyEnv("venv", str(prefix), str(prefix / "bin/python"), "x")
    conda = envs.PyEnv("conda", "/opt/envs/dl", "/opt/envs/dl/bin/python", "dl")

    assert envs.activation_command("/bin/zsh", envs.Choice(venv, "project")) == f"source '{prefix}/bin/activate'"
    assert envs.activation_command("/bin/sh", envs.Choice(venv, "manual")).startswith(". ")
    assert envs.activation_command("/bin/bash", envs.Choice(conda, "config")) == (
        'conda activate /opt/envs/dl || export PATH=/opt/envs/dl/bin:"$PATH"'
    )
    # 终端本来就在这个环境里,不用再激活
    assert envs.activation_command("/bin/zsh", envs.Choice(venv, "activated")) == ""
    assert envs.activation_command("/bin/zsh", envs.Choice(None, "none")) == ""


def test_run_during_startup_and_recovery(client, isolated):
    script = Path(isolated["workspace"]) / "ask.py"
    with connect(client, isolated["workspace"]) as socket:
        until(socket, control="ready")
        run = {"type": "run", "path": script.name}
        socket.send_json(run)
        assert '"recoverable":true' in until(socket, control="error")
        script.write_text("print('answer=' + input('waiting>'))\n", encoding="utf-8")
        socket.send_json(run)
        socket.send_json(run)
        until(socket, control="busy")
        until(socket, b"waiting>")
        socket.send_json(run)
        until(socket, control="busy")
        socket.send_json({"type": "input", "data": "hello\r"})
        until(socket, b"answer=hello")
        if not WINDOWS:
            # 等一条手敲命令执行完,保证 shell 已经输出了上一次的完成标记。
            socket.send_json({"type": "input", "data": printing("returned")})
            until(socket, b"returned")
            socket.send_json(run)
            until(socket, b"waiting>")


def test_startup_input_limit_preserves_earlier_bytes(monkeypatch):
    from graphcode.api import routes_terminal

    monkeypatch.setattr(routes_terminal, "TERMINAL_INPUT_MAX", 4)
    session = routes_terminal._Session(Mock(), Mock(), "sh", "")
    assert session.type(b"123")
    assert not session.type("中".encode())
    assert session.type(b"4")
    assert session.queued == b"1234"


def test_silent_receive_times_out(client, isolated):
    with connect(client, isolated["workspace"]) as socket:
        until(socket, control="ready")
        with pytest.raises(AssertionError, match="没等到"):
            until(socket, b"never", limit=0.2)
        socket.send_json({"type": "input", "data": printing("stillalive")})
        until(socket, b"stillalive")


def test_windows_writer_respects_byte_limit_and_order(monkeypatch):
    from graphcode.terminal import windows

    started, release, done = threading.Event(), threading.Event(), threading.Event()
    writes = []

    def write(text):
        writes.append(text)
        if len(writes) == 1:
            started.set()
            release.wait(5)
        else:
            done.set()

    proc = Mock(pid=123, write=write)
    monkeypatch.setattr(windows, "_spawn", Mock(return_value=proc))
    monkeypatch.setattr(windows.subprocess, "run", Mock())
    monkeypatch.setattr(windows, "TERMINAL_INPUT_MAX", 5)
    term = windows.WindowsTerminal([], "", {}, 80, 24)
    try:
        assert not term.busy()
        assert term.write("中".encode())
        assert started.wait(2) and term.busy()
        assert term.write(b"a") and term.write(b"b")
        assert not term.write(b"c")
        release.set()
        assert done.wait(2)
        assert writes == ["中", "ab"]
    finally:
        release.set()
        term.close()
        term._writer.join(2)
    assert not term._writer.is_alive()

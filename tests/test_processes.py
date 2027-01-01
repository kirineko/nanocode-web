"""用真实子进程验证命令退出后资源已释放,避免只检查 shell 的退出码。"""

import os
import sqlite3
import sys
import time
from contextlib import closing

import pytest

from graphcode.agent.tools import shell
from graphcode.jobs import manager


def command(ws, code):
    script = ws / "测试 command.py"
    script.write_text(code, encoding="utf-8")
    return f'"{sys.executable}" "{script.name}"'


def test_command_output_and_exit_code(isolated):
    cmd = command(isolated["workspace"], """
import sys
print("标准输出")
print("错误输出", file=sys.stderr)
sys.exit(7)
""")
    assert shell.run_command(cmd, 10) == (7, "标准输出\n错误输出\n")


@pytest.mark.skipif(os.name != "nt", reason="仅 Windows 使用 cmd.exe")
def test_cmd_shell(monkeypatch):
    monkeypatch.setenv("GRAPHCODE_TEST_VALUE", "hello world")
    assert shell.run_command("echo %GRAPHCODE_TEST_VALUE%", 10) == (0, "hello world\n")


def tree(ws, *, detach=False):
    # 孙进程持有写锁。无论平台是否保留僵尸进程,退出后操作系统都会释放它。
    (ws / "child.py").write_text("""
import os
os.environ["GRAPHCODE_DB"] = "held.db"
import sqlite3, time
from pathlib import Path
db = sqlite3.connect(os.environ["GRAPHCODE_DB"])
db.execute("BEGIN IMMEDIATE")
Path("ready").touch()
time.sleep(30)
""", encoding="utf-8")
    return command(ws, f"""
import subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, "child.py"])
while not Path("ready").exists():
    if child.poll() is not None:
        sys.exit(2)
    time.sleep(0.01)
if not {detach}:
    child.wait()
""")


def assert_released(ws):
    assert (ws / "ready").exists()
    with closing(sqlite3.connect(ws / "held.db", timeout=3)) as db:
        db.execute("BEGIN IMMEDIATE")


@pytest.mark.parametrize("mode", ["cancel", "timeout", "exit"])
def test_command_tree(isolated, monkeypatch, mode):
    ws = isolated["workspace"]
    cmd = tree(ws, detach=mode == "exit")
    if mode == "cancel":
        monkeypatch.setattr(shell, "is_cancelled", (ws / "ready").exists)
        assert shell.run_command(cmd, 10) is None
    elif mode == "timeout":
        with pytest.raises(TimeoutError):
            shell.run_command(cmd, 3)
    else:
        assert shell.run_command(cmd, 10) == (0, "")
    assert_released(ws)


def test_job_tree(isolated, monkeypatch):
    ws = isolated["workspace"]
    jobs = manager.JobManager()
    monkeypatch.setattr(manager, "STARTUP_PROBE_SECONDS", 0.1)
    job, error = jobs.start(tree(ws), cwd=str(ws))
    assert job is not None, error
    try:
        deadline = time.monotonic() + 10
        while not (ws / "ready").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (ws / "ready").exists(), job.tail(10)
        with (
            closing(sqlite3.connect(ws / "held.db", timeout=0)) as db,
            pytest.raises(sqlite3.OperationalError, match="locked"),
        ):
            db.execute("BEGIN IMMEDIATE")

        def fail_stop(proc):
            raise OSError("拒绝访问")

        with monkeypatch.context() as patch:
            patch.setattr(manager, "terminate_process", fail_stop)
            assert not jobs.remove(job.id)
            assert jobs.restart(job.id)[0] is None
            assert jobs.list() == [job] and job.status == "running"
        assert jobs.stop(job.id) == (job, "")
        assert job.status == "stopped"
        assert_released(ws)
    finally:
        jobs.shutdown()

"""输入框 `@路径`:解析、附件限额,以及经真实 worker 后模型与界面各看到什么。"""

import os
from pathlib import Path

import pytest
from conftest import text_chunks

from graphcode import storage
from graphcode.api import worker
from graphcode.api.runtime import EventQueue, Session
from graphcode.common import mentions


def names(text, workspace):
    return [name for name, _ in mentions.find_mentions(text, str(workspace))]


def test_only_existing_paths_are_mentions(isolated):
    ws = isolated["workspace"]
    (ws / "src").mkdir()
    (ws / "src" / "a.py").write_text("x = 1\n")
    (ws / "my notes.txt").write_text("n")
    assert names("看@src/a.py然后解释", ws) == ["src/a.py"]
    assert names("看 @src/a.py, 再看 @src/a.py。", ws) == ["src/a.py"]
    assert names('读 @"my notes.txt" 和 (@src)', ws) == ["my notes.txt", "src"]
    assert names("邮件 bob@src，装饰器 @dataclass，包 @types/node", ws) == []
    assert names("看@src/不存在.py", ws) == []
    (ws / "src" / "中文.py").touch()
    assert names("看@src/中文.py然后解释", ws) == ["src/中文.py"]


def test_multiple_mentions_and_quoted_at(isolated):
    ws = isolated["workspace"]
    for name in ("a.py", "b.py", "x@y.py"):
        (ws / name).touch()
    assert names("比较@a.py和@b.py", ws) == ["a.py", "b.py"]
    assert names('@a.py,@b.py, @"x@y.py"', ws) == ["a.py", "b.py", "x@y.py"]
    assert names("邮箱 someone@a.py", ws) == []


def test_relative_paths_stay_in_workspace(isolated):
    ws = isolated["workspace"]
    (ws / "~").mkdir()
    (ws / "~" / "demo").write_text("local")
    (Path.home() / "demo").write_text("home")
    assert "\nlocal\n" in mentions.mention_attachments("@./~/demo", str(ws))
    assert "\nhome\n" in mentions.mention_attachments("@~/demo", str(ws))
    outside = ws.parent / "other.txt"
    outside.write_text("outside")
    assert not names("@../other.txt", ws)
    assert names(f'@"{outside}"', ws) == [str(outside)]


@pytest.mark.skipif(os.name != "posix", reason="Windows 创建符号链接需要额外权限")
def test_links_are_checked_at_send_time(isolated):
    ws = isolated["workspace"]
    outside = ws.parent / "other.txt"
    outside.write_text("outside")
    (ws / "a.py").touch()
    (ws / "alias").symlink_to(ws / "a.py")
    assert names("@alias @a.py", ws) == ["alias"]
    (ws / "alias").unlink()
    (ws / "alias").symlink_to(outside)
    (ws / "link").symlink_to(ws.parent, target_is_directory=True)
    assert not names("@alias @link/ @link/other.txt", ws)


def test_attachments_for_file_directory_and_binary(isolated):
    ws = isolated["workspace"]
    (ws / "pkg").mkdir()
    (ws / "pkg" / "sub").mkdir()
    (ws / "pkg" / "a.py").write_text("x = 1\n")
    (ws / "pkg" / "node_modules").mkdir()
    (ws / "blob.bin").write_bytes(b"\x00\x01\xff")
    text = mentions.mention_attachments("@pkg/a.py @pkg/ @blob.bin", str(ws))
    assert '<file path="pkg/a.py">\nx = 1\n\n</file>' in text
    assert '<directory path="pkg/">\nsub/\na.py\n</directory>' in text
    assert "(binary file, content not attached)" in text
    assert mentions.mention_attachments("没有提到文件", str(ws)) == ""


def test_large_files_are_cut_at_line_and_total_is_capped(isolated, monkeypatch):
    ws = isolated["workspace"]
    monkeypatch.setattr(mentions, "MENTION_FILE_CHARS", 10)
    monkeypatch.setattr(mentions, "MENTION_MAX_PATHS", 2)
    (ws / "big.txt").write_text("1234\n5678\nrest\n")
    (ws / "b.txt").write_text("abcdefghijkl")
    (ws / "c.txt").write_text("c\n")
    text = mentions.mention_attachments("@big.txt @b.txt @c.txt", str(ws))
    assert "1234\n5678\n... [truncated, read the rest with read(path, offset=3)]" in text
    assert "read(path, offset=1)" in text
    assert "Not attached (limit reached), read them if needed: c.txt" in text


def test_budget_includes_directory_entries_and_notices(isolated, monkeypatch):
    ws = isolated["workspace"]
    monkeypatch.setattr(mentions, "MENTION_TOTAL_CHARS", 600)
    (ws / "big").write_text("x" * 220)
    (ws / "many").mkdir()
    for i in range(20):
        (ws / "many" / (str(i) + "a" * 40)).touch()
    text = mentions.mention_attachments("@big @many/", str(ws))
    assert len(text) <= 600
    assert "0" + "a" * 40 + "\n" in text and "more entries" in text
    assert text.endswith("</directory>\n</attached_files>")
    (ws / "huge").write_text("y" * 1000)
    text = mentions.mention_attachments("@huge @many/ @big", str(ws))
    assert len(text) <= 600 and "truncated" in text and "paths omitted" in text


def test_model_gets_content_while_history_keeps_typed_text(sid, isolated, use_model):
    ws = isolated["workspace"]
    (ws / "a.py").write_text("SECRET_MARKER = 1\n")
    storage.touch_session(sid, message="测试")
    session = Session(sid, workspace=str(ws), auto_title=False)
    model = use_model(text_chunks("好"), text_chunks("好"))

    events = EventQueue()
    assert session.lock.acquire(blocking=False)
    worker.agent_worker(session, events, "解释 @a.py")
    assert "SECRET_MARKER" in str(model.prompts[0])

    # 排队消息走另一条路:交接时同样附带,界面事件与流水只有原文
    session.queued.append({"id": "q1", "mode": "enqueue", "content": "再看 @a.py"})
    session.handing_off, session.queued = session.queued, []
    events = EventQueue()
    session.run_events = events
    worker.enqueue_queued(session, events, None)
    consumed = next(e for e in events.queue if e and e["type"] == "queue_consumed")
    assert consumed["items"][0]["text"] == "再看 @a.py"
    session.run_events = None
    assert session.lock.acquire(blocking=False)
    worker.agent_worker(session, EventQueue(), None)
    assert str(model.prompts[1]).count("SECRET_MARKER") == 2

    history = str(storage.history.page(sid, limit=20))
    assert "解释 @a.py" in history and "再看 @a.py" in history
    assert "SECRET_MARKER" not in history

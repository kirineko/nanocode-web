"""通用文本处理与轻量任务清单(纯函数)。"""

import pytest
from langchain.messages import AIMessage, HumanMessage, ToolMessage

from graphcode.agent.tasks import normalize_tasks, render_tasks, task_snapshot
from graphcode.common.text import (
    estimate_message_tokens,
    estimate_text_tokens,
    image_urls,
    message_text,
    middle_truncate,
    rel_path,
    should_ignore,
    truncate_output,
    user_content,
)
from graphcode.settings import IGNORE_DIRS, MAX_OUTPUT


# ---------------------------------------------------------------- 截断
def test_middle_truncate_short_text_unchanged():
    assert middle_truncate("hello", 10) == "hello"


def test_middle_truncate_keeps_head_and_tail():
    text = "a" * 50
    out = middle_truncate(text, 20)
    assert out.startswith("a" * 10)
    assert out.endswith("a" * 10)
    assert "truncated 30 chars" in out


def test_truncate_output_short_text_unchanged():
    assert truncate_output("x" * 100, limit=MAX_OUTPUT) == "x" * 100


def test_truncate_output_saves_artifact_and_mentions_ref(isolated):
    text = "".join(f"line {i}\n" for i in range(2000))
    out = truncate_output(text, "bash", limit=1000)
    assert "/artifacts/" in out
    assert "artifact_id=" in out
    assert "output truncated" in out
    # 头尾都保留了(头尾各约一半预算)
    assert text[:400] in out
    assert text[-100:] in out
    # 完整内容真落盘了
    name = out.split("artifact_id=/artifacts/")[1].split(" ")[0]
    saved = (isolated["data"] / "artifacts" / "test-session" / name).read_text(encoding="utf-8")
    assert saved == text


def test_truncate_output_rejects_non_positive_limit():
    with pytest.raises(ValueError):
        truncate_output("abc", limit=0)


# ---------------------------------------------------------------- 路径与内容
def test_should_ignore_matches_ignore_dirs():
    assert should_ignore(("src", "node_modules", "x.js"))
    assert should_ignore((".git", "HEAD"))
    assert not should_ignore(("src", "app.py"))
    assert should_ignore(IGNORE_DIRS)


def test_rel_path_inside_and_outside(tmp_path):
    root = tmp_path / "ws"
    inside = root / "a" / "b.py"
    assert rel_path(inside, str(root)) == "a/b.py"
    outside = tmp_path / "other" / "c.py"
    assert rel_path(outside, str(root)) == str(outside)


def test_message_text_handles_str_and_blocks():
    assert message_text("plain") == "plain"
    assert message_text([
        {"type": "text", "text": "hi "},
        {"type": "image_url", "image_url": {"url": "data:..."}},
        {"type": "text", "text": "there"},
    ]) == "hi there"
    assert message_text(123) == ""


def test_image_urls_extracts_both_block_shapes():
    content = [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
        {"type": "image", "url": "data:image/jpeg;base64,BBB"},
        {"type": "image_url", "image_url": "data:image/gif;base64,CCC"},
    ]
    assert image_urls(content) == [
        "data:image/png;base64,AAA",
        "data:image/jpeg;base64,BBB",
        "data:image/gif;base64,CCC",
    ]
    assert image_urls("plain text") == []


def test_user_content_without_images_stays_string():
    assert user_content("hello") == "hello"
    assert user_content("hello", []) == "hello"


def test_user_content_with_images_builds_blocks():
    content = user_content("看图", ["data:image/png;base64,AAA"])
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "看图"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"] == "data:image/png;base64,AAA"


def test_estimate_text_tokens_grows_with_length_and_cjk_is_costlier():
    assert estimate_text_tokens("") == 0
    assert estimate_text_tokens("a" * 100) > 0
    # 中文按 0.55 token/字,英文 0.28:同样长度中文估得更多
    assert estimate_text_tokens("中" * 100) > estimate_text_tokens("a" * 100)


def test_estimate_message_tokens_counts_tool_calls_and_images():
    plain = AIMessage(content="hi")
    with_call = AIMessage(
        content="hi",
        tool_calls=[{"name": "read", "args": {"path": "a.py"}, "id": "c1", "type": "tool_call"}],
    )
    assert estimate_message_tokens(with_call) > estimate_message_tokens(plain)
    with_image = HumanMessage(
        content=[{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]
    )
    assert estimate_message_tokens(with_image) > estimate_message_tokens(HumanMessage(content="x"))


# ---------------------------------------------------------------- 任务清单
def test_normalize_tasks_valid_items_are_trimmed():
    tasks = normalize_tasks([
        {"id": " 1 ", "content": " 读代码 ", "status": "in_progress", "note": " start "},
        {"id": "2", "content": "写测试"},
    ])
    assert tasks == [
        {"id": "1", "content": "读代码", "status": "in_progress", "note": "start"},
        {"id": "2", "content": "写测试", "status": "pending", "note": ""},
    ]


@pytest.mark.parametrize(
    "bad",
    [
        "not a list",
        [1],
        [{"id": "", "content": "x"}],
        [{"id": "1", "content": ""}],
        [{"id": "1", "content": "a"}, {"id": "1", "content": "b"}],
        [{"id": "1", "content": "a", "status": "running"}],
        [
            {"id": "1", "content": "a", "status": "in_progress"},
            {"id": "2", "content": "b", "status": "in_progress"},
        ],
        [{"id": "1", "content": "a" * 161}],
        [{"id": "1", "content": "a", "note": "n" * 161}],
    ],
)
def test_normalize_tasks_rejects_invalid(bad):
    with pytest.raises(ValueError):
        normalize_tasks(bad)


def test_normalize_tasks_rejects_too_many_items():
    items = [{"id": str(i), "content": "x"} for i in range(13)]
    with pytest.raises(ValueError):
        normalize_tasks(items)


def test_task_snapshot_counts_done():
    tasks = normalize_tasks([
        {"id": "1", "content": "a", "status": "done"},
        {"id": "2", "content": "b", "status": "pending"},
        {"id": "3", "content": "c", "status": "in_progress"},
    ])
    snapshot = task_snapshot(tasks)
    assert snapshot["done"] == 1
    assert snapshot["total"] == 3
    assert snapshot["items"] == tasks


def test_render_tasks_empty_and_nonempty():
    assert "任务清单为空" in render_tasks([])
    tasks = normalize_tasks([
        {"id": "1", "content": "读代码", "status": "in_progress", "note": "start"},
        {"id": "2", "content": "写测试", "status": "pending"},
        {"id": "3", "content": "收尾", "status": "done"},
    ])
    text = render_tasks(tasks)
    lines = text.splitlines()
    assert lines[0] == "→ 1 [in_progress] 读代码 — start"
    assert lines[1] == "○ 2 [pending] 写测试"
    assert lines[2] == "✓ 3 [done] 收尾"


def test_tool_message_is_properly_constructible_reports_text():
    msg = ToolMessage(content="ok", tool_call_id="c1", name="read")
    assert message_text(msg.content) == "ok"

"""上下文压缩(compact):needs_compaction / split_history / compact_node / 摘要渲染。"""

from langchain.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langchain_core.messages import RemoveMessage

from graphcode import config
from graphcode.agent import compact
from graphcode.agent.compact import (
    SummaryAttempt,
    compact_node,
    needs_compaction,
    render_for_summary,
    render_history,
)
from graphcode.settings import SUMMARY_MSG_MAX_CHARS


def long_messages(count: int = 30) -> list[AnyMessage]:
    msgs: list[AnyMessage] = []
    for i in range(count):
        msgs.append(HumanMessage(content=f"第 {i} 轮提问 " + "内容" * 80))
        msgs.append(AIMessage(content=f"第 {i} 轮回答 " + "回复" * 80))
    return msgs


def state_with(messages, **extra):
    state = {
        "messages": messages,
        "llm_calls": 1,
        "summary": "",
        "compact_request": None,
        "compaction": None,
        "user_input": None,
        "tool_groups": None,
        "task_list": None,
        "pending_analysis": None,
        "pending_script": None,
    }
    state.update(extra)
    return state


# ---------------------------------------------------------------- needs_compaction
def test_manual_request_always_needs_compaction():
    assert needs_compaction({"messages": [HumanMessage(content="hi")], "compact_request": {"focus": ""}})


def test_short_history_never_needs_compaction():
    assert not needs_compaction(state_with([HumanMessage(content="hi"), AIMessage(content="hello")]))


def test_auto_compaction_triggers_above_threshold(monkeypatch):
    # 把窗口调小,让估算用量跨过 40% 阈值
    monkeypatch.setattr(config, "context_window", lambda name=None: 2_000)
    state = state_with(long_messages(30))
    assert needs_compaction(state)


def test_auto_compaction_respects_global_percent(monkeypatch):
    monkeypatch.setattr(config, "context_window", lambda name=None: 2_000)
    state = state_with(long_messages(30))
    config.set_auto_compact_percent(90)  # 阈值 = 1800 tokens,而估算用量没那么多
    monkeypatch.setattr(config, "context_window", lambda name=None: 20_000)
    assert not needs_compaction(state)


# ---------------------------------------------------------------- 渲染
def test_render_for_summary_includes_roles_and_tool_calls():
    msgs: list[AnyMessage] = [
        HumanMessage(content="帮我读文件"),
        AIMessage(
            content="",
            tool_calls=[{"name": "read", "args": {"path": "a.py"}, "id": "c1", "type": "tool_call"}],
        ),
        ToolMessage(content="文件内容", tool_call_id="c1", name="read"),
    ]
    text = render_for_summary(msgs)
    assert "### User" in text
    assert "帮我读文件" in text
    assert "### Assistant" in text
    assert "read(" in text
    assert "### Tool result (read)" in text
    assert "文件内容" in text


def test_render_for_summary_notes_images():
    msg = HumanMessage(
        content=[{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]
    )
    assert "[1 张图片]" in render_for_summary([msg])


def test_render_history_does_not_truncate_long_messages():
    big = "x" * (SUMMARY_MSG_MAX_CHARS + 5000)
    text = render_history([HumanMessage(content=big)], "")
    assert big in text


def test_render_history_marks_previous_summary():
    text = render_history([HumanMessage(content="a")], "旧摘要")
    assert "Compacted at" in text
    assert "merged into the summary" in text


# ---------------------------------------------------------------- compact_node
def test_compact_node_replaces_messages_and_records_history(isolated, monkeypatch, sid):
    from graphcode.common import runtime

    runtime.set_session_id(sid)
    monkeypatch.setattr(compact, "KEEP_RECENT_MESSAGES", 2)
    monkeypatch.setattr(compact, "KEEP_RECENT_TOKENS", 0)
    monkeypatch.setattr(
        compact, "summarize", lambda *a, **kw: SummaryAttempt(text="这是摘要")
    )
    msgs = long_messages(30)
    out = compact_node(state_with(msgs, compact_request={"focus": "关注测试"}))
    assert out["summary"] == "这是摘要"
    assert out["compact_request"] is None
    compaction = out["compaction"]
    assert compaction["manual"] is True
    assert compaction["skipped"] is False
    assert compaction["focus"] == "关注测试"
    assert compaction["summarized"] > 0
    # messages 第一条是 RemoveMessage(清空旧消息),其余是保留段
    assert isinstance(out["messages"][0], RemoveMessage)
    kept = out["messages"][1:]
    assert kept
    assert len(kept) < len(msgs)
    # 被压掉的原文落盘了
    history_path = compaction["history_path"]
    assert history_path
    from pathlib import Path

    assert Path(history_path).is_file()
    content = Path(history_path).read_text(encoding="utf-8")
    assert "Compacted at" in content
    assert "第 0 轮提问" in content


def test_compact_node_keeps_task_list(isolated, monkeypatch):
    from graphcode.common import runtime

    runtime.set_session_id("test-session")
    monkeypatch.setattr(compact, "KEEP_RECENT_MESSAGES", 2)
    monkeypatch.setattr(compact, "KEEP_RECENT_TOKENS", 0)
    monkeypatch.setattr(compact, "summarize", lambda *a, **kw: SummaryAttempt(text="摘要"))
    task_list = {"items": [{"id": "1", "content": "a", "status": "done", "note": ""}], "done": 1, "total": 1}
    out = compact_node(state_with(long_messages(20), compact_request={"focus": ""}, task_list=task_list))
    assert out["task_list"] == task_list


def test_compact_node_skips_when_history_too_short():
    msgs = [HumanMessage(content="hi"), AIMessage(content="hello")]
    out = compact_node(state_with(msgs, compact_request={"focus": ""}))
    compaction = out["compaction"]
    assert compaction["skipped"] is True
    assert "messages" not in out  # 不改动消息
    assert out["compact_request"] is None


def test_compact_node_raises_when_summary_empty(monkeypatch):
    from graphcode.common import runtime

    runtime.set_session_id("test-session")
    monkeypatch.setattr(compact, "KEEP_RECENT_MESSAGES", 2)
    monkeypatch.setattr(compact, "KEEP_RECENT_TOKENS", 0)
    monkeypatch.setattr(
        compact, "summarize", lambda *a, **kw: SummaryAttempt(text="", finish_reason="length")
    )
    import pytest

    with pytest.raises(RuntimeError, match="摘要生成失败"):
        compact_node(state_with(long_messages(20), compact_request={"focus": ""}))


def test_summary_attempt_diagnosis_and_truncated():
    attempt = SummaryAttempt(text="", finish_reason="length", reasoning_chars=12, tool_calls=1)
    assert attempt.truncated is True
    text = attempt.diagnosis()
    assert "finish_reason=length" in text
    assert "12" in text
    assert "1" in text
    assert SummaryAttempt(text="ok").truncated is False

"""历史修复与切分:ensure_tool_results / repair_empty_assistant / group_messages / split_history。

这些函数守着「发给模型的 messages 一定合法」这条底线(少一条 ToolMessage 就是 400)。
"""

from typing import Any, cast

from langchain.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage

from graphcode.agent.history import (
    ensure_tool_results,
    evict_old_tool_results,
    group_messages,
    pending_tool_call,
    repair_empty_assistant,
    shrink_old_tool_args,
    split_history,
)
from graphcode.settings import (
    EMPTY_REPLY_PLACEHOLDER,
    INTERRUPTED_TOOL_RESULT,
    MALFORMED_TOOL_RESULT,
)


def ai_call(call_id: str, name: str = "read", **args: Any) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {"name": name, "args": args or {"path": "a.py"}, "id": call_id, "type": "tool_call"}
        ],
    )


def tool_result(call_id: str, content: str = "ok", name: str = "read") -> ToolMessage:
    return ToolMessage(content=content, tool_call_id=call_id, name=name)


def ai_with_bad_call(bad_id: str | None) -> AIMessage:
    """带一条 invalid_tool_calls(模型把 arguments 写成坏 JSON)的消息。"""
    bad = {"name": "read", "args": "{bad", "id": bad_id, "error": "bad json"}
    return AIMessage(content="", invalid_tool_calls=[cast(Any, bad)])


# ---------------------------------------------------------------- ensure_tool_results
def test_complete_history_untouched():
    msgs: list[AnyMessage] = [HumanMessage(content="hi"), ai_call("c1"), tool_result("c1")]
    out = ensure_tool_results(msgs)
    assert [type(m) for m in out] == [HumanMessage, AIMessage, ToolMessage]
    tool_msgs = [m for m in out if isinstance(m, ToolMessage)]
    assert tool_msgs[0].content == "ok"


def test_missing_tool_result_is_filled_with_interrupted():
    msgs: list[AnyMessage] = [HumanMessage(content="hi"), ai_call("c1")]
    out = ensure_tool_results(msgs)
    assert len(out) == 3
    last = out[-1]
    assert isinstance(last, ToolMessage)
    assert last.tool_call_id == "c1"
    assert last.content == INTERRUPTED_TOOL_RESULT
    # 不修改原列表
    assert len(msgs) == 2


def test_orphan_tool_message_is_dropped():
    msgs: list[AnyMessage] = [HumanMessage(content="hi"), tool_result("ghost")]
    out = ensure_tool_results(msgs)
    assert not any(isinstance(m, ToolMessage) for m in out)


def test_existing_result_is_preserved_not_replaced():
    msgs: list[AnyMessage] = [ai_call("c1"), tool_result("c1", "real")]
    out = ensure_tool_results(msgs)
    results = [m.content for m in out if isinstance(m, ToolMessage)]
    assert results == ["real"]


def test_multiple_tool_calls_get_paired_results_in_order():
    ai = AIMessage(
        content="",
        tool_calls=[
            {"name": "read", "args": {"path": "a"}, "id": "c1", "type": "tool_call"},
            {"name": "read", "args": {"path": "b"}, "id": "c2", "type": "tool_call"},
        ],
    )
    msgs: list[AnyMessage] = [ai, tool_result("c1", "one")]
    out = ensure_tool_results(msgs)
    results = {m.tool_call_id: m.content for m in out if isinstance(m, ToolMessage)}
    assert results == {"c1": "one", "c2": INTERRUPTED_TOOL_RESULT}


def test_invalid_tool_calls_with_id_get_malformed_result():
    msgs: list[AnyMessage] = [HumanMessage(content="hi"), ai_with_bad_call("bad1")]
    out = ensure_tool_results(msgs)
    results = [m for m in out if isinstance(m, ToolMessage)]
    assert len(results) == 1
    assert results[0].tool_call_id == "bad1"
    assert results[0].content == MALFORMED_TOOL_RESULT


def test_invalid_tool_call_without_id_not_paired():
    out = ensure_tool_results([ai_with_bad_call(None)])
    assert not any(isinstance(m, ToolMessage) for m in out)


def test_invalid_tool_call_with_existing_result_kept():
    msgs: list[AnyMessage] = [ai_with_bad_call("bad1"), tool_result("bad1", "real")]
    out = ensure_tool_results(msgs)
    results = [m.content for m in out if isinstance(m, ToolMessage)]
    assert results == ["real"]


# ---------------------------------------------------------------- repair_empty_assistant
def test_empty_assistant_gets_placeholder():
    msgs: list[AnyMessage] = [HumanMessage(content="hi"), AIMessage(content="")]
    out, changed = repair_empty_assistant(msgs)
    fixed = out[1]
    assert isinstance(fixed, AIMessage) and fixed.content == EMPTY_REPLY_PLACEHOLDER
    assert len(changed) == 1


def test_non_empty_assistant_untouched():
    msgs: list[AnyMessage] = [AIMessage(content="answer")]
    out, changed = repair_empty_assistant(msgs)
    first = out[0]
    assert isinstance(first, AIMessage) and first.content == "answer"
    assert changed == []


def test_assistant_with_tool_calls_untouched():
    msgs: list[AnyMessage] = [ai_call("c1")]
    out, changed = repair_empty_assistant(msgs)
    assert out[0] is msgs[0]
    assert changed == []


def test_placeholder_replaces_whitespace_only_content():
    msgs: list[AnyMessage] = [AIMessage(content="  \n ")]
    out, changed = repair_empty_assistant(msgs)
    fixed = out[0]
    assert isinstance(fixed, AIMessage) and fixed.content == EMPTY_REPLY_PLACEHOLDER
    assert len(changed) == 1


# ---------------------------------------------------------------- pending_tool_call
def test_pending_tool_call_finds_unanswered():
    msgs: list[AnyMessage] = [HumanMessage(content="hi"), ai_call("c1")]
    call = pending_tool_call(msgs)
    assert call is not None and call["id"] == "c1"


def test_pending_tool_call_none_when_answered():
    msgs: list[AnyMessage] = [HumanMessage(content="hi"), ai_call("c1"), tool_result("c1")]
    assert pending_tool_call(msgs) is None


def test_pending_tool_call_stops_at_last_human():
    msgs: list[AnyMessage] = [ai_call("old"), HumanMessage(content="new turn")]
    assert pending_tool_call(msgs) is None


def test_pending_tool_call_returns_first_unanswered_of_two():
    ai = AIMessage(
        content="",
        tool_calls=[
            {"name": "read", "args": {}, "id": "c1", "type": "tool_call"},
            {"name": "read", "args": {}, "id": "c2", "type": "tool_call"},
        ],
    )
    msgs: list[AnyMessage] = [ai, tool_result("c1")]
    call = pending_tool_call(msgs)
    assert call is not None and call["id"] == "c2"


# ---------------------------------------------------------------- group_messages
def test_group_messages_keeps_ai_with_its_tool_results():
    msgs: list[AnyMessage] = [
        HumanMessage(content="hi"), ai_call("c1"), tool_result("c1"), ai_call("c2"),
    ]
    groups = group_messages(msgs)
    assert [len(g) for g in groups] == [1, 2, 1]
    assert isinstance(groups[1][0], AIMessage) and isinstance(groups[1][1], ToolMessage)


# ---------------------------------------------------------------- split_history
def test_split_history_small_history_has_nothing_to_compress():
    msgs: list[AnyMessage] = [HumanMessage(content="a"), AIMessage(content="b")]
    old, recent = split_history(msgs, keep_messages=10, keep_tokens=1000)
    assert old == []
    assert recent == msgs


def test_split_history_keeps_recent_and_cuts_at_group_boundary():
    msgs: list[AnyMessage] = []
    for i in range(30):
        msgs.append(HumanMessage(content=f"u{i} " + "x" * 400))
        msgs.append(ai_call(f"c{i}"))
        msgs.append(tool_result(f"c{i}", "y" * 400))
    old, recent = split_history(msgs, keep_messages=4, keep_tokens=0)
    assert old and recent
    # 切点不能把 ai_call 和它的 ToolMessage 分开
    if isinstance(recent[0], AIMessage):
        assert isinstance(recent[1], ToolMessage)
    # 待压缩段 + 保留段 = 全量,顺序不变
    assert old + recent == msgs


def test_split_history_recent_starts_with_human_when_budget_allows():
    msgs: list[AnyMessage] = [HumanMessage(content="first"), AIMessage(content="reply")]
    for i in range(6):
        msgs.append(HumanMessage(content=f"q{i}"))
        msgs.append(AIMessage(content=f"a{i}"))
    old, recent = split_history(msgs, keep_messages=4, keep_tokens=0)
    assert isinstance(recent[0], HumanMessage)
    assert old + recent == msgs


# ---------------------------------------------------------------- 旧工具参数/结果替身
def test_evict_old_tool_results_noop_under_budget():
    msgs: list[AnyMessage] = [ai_call("c1"), tool_result("c1", "small")]
    out, replaced = evict_old_tool_results(msgs, budget=10**6, keep_budget=10**6)
    assert replaced == []
    assert out == msgs


def test_evict_old_tool_results_replaces_old_big_result_with_stub():
    big = "长" * 5000
    msgs: list[AnyMessage] = [
        ai_call("c1"), tool_result("c1", big, name="bash"),
        ai_call("c2"), tool_result("c2", "small"),
    ]
    out, replaced = evict_old_tool_results(msgs, budget=1000, keep_budget=200)
    assert len(replaced) == 1
    new_msg = out[1]
    assert isinstance(new_msg, ToolMessage)
    assert "elided" in str(new_msg.content)
    assert len(str(new_msg.content)) < len(big)
    assert new_msg.id == msgs[1].id  # 保留原 id(原位替换)


def test_shrink_old_tool_args_only_touches_answered_calls():
    ai = AIMessage(
        content="",
        id="m1",
        tool_calls=[
            {"name": "write", "args": {"path": "a.py", "content": "x" * 5000}, "id": "c1", "type": "tool_call"},
        ],
    )
    unanswered = AIMessage(
        content="",
        id="m2",
        tool_calls=[
            {"name": "write", "args": {"path": "b.py", "content": "y" * 5000}, "id": "c2", "type": "tool_call"},
        ],
    )
    msgs: list[AnyMessage] = [ai, tool_result("c1"), unanswered]
    out, changed = shrink_old_tool_args(msgs, budget=100, keep_budget=0, max_chars=100)
    assert [m.id for m in changed] == ["m1"]
    first = out[0]
    assert isinstance(first, AIMessage)
    shrunk = first.tool_calls[0]["args"]["content"]
    assert "argument elided" in shrunk
    # 没结果的调用原样保留,参数不能截(否则工具收到残缺参数)
    third = out[2]
    assert isinstance(third, AIMessage)
    assert third.tool_calls[0]["args"]["content"] == "y" * 5000


def test_shrink_old_tool_args_noop_under_budget():
    ai = AIMessage(
        content="",
        id="m1",
        tool_calls=[
            {"name": "write", "args": {"path": "a.py", "content": "x" * 500}, "id": "c1", "type": "tool_call"},
        ],
    )
    msgs: list[AnyMessage] = [ai, tool_result("c1")]
    out, changed = shrink_old_tool_args(msgs, budget=10**6, keep_budget=10**6, max_chars=100)
    assert changed == []
    assert out[0] is ai

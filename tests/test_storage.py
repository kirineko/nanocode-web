"""SQLite 持久化层:会话元数据、界面历史流水、用量累计、checkpoint 辅助。"""

import time

from langchain.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages import BaseMessage

from graphcode import storage
from graphcode.common import notices
from graphcode.storage import history, usage
from graphcode.storage.db import strip_reasoning_content


# ---------------------------------------------------------------- sessions
def test_touch_session_derives_title_and_defaults(sid):
    storage.touch_session(sid, "  第一条   消息  ")
    meta = storage.get_session(sid)
    assert meta is not None
    assert meta["title"] == "第一条 消息"
    assert meta["status"] == storage.STATUS_IDLE
    assert meta["approval_required"] is False
    assert meta["code_mode"] is False
    assert meta["provider"] == ""
    assert meta["reasoning_effort"] == storage.DEFAULT_REASONING_EFFORT


def test_derive_title_truncates_and_collapses():
    assert storage.derive_title("a\n  b   c") == "a b c"
    long = "字" * 100
    title = storage.derive_title(long)
    assert len(title) == storage.db.TITLE_MAX + 1  # 60 字 + 省略号
    assert title.endswith("…")


def test_touch_session_keeps_title_and_updates_status(sid):
    storage.touch_session(sid, "旧标题")
    storage.touch_session(sid, "新标题", status=storage.STATUS_RUNNING)
    meta = storage.get_session(sid)
    assert meta is not None
    assert meta["title"] == "旧标题"  # 已有标题不覆盖
    assert meta["status"] == storage.STATUS_RUNNING


def test_session_setters_update_columns(sid):
    storage.touch_session(sid, "hi")
    storage.set_approval_required(sid, True)
    storage.set_reasoning_effort(sid, "max")
    storage.set_workspace(sid, "/tmp/ws")
    storage.set_code_mode(sid, True)
    storage.set_provider(sid, "local")
    storage.set_title(sid, "改名了")
    meta = storage.get_session(sid)
    assert meta is not None
    assert meta["approval_required"] is True
    assert meta["reasoning_effort"] == "max"
    assert meta["workspace"] == "/tmp/ws"
    assert meta["code_mode"] is True
    assert meta["provider"] == "local"
    assert meta["title"] == "改名了"


def test_session_setters_ignore_missing_session(sid):
    # 会话不存在时静默忽略(并发删除时不清脏数据)
    storage.set_title(sid + "-nope", "x")
    assert storage.get_session(sid + "-nope") is None


def test_list_sessions_orders_by_updated_at(sid):
    other = sid + "-2"
    storage.touch_session(sid, "a")
    storage.touch_session(other, "b")
    # 手动把第一个的 updated_at 调新,确认按它倒序
    conn = storage.db._conn
    with conn:
        conn.execute("UPDATE sessions SET updated_at = ? WHERE session_id = ?", (time.time() + 100, sid))
    listed = [s["session_id"] for s in storage.list_sessions()]
    assert listed.index(sid) < listed.index(other)


def test_delete_session_cleans_metadata_and_records(sid):
    storage.touch_session(sid, "hi")
    history.append(sid, [HumanMessage(content="你好")])
    usage.record(sid, {"input_tokens": 10, "output_tokens": 5})
    notices.publish(sid, {"id": "n1"})
    assert storage.delete_session(sid) is True
    assert storage.get_session(sid) is None
    assert history.bounds(sid)["total"] == 0
    assert usage.get(sid)["calls"] == 0
    assert notices.take(sid) == []
    assert storage.delete_session(sid) is False


# ---------------------------------------------------------------- 历史流水
def test_append_serializes_and_dedupes(sid):
    msgs: list[BaseMessage] = [
        HumanMessage(content="你好"),
        AIMessage(content="我在", id="ai-1"),
        ToolMessage(content="结果", tool_call_id="c1", name="read"),
    ]
    assert history.append(sid, msgs) == 3
    # 重放同一批消息(恢复运行时节点会重跑):按去重键跳过,不重复追加
    assert history.append(sid, msgs) == 0
    records = history.after(sid, 0)
    assert [r["kind"] for r in records] == ["human", "ai", "tool"]
    assert [r["seq"] for r in records] == [1, 2, 3]


def test_append_skips_unknown_and_empty_ai(sid):
    # 空正文无调用的 AIMessage 是毒消息,不写进界面流水
    assert history.append(sid, [AIMessage(content="")]) == 0
    assert history.append(sid, [SystemMessage(content="普通系统消息")]) == 0
    assert history.bounds(sid)["total"] == 0


def test_serialize_keeps_reasoning_and_tool_calls():
    msg = AIMessage(
        content="",
        id="ai-1",
        additional_kwargs={"reasoning_content": "先想想"},
        tool_calls=[{"name": "read", "args": {"path": "a.py"}, "id": "c1", "type": "tool_call"}],
    )
    record = history.serialize(msg)
    assert record is not None
    assert record["kind"] == "ai"
    assert record["reasoning"] == "先想想"
    assert record["tool_calls"] == [{"id": "c1", "name": "read", "args": {"path": "a.py"}}]


def test_human_with_images_serialized(sid):
    msg = HumanMessage(
        content=[
            {"type": "text", "text": "看图"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
        ]
    )
    history.append(sid, [msg])
    record = history.after(sid, 0)[0]
    assert record["text"] == "看图"
    assert record["images"] == ["data:image/png;base64,AAA"]


def test_after_returns_only_newer_records(sid):
    history.append(sid, [HumanMessage(content="a"), AIMessage(content="b")])
    records = history.after(sid, 1)
    assert [r["seq"] for r in records] == [2]


def test_bounds_reports_total_and_seq_range(sid):
    history.append(sid, [HumanMessage(content="a"), AIMessage(content="b")])
    b = history.bounds(sid)
    assert b == {"total": 2, "first_seq": 1, "last_seq": 2}
    assert history.bounds("empty-" + sid) == {"total": 0, "first_seq": 0, "last_seq": 0}


def test_page_by_turns_returns_last_turn_with_context(sid):
    for i in range(3):
        history.append(sid, [
            HumanMessage(content=f"q{i}"),
            AIMessage(content="", id=f"ai{i}", tool_calls=[
                {"name": "read", "args": {}, "id": f"c{i}", "type": "tool_call"}
            ]),
            ToolMessage(content=f"r{i}", tool_call_id=f"c{i}", name="read"),
        ])
    page = history.page(sid, limit=100, turns=1)
    kinds = [p["kind"] for p in page]
    # 只取最近一个提问:human + ai + tool
    assert kinds == ["human", "ai", "tool"]
    assert page[0]["text"] == "q2"


def test_delete_history_only_affects_that_session(sid):
    other = sid + "-b"
    history.append(sid, [HumanMessage(content="a")])
    history.append(other, [HumanMessage(content="b")])
    history.delete(sid)
    assert history.bounds(sid)["total"] == 0
    assert history.bounds(other)["total"] == 1


# ---------------------------------------------------------------- 用量
def test_usage_record_accumulates(sid):
    usage.record(sid, {"input_tokens": 100, "output_tokens": 20})
    usage.record(sid, {
        "input_tokens": 300,
        "output_tokens": 30,
        "input_token_details": {"cache_read": 200},
    })
    data = usage.get(sid)
    assert data == {
        "calls": 2,
        "input_tokens": 400,
        "cache_hit_tokens": 200,
        "output_tokens": 50,
        "hit_rate": 50.0,
    }


def test_usage_numbers_rejects_empty_or_invalid():
    assert usage.usage_numbers(None) is None
    assert usage.usage_numbers({}) is None
    assert usage.usage_numbers({"input_tokens": 0, "output_tokens": 0}) is None
    assert usage.usage_numbers({"input_tokens": 10, "output_tokens": 0}) == (10, 0, 0)


def test_usage_clamps_cache_hit_to_input():
    assert usage.usage_numbers({
        "input_tokens": 10, "output_tokens": 0,
        "input_token_details": {"cache_read": 99},
    }) == (10, 10, 0)


def test_usage_get_missing_session_is_zero(sid):
    data = usage.get("missing-" + sid)
    assert data == {"calls": 0, "input_tokens": 0, "cache_hit_tokens": 0, "output_tokens": 0, "hit_rate": 0.0}


# ---------------------------------------------------------------- 写 checkpoint 前剥思考内容
def test_strip_reasoning_content_keeps_current_turn_only():
    old = AIMessage(content="", id="a1", additional_kwargs={"reasoning_content": "旧思考"})
    cur = AIMessage(content="", id="a2", additional_kwargs={"reasoning_content": "本轮思考"})
    msgs = [HumanMessage(content="q1"), old, HumanMessage(content="q2"), cur]
    stripped, changed = strip_reasoning_content(msgs)
    assert changed is True
    by_id = {m.id: m for m in stripped if isinstance(m, AIMessage)}
    assert "reasoning_content" not in (by_id["a1"].additional_kwargs or {})
    assert by_id["a2"].additional_kwargs["reasoning_content"] == "本轮思考"


def test_strip_reasoning_content_noop_returns_same_list():
    msgs = [HumanMessage(content="q"), AIMessage(content="a", id="a1")]
    stripped, changed = strip_reasoning_content(msgs)
    assert changed is False
    assert stripped is msgs


def test_strip_reasoning_content_without_any_human_strips_all():
    msg = AIMessage(content="a", id="a1", additional_kwargs={"reasoning_content": "x"})
    stripped, changed = strip_reasoning_content([msg])
    assert changed is True
    assert "reasoning_content" not in (stripped[0].additional_kwargs or {})


# ---------------------------------------------------------------- artifacts 登记
def test_artifact_registry_roundtrip(sid):
    storage.db.register_artifact(sid, "out.txt", "digest123")
    assert storage.db.artifact_digest(sid, "out.txt") == "digest123"
    assert storage.db.artifact_digest(sid, "missing.txt") is None
    assert storage.db.artifact_digest("other-" + sid, "out.txt") is None


def test_prune_checkpoints_keeps_newest(sid):
    """只保留每个会话最新 KEEP_CHECKPOINTS 个 checkpoint(库不涨到几 GB)。"""
    conn = storage.db._conn
    with conn:
        for i in range(6):
            conn.execute(
                "INSERT OR REPLACE INTO checkpoints "
                "(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) "
                "VALUES (?, '', ?, NULL, 'json', ?, '{}')",
                (sid, f"{i:06d}", "{}"),
            )
    removed = storage.prune_checkpoints(sid, keep=3)
    assert removed >= 3
    kept = [
        row[0] for row in conn.execute(
            "SELECT checkpoint_id FROM checkpoints WHERE thread_id = ? ORDER BY checkpoint_id",
            (sid,),
        ).fetchall()
    ]
    assert kept == ["000003", "000004", "000005"]


def test_strip_checkpoint_only_touches_messages_channel():
    """checkpoint 的 channel_values.messages 里上一轮的思考内容在落盘前被剥掉。"""
    old = AIMessage(content="", id="a1", additional_kwargs={"reasoning_content": "x"})
    payload = {
        "channel_values": {
            "messages": [HumanMessage(content="q"), old, HumanMessage(content="q2")],
        },
        "other": {"keep": "me"},
    }
    out = storage.db.strip_checkpoint(payload)
    cleaned = [m for m in out["channel_values"]["messages"] if isinstance(m, AIMessage)]
    assert cleaned[0].additional_kwargs == {}
    assert out["other"] == {"keep": "me"}


def test_strip_checkpoint_noop_returns_same_object():
    payload = {"channel_values": {"messages": [HumanMessage(content="q")]}}
    assert storage.db.strip_checkpoint(payload) is payload
    assert storage.db.strip_checkpoint("not a dict") == "not a dict"

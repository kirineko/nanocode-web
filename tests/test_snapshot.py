"""快照/事件翻译(api/snapshot.py 与 api/worker.py 的纯函数部分)。"""

import queue

from langchain.messages import AIMessage, HumanMessage, ToolMessage

from graphcode.api import snapshot
from graphcode.api.worker import (
    emit_chunk,
    emit_compaction,
    emit_interrupt,
    emit_tool_ends,
    emit_tool_starts,
)
from graphcode.settings import CANCELLED_TOOL_RESULT


class Intr:
    def __init__(self, value):
        self.value = value


# ---------------------------------------------------------------- approval_payload
def test_approval_payload_whitelists_known_fields():
    payload = snapshot.approval_payload(
        {
            "reason": "approval",
            "tool_call_id": "c1",
            "name": "write",
            "args": {"path": "a.py"},
            "rule": "path",
            "target": "/etc/x",
            "parent_id": "p1",
            "secret": "should-not-leak",
        }
    )
    assert payload == {
        "id": "c1",
        "name": "write",
        "args": {"path": "a.py"},
        "rule": "path",
        "target": "/etc/x",
        "parent_id": "p1",
    }
    assert "secret" not in payload


def test_approval_payload_minimal():
    assert snapshot.approval_payload({}) == {"id": "", "name": "", "args": {}}


# ---------------------------------------------------------------- 挂起识别
class Snap:
    """模拟 LangGraph 快照(next / interrupts / tasks 三个字段)。"""

    def __init__(self, next_=(), interrupts=(), tasks=()):
        self.next = next_
        self.interrupts = interrupts
        self.tasks = tasks


def test_pending_work_checks_next_and_interrupts():
    assert snapshot._pending_work(None) is False
    assert snapshot._pending_work(Snap()) is False
    assert snapshot._pending_work(Snap(next_=("tool_node",))) is True
    assert snapshot._pending_work(Snap(interrupts=(Intr({"reason": "stopped by user"}),))) is True


def test_pending_approval_only_from_approval_interrupt():
    assert snapshot._pending_approval(Snap(interrupts=(Intr({"reason": "stopped by user"}),))) is None
    snap = Snap(
        interrupts=(Intr({"reason": "approval", "tool_call_id": "c1", "name": "bash", "args": {}}),)
    )
    got = snapshot._pending_approval(snap)
    assert got is not None and got["id"] == "c1"


# ---------------------------------------------------------------- records_to_turns
def test_records_to_turns_basic_dialogue():
    records = [
        {"seq": 1, "kind": "human", "text": "你好"},
        {"seq": 2, "kind": "ai", "text": "你好呀", "reasoning": "先问好"},
    ]
    turns, tool_results = snapshot.records_to_turns(records)
    assert [t["role"] for t in turns] == ["user", "assistant"]
    assistant_parts = turns[1]["parts"]
    assert [p["kind"] for p in assistant_parts] == ["reasoning", "text"]
    assert tool_results == []


def test_records_to_turns_matches_tool_result_to_call():
    records = [
        {"seq": 1, "kind": "human", "text": "读文件"},
        {
            "seq": 2,
            "kind": "ai",
            "text": "",
            "tool_calls": [{"id": "c1", "name": "read", "args": {"path": "a.py"}}],
        },
        {"seq": 3, "kind": "tool", "tool_call_id": "c1", "name": "read", "result": "内容"},
    ]
    turns, tool_results = snapshot.records_to_turns(records)
    tool_parts = [p for t in turns for p in t["parts"] if p["kind"] == "tool"]
    assert tool_parts[0]["result"] == "内容"
    assert tool_results == []


def test_records_to_turns_unmatched_tool_result_returned_separately():
    records = [{"seq": 1, "kind": "tool", "tool_call_id": "ghost", "name": "read", "result": "x"}]
    turns, tool_results = snapshot.records_to_turns(records)
    assert turns == []
    assert tool_results[0]["id"] == "ghost"


def test_records_to_turns_marks_cancelled_and_unfinished():
    records = [
        {"seq": 1, "kind": "human", "text": "q"},
        {"seq": 2, "kind": "ai", "text": "", "tool_calls": [{"id": "c1", "name": "bash", "args": {}}]},
    ]
    turns, _ = snapshot.records_to_turns(records, mark_paused=True)
    part = turns[-1]["parts"][0]
    assert part.get("paused") is True
    assert "result" not in part

    turns, _ = snapshot.records_to_turns(records)
    part = turns[-1]["parts"][0]
    assert part.get("cancelled") is True
    assert part["result"] == snapshot.INTERRUPTED_TOOL_RESULT

    turns, _ = snapshot.records_to_turns(records, mark_running=True)
    assert turns[-1]["parts"][0].get("running") is True


# ---------------------------------------------------------------- worker emit
def test_emit_compaction_translates_fields():
    events: queue.Queue = queue.Queue()
    emit_compaction(events, {"compaction": {"manual": True, "summarized": 5, "kept": 2, "tokens_before": 100, "tokens_after": 40}})
    event = events.get_nowait()
    assert event["type"] == "compaction"
    assert event["manual"] is True
    assert event["summarized"] == 5
    assert event["tokens_after"] == 40
    emit_compaction(events, {})
    assert events.empty()


def test_emit_tool_starts_dedupes_by_ai_message_id():
    events: queue.Queue = queue.Queue()
    msg = AIMessage(
        content="",
        id="ai-1",
        tool_calls=[{"name": "read", "args": {"path": "a"}, "id": "c1", "type": "tool_call"}],
    )
    announced: set[str | None] = set()
    emit_tool_starts(events, [msg], announced)
    emit_tool_starts(events, [msg], announced)  # 同一消息重放不再广播
    got = []
    while not events.empty():
        got.append(events.get_nowait())
    assert len(got) == 1
    assert got[0] == {"type": "tool_start", "id": "c1", "name": "read", "args": {"path": "a"}}


def test_emit_tool_ends_emits_tool_end_and_tokens():
    events: queue.Queue = queue.Queue()
    emit_tool_ends(
        events,
        [
            ToolMessage(content="结果", tool_call_id="c1", name="read"),
            AIMessage(content="顺带一句"),
        ],
    )
    got = []
    while not events.empty():
        got.append(events.get_nowait())
    assert got[0]["type"] == "tool_end"
    assert got[0]["result"] == "结果"
    assert got[0]["cancelled"] is False
    assert got[1] == {"type": "token", "content": "顺带一句"}


def test_emit_tool_ends_flags_cancelled():
    events: queue.Queue = queue.Queue()
    emit_tool_ends(events, [ToolMessage(content=CANCELLED_TOOL_RESULT, tool_call_id="c1", name="bash")])
    assert events.get_nowait()["cancelled"] is True


def test_emit_chunk_emits_token_and_reasoning_skipping_replay():
    events: queue.Queue = queue.Queue()
    msg = AIMessage(
        content="正文",
        id="ai-1",
        additional_kwargs={"reasoning_content": "思考"},
    )
    emit_chunk(events, msg, set())
    tokens = []
    while not events.empty():
        tokens.append(events.get_nowait())
    assert {"type": "token", "content": "正文"} in tokens
    assert {"type": "reasoning", "content": "思考"} in tokens

    emit_chunk(events, msg, {"ai-1"})  # 重放的消息不再广播
    assert events.empty()


def test_emit_interrupt_maps_approval_budget_and_stop():
    events: queue.Queue = queue.Queue()
    reason = emit_interrupt(
        events,
        [Intr({"reason": "approval", "tool_call_id": "c1", "name": "bash", "args": {"command": "ls"}})],
    )
    assert reason == "approval"
    assert events.get_nowait()["type"] == "approval_request"

    reason = emit_interrupt(events, [Intr({"reason": "budget_limit", "calls": 200, "budget": 200})])
    assert reason == "budget_limit"
    event = events.get_nowait()
    assert event == {"type": "budget_limit", "calls": 200, "budget": 200}

    reason = emit_interrupt(events, [Intr({"reason": "stopped by user"})])
    assert reason == "stopped by user"
    assert events.empty()
    assert emit_interrupt(events, None) is None


def test_emit_tool_starts_ignores_human_messages():
    events: queue.Queue = queue.Queue()
    emit_tool_starts(events, [HumanMessage(content="hi")], set())
    assert events.empty()

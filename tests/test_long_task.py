"""通过真实 worker 和 SQLite 检查点验证分段授权,不请求外部模型。"""

import pytest
from conftest import text_chunks, tool_chunks
from langchain.messages import ToolMessage
from pydantic import ValidationError

from graphcode import storage
from graphcode.agent import graph
from graphcode.api import snapshot, worker
from graphcode.api.runtime import EventQueue, Session
from graphcode.api.schemas import ChatRequest, ResumeRequest
from graphcode.launch import build_parser


@pytest.fixture
def session(sid, isolated, monkeypatch):
    monkeypatch.setattr(graph, "MAX_LLM_CALLS", 1)
    storage.touch_session(sid, message="测试")
    return Session(sid, workspace=str(isolated["workspace"]), auto_title=False)


def run(session, segments=1, resume=None, disconnected=False):
    events = EventQueue()
    events.abandoned = disconnected
    assert session.lock.acquire(blocking=False)
    worker.agent_worker(session, events, None if resume else "测试", resume_value=resume, max_segments=segments)
    assert not session.lock.locked()
    output = [event for event in events.queue if event]
    assert not [event for event in output if event["type"] == "error"]
    return [event["type"] for event in output]


def read_tool(i):
    return tool_chunks("ls", {"path": "."}, str(i))


def test_auto_limit_and_extend(session, use_model):
    replies = [read_tool(i) for i in range(4)]
    replies[0][0].usage_metadata = {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}
    model = use_model(*replies, text_chunks("完成"))
    events = run(session, 3)
    assert events.count("segment_continue") == 2
    assert events.count("budget_limit") == events.count("done") == 1
    assert len(model.prompts) == 3
    state = snapshot.session_state(session.session_id)
    assert state["pending_budget_limit"]
    assert state["task_progress"] == {
        "current_segment": 3,
        "max_segments": 3,
        "total_calls": 3,
        "total_tokens": 10,
        "long_task": True,
        "calls": 1,
        "budget": 1,
    }
    # 重建进程内会话,段数必须来自 SQLite。
    fresh = Session(session.session_id, workspace=session.workspace, auto_title=False)
    events = run(fresh, resume="extend:2")
    assert "budget_limit" not in events
    values = snapshot.state_values(session.session_id)
    assert values["task_budget"]["total_calls"] == 5
    assert values["task_budget"]["max_segments"] == 5
    assert [m.tool_call_id for m in values["messages"] if isinstance(m, ToolMessage)] == ["0", "1", "2", "3"]


def test_disconnect_and_new_message(session, use_model):
    model = use_model(read_tool(1), text_chunks("完成"), read_tool(2))
    run(session, 3, disconnected=True)
    assert len(model.prompts) == 2
    assert not snapshot.has_pending_work(session.session_id)
    assert "budget_limit" in run(session)
    assert snapshot.state_values(session.session_id)["task_budget"]["max_segments"] == 1


def test_auto_never_approves(session, use_model):
    session.approval_switch.enabled = True
    model = use_model(tool_chunks("write", {"path": "blocked.txt", "content": "x"}), text_chunks("完成"))
    events = run(session, 3)
    assert "approval_request" in events and "budget_limit" not in events
    assert len(model.prompts) == 1
    assert snapshot.pending_approval(session.session_id)
    assert "budget_limit" not in run(session, resume="reject")
    assert snapshot.state_values(session.session_id)["task_budget"]["current_segment"] == 2


@pytest.mark.parametrize("mode", ["manual", "enqueue", "interrupt"])
def test_boundary_priority(session, use_model, monkeypatch, mode):
    model = use_model(read_tool(1), text_chunks("越界"))
    original = worker._run_round

    def late_request(*args):
        reason = original(*args)
        if mode == "manual":
            session.stop_signal.request("manual")
        else:
            session.queued.append({"mode": mode, "id": "q", "content": "新消息"})
            if mode == "interrupt":
                session.stop_signal.request("queue_interrupt")
        return reason

    monkeypatch.setattr(worker, "_run_round", late_request)
    events = run(session, 3)
    assert "budget_limit" in events and "segment_continue" not in events
    assert len(model.prompts) == 1
    assert bool(session.queued) == (mode != "manual")


def test_budget_parameters():
    assert build_parser().parse_args(["chat", "--max-segments", "3"]).max_segments == 3
    assert ChatRequest().max_segments == 1
    for bad in (0, 11, True, 2.5):
        with pytest.raises(ValidationError):
            ChatRequest(max_segments=bad)
        with pytest.raises(ValidationError):
            ResumeRequest(additional_segments=bad)


def test_cli_runs_until_limit_and_accepts_extra_segments(session, use_model, monkeypatch, capsys):
    from graphcode import cli

    model = use_model(read_tool(1), read_tool(2), read_tool(3), text_chunks("终端完成"))
    # 如果未到上限就要求人工确认,预设输入不足,测试会失败。
    answers = iter(["开始", "2", "/q"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(cli, "cli_config", lambda _: worker.config_for(session.session_id))
    cli.main(max_segments=2)
    output = capsys.readouterr().out
    assert "自动进入第 2/2 段" in output
    assert "自动进入第 4/4 段" in output
    assert "终端完成" in output
    assert len(model.prompts) == 4


def test_budget_stop_preserves_completed_tools(session, use_model):
    model = use_model(read_tool(1), read_tool(2))
    assert "budget_limit" in run(session, 2)
    assert "segment_continue" not in run(session, resume="stop")
    assert not snapshot.has_pending_work(session.session_id)
    assert len(model.prompts) == 2
    tools = [m for m in snapshot.state_values(session.session_id)["messages"] if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in tools] == ["1", "2"]
    assert tools[0].content != graph.SKIPPED_TOOL_RESULT
    assert tools[1].content == graph.SKIPPED_TOOL_RESULT


def test_auto_cannot_override_cap_or_missing_authorization():
    from graphcode.agent.budget import can_continue, new_budget, next_segment

    assert not can_continue(None)
    with pytest.raises(ValueError):
        next_segment(new_budget(), "auto")
    with pytest.raises(ValidationError):
        ResumeRequest(action="auto")


def queue_after_rounds(session, monkeypatch, *modes):
    """依次在每轮结束、worker 收尾前塞一条等待消息,模拟段末刚好有人发消息。"""
    original = worker._run_round
    pending = list(modes)

    def late_request(*args):
        reason = original(*args)
        if pending:
            mode = pending.pop(0)
            session.queued.append({"mode": mode, "id": f"q{len(pending)}", "content": "补充要求"})
            if mode == "interrupt":
                session.stop_signal.request("queue_interrupt")
        return reason

    monkeypatch.setattr(worker, "_run_round", late_request)


def test_reauthorized_task_keeps_enqueued_message_for_later(session, use_model, monkeypatch):
    model = use_model(read_tool(1), read_tool(2), text_chunks("完成"), text_chunks("补充完成"))
    queue_after_rounds(session, monkeypatch, "enqueue")
    assert "budget_limit" in run(session, 3)
    events = run(session, resume="extend:3")
    assert "budget_limit" not in events
    assert "补充要求" not in str(model.prompts[2]) and "补充要求" in str(model.prompts[3])
    assert not session.queued
    # 排队消息开启的新一轮要立刻换掉界面上旧任务的进度。
    assert "task_progress" in events[events.index("queue_consumed") :]


def test_resume_delivers_priority_message_without_cancelling_tool(session, use_model, monkeypatch):
    model = use_model(read_tool(1), read_tool(2), text_chunks("完成"))
    queue_after_rounds(session, monkeypatch, "interrupt")
    assert "budget_limit" in run(session, 3)
    events = run(session, resume="extend:3")
    assert "queue_consumed" in events and "budget_limit" not in events
    assert "补充要求" in str(model.prompts[1])
    values = snapshot.state_values(session.session_id)
    assert values["task_budget"]["total_calls"] == 3
    assert values["task_budget"]["max_segments"] == 4
    tools = [m for m in values["messages"] if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in tools] == ["1", "2"]
    assert graph.CANCELLED_TOOL_RESULT not in [m.content for m in tools]


def test_message_sent_after_reauthorization_still_pauses(session, use_model, monkeypatch):
    model = use_model(read_tool(1), read_tool(2))
    queue_after_rounds(session, monkeypatch, "enqueue", "enqueue")
    run(session, 3)
    events = run(session, resume="extend:3")
    assert "budget_limit" in events
    assert len(model.prompts) == 2 and len(session.queued) == 2


def test_only_multi_segment_authorization_is_long_task(session, use_model):
    use_model(read_tool(1), read_tool(2), text_chunks("完成"))
    run(session)
    run(session, resume="continue")
    assert snapshot.session_state(session.session_id)["task_progress"]["long_task"] is False
    run(session, resume="extend:3")
    assert snapshot.session_state(session.session_id)["task_progress"]["long_task"] is True

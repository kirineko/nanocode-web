"""图级流程测试:用脚本化假模型(替换 model_for_effort)跑真图。

覆盖:简单问答、工具调用、审批中断/恢复、拒绝、路径守卫、停止中断、
排队消息消费、历史修复、空回复占位、步数预算暂停与续期。
"""

import json
import threading

from conftest import text_chunks, tool_chunks
from langchain.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from graphcode.common.runtime import ApprovalSwitch, set_approval_switch, set_code_mode, set_stop_event
from graphcode.settings import (
    CANCELLED_TOOL_RESULT,
    EMPTY_REPLY_PLACEHOLDER,
    INTERRUPTED_TOOL_RESULT,
    REJECTED_TOOL_RESULT,
)


def first_interrupt(result: dict) -> dict:
    """invoke 的返回里取第一个中断的 value。"""
    interrupts = result.get("__interrupt__") or ()
    assert interrupts, f"应当中断,实际没有: {result!r}"
    value = interrupts[0].value
    assert isinstance(value, dict)
    return value


# ---------------------------------------------------------------- 基本流程
def test_simple_qa_returns_answer(make_graph, use_model, isolated):
    model = use_model(text_chunks("你好,我是 graphcode"))
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="你好")]}, conf)
    last = result["messages"][-1]
    assert isinstance(last, AIMessage)
    assert last.content == "你好,我是 graphcode"
    assert len(model.prompts) == 1
    # 系统提示词里带着工作区路径
    system = model.prompts[0][0]
    assert str(isolated["workspace"]) in str(system.content)


def test_tool_call_executes_then_final_answer(make_graph, use_model, isolated):
    ws = isolated["workspace"]
    (ws / "hello.txt").write_text("hello from file", encoding="utf-8")
    model = use_model(
        tool_chunks("read", {"path": "hello.txt"}),
        text_chunks("文件里写的是 hello from file"),
    )
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="读 hello.txt")]}, conf)
    tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    assert "hello from file" in str(tool_msgs[0].content)
    assert result["messages"][-1].content == "文件里写的是 hello from file"
    # 第二次模型调用把工具结果带上了
    assert len(model.prompts) == 2
    assert any(isinstance(m, ToolMessage) for m in model.prompts[1])


def test_unknown_tool_returns_error_tool_message(make_graph, use_model):
    use_model(tool_chunks("no_such_tool", {}), text_chunks("好吧"))
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="试试")]}, conf)
    tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    assert "unknown tool" in str(tool_msgs[0].content)


def test_empty_model_reply_gets_placeholder(make_graph, use_model):
    use_model(text_chunks("   "))
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="你好")]}, conf)
    assert result["messages"][-1].content == EMPTY_REPLY_PLACEHOLDER


def test_dangling_tool_call_in_history_is_repaired_before_model_call(
    make_graph, use_model
):
    from langchain.messages import AIMessage

    dangling = AIMessage(
        content="",
        tool_calls=[{"name": "ls", "args": {"path": "."}, "id": "c_old", "type": "tool_call"}],
    )
    model = use_model(text_chunks("继续"))
    graph, conf = make_graph()
    graph.invoke(
        {"messages": [HumanMessage(content="看看"), dangling, HumanMessage(content="继续")]},
        conf,
    )
    sent = model.prompts[0]
    results = [m for m in sent if isinstance(m, ToolMessage)]
    assert results and results[0].tool_call_id == "c_old"
    assert results[0].content == INTERRUPTED_TOOL_RESULT


# ---------------------------------------------------------------- 审批中断与恢复
def test_write_inside_workspace_runs_without_approval(make_graph, use_model, isolated):
    use_model(
        tool_chunks("write", {"path": "new.txt", "content": "hi"}),
        text_chunks("写好了"),
    )
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="写文件")]}, conf)
    assert (isolated["workspace"] / "new.txt").read_text(encoding="utf-8") == "hi"
    assert result["messages"][-1].content == "写好了"


def test_approval_interrupt_then_approve_executes(make_graph, use_model, isolated):
    set_approval_switch(ApprovalSwitch(True))
    use_model(
        tool_chunks("write", {"path": "with-approval.txt", "content": "ok"}),
        text_chunks("写好了"),
    )
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="写文件")]}, conf)
    value = first_interrupt(result)
    assert value["reason"] == "approval"
    assert value["rule"] == "tool"
    assert value["name"] == "write"
    # 中断时工具还没执行
    assert not (isolated["workspace"] / "with-approval.txt").exists()

    # 等待审批时打开脚本模式,不能让原先的直接调用丢掉审批决定。
    set_code_mode(True)
    resumed = graph.invoke(Command(resume="approve"), conf)
    assert (isolated["workspace"] / "with-approval.txt").read_text(encoding="utf-8") == "ok"
    assert resumed["messages"][-1].content == "写好了"


def test_approval_interrupt_then_reject_returns_rejected_result(make_graph, use_model, isolated):
    set_approval_switch(ApprovalSwitch(True))
    use_model(
        tool_chunks("write", {"path": "nope.txt", "content": "x"}),
        text_chunks("那就不写了"),
    )
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="写文件")]}, conf)
    first_interrupt(result)
    resumed = graph.invoke(Command(resume="reject"), conf)
    assert not (isolated["workspace"] / "nope.txt").exists()
    tool_msgs = [m for m in resumed["messages"] if isinstance(m, ToolMessage)]
    assert tool_msgs[-1].content == REJECTED_TOOL_RESULT
    assert resumed["messages"][-1].content == "那就不写了"


def test_approval_batch_of_two_calls_each_asked(make_graph, use_model, isolated):
    from langchain.messages import AIMessageChunk

    set_approval_switch(ApprovalSwitch(True))
    # 一次 AI 消息里同时发起两个 write 调用:每个都必须过闸门
    two_calls = AIMessageChunk(
        content="",
        tool_call_chunks=[
            {"name": "write", "args": json.dumps({"path": "a.txt", "content": "1"}), "id": "c1", "index": 0},
            {"name": "write", "args": json.dumps({"path": "b.txt", "content": "2"}), "id": "c2", "index": 1},
        ],
    )
    use_model([two_calls], text_chunks("都写好了"))
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="写两个文件")]}, conf)
    assert first_interrupt(result)["tool_call_id"] == "c1"
    resumed = graph.invoke(Command(resume="approve"), conf)
    assert first_interrupt(resumed)["tool_call_id"] == "c2"
    final = graph.invoke(Command(resume="approve"), conf)
    assert final["messages"][-1].content == "都写好了"
    assert (isolated["workspace"] / "a.txt").read_text(encoding="utf-8") == "1"
    assert (isolated["workspace"] / "b.txt").read_text(encoding="utf-8") == "2"


def test_path_guard_interrupt_even_when_switch_off(make_graph, use_model, isolated, tmp_path, monkeypatch):
    from graphcode.agent import permissions

    monkeypatch.setattr(permissions, "_temp_roots", lambda: [])
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    target = outside / "x.txt"
    use_model(
        tool_chunks("write", {"path": str(target), "content": "越界"}),
        text_chunks("好吧"),
    )
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="写外面")]}, conf)
    value = first_interrupt(result)
    assert value["reason"] == "approval"
    assert value["rule"] == "path"
    assert value["target"] == str(target.resolve())
    assert not target.exists()
    resumed = graph.invoke(Command(resume="approve"), conf)
    assert target.read_text(encoding="utf-8") == "越界"
    assert resumed["messages"][-1].content == "好吧"


# ---------------------------------------------------------------- 停止中断
def test_stop_request_interrupts_in_llm_call(make_graph, use_model):
    event = threading.Event()
    event.set()
    set_stop_event(event)
    model = use_model(text_chunks("不该被调用"))
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="hi")]}, conf)
    value = first_interrupt(result)
    assert value["reason"] == "stopped by user"
    assert value["node"] == "llm_call"
    assert model.prompts == []


# ---------------------------------------------------------------- 排队消息
def test_queued_user_input_is_merged_and_cleared(make_graph, use_model):
    model = use_model(text_chunks("回答两条"))
    graph, conf = make_graph()
    result = graph.invoke(
        {
            "messages": [HumanMessage(content="第一条")],
            "user_input": [HumanMessage(content="插队的第二条")],
        },
        conf,
    )
    # 两条都在历史里,且 user_input 被清空(不然下一轮会重复并入)
    texts = [str(m.content) for m in result["messages"] if isinstance(m, HumanMessage)]
    assert "第一条" in texts
    assert any("插队的第二条" in t for t in texts)
    assert result["user_input"] is None
    # 模型收到的是把插队消息并进去之后的完整历史
    human_in_prompt = [m for m in model.prompts[0] if isinstance(m, HumanMessage)]
    assert any("插队的第二条" in str(m.content) for m in human_in_prompt)


# ---------------------------------------------------------------- 步数预算
def test_budget_limit_interrupt_and_continue(make_graph, use_model, monkeypatch):
    from graphcode.agent import graph as graph_module

    # 把预算调成 1:第一次模型调用后 state.llm_calls 就超预算(真实值是 200)
    monkeypatch.setattr(graph_module, "MAX_LLM_CALLS", 1)
    model = use_model(
        tool_chunks("ls", {"path": "."}),
        text_chunks("继续干了"),
    )
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="干活")]}, conf)
    value = first_interrupt(result)
    assert value["reason"] == "budget_limit"
    assert value["calls"] == 1
    assert value["budget"] == 1
    assert len(model.prompts) == 1  # 中断前模型只被调了一次
    # 预算暂停时工具还没执行(不存在 ToolMessage)
    assert not any(isinstance(m, ToolMessage) for m in result["messages"])

    resumed = graph.invoke(Command(resume="continue"), conf)
    assert resumed["messages"][-1].content == "继续干了"
    assert any(isinstance(m, ToolMessage) for m in resumed["messages"])


def test_budget_limit_stop_marks_tool_skipped(make_graph, use_model, monkeypatch):
    from graphcode.agent import graph as graph_module

    monkeypatch.setattr(graph_module, "MAX_LLM_CALLS", 1)
    use_model(tool_chunks("ls", {"path": "."}))
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="干活")]}, conf)
    first_interrupt(result)
    final = graph.invoke(Command(resume="stop"), conf)
    tool_msgs = [m for m in final["messages"] if isinstance(m, ToolMessage)]
    assert tool_msgs[-1].content == CANCELLED_TOOL_RESULT

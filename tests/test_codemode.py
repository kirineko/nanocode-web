"""Code Mode(脚本模式):host 函数、脚本在图里的执行、写入的审批中断/恢复。

沙箱真的会起 pydantic_monty 子进程(Monty),这里只跑很短的脚本(读目录/写文件),
不依赖网络与外部服务。
"""

import json

from langchain.messages import AIMessageChunk, HumanMessage, ToolMessage
from langgraph.types import Command

from graphcode.agent import codemode
from graphcode.agent.codemode import new_script
from graphcode.agent.tools import codemode as host
from graphcode.common.runtime import ApprovalSwitch, set_approval_switch, set_code_mode
from graphcode.settings import CODE_MODE_CODE_CHARS, CODE_MODE_MAX_CALLS


def script_chunks(code: str, call_id: str = "c1"):
    return [
        AIMessageChunk(
            content="",
            tool_call_chunks=[
                {
                    "name": "code_mode",
                    "args": json.dumps({"code": code}),
                    "id": call_id,
                    "index": 0,
                }
            ],
        )
    ]


def text_chunks(text: str):
    return [AIMessageChunk(content=text)]


def first_interrupt(result: dict) -> dict:
    interrupts = result.get("__interrupt__") or ()
    assert interrupts, f"应当中断,实际没有: {result!r}"
    value = interrupts[0].value
    assert isinstance(value, dict)
    return value


def code_receipts(result: dict) -> list[ToolMessage]:
    """图执行结果里的 code_mode 工具回执(收据)。"""
    return [
        m for m in result["messages"]
        if isinstance(m, ToolMessage) and m.name == "code_mode"
    ]


def code_receipt(result: dict) -> ToolMessage:
    return code_receipts(result)[0]


def run_script(make_graph, use_model, code: str, final_text: str = "完成"):
    set_code_mode(True)
    use_model(script_chunks(code), text_chunks(final_text))
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="跑脚本")]}, conf)
    return graph, conf, result


# ---------------------------------------------------------------- host 函数(不经过沙箱)
def test_host_ls_and_read(isolated):
    ws = isolated["workspace"]
    (ws / "a.txt").write_text("hello", encoding="utf-8")
    assert host.ls(str(ws)) == ["a.txt"]
    assert host.read("a.txt") == "hello"
    assert host.read("a.txt", offset=1, limit=1) == "hello"


def test_host_grep_returns_dicts(isolated):
    ws = isolated["workspace"]
    (ws / "a.txt").write_text("foo\nbar\nfoo2", encoding="utf-8")
    matches = host.grep("foo", path=".")
    assert [m["text"] for m in matches] == ["foo", "foo2"]
    assert matches[0]["path"] == "/workspace/a.txt"
    assert matches[0]["line"] == 1


def test_host_glob_finds_files(isolated):
    ws = isolated["workspace"]
    (ws / "sub").mkdir()
    (ws / "sub" / "x.py").write_text("x", encoding="utf-8")
    assert host.glob("*.py") == ["/workspace/sub/x.py"]


def test_host_read_rejects_huge_file(isolated, monkeypatch):
    from graphcode.agent.tools import codemode as tools

    ws = isolated["workspace"]
    (ws / "big.txt").write_text("aaa\nbbb\nccc\n", encoding="utf-8")
    monkeypatch.setattr(tools, "MONTY_INPUT_BYTES", 5)
    import pytest

    with pytest.raises(ValueError):
        host.read("big.txt")
    # 给了 offset/limit 就能读一小段
    assert host.read("big.txt", offset=1, limit=1) == "aaa\n"


def test_every_stub_has_a_host_function():
    import re

    names = set(re.findall(r"^async def ([a-z_]+)\(", host.stubs(web=True), re.M))
    assert names <= set(host.FUNCTIONS), names - set(host.FUNCTIONS)
    # 有副作用的函数逐个待审批
    assert host.EFFECT_FUNCTIONS
    assert set(host.EFFECT_FUNCTIONS) <= set(host.FUNCTIONS)


def test_new_script_shape():
    script = new_script("call_1", "print(1)")
    assert script["id"] == "call_1"
    assert script["code"] == "print(1)"
    assert script["calls"] == 0 and script["effects"] == 0
    assert script["trace"] == [] and script["changed"] == []
    assert script["pending"] == {} and script["waiting"] == []


def test_script_with_empty_code_is_rejected():
    script = new_script("c1", "")
    import pytest

    with pytest.raises(codemode.ScriptRejected):
        codemode._advance(script, None) if False else codemode._start(script)


def test_script_longer_than_limit_is_rejected():
    script = new_script("c1", "x" * (CODE_MODE_CODE_CHARS + 1))
    import pytest

    with pytest.raises(codemode.ScriptRejected):
        codemode._start(script)


# ---------------------------------------------------------------- 图里执行脚本
def test_script_runs_and_prints_result(make_graph, use_model, isolated):
    (isolated["workspace"] / "note.txt").write_text("hi", encoding="utf-8")
    _, _, result = run_script(make_graph, use_model, 'print(await ls("."))')
    receipts = code_receipts(result)
    assert len(receipts) == 1
    assert "note.txt" in str(receipts[0].content)
    assert result["messages"][-1].content == "完成"


def test_script_return_value_is_reproduced(make_graph, use_model, isolated):
    _, _, result = run_script(make_graph, use_model, '1 + 2')
    receipt = code_receipt(result)
    assert str(receipt.content).strip() == "3"


def test_script_with_syntax_error_reports_failure(make_graph, use_model):
    _, _, result = run_script(make_graph, use_model, "this is not python")
    receipt = code_receipt(result)
    content = str(receipt.content)
    assert "error" in content


def test_script_timeout_is_stopped(make_graph, use_model):
    # 死循环:沙箱 max_feed_duration_secs 到点会终止
    _, _, result = run_script(make_graph, use_model, "while True:\n    pass")
    receipt = code_receipt(result)
    assert "error" in str(receipt.content)


def test_read_only_script_runs_without_approval_even_when_switch_on(
    make_graph, use_model, isolated
):
    set_approval_switch(ApprovalSwitch(True))
    (isolated["workspace"] / "f.txt").write_text("x", encoding="utf-8")
    _, _, result = run_script(make_graph, use_model, 'print(await ls("."))')
    receipts = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert receipts[0].content and "error" not in str(receipts[0].content)
    assert result["messages"][-1].content == "完成"


def test_write_inside_script_asks_approval_and_resumes(make_graph, use_model, isolated):
    set_approval_switch(ApprovalSwitch(True))
    set_code_mode(True)
    use_model(
        script_chunks('print(await write("made.txt", "hello"))'),
        text_chunks("写完了"),
    )
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="写文件")]}, conf)
    value = first_interrupt(result)
    assert value["reason"] == "approval"
    assert value["name"] == "write"
    assert value["parent_id"] == "c1"
    assert value["tool_call_id"] == "c1:1"
    assert not (isolated["workspace"] / "made.txt").exists()

    resumed = graph.invoke(Command(resume="approve"), conf)
    assert (isolated["workspace"] / "made.txt").read_text(encoding="utf-8") == "hello"
    assert resumed["messages"][-1].content == "写完了"


def test_write_inside_script_rejected_stops_script(make_graph, use_model, isolated):
    set_approval_switch(ApprovalSwitch(True))
    set_code_mode(True)
    use_model(
        script_chunks('await write("nope.txt", "x")\nprint("should not print")'),
        text_chunks("那算了"),
    )
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="写文件")]}, conf)
    first_interrupt(result)
    resumed = graph.invoke(Command(resume="reject"), conf)
    assert not (isolated["workspace"] / "nope.txt").exists()
    receipt = code_receipt(resumed)
    content = str(receipt.content)
    assert "rejected" in content
    assert "should not print" not in content
    assert resumed["messages"][-1].content == "那算了"


def test_script_calls_are_recorded_in_receipt_artifact(make_graph, use_model, isolated):
    (isolated["workspace"] / "a.txt").write_text("alpha", encoding="utf-8")
    _, _, result = run_script(make_graph, use_model, 'print(await read("a.txt"))')
    receipt = code_receipt(result)
    artifact = receipt.artifact
    assert isinstance(artifact, dict)
    calls = artifact["calls"]
    assert calls and calls[0]["name"] == "read"
    assert "alpha" in str(receipt.content)


def test_script_call_budget_limit(make_graph, use_model, monkeypatch):
    from graphcode.agent import codemode as cm

    monkeypatch.setattr(cm, "CODE_MODE_MAX_CALLS", 1)
    # 第二次调用会被拒(limit 1),脚本拿到异常
    code = 'print(await ls("."))\nprint(await ls("."))'
    _, _, result = run_script(make_graph, use_model, code)
    receipt = code_receipt(result)
    assert "too many calls" in str(receipt.content) or "Traceback" in str(receipt.content)
    assert CODE_MODE_MAX_CALLS > 1


def test_exec_run_effect_path_in_graph_does_not_loop(make_graph, use_model, isolated):
    """脚本里的写入会占一个独立图步骤并落盘,恢复后不重复执行。"""
    set_code_mode(True)
    use_model(
        script_chunks('await write("x.txt", "1")\nprint(await read("x.txt"))'),
        text_chunks("done"),
    )
    graph, conf = make_graph()
    result = graph.invoke({"messages": [HumanMessage(content="跑")]}, conf)
    # 权重开关关着:写入直接执行,不需要中断
    receipt = code_receipt(result)
    assert "1" in str(receipt.content)
    assert (isolated["workspace"] / "x.txt").read_text(encoding="utf-8") == "1"
    assert result["messages"][-1].content == "done"


def test_interrupted_receipt_lists_already_executed_effects(isolated):
    script = new_script("c1", "print(1)")
    script["trace"] = [
        {"name": "write", "status": "done", "summary": "x.txt", "args": {"path": "x.txt"}, "ms": 1}
    ]
    msg = codemode.interrupted_receipt(script)
    assert isinstance(msg, ToolMessage)
    assert msg.tool_call_id == "c1"
    assert "interrupted" in str(msg.content)
    assert "write x.txt" in str(msg.content)


def test_switch_mode_between_turns(monkeypatch, isolated):
    """同一会话保留历史时,模型可能照抄上轮的调用,即使绑定的工具已经换了。"""
    from conftest import FakeChatModel, tool_chunks
    from fastapi.testclient import TestClient

    from graphcode.agent import llm
    from graphcode.api.app import app

    ws = isolated["workspace"]
    bindings = []

    class Model(FakeChatModel):
        def bind_tools(self, tools):
            bindings.append({tool.name for tool in tools})
            return self

    model = Model([
        tool_chunks("write", {"path": "first", "content": "ok"}, "first"),
        text_chunks("完成"),
        tool_chunks("write", {"path": "stale", "content": "bad"}, "stale"),
        script_chunks('await write("second", "ok")', "second"),
        text_chunks("完成"),
        script_chunks('await write("stale_script", "bad")', "stale_script"),
        tool_chunks("write", {"path": "third", "content": "ok"}, "third"),
        text_chunks("完成"),
    ])
    monkeypatch.setattr(llm, "chat_model", lambda: model)
    client = TestClient(app, client=("127.0.0.1", 50000))
    # Host 用本机地址(api/security.py 拒绝伪造 Host;TestClient 默认是 testserver)
    local = {"host": "127.0.0.1:8001"}

    def chat(**kwargs):
        response = client.post("/api/chat", headers=local, json={
            "message": "写文件", "workspace": str(ws), "auto_title": False,
            "approval_required": False, **kwargs,
        })
        events = [json.loads(line) for line in response.iter_lines()]
        assert not [e for e in events if e["type"] == "error"]
        return events[0]["session_id"]

    sid = chat(code_mode=False)
    assert (ws / "first").exists()
    assert "write" in bindings[0] and "code_mode" not in bindings[0]
    client.post("/api/code-mode", headers=local, json={"session_id": sid, "enabled": True}).raise_for_status()
    chat(session_id=sid)
    assert "code_mode" in bindings[2] and "write" not in bindings[2]
    assert "code_mode" in model.prompts[2][0].content
    assert not (ws / "stale").exists()
    assert (ws / "second").exists()
    client.post("/api/code-mode", headers=local, json={"session_id": sid, "enabled": False}).raise_for_status()
    chat(session_id=sid)
    assert "write" in bindings[5] and "code_mode" not in bindings[5]
    assert not (ws / "stale_script").exists()
    assert (ws / "third").exists()

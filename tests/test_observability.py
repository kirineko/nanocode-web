"""可观测性:日志配置(common/logging_setup.py)、会话/run 上下文与关键路径日志。

这里验证的是「用户报问题时,日志文件里必须有什么」:
- 日志真的落到 <DATA_DIR>/logs/graphcode.log,按会话/run 能串起来;
- 默认只收 INFO 及以上,终端只收 WARNING;GRAPHCODE_LOG_LEVEL=debug 才放开;
- 模型调用、工具、审批、压缩都在日志里留痕;
- 密钥与用户消息原文**不进**日志(明文文件,不能漏)。
"""

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from conftest import text_chunks, tool_chunks
from langchain.messages import HumanMessage
from langgraph.types import Command

from graphcode import config
from graphcode.common import logging_setup, runtime
from graphcode.common.runtime import ApprovalSwitch, set_approval_switch
from graphcode.settings import LOG_BACKUPS, LOG_MAX_BYTES


def read_log(isolated) -> str:
    return Path(logging_setup.log_file()).read_text(encoding="utf-8")


# ---------------------------------------------------------------- setup_logging
def test_setup_logging_writes_file_under_data_dir(isolated):
    path = logging_setup.setup_logging()
    assert path == str(isolated["data"] / "logs" / "graphcode.log")
    assert ".graphcode" not in path  # 不碰真实 ~/.graphcode

    logging.getLogger("graphcode.test").info("hello 日志")
    content = read_log(isolated)
    assert "hello 日志" in content
    assert "INFO" in content


def test_log_line_carries_session_and_run_id(isolated):
    logging_setup.setup_logging()
    runtime.set_session_id("sess-abc")
    runtime.set_run_id("run-9")
    logging.getLogger("graphcode.test").info("带上下文的日志")
    assert "[sess-abc/run-9]" in read_log(isolated)


def test_log_context_defaults_to_dash_when_unset(isolated):
    logging_setup.setup_logging()
    runtime.set_session_id(None)
    runtime.set_run_id(None)
    logging.getLogger("graphcode.test").info("没有上下文的日志")
    assert "[-/-]" in read_log(isolated)
    assert runtime.log_context() == ("-", "-")
    # current_session_id() 的对外行为不变:没设置仍是 "cli"(artifacts 目录按它分)
    assert runtime.current_session_id() == "cli"


def test_setup_logging_is_idempotent(isolated):
    logging_setup.setup_logging()
    logging_setup.setup_logging()
    assert len(logging.getLogger("graphcode").handlers) == 2  # 不累积 handler
    logging.getLogger("graphcode.test").info("只该出现一次")
    assert read_log(isolated).count("只该出现一次") == 1


def test_handler_levels_and_rotation(isolated):
    logging_setup.setup_logging()
    logger = logging.getLogger("graphcode")
    assert logger.level == logging.INFO
    file_handler = next(h for h in logger.handlers if isinstance(h, RotatingFileHandler))
    stream_handler = next(h for h in logger.handlers if not isinstance(h, RotatingFileHandler))
    assert file_handler.level == logging.DEBUG  # 文件按 logger 级别过滤
    assert file_handler.maxBytes == LOG_MAX_BYTES
    assert file_handler.backupCount == LOG_BACKUPS
    assert stream_handler.level == logging.WARNING  # 终端别被 INFO 刷屏


def test_debug_messages_hidden_by_default(isolated):
    logging_setup.setup_logging()
    logging.getLogger("graphcode.test").debug("不该出现的 debug")
    assert "不该出现的 debug" not in read_log(isolated)


def test_env_level_debug_opens_everything(isolated, monkeypatch):
    monkeypatch.setenv("GRAPHCODE_LOG_LEVEL", "debug")
    logging_setup.setup_logging()
    logging.getLogger("graphcode.test").debug("debug 细节")
    stream = next(
        h for h in logging.getLogger("graphcode").handlers if not isinstance(h, RotatingFileHandler)
    )
    assert "debug 细节" in read_log(isolated)
    assert stream.level == logging.DEBUG  # 终端也跟着放开


def test_unknown_level_falls_back_to_info():
    assert logging_setup._resolve_level("nonsense") == logging.INFO
    assert logging_setup._resolve_level("debug") == logging.DEBUG


def test_reset_logging_removes_handlers(isolated):
    logging_setup.setup_logging()
    logging_setup.reset_logging()
    assert logging.getLogger("graphcode").handlers == []


# ---------------------------------------------------------------- 关键路径留痕
def test_graph_flow_logs_model_tool_and_approval(isolated, make_graph, use_model):
    logging_setup.setup_logging()
    # write 在 APPROVAL_TOOLS 里(开关开着就要批);read 不需要审批
    set_approval_switch(ApprovalSwitch(True))
    use_model(tool_chunks("write", {"path": "a.txt", "content": "hi"}), text_chunks("写好了"))
    graph, conf = make_graph()
    graph.invoke({"messages": [HumanMessage(content="写文件")]}, conf)
    first = graph.invoke(Command(resume="approve"), conf)
    assert first["messages"][-1].content == "写好了"
    assert (isolated["workspace"] / "a.txt").read_text(encoding="utf-8") == "hi"

    log = read_log(isolated)
    assert "[test-session/" in log  # isolated fixture 设的会话 id
    assert "模型回复" in log  # llm_call 的用量与耗时
    assert "工具 write" in log  # tool_node 的执行记录
    assert "审批通过: write rule=tool" in log


def test_rejected_approval_logged_as_warning(isolated, make_graph, use_model):
    logging_setup.setup_logging()
    set_approval_switch(ApprovalSwitch(True))
    use_model(tool_chunks("write", {"path": "x.txt", "content": "x"}), text_chunks("那算了"))
    graph, conf = make_graph()
    graph.invoke({"messages": [HumanMessage(content="写文件")]}, conf)
    graph.invoke(Command(resume="reject"), conf)
    log = read_log(isolated)
    assert "审批被拒绝: write rule=tool" in log
    assert not (isolated["workspace"] / "x.txt").exists()


def test_log_never_contains_secrets_or_user_text(isolated, make_graph, use_model):
    """日志是明文躺在 ~/.graphcode 下的:API Key 与用户消息原文都不许进去。"""
    config.set_fields("deepseek", api_key="sk-super-secret-9876")
    logging_setup.setup_logging("debug")
    use_model(tool_chunks("read", {"path": "a.txt"}), text_chunks("好的"))
    (isolated["workspace"] / "a.txt").write_text("x", encoding="utf-8")
    graph, conf = make_graph()
    graph.invoke({"messages": [HumanMessage(content="我的密码是 hunter2")]}, conf)
    log = read_log(isolated)
    assert "sk-super-secret-9876" not in log
    assert "hunter2" not in log


def test_http_request_logged_by_middleware(isolated):
    """写操作与失败请求记 INFO;正常 GET 是 DEBUG(前端 1.5s 轮询一次,不能刷屏)。"""
    from fastapi.testclient import TestClient

    from graphcode.api.app import app

    # Host 用本机地址(api/security.py 拒绝伪造 Host 的请求,TestClient 默认是 testserver)
    headers = {"host": "127.0.0.1:8001"}
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/definitely-missing", headers=headers).status_code == 404
        assert client.get("/api/sessions", headers=headers).status_code == 200
    log = read_log(isolated)
    # 404 走 INFO,能看到方法与路径
    assert "GET /api/definitely-missing → 404" in log
    # 正常 GET 只在 DEBUG:默认 INFO 下不出现
    assert "GET /api/sessions → 200" not in log
    # lifespan 也记了服务就绪(带日志路径)
    assert "服务就绪" in log


def test_compaction_logs_tokens_before_and_after(isolated, monkeypatch):
    """压缩换掉整个前缀(缓存必冷):压了哪些量必须留痕。"""
    from langchain.messages import AIMessage

    from graphcode.agent import compact
    from graphcode.agent.compact import SummaryAttempt, compact_node

    logging_setup.setup_logging()
    monkeypatch.setattr(compact, "summarize", lambda *a, **kw: SummaryAttempt(text="这是摘要"))
    msgs = []
    for i in range(25):
        msgs.append(HumanMessage(content=f"问题 {i} " + "内容" * 80))
        msgs.append(AIMessage(content=f"回答 {i} " + "回复" * 80))
    state = {
        "messages": msgs,
        "llm_calls": 1,
        "summary": "",
        "compact_request": {"focus": ""},
        "compaction": None,
        "user_input": None,
        "tool_groups": None,
        "task_list": None,
        "pending_analysis": None,
        "pending_script": None,
    }
    out = compact_node(state)
    assert out["compaction"]["skipped"] is False
    log = read_log(isolated)
    assert "压缩完成(手动" in log
    assert "tokens" in log


def test_worker_round_logs_start_and_end(isolated, use_model):
    """worker 的每一轮:开始/结束各一行,带 run id(同一轮里的模型/工具日志靠它串起来)。"""
    from graphcode.api.runtime import EventQueue, Session
    from graphcode.api.worker import _run_round

    logging_setup.setup_logging()
    use_model(text_chunks("你好"))
    sid = "obs-round"
    session = Session(session_id=sid)
    reason = _run_round(session, EventQueue(), "hi", None, None, None)
    assert reason is None
    log = read_log(isolated)
    assert f"[{sid}/" in log
    assert "本轮开始(新消息)" in log
    assert "本轮结束(新消息)" in log
    # 同一轮里的 model 日志共用同一个 run id(不是 "-")
    run_ids = {line.split("[")[1].split("]")[0].split("/")[1] for line in log.splitlines() if f"[{sid}/" in line}
    assert len(run_ids) == 1 and "-" not in run_ids


def test_exception_logs_exclude_arguments_and_script(isolated, make_graph, use_model, capsys):
    logging_setup.setup_logging("debug")
    runtime.set_code_mode(True)
    use_model(
        tool_chunks("code_mode", {"code": 'raise ValueError("private-script")'}),
        text_chunks("结束"),
    )
    graph, conf = make_graph()
    graph.invoke({"messages": [HumanMessage(content="执行")]}, conf)
    runtime.set_code_mode(False)
    use_model(
        tool_chunks("read", {"path": "a", "limit": "private-input"}, "bad"),
        text_chunks("结束"),
    )
    graph.invoke({"messages": [HumanMessage(content="读文件")]}, conf)
    for log in (read_log(isolated), capsys.readouterr().err):
        assert "ValidationError" in log and "MontyRuntimeError" in log
        assert "private-script" not in log and "private-input" not in log
        assert "graph.py:" in log


def test_retry_omits_provider_error_body(isolated, monkeypatch):
    import httpx

    from graphcode.agent import retry

    logging_setup.setup_logging()
    monkeypatch.setattr(retry, "wait_before_retry", lambda _: True)
    request = httpx.Request("GET", "https://invalid.example")
    response = httpx.Response(429, request=request)
    attempts = iter([False, True])

    def stream():
        if not next(attempts):
            raise httpx.HTTPStatusError("private-response", request=request, response=response)
        yield "ok"

    assert list(retry.stream_with_retry(stream)) == ["ok"]
    log = read_log(isolated)
    assert "HTTP 429" in log and "private-response" not in log


def test_rotation_across_processes(isolated):
    import subprocess
    import sys

    # 子进程轮转后,父进程的下一条必须进当前文件,不能继续追加到备份。
    logging_setup.setup_logging()
    logger = logging.getLogger("graphcode.test")
    logger.info("轮转前")
    subprocess.run(
        [sys.executable, "-c", """
import logging, sys
from graphcode import config
from graphcode.common import logging_setup
config.DATA_DIR = sys.argv[1]
logging_setup.LOG_MAX_BYTES = 1
logging_setup.setup_logging()
logging.getLogger("graphcode.test").info("子进程")
""", str(isolated["data"])],
        check=True,
    )
    logger.info("轮转后")
    current = read_log(isolated)
    backup = Path(logging_setup.log_file() + ".1").read_text(encoding="utf-8")
    assert "轮转前" in backup and "轮转后" not in backup
    assert "子进程" in current and "轮转后" in current


def test_unavailable_file_falls_back_to_terminal(isolated, capsys):
    directory = isolated["data"] / "logs"
    directory.parent.mkdir(exist_ok=True)
    directory.touch()
    assert logging_setup.setup_logging() is None
    logging.getLogger("graphcode.test").info("仍可运行")
    output = capsys.readouterr().err
    assert "仅写终端" in output and "仍可运行" in output


def test_tool_error_and_shell_status(isolated, make_graph, use_model, monkeypatch):
    from graphcode.agent.tools import shell

    logging_setup.setup_logging()
    results = iter([(7, "private-output"), (0, "[exit code 9]"), None])
    monkeypatch.setattr(shell, "run_command", lambda *_: next(results))
    use_model(
        tool_chunks("read", {"path": "missing"}),
        *(tool_chunks("bash", {"cmd": "private-command"}, str(i)) for i in range(3)),
        text_chunks("结束"),
    )
    graph, conf = make_graph()
    graph.invoke({"messages": [HumanMessage(content="测试")]}, conf)
    log = read_log(isolated)
    assert any("工具 read" in line and "失败" in line for line in log.splitlines())
    assert "失败 exit_code=7" in log and "完成 exit_code=0" in log
    assert "取消" in log and "private-" not in log


def test_access_log_waits_for_last_chunk(isolated, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import pytest

    from graphcode.api import app as web

    logging_setup.setup_logging()
    clock = SimpleNamespace(perf_counter=lambda: now)
    monkeypatch.setattr(web, "time", clock)
    now = 0.0

    async def stream(scope, receive, send):
        nonlocal now
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "more_body": True})
        assert "→ 200" not in read_log(isolated)
        now += 1.25
        if scope["path"] == "/broken":
            raise ValueError("private-stream")
        await send({"type": "http.response.body"})

    async def receive():
        return {"type": "http.request"}

    async def discard(message):
        pass

    middleware = web.AccessLogMiddleware(stream)
    scope = {"type": "http", "method": "POST", "path": "/broken"}
    with pytest.raises(ValueError):
        asyncio.run(middleware(scope, receive, discard))
    scope["path"] = "/stream"
    asyncio.run(middleware(scope, receive, discard))
    log = read_log(isolated)
    assert "请求出错: POST /broken" in log and "private-stream" not in log
    assert "/broken → 200" not in log
    assert "POST /stream → 200 1250ms" in log


def test_cli_each_turn_has_own_run_id(monkeypatch):
    from graphcode import cli

    inputs = iter(["第一轮", "/compact", "第二轮", "/q"])
    contexts = []

    def invoke(state, config):
        contexts.append(runtime.log_context())
        return state

    monkeypatch.setattr("builtins.input", lambda _: next(inputs))
    monkeypatch.setattr(cli.agent, "invoke", invoke)
    monkeypatch.setattr(cli, "run_compact", lambda *_: contexts.append(runtime.log_context()))
    cli.main()
    assert len(contexts) == 3
    assert {session for session, _ in contexts} == {"cli-0"}
    assert len({run for _, run in contexts if run != "-"}) == 3


def test_script_nonzero_exit_logged_without_command(isolated, make_graph, use_model, monkeypatch):
    from graphcode.agent.tools import codemode

    logging_setup.setup_logging()
    runtime.set_code_mode(True)
    monkeypatch.setattr(codemode, "run_command", lambda *_: (13, "private-output"))
    use_model(
        tool_chunks("code_mode", {"code": 'await bash("private-command")'}),
        text_chunks("结束"),
    )
    graph, conf = make_graph()
    graph.invoke({"messages": [HumanMessage(content="执行")]}, conf)
    log = read_log(isolated)
    assert "脚本内调用 bash" in log and "失败 exit_code=13" in log
    assert "private-" not in log


def test_fallback_omits_provider_error_body(isolated, monkeypatch):
    import httpx

    from graphcode.agent import llm, retry

    logging_setup.setup_logging()
    config.set_fields("local", api_key="private-key")
    config.set_fallback("local", enabled=True)
    monkeypatch.setattr(retry, "MODEL_RETRIES", 0)

    def stream():
        if config._name(None) != "local":
            raise httpx.ConnectError("private-response")
        yield "ok"

    assert list(llm.stream_model_with_fallback(stream)) == ["ok"]
    log = read_log(isolated)
    assert "ConnectError" in log and "private-" not in log

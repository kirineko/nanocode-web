"""执行 code_mode 脚本的图节点。

Monty 在调用宿主函数处把脚本冻结成几 KB 的快照,宿主执行完工具再带着结果恢复它。由此:

- 沙箱进程只在算脚本时占用,执行工具(bash 最长 600 秒)期间归还给进程池;
- **写入和命令调用各占一个图步骤,并且总是步骤里的第一个动作**:快照和参数先进 checkpoint,
  审批的 interrupt() 恢复后重跑节点拿到的一定是同一组参数,结果和新快照随即落盘,之后的暂停、
  重启都不会重复执行它。只读调用可以重放,所以同一步里可以跑很多个;
- 进程恰好在工具执行途中崩溃时,恢复会重做这一个调用,与直接工具一致。
"""

import copy
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context

from langchain.messages import ToolMessage
from langgraph.errors import GraphBubbleUp
from langgraph.types import interrupt
from pydantic_monty import (
    CollectString,
    FunctionSnapshot,
    FutureSnapshot,
    MontyComplete,
    MontyTypingError,
    ResourceLimits,
)

from graphcode import config
from graphcode.agent.history import pending_tool_call
from graphcode.agent.permissions import approval_request
from graphcode.agent.tools import codemode as host
from graphcode.agent.tools.analysis import worker_pool
from graphcode.common.runtime import is_cancelled, publish_runtime, should_abandon
from graphcode.common.text import middle_truncate, truncate_output
from graphcode.settings import (
    CANCELLED_TOOL_RESULT,
    CODE_MODE_CODE_CHARS,
    CODE_MODE_MAX_CALLS,
    CODE_MODE_MAX_EFFECTS,
    CODE_MODE_OUTPUT_CHARS,
    CODE_MODE_PARALLEL,
    CODE_MODE_PRINT_BYTES,
    CODE_MODE_SECONDS,
    CODE_MODE_SNAPSHOT_BYTES,
    MONTY_MEMORY_BYTES,
)

logger = logging.getLogger(__name__)

# 只拦「按工具约定肯定会失败」的诊断;其余放行,交给运行时。实测 ty 会把
# `re.search(...).group()`、先赋 None 再赋值这类正常写法也报出来,全拒会白白多一轮。
BLOCKING_CODES = frozenset({
    "invalid-syntax", "missing-argument", "unknown-argument", "too-many-positional-arguments",
    "parameter-already-assigned", "invalid-argument-type", "invalid-key",
    "unresolved-reference", "unused-awaitable",
})
# 传给沙箱时保留原类型,脚本可以按类型 except;其余归为 RuntimeError。
SAFE_ERRORS = (ValueError, TypeError, KeyError, FileNotFoundError, PermissionError, TimeoutError)
_PRELUDE_LINES = host.PRELUDE.count("\n")


class ScriptRejected(Exception):
    """类型检查没过,脚本一行都没执行。"""


def new_script(tool_call_id: str, code: str) -> dict:
    return {
        "id": tool_call_id,
        "code": code,
        "web": config.search_enabled(),
        "blob": None,
        "pending": {},  # 沙箱调用号 -> {name, args, n}
        "waiting": [],  # 脚本正在等结果的调用号
        "effect": None,  # 下一步要执行的写入/命令调用号
        "printed": "",
        "calls": 0,
        "effects": 0,
        "trace": [],  # 给界面和回执的调用记录
        "changed": [],
    }


# ---------------------------------------------------------------- 沙箱
@contextmanager
def _sandbox(script: dict, **options):
    """借一个 worker 算一段,打印内容不管成败都收进脚本状态(快照里不含打印)。"""
    printed = CollectString(max_bytes=CODE_MODE_PRINT_BYTES)
    limits: ResourceLimits = {
        "max_feed_duration_secs": CODE_MODE_SECONDS,
        "max_memory": MONTY_MEMORY_BYTES,
        "max_total_sleep_secs": 0,
        "max_suspensions": CODE_MODE_MAX_CALLS * 4,
    }
    try:
        with worker_pool().checkout(limits=limits, **options) as session:
            yield session, printed
    finally:
        if printed.output:
            script["printed"] = middle_truncate(
                script["printed"] + printed.output, CODE_MODE_PRINT_BYTES
            )


def blocking_diagnostics(report: str) -> list[str]:
    problems = []
    for item in json.loads(report):
        code, message = str(item.get("code")), str(item.get("message"))
        # 字典取值得到的 `str | None` 传给 str 参数,运行时通常没问题。
        # 只看实参类型:`str["k"]` 的消息里带着 `slice[... | None]`,不能因此放行。
        maybe_none = code == "invalid-argument-type" and bool(
            re.search(r"found `[^`]*\bNone\b", message)
        )
        wrong_field = code == "unresolved-attribute" and any(
            f"`{name}`" in message for name in host.RECORD_TYPES
        )
        missing_await = "CoroutineType" in message
        if (code in BLOCKING_CODES and not maybe_none) or wrong_field or missing_await:
            row = int(item["location"]["row"]) - _PRELUDE_LINES
            hint = " (missing `await`?)" if missing_await else ""
            problems.append(f"line {row}: {message}{hint}")
    return problems


def _register(script: dict, call: FunctionSnapshot) -> dict:
    """记下一次调用但先不执行(返回 future):脚本没 await 的调用永远不会发生。"""
    name = call.function_name
    if name not in host.FUNCTIONS or (name.startswith("web_") and not script["web"]):
        return {"exception": NameError(f"name '{name}' is not defined")}
    try:
        args = dict(host.SIGNATURES[name].bind(*call.args, **call.kwargs).arguments)
    except TypeError as err:
        return {"exception": TypeError(f"{name}(): {err}")}
    if not all(isinstance(value, str | int | float | bool | None) for value in args.values()):
        return {"exception": TypeError(f"{name}() accepts only str, int, bool or None")}
    if script["calls"] >= CODE_MODE_MAX_CALLS:
        return {"exception": RuntimeError(f"too many calls in one script (limit {CODE_MODE_MAX_CALLS})")}
    if name in host.EFFECT_FUNCTIONS:
        if script["effects"] >= CODE_MODE_MAX_EFFECTS:
            return {"exception": RuntimeError(
                f"too many bash/write/edit calls in one script (limit {CODE_MODE_MAX_EFFECTS})"
            )}
        script["effects"] += 1
    script["calls"] += 1
    script["pending"][str(call.call_id)] = {"name": name, "args": args, "n": script["calls"]}
    return {"future": ...}


def _advance(script: dict, snapshot) -> tuple[bool, object]:
    """运行到脚本需要结果或结束。返回(是否结束, 最后一个表达式的值)。"""
    while not isinstance(snapshot, MontyComplete):
        if isinstance(snapshot, FutureSnapshot):
            script["blob"] = snapshot.dump()
            script["waiting"] = sorted(snapshot.pending_call_ids)
            return False, None
        if isinstance(snapshot, FunctionSnapshot):
            if snapshot.is_os_function:
                snapshot = snapshot.resume({"exception": PermissionError(
                    "no direct file, environment or network access; "
                    "use the provided functions such as await read() or await bash()"
                )})
            else:
                snapshot = snapshot.resume(_register(script, snapshot))
        else:  # 未知名字:不给值,沙箱内抛 NameError
            snapshot = snapshot.resume()
    return True, snapshot.output


def _start(script: dict) -> tuple[bool, object]:
    if not script["code"].strip() or len(script["code"]) > CODE_MODE_CODE_CHARS:
        raise ScriptRejected([f"code must be 1 to {CODE_MODE_CODE_CHARS} characters"])
    source = host.PRELUDE + script["code"]
    with _sandbox(
        script,
        type_check=True,
        type_check_stubs=host.stubs(script["web"]),
        type_check_format="json",
    ) as (session, printed):
        try:
            snapshot = session.feed_start(source, print_callback=printed)
        except MontyTypingError as err:
            problems = blocking_diagnostics(err.display())
            if problems:
                raise ScriptRejected(problems) from err
            snapshot = session.feed_start(source, print_callback=printed, skip_type_check=True)
        return _advance(script, snapshot)


def _resume(script: dict, replies: dict) -> tuple[bool, object]:
    for call_id in replies:
        script["pending"].pop(str(call_id), None)
    with _sandbox(script) as (session, printed):
        snapshot = session.load_snapshot(script["blob"], print_callback=printed)
        return _advance(script, snapshot.resume(replies))


# ---------------------------------------------------------------- 执行宿主调用
def _summary(args: dict) -> str:
    for key in ("cmd", "path", "pattern", "query", "url", "artifact_id"):
        if value := args.get(key):
            text = f"{value} in {args['path']}" if key == "pattern" and args.get("path") else str(value)
            return " ".join(text.split())[:160]
    return "."


def _record(script: dict, call: dict, status: str, **extra) -> None:
    entry = {"n": call["n"], "name": call["name"], "summary": _summary(call["args"]),
             "status": status, **extra}
    script["trace"] = [item for item in script["trace"] if item["n"] != call["n"]]
    script["trace"].append(entry)
    script["trace"].sort(key=lambda item: item["n"])
    publish_runtime({"type": "script_call", "id": script["id"], "call": entry})


def _invoke(call: dict) -> tuple[dict, dict]:
    """执行一个调用,返回(给沙箱的回复, 记录字段)。停止信号照常向外抛。"""
    started = time.monotonic()
    extra: dict = {}
    try:
        value = host.FUNCTIONS[call["name"]](**call["args"])
        reply = {"return_value": value}
        if call["name"] == "bash":
            extra["exit_code"] = value["exit_code"]
    except host.ScriptCancelled:
        raise
    except Exception as exc:
        cls = type(exc) if type(exc) in SAFE_ERRORS else RuntimeError
        text = str(exc) if cls is not RuntimeError else f"{type(exc).__name__}: {exc}"
        reply = {"exception": cls(text)}
        extra["error"] = middle_truncate(text, 200)
    extra["ms"] = int((time.monotonic() - started) * 1000)
    return reply, extra


def _run_reads(script: dict, call_ids: list[int]) -> dict:
    calls = [script["pending"][str(call_id)] for call_id in call_ids]
    for call in calls:
        _record(script, call, "running")
    with ThreadPoolExecutor(max_workers=min(len(calls), CODE_MODE_PARALLEL)) as pool:
        # 每个线程拿一份 Context 副本:工作区、会话和停止信号都存在 ContextVar 里。
        futures = [pool.submit(copy_context().run, _invoke, call) for call in calls]
        outcomes = [future.result() for future in futures]
    replies = {}
    # 三者同长(都由 call_ids 派生),strict=True 让长度不一致时立刻报错而不是静默截断
    for call_id, call, (reply, extra) in zip(call_ids, calls, outcomes, strict=True):
        replies[call_id] = reply
        _record(script, call, "error" if "error" in extra else "done", **extra)
    return replies


# ---------------------------------------------------------------- 回执
def _render(printed: str, value: object) -> str:
    text = printed
    if value is not None:
        encoder = json.JSONEncoder(
            ensure_ascii=False,
            default=lambda obj: list(obj) if isinstance(obj, set) else str(obj),
        )
        # 分块编码:大量重复引用的列表不会先在宿主里整个展开。
        parts = (value,) if isinstance(value, str) else encoder.iterencode(value)
        chunks, size = [], 0
        for part in parts:
            chunks.append(part)
            size += len(part)
            if size > CODE_MODE_PRINT_BYTES:
                break
        text += "".join(chunks)
    return text.strip()


def _effects_done(script: dict) -> str:
    lines = []
    for item in script["trace"]:
        if item["name"] not in host.EFFECT_FUNCTIONS or item["status"] not in ("done", "error"):
            continue
        if "exit_code" in item:
            outcome = f"exit code {item['exit_code']}"
        else:
            outcome = f"failed: {item['error']}" if "error" in item else "ok"
        lines.append(f"- {item['name']} {item['summary']} ({outcome})")
    if not lines:
        return ""
    return "Already executed by this script (do not repeat blindly):\n" + "\n".join(lines)


def _receipt(script: dict, text: str) -> ToolMessage:
    return ToolMessage(
        content=truncate_output(text, "code", limit=CODE_MODE_OUTPUT_CHARS),
        tool_call_id=script["id"],
        name="code_mode",
        artifact={"changed": list(script["changed"]), "calls": list(script["trace"])},
    )


def _finish(script: dict, text: str) -> dict:
    return {"pending_script": None, "messages": [_receipt(script, text)]}


def _succeed(script: dict, value: object) -> dict:
    text = _render(script["printed"], value)
    return _finish(script, text or "(no output: print what you need or end with an expression)")


def _stop(script: dict, headline: str) -> dict:
    """脚本没跑完就结束:说明原因、已经生效的操作和此前的打印。"""
    parts = [headline, _effects_done(script)]
    if printed := script["printed"].strip():
        parts.append("Output before it stopped:\n" + printed)
    return _finish(script, "\n\n".join(part for part in parts if part))


def _traceback(exc: Exception) -> str:
    display = getattr(exc, "display", None)
    text = display() if callable(display) else f"{type(exc).__name__}: {exc}"
    # 行号减掉补上的导入行,让模型对得上自己写的代码。
    text = re.sub(
        r'(File "[^"]*", line )(\d+)',
        lambda match: f"{match[1]}{max(int(match[2]) - _PRELUDE_LINES, 1)}",
        text,
    )
    return middle_truncate(text.strip(), 2_000)


def interrupted_receipt(script: dict) -> ToolMessage:
    """脚本停在半路、用户直接发了新消息时补的回执,免得模型不知道哪些写操作已经生效。"""
    parts = ["error: the script was interrupted before finishing", _effects_done(script)]
    return _receipt(script, "\n\n".join(part for part in parts if part))


# ---------------------------------------------------------------- 节点
def code_node(state: dict) -> dict:
    script = copy.deepcopy(state["pending_script"])
    call = pending_tool_call(state["messages"])
    if call is None or call.get("id") != script["id"]:
        return {"pending_script": None}  # 对应的调用已经用别的方式收尾了
    if (is_cancelled() or should_abandon()) and (
        interrupt({"reason": "stopped by user", "node": "code_node"}) == "interrupt"
    ):
        return _stop(script, CANCELLED_TOOL_RESULT)
    try:
        if script["effect"] is not None:
            return _run_effect(script)
        if script["blob"] is None:
            done, value = _start(script)
        else:
            done, value = False, None
        while not done:
            first = script["pending"][str(script["waiting"][0])]
            if first["name"] in host.EFFECT_FUNCTIONS:
                return _suspend_for_effect(script)
            batch = []
            for call_id in script["waiting"]:
                if script["pending"][str(call_id)]["name"] in host.EFFECT_FUNCTIONS:
                    break
                batch.append(call_id)
            try:
                replies = _run_reads(script, batch)
            except host.ScriptCancelled:
                replies = None
            if replies is None or is_cancelled():
                # 这一步还没有任何副作用,恢复时从上一个快照(或脚本开头)重放即可。
                interrupt({"reason": "stopped by user", "node": "code_node"})
                return _stop(script, CANCELLED_TOOL_RESULT)
            done, value = _resume(script, replies)
        return _succeed(script, value)
    except ScriptRejected as exc:
        # 脚本一行没跑就因类型检查被拒:模型自己看得见回执,日志留一份供排查
        logger.warning("脚本被拒绝(未执行): %d 条诊断", len(exc.args[0]))
        return _finish(
            script,
            "error: script rejected before running (nothing was executed):\n"
            + "\n".join(exc.args[0][:8]),
        )
    except GraphBubbleUp:  # interrupt() 用异常实现,必须放行
        raise
    except Exception as exc:
        logger.warning("脚本执行失败", exc_info=True)
        return _stop(script, "error: script failed:\n" + _traceback(exc))


def _suspend_for_effect(script: dict) -> dict:
    if len(script["blob"]) > CODE_MODE_SNAPSHOT_BYTES:
        return _stop(
            script,
            "error: the script holds too much data when it reaches a bash/write/edit call; "
            "filter or drop large results before that point",
        )
    script["effect"] = script["waiting"][0]
    return {"pending_script": script}


def _run_effect(script: dict) -> dict:
    call_id = script["effect"]
    call = script["pending"][str(call_id)]
    name, args = call["name"], call["args"]
    nested_id = f"{script['id']}:{call['n']}"
    gate = approval_request(name, args, nested_id)
    if gate is not None:
        request = {
            "reason": "approval",
            "node": "code_node",
            "tool_call_id": nested_id,
            "parent_id": script["id"],
            "name": name,
            "args": args,
            **gate,
        }
        decision = interrupt(request)
        if decision == "continue":
            # 停止后点「继续」的续跑值会落到这个位置:它不是审批结论,重新询问。
            decision = interrupt(request)
        if decision == "interrupt":
            logger.info("审批未决(等待期间插队): 脚本内 %s", name)
            return _stop(script, CANCELLED_TOOL_RESULT)
        if decision != "approve":
            logger.warning("审批被拒绝: 脚本内 %s rule=%s", name, gate.get("rule") or "tool")
            _record(script, call, "rejected")
            return _stop(
                script,
                f"error: {name} {_summary(args)} was rejected by user (未通过人工审批); "
                "the script stopped there and nothing after it ran",
            )
        logger.info(
            "审批通过: 脚本内 %s rule=%s%s",
            name,
            gate.get("rule") or "tool",
            f" target={gate['target']}" if gate.get("target") else "",
        )
    _record(script, call, "running")
    try:
        reply, extra = _invoke(call)
    except host.ScriptCancelled:
        logger.info("脚本内调用 %s 取消", name)
        interrupt({"reason": "stopped by user", "node": "code_node", "tool_call_id": nested_id})
        return _stop(script, CANCELLED_TOOL_RESULT)
    _record(script, call, "error" if "error" in extra else "done", **extra)
    # 脚本里带副作用的调用(bash/write/edit)各占一个图步骤,日志里要看得见是哪一步、多久
    logger.info(
        "脚本内调用 %s %sms %s%s",
        name,
        int(extra.get("ms") or 0),
        "失败" if "error" in extra or extra.get("exit_code") else "完成",
        f" exit_code={extra['exit_code']}" if "exit_code" in extra else "",
    )
    if name in host.CHANGES_FILE and "error" not in extra:
        script["changed"].append(args["path"])
    script["effect"] = None
    # 结果已经产生:这之后任何失败都要带着执行记录收尾,不能让节点抛错后重做。
    done, value = _resume(script, {call_id: reply})
    if done:
        return _succeed(script, value)
    if script["pending"][str(script["waiting"][0])]["name"] in host.EFFECT_FUNCTIONS:
        return _suspend_for_effect(script)
    return {"pending_script": script}

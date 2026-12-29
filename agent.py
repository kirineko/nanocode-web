import contextvars
import operator
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict, cast

from langchain.chat_models import init_chat_model
from langchain_core.runnables import RunnableConfig
from langchain.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain.tools import tool
from langchain_core.messages import AIMessageChunk
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from storage import checkpointer

MODEL = "deepseek-flash"
model = init_chat_model(MODEL)

# 全局约束
CWD = os.getcwd()
MAX_OUTPUT = 30_000  # 工具输出最大字符数，防止撑爆上下文
BASH_TIMEOUT = 30  # bash 命令超时（秒）
IGNORE_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build"}

# 当前 worker 的停止信号。ContextVar 按线程隔离,web 端每次运行设置,
# 工具执行期间轮询它,从而实现真正的取消;CLI 不设置(始终为 None)。
_stop_event: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "nanocode_stop_event", default=None
)
CANCELLED_TOOL_RESULT = "error: cancelled by user"


def set_stop_event(event: threading.Event | None):
    return _stop_event.set(event)


def reset_stop_event(token) -> None:
    _stop_event.reset(token)


def is_cancelled() -> bool:
    event = _stop_event.get()
    return event is not None and event.is_set()


def truncate(text: str) -> str:
    """截断过长的输出，保留头尾"""
    if len(text) <= MAX_OUTPUT:
        return text
    head = text[: MAX_OUTPUT // 2]
    tail = text[-MAX_OUTPUT // 2 :]
    return f"{head}\n... [truncated {len(text) - MAX_OUTPUT} chars] ...\n{tail}"


def should_ignore(parts) -> bool:
    """路径各段中是否包含应忽略的目录"""
    return any(part in IGNORE_DIRS for part in parts)


# 1. 工具定义
def _terminate_process(proc: subprocess.Popen) -> None:
    """终止 bash 及其整个进程组(先 SIGTERM,超时再 SIGKILL)。"""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, AttributeError):
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=0.5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, AttributeError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass


@tool
def bash(cmd: str) -> str:
    """Run a shell command and return its combined stdout/stderr.

    Args:
        cmd: The shell command to execute
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    try:
        # start_new_session:让命令及子进程处于独立进程组,停止时可以整组杀掉
        proc = subprocess.Popen(
            cmd,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=CWD,
            start_new_session=True,
        )
    except Exception as err:
        return f"error: {err}"

    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def drain(pipe, chunks: list[str]) -> None:
        try:
            data = pipe.read() if pipe is not None else ""
            if data:
                chunks.append(data)
        except Exception:
            pass

    out_thread = threading.Thread(target=drain, args=(proc.stdout, out_chunks), daemon=True)
    err_thread = threading.Thread(target=drain, args=(proc.stderr, err_chunks), daemon=True)
    out_thread.start()
    err_thread.start()

    deadline = time.monotonic() + BASH_TIMEOUT
    cancelled = False
    timed_out = False
    while proc.poll() is None:
        if is_cancelled():
            cancelled = True
            _terminate_process(proc)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            _terminate_process(proc)
            break
        time.sleep(0.05)

    out_thread.join(timeout=1.0)
    err_thread.join(timeout=1.0)
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass

    if cancelled:
        return CANCELLED_TOOL_RESULT
    if timed_out:
        return f"error: command timed out after {BASH_TIMEOUT}s"

    output = "".join(out_chunks) + "".join(err_chunks)
    if proc.returncode != 0:
        output = f"[exit code {proc.returncode}]\n{output}"
    return truncate(output.strip() or "(empty)")


@tool
def read(path: str, offset: int = 1, limit: int = 2000) -> str:
    """Read a text file and return line-numbered content.

    Args:
        path: File path relative to cwd
        offset: 1-based line number to start from
        limit: Maximum number of lines to return
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    try:
        file = Path(CWD, path).expanduser()
        lines = file.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return f"error: file not found: {path}"
    except IsADirectoryError:
        return f"error: {path} is a directory"

    selected = lines[offset - 1 : offset - 1 + limit]
    if not selected:
        return "(empty)"
    numbered = [f"{offset + i}: {line}" for i, line in enumerate(selected)]
    if offset - 1 + limit < len(lines):
        numbered.append(f"... [{len(lines) - (offset - 1 + limit)} more lines]")
    return truncate("\n".join(numbered))


@tool
def write(path: str, content: str) -> str:
    """Write content to a file, creating parent directories and overwriting if it exists.

    Args:
        path: File path relative to cwd
        content: Full file content to write
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    try:
        file = Path(CWD, path)
        file.parent.mkdir(parents=True, exist_ok=True)
        if is_cancelled():
            return CANCELLED_TOOL_RESULT
        file.write_text(content, encoding="utf-8")
        return f"wrote {len(content)} chars to {path}"
    except Exception as err:
        return f"error: {err}"


@tool
def edit(path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
    """Replace an exact string in a file. `old_text` must match the file content exactly.

    Fails if `old_text` is not found, or matches multiple times (use replace_all to allow that).

    Args:
        path: File path relative to cwd
        old_text: Exact text to replace (must be unique unless replace_all=True)
        new_text: Replacement text
        replace_all: If True, replace every occurrence
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    try:
        file = Path(CWD, path)
        content = file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return f"error: file not found: {path}"
    except IsADirectoryError:
        return f"error: {path} is a directory"

    count = content.count(old_text)
    if count == 0:
        return f"error: old_text not found in {path}"
    if count > 1 and not replace_all:
        return f"error: old_text matches {count} times in {path}; make it unique or set replace_all=True"

    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    updated = (
        content.replace(old_text, new_text)
        if replace_all
        else content.replace(old_text, new_text, 1)
    )
    file.write_text(updated, encoding="utf-8")
    return f"edited {path} ({count if replace_all else 1} replacement{'s' if (count if replace_all else 1) > 1 else ''})"


@tool
def grep(pattern: str, path: str = ".", include: str = "*") -> str:
    """Search file contents with a regex pattern and return matching lines.

    Args:
        pattern: RE2/Python-compatible regular expression
        path: Directory or file to search in, relative to cwd
        include: Glob to filter file names, e.g. "*.py"
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    root = Path(CWD, path)
    if not root.exists():
        return f"error: path not found: {path}"

    try:
        regex = re.compile(pattern)
    except re.error as err:
        return f"error: invalid regex: {err}"

    files = (
        [root]
        if root.is_file()
        else [
            f
            for f in root.rglob("*")
            if f.is_file()
            and f.match(include)
            and not should_ignore(f.relative_to(CWD).parts)
        ]
    )

    results = []
    for file in files:
        if is_cancelled():
            return CANCELLED_TOOL_RESULT
        try:
            for lineno, line in enumerate(
                file.read_text(encoding="utf-8", errors="replace").splitlines(), 1
            ):
                if regex.search(line):
                    results.append(f"{file.relative_to(CWD)}:{lineno}: {line.strip()}")
        except Exception:
            continue  # 跳过二进制/不可读文件

    if not results:
        return f"no matches for /{pattern}/"
    return truncate("\n".join(results))


@tool
def glob(pattern: str, path: str = ".") -> str:
    """List file paths matching a glob pattern, sorted by modification time (newest first).

    Args:
        pattern: Glob pattern, e.g. "*.py" or "src/**/*.ts"
        path: Directory to search in, relative to cwd
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    root = Path(CWD, path)
    if not root.is_dir():
        return f"error: directory not found: {path}"

    matches = [
        f
        for f in root.glob(pattern)
        if f.is_file() and not should_ignore(f.relative_to(CWD).parts)
    ]
    if not matches:
        return f"no files match {pattern}"

    matches.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return truncate("\n".join(str(f.relative_to(CWD)) for f in matches))


# 工具列表
tools = [bash, read, write, edit, grep, glob]
tools_by_name = {tool.name: tool for tool in tools}
model_with_tools = model.bind_tools(tools)


# 2. State定义
class MessagesState(TypedDict):
    messages: Annotated[list[AnyMessage], operator.add]
    llm_calls: int


INTERRUPTED_TOOL_RESULT = "error: tool call was interrupted before returning a result"

# 工具循环步数上限(按 LLM 调用次数计)。不用 LangGraph 的 recursion_limit 兜底:
# 后者按节点计步,llm_call ⇄ tool_node 一来一回消耗 2 步,数值直观性差且报错难以解释。
MAX_LLM_CALLS = 40
SKIPPED_TOOL_RESULT = "error: tool call skipped (step limit reached)"
STEP_LIMIT_NOTICE = (
    f"已达到工具调用步数上限({MAX_LLM_CALLS} 次),本轮自动执行已停止。"
    "请把任务拆小一些,或发送新消息继续处理。"
)


def round_llm_calls(messages: list[AnyMessage]) -> int:
    """统计当前用户回合内的 LLM 调用次数(遇到最近的 HumanMessage 即重置)。

    用消息历史而不是持久化的 llm_calls 计数,这样 /api/chat 的新一轮、
    /api/resume 的恢复以及历史遗留的超限旧会话都会自动获得新的步数预算。
    """
    count = 0
    for msg in reversed(messages):
        if isinstance(msg, HumanMessage):
            break
        if isinstance(msg, AIMessage):
            count += 1
    return count


def ensure_tool_results(messages: list[AnyMessage]) -> list[AnyMessage]:
    """修复不完整的历史:每个带 tool_calls 的 AIMessage 后面必须紧跟对应的 ToolMessage。

    运行在 tool_node 执行中途被停止或抛错时,checkpoint 里可能只留下
    AIMessage(tool_calls) 而没有对应的 ToolMessage;下一次请求若直接追加
    HumanMessage,模型 API 会返回 400。这里为缺失的调用补上中断结果,并丢弃
    没有对应调用的孤立 ToolMessage。返回新列表,不修改原消息对象。
    """
    repaired: list[AnyMessage] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        if isinstance(msg, AIMessage) and msg.tool_calls:
            repaired.append(msg)
            # 收集紧跟其后的工具结果(正常情况下每个 tool_call 恰好一个)
            tool_results: dict[str, ToolMessage] = {}
            j = i + 1
            while j < len(messages):
                candidate = messages[j]
                if not isinstance(candidate, ToolMessage):
                    break
                if candidate.tool_call_id not in tool_results:
                    tool_results[candidate.tool_call_id] = candidate
                j += 1
            for call in msg.tool_calls:
                result = tool_results.get(call["id"])
                if result is None:
                    result = ToolMessage(
                        content=INTERRUPTED_TOOL_RESULT, tool_call_id=call["id"]
                    )
                repaired.append(result)
            i = j
            continue
        if isinstance(msg, ToolMessage):
            # 孤立的工具结果,没有对应的 tool_call,同样会触发 400
            i += 1
            continue
        repaired.append(msg)
        i += 1
    return repaired


def llm_call(state: dict):
    """LLM decides whether to call a tool or not"""

    last = state["messages"][-1]
    llm_calls = 1 if isinstance(last, HumanMessage) else state.get("llm_calls", 0) + 1

    # 已请求暂停:在此 interrupt,当前节点不产生结果;resume 时从这里重新调用模型
    if is_cancelled():
        interrupt({"reason": "stopped by user", "node": "llm_call"})

    prompt = [
        SystemMessage(
            content=(
                "You are a coding agent. You help the user read, write and refactor code.\n"
                f"Working directory: {CWD}\n"
                "Prefer read/grep/glob to understand code before editing.\n"
                "Use edit for precise changes; verify with bash (e.g. run tests) when useful."
            )
        )
    ] + ensure_tool_results(state["messages"])

    # 自己消费流式 chunk:每个 chunk 之间检查停止信号,用户暂停时立即关闭流并 interrupt,
    # 不会继续跑完整个模型输出;累积出的消息保留流式 chunk 的 id,避免重复发送 token。
    stream = model_with_tools.stream(prompt)
    full: Any = None
    try:
        for chunk in stream:
            full = chunk if full is None else full + chunk
            if is_cancelled():
                interrupt({"reason": "stopped by user", "node": "llm_call"})
    finally:
        close = getattr(stream, "close", None)
        if close:
            close()

    if is_cancelled():
        interrupt({"reason": "stopped by user", "node": "llm_call"})

    if full is None:
        response = AIMessage(content="")
    else:
        acc = cast(AIMessageChunk, full)
        response = AIMessage(
            content=acc.content,
            tool_calls=acc.tool_calls,
            invalid_tool_calls=acc.invalid_tool_calls,
            id=acc.id,
            additional_kwargs=acc.additional_kwargs,
            response_metadata=acc.response_metadata,
        )

    return {"messages": [response], "llm_calls": llm_calls}


def pending_tool_call(messages: list[AnyMessage]):
    """返回最近一条 AI 消息中尚未有 ToolMessage 结果的第一个 tool_call。"""
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        if isinstance(msg, HumanMessage):
            return None
        if isinstance(msg, AIMessage) and msg.tool_calls:
            answered: set[str] = set()
            j = idx + 1
            while j < len(messages):
                nxt = messages[j]
                if not isinstance(nxt, ToolMessage):
                    break
                answered.add(nxt.tool_call_id)
                j += 1
            for call in msg.tool_calls:
                if call["id"] not in answered:
                    return call
            return None
    return None


def tool_node(state: dict):
    """执行下一个尚未完成的工具调用;每个 superstep 只执行一个,便于暂停/续跑不重复已完成项。"""

    # 已请求暂停:在执行工具前 interrupt,保证不会产生副作用,resume 后从这里继续
    if is_cancelled():
        interrupt({"reason": "stopped by user", "node": "tool_node"})

    tool_call = pending_tool_call(state["messages"])
    if tool_call is None:
        return {"messages": []}

    name = tool_call["name"]
    tool = tools_by_name.get(name)
    if tool is None:
        observation = f"error: unknown tool: {name}"
    else:
        try:
            observation = tool.invoke(tool_call["args"])
        except Exception as err:
            # 单个工具失败也必须返回 ToolMessage,否则历史会缺少配对结果
            observation = f"error: tool {name} failed: {type(err).__name__}: {err}"

    # 工具执行期间用户按了暂停(例如 bash 进程组已被中止):结果作废,在这里 interrupt,
    # 恢复时会重新执行同一个 tool_call,而不是把它当成已取消的工具结果。
    # 只在"工具确实被中止"时作废:如果工具已经跑完(暂停信号只是迟到,例如命令刚结束
    # 用户才点停止),就提交这个真实结果,避免恢复后把已经生效的操作再执行一次;
    # 暂停挂起点留到下一个节点入口(tool_node/llm_call 的入口 interrupt)去建立。
    if is_cancelled() and observation == CANCELLED_TOOL_RESULT:
        interrupt(
            {"reason": "stopped by user", "node": "tool_node", "tool_call_id": tool_call["id"]}
        )

    return {"messages": [ToolMessage(content=observation, tool_call_id=tool_call["id"])]}


def should_continue(state: MessagesState) -> Literal["tool_node", "limit_node", "__end__"]:
    """Decide if we should continue the loop or stop based upon whether the LLM made a tool call"""

    messages = state["messages"]
    last_message = messages[-1]

    # If the LLM makes a tool call, then perform an action
    if isinstance(last_message, AIMessage) and last_message.tool_calls:
        # 已请求暂停:交给 tool_node 入口 interrupt,保住这个挂起点
        if is_cancelled():
            return "tool_node"
        # 步数预算按本轮(最近一条用户消息之后)计算;用尽则转入 limit_node 收尾
        if round_llm_calls(messages) >= MAX_LLM_CALLS:
            return "limit_node"
        return "tool_node"

    # Otherwise, we stop (reply to the user); END 的值即 "__end__"
    return "__end__"


def after_tool_node(state: MessagesState) -> Literal["tool_node", "llm_call"]:
    """还有未执行的 tool_call 就继续下一个;否则回到模型生成下一步。"""
    if pending_tool_call(state["messages"]) is not None:
        return "tool_node"
    return "llm_call"


def limit_node(state: dict):
    """步数预算用尽时收尾:为未执行的工具调用补上结果,再追加一条说明。

    补 ToolMessage 是为了保持历史合法(AIMessage 的每个 tool_call 都必须有配对结果),
    否则下一轮请求模型 API 会返回 400。
    """
    last_message = state["messages"][-1]
    results = [
        ToolMessage(content=SKIPPED_TOOL_RESULT, tool_call_id=call["id"])
        for call in last_message.tool_calls
    ]
    return {"messages": [*results, AIMessage(content=STEP_LIMIT_NOTICE)]}


# Build workflow
# 注：下行 ignore 为 ty 误报——typing.TypedDict 运行时具备 __required_keys__/__optional_keys__，满足 StateGraph 的 StateLike bound
agent_builder = StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]

# Add nodes
agent_builder.add_node("llm_call", llm_call)
agent_builder.add_node("tool_node", tool_node)
agent_builder.add_node("limit_node", limit_node)

# Add edges to connect nodes
agent_builder.add_edge(START, "llm_call")
agent_builder.add_conditional_edges(
    "llm_call", should_continue, ["tool_node", "limit_node", END]
)
agent_builder.add_conditional_edges(
    "tool_node", after_tool_node, ["tool_node", "llm_call"]
)
agent_builder.add_edge("limit_node", END)

# Compile the agent
# checkpointer 来自 storage.checkpointer: SqliteSaver,按 thread_id 把每步状态写入
# SQLite(.data/nanocode.db),进程重启后历史与中断点仍在,支持中断后续跑
agent = agent_builder.compile(checkpointer=checkpointer)


# 3. 命令行交互入口
def cli_config(thread_no: int) -> RunnableConfig:
    return {
        "configurable": {"thread_id": f"cli-{thread_no}"},
        # 与 web_server.RECURSION_LIMIT 一致:主控制是 MAX_LLM_CALLS,这里只是兜底
        "recursion_limit": 500,
    }


def main():
    print(f"coding-agent | {MODEL} | {CWD}")
    # 历史由 checkpointer 管理,每轮只传新增的用户消息;
    # /c 通过切换 thread_id 开启全新会话
    thread_no = 0
    config = cli_config(thread_no)
    while True:
        try:
            user_input = input("\n❯ ").strip()
        except (KeyboardInterrupt, EOFError):
            break
        if not user_input:
            continue
        if user_input in ("/q", "exit"):
            break
        if user_input == "/c":
            thread_no += 1
            config = cli_config(thread_no)
            print("⏺ 已清空会话")
            continue

        result = agent.invoke(
            {"messages": [HumanMessage(content=user_input)]}, config=config
        )
        messages = result["messages"]

        # 只回显最终回复（无 tool_calls 的最后一条 AI 消息）
        final = messages[-1]
        if getattr(final, "content", None):
            print(f"\n⏺ {final.content}")


if __name__ == "__main__":
    main()

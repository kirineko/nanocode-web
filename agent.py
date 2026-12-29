import operator
import os
import re
import subprocess
from pathlib import Path
from typing import Annotated, Literal, TypedDict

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
from langgraph.graph import END, START, StateGraph

from storage import checkpointer

MODEL = "deepseek-flash"
model = init_chat_model(MODEL)

# 全局约束
CWD = os.getcwd()
MAX_OUTPUT = 30_000  # 工具输出最大字符数，防止撑爆上下文
BASH_TIMEOUT = 30  # bash 命令超时（秒）
IGNORE_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build"}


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
@tool
def bash(cmd: str) -> str:
    """Run a shell command and return its combined stdout/stderr.

    Args:
        cmd: The shell command to execute
    """
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=BASH_TIMEOUT,
            cwd=CWD,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0:
            output = f"[exit code {proc.returncode}]\n{output}"
        return truncate(output.strip() or "(empty)")
    except subprocess.TimeoutExpired:
        return f"error: command timed out after {BASH_TIMEOUT}s"


@tool
def read(path: str, offset: int = 1, limit: int = 2000) -> str:
    """Read a text file and return line-numbered content.

    Args:
        path: File path relative to cwd
        offset: 1-based line number to start from
        limit: Maximum number of lines to return
    """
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
    try:
        file = Path(CWD, path)
        file.parent.mkdir(parents=True, exist_ok=True)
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
    "请把任务拆小一些再继续,或回复“继续”让我接着做。"
)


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

    # 改变State： messages增加一个AIMessage，llm_calls增加1
    return {
        "messages": [
            model_with_tools.invoke(
                [
                    SystemMessage(
                        content=(
                            "You are a coding agent. You help the user read, write and refactor code.\n"
                            f"Working directory: {CWD}\n"
                            "Prefer read/grep/glob to understand code before editing.\n"
                            "Use edit for precise changes; verify with bash (e.g. run tests) when useful."
                        )
                    )
                ]
                + ensure_tool_results(state["messages"])
            )
        ],
        "llm_calls": state.get("llm_calls", 0) + 1,
    }


def tool_node(state: dict):
    """Performs the tool call"""

    result = []
    for tool_call in state["messages"][-1].tool_calls:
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
        result.append(ToolMessage(content=observation, tool_call_id=tool_call["id"]))
    return {"messages": result}


def should_continue(state: MessagesState) -> Literal["tool_node", "limit_node", "__end__"]:
    """Decide if we should continue the loop or stop based upon whether the LLM made a tool call"""

    messages = state["messages"]
    last_message = messages[-1]

    # If the LLM makes a tool call, then perform an action
    if isinstance(last_message, AIMessage) and last_message.tool_calls:
        # 步数预算用尽:不再执行工具,转入 limit_node 收尾(避免撞 recursion_limit 硬报错)
        if state.get("llm_calls", 0) >= MAX_LLM_CALLS:
            return "limit_node"
        return "tool_node"

    # Otherwise, we stop (reply to the user); END 的值即 "__end__"
    return "__end__"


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
agent_builder.add_edge("tool_node", "llm_call")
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
        "recursion_limit": 200,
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

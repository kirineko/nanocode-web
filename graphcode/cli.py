"""命令行交互入口:python -m graphcode.cli。

支持 /q 退出、/c 清空会话、/compact [重点] 主动压缩;需要人工审批时在终端里询问。
"""

from collections.abc import Mapping
from typing import Any

from langchain.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import Command

from graphcode import config as app_config
from graphcode.agent import RECURSION_LIMIT, agent
from graphcode.agent.budget import can_continue, new_budget
from graphcode.agent.tool_selection import select_tool_groups
from graphcode.common.runtime import set_loaded_tool_groups, set_session_id, set_skill_tools, start_log_run, workspace
from graphcode.common.skills import expand_command
from graphcode.settings import MAX_TASK_SEGMENTS


def cli_config(thread_no: int) -> RunnableConfig:
    return {
        "configurable": {"thread_id": f"cli-{thread_no}"},
        "recursion_limit": RECURSION_LIMIT,
    }


def pending_approval_of(result: Mapping[str, Any]) -> dict | None:
    """从 invoke 的返回结果里取出待审批的请求(没有则返回 None)。"""
    for intr in result.get("__interrupt__") or ():
        value = getattr(intr, "value", None)
        if isinstance(value, dict) and value.get("reason") == "approval":
            return value
    return None


def pending_budget_of(result: Mapping[str, Any]) -> dict | None:
    """从 invoke 的返回结果里取出阶段预算暂停(没有则返回 None)。"""
    for intr in result.get("__interrupt__") or ():
        value = getattr(intr, "value", None)
        if isinstance(value, dict) and value.get("reason") == "budget_limit":
            return value
    return None


def describe_approval(request: dict) -> str:
    """把待审批的工具调用渲染成终端可读的形式。"""
    name = str(request.get("name") or "")
    args = request.get("args") or {}
    path = args.get("path", "")
    if name == "bash":
        body = f"命令: {args.get('cmd', '')}"
        if args.get("result_code"):
            body += f"\nMonty 输出处理脚本:\n{args['result_code']}"
    elif name == "write":
        content = str(args.get("content", ""))
        preview = (
            content if len(content) <= 800 else content[:800] + f"…(共 {len(content)} 字符)"
        )
        body = f"写入文件: {path}\n{preview}"
    elif name == "edit":
        body = (
            f"编辑文件: {path}\n"
            f"- {args.get('old_text', '')}\n"
            f"+ {args.get('new_text', '')}"
        )
    else:
        body = f"{name}({args})"
    if request.get("rule") == "path":
        # 路径级守卫(不看会话开关):说不清为什么拦,用户只能盲点
        body = (
            f"⚠ 目标在工作区之外: {request.get('target', '')}\n"
            f"  (当前工作区: {workspace()})\n"
            f"  (工作区之外的写操作不受「人工审批」开关控制,每次都要确认)\n"
            f"{body}"
        )
    return body


def ask_approval(request: dict) -> str:
    """命令行下询问是否批准;返回 approve / reject。"""
    print(f"\n⏺ 需要确认: {request.get('name')}")
    print(f"  {describe_approval(request)}")
    try:
        answer = input("  允许执行? [y/N] ").strip().lower()
    except (KeyboardInterrupt, EOFError):
        return "reject"
    return "approve" if answer in ("y", "yes") else "reject"


def run_compact(config: RunnableConfig, focus: str) -> None:
    """主动压缩:/compact [重点提示],与网页端的「压缩上下文」按钮等价"""
    result = agent.invoke({"compact_request": {"focus": focus}}, config=config)
    compaction = result.get("compaction") or {}
    if compaction.get("skipped"):
        print("⏺ 历史太短,没有可压缩的内容")
    else:
        print(
            f"⏺ 已压缩 {compaction.get('summarized', 0)} 条旧消息"
            f",上下文 {compaction.get('tokens_before', 0)} → "
            f"{compaction.get('tokens_after', 0)} tokens"
        )


def main(max_segments: int = 1) -> None:
    from graphcode.common.logging_setup import setup_logging

    setup_logging()
    print(f"graphcode | {app_config.model_name()} | {workspace()}")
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
        # CLI 每次 /c 都会切换 checkpoint,产物的授权范围也必须一同切换。
        set_session_id(f"cli-{thread_no}")
        start_log_run()
        if user_input == "/compact" or user_input.startswith("/compact "):
            run_compact(config, user_input[len("/compact") :].strip())
            continue

        expanded, skill = expand_command(user_input)
        set_skill_tools(tuple(skill.tools) if skill is not None else ())
        set_loaded_tool_groups(select_tool_groups(user_input))
        content = expanded if skill is not None else user_input
        result = agent.invoke(
            {
                "messages": [HumanMessage(content=content)],
                "llm_calls": 0,
                "task_budget": new_budget(max_segments),
                "tool_groups": list(select_tool_groups(user_input)),
            },
            config=config,
        )
        # 中断可能是人工审批或阶段预算暂停;前者由终端批准,后者由用户决定续期/停止。
        while True:
            request = pending_approval_of(result)
            if request is not None:
                result = agent.invoke(Command(resume=ask_approval(request)), config=config)
                continue
            budget = pending_budget_of(result)
            if budget is None:
                break
            progress = budget.get("task_budget")
            if progress and len(result.get("__interrupt__") or []) == 1 and can_continue(progress):
                print(
                    f"自动进入第 {progress['current_segment'] + 1}/{progress['max_segments']} 段，"
                    f"累计 {progress['total_calls']} 次主模型调用，已报告 {progress['total_tokens']} tokens"
                )
                result = agent.invoke(Command(resume="auto"), config=config)
                continue
            calls = int(budget.get("calls") or 0)
            budget_max = int(budget.get("budget") or 0)
            try:
                answer = input(
                    f"\n本段 {calls} 次模型调用已完成（上限 {budget_max}）。"
                    f"输入 y 继续一段，或输入 1–{MAX_TASK_SEGMENTS} 追加段数，回车停止 [N] "
                ).strip().lower()
            except EOFError:
                answer = "n"
            decision = "continue" if answer in ("y", "yes") else "stop"
            if answer in {str(n) for n in range(1, MAX_TASK_SEGMENTS + 1)}:
                decision = f"extend:{answer}"
            result = agent.invoke(Command(resume=decision), config=config)
        messages = result["messages"]

        # 只回显最终回复(无 tool_calls 的最后一条 AI 消息)
        final = messages[-1]
        if getattr(final, "content", None):
            print(f"\n⏺ {final.content}")


if __name__ == "__main__":
    main()

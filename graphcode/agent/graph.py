"""Agent 的图:状态定义、节点(tool_node / limit_node)、条件路由与编译。

    START → route_entry ─┬─ compact_node ─(手动→END / 自动→llm_call)
                         └─ llm_call ─┬─ tool_node ⇄ (工具/压缩/模型)
                                      │    └─ code_node ⟲ (code_mode 脚本,写入处分步)
                                      ├─ limit_node ─ 暂停 → 续期 / 停止
                                      └─ END

运行期间用户插队/排队的消息放在状态字段 `user_input` 里,由 llm_call 在调模型前
消费并清空(见 llm.py: llm_call)。
"""

import logging
import time
from pathlib import Path
from typing import Annotated, Literal, TypedDict

from langchain.messages import AIMessage, AnyMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import patch_config
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command, interrupt

from graphcode.agent.budget import TaskBudget, new_budget, next_segment
from graphcode.agent.codemode import code_node, new_script
from graphcode.agent.compact import compact_node, needs_compaction
from graphcode.agent.history import pending_tool_call
from graphcode.agent.llm import llm_call
from graphcode.agent.lsp import LANGUAGES
from graphcode.agent.permissions import approval_request
from graphcode.agent.tools import CODE_MODE_REPLACES, tools, tools_by_name
from graphcode.agent.tools.diagnostics import check_paths, lsp_enabled
from graphcode.agent.tools.shell import finish_analysis
from graphcode.common.paths import target_path
from graphcode.common.runtime import is_cancelled, publish_runtime, should_abandon, workspace
from graphcode.settings import (
    CANCELLED_TOOL_RESULT,
    CODE_MODE_MAX_EFFECTS,
    MAX_LLM_CALLS,
    REJECTED_TOOL_RESULT,
)
from graphcode.storage import checkpointer

logger = logging.getLogger(__name__)

# 与 api.runtime.RECURSION_LIMIT 同源的兜底上限:主控制是 MAX_LLM_CALLS,这里只是保险
# code_mode 每个写入/命令调用另占一步。
RECURSION_LIMIT = MAX_LLM_CALLS * (2 * len(tools) + 3 + CODE_MODE_MAX_EFFECTS) + 100


# ---------------------------------------------------------------- 状态
class MessagesState(TypedDict):
    # 用 add_messages 而不是 operator.add:它支持 RemoveMessage(压缩历史时删消息),
    # 并给缺少 id 的消息(如 tool_node 产出的 ToolMessage)补上 id,便于精确替换/删除
    messages: Annotated[list[AnyMessage], add_messages]
    llm_calls: int
    task_budget: TaskBudget
    summary: str  # 压缩后的历史摘要(空串 = 还没压缩过)
    compact_request: dict | None  # 手动压缩请求,{"focus": str};None 表示没有
    compaction: dict | None  # 最近一次压缩的信息(tokens/条数/是否手动),给 UI 用
    # 运行期间用户插队/排队的消息(见 api/worker.py 的收尾入队):下一次进 llm_call 时
    # 由节点消费并清空 —— 走 checkpoint,所以进程重启后也不会丢
    user_input: list[AnyMessage] | None
    # 本次连续任务实际绑定的可选工具组;恢复/压缩沿用,避免 schema 与主请求不一致。
    tool_groups: list[str] | None
    # 审批恢复时会话开关可能已变,待执行调用仍按生成它时的模式校验。
    tool_code_mode: bool
    # 当前用户请求的轻量清单:状态快照随 checkpoint 恢复,不进只追加消息流水。
    task_list: dict | None
    # 命令和脚本之间的持久化边界,只存原文引用、退出信息及脚本。
    pending_analysis: dict | None
    # 执行中的 code_mode 脚本:代码、沙箱快照、待执行调用和记录,见 agent/codemode.py。
    pending_script: dict | None


SKIPPED_TOOL_RESULT = CANCELLED_TOOL_RESULT


# ---------------------------------------------------------------- 节点
def _cancelled_tool_result(state: dict) -> dict:
    """把当前挂起的 tool_call 作废:补一条「已取消」的 ToolMessage。

    用于「用户插队」的续跑(见 api/worker.py 的 enqueue_queued):续跑时 resume 值是
    固定的 "interrupt",节点重新从入口跑一遍 —— 要是不作废,就会真的去执行那个被
    插队打断的工具;而且历史里悬空的 tool_call 会让下一轮请求模型 API 400。
    """
    tool_call = pending_tool_call(state["messages"])
    if tool_call is None:
        return {"messages": []}
    return {
        "messages": [
            ToolMessage(
                content=CANCELLED_TOOL_RESULT,
                tool_call_id=tool_call["id"],
                name=tool_call.get("name"),
            )
        ]
    }


def tool_node(state: dict, config: RunnableConfig | None = None):
    """执行下一个尚未完成的工具调用;每个 superstep 只执行一个,便于暂停/续跑不重复已完成项。"""

    # 已请求暂停:在执行工具前 interrupt,保证不会产生副作用,resume 后从这里继续。
    # 两种情况下要在执行工具前 interrupt:
    # - is_cancelled():用户按了停止 / 插队,挂起点留在这里;
    # - should_abandon():这次续跑是来消费插队消息的(api/worker.py),把挂起的 interrupt
    #   用 resume 值 "interrupt" 顶回去,再把那个工具调用作废(不重新执行它)。
    if (is_cancelled() or should_abandon()) and (
        interrupt({"reason": "stopped by user", "node": "tool_node"}) == "interrupt"
    ):
        return _cancelled_tool_result(state)

    tool_call = pending_tool_call(state["messages"])
    if tool_call is None:
        return {"messages": []}

    name = tool_call["name"]

    # 模型会模仿历史里已撤下的工具。审批前拦住,旧 checkpoint 没有模式时保留原审批流程。
    scripted = state.get("tool_code_mode")
    if (scripted is True and name in CODE_MODE_REPLACES) or (
        scripted is False and name == "code_mode"
    ):
        hint = (
            f"Call {name} inside code_mode using await."
            if scripted else "Use direct tools instead."
        )
        return {
            "messages": [
                ToolMessage(
                    content=f"error: {name} is unavailable in this mode. {hint}",
                    tool_call_id=tool_call["id"],
                    name=name,
                    status="error",
                )
            ]
        }

    # 人工审批闸门:两条规则(工具名级开关 + 路径级守卫)在 approval_request 里**一次**判定完。
    # 这个 interrupt 调用位置固定,只有 gate 的判定决定要不要弹窗;判定是纯函数
    # (只看工具名、参数里的 path、会话开关、工作区),所以恢复运行时重新判定会得到同一个结果,
    # LangGraph 按调用顺序把 resume 值配给 interrupt(),不会重复弹窗。
    # 注意:如果 checkpoint 里已经有待审批的挂起,恢复运行必须保持闸门成立——
    # 所以审查开关有待审批时不许关(api/routes_sessions.py)、也不能改工作区(判定依赖它)。
    gate = approval_request(name, tool_call["args"], str(tool_call.get("id") or ""))
    if gate is not None:
        request = {
            "reason": "approval",
            "node": "tool_node",
            "tool_call_id": tool_call["id"],
            "name": name,
            "args": tool_call["args"],
            **gate,
        }
        decision = interrupt(request)
        # 先按过停止时,这次重跑不再经过入口的停止 interrupt,续跑带的 "continue" 会落到
        # 这里。它不是审批结论,要重新询问,否则会被当成拒绝。
        while decision == "continue":
            decision = interrupt(request)
        # 审批结论进日志(审计):谁在什么规则下被放行/拒绝,事后只能靠这几行还原。
        # 首次进入时 interrupt 会直接抛出挂起,所以这里只在恢复那一次记一笔。
        rule = str(gate.get("rule") or "tool")
        target = str(gate.get("target") or "")
        where = f" target={target}" if target else ""
        if decision == "interrupt":
            logger.info("审批未决(等待期间插队): %s rule=%s", name, rule)
            # 等审批期间用户插队了新消息:这次工具调用作废(补一条「已取消」结果),
            # 接着进 llm_call 由它把插队消息并进历史、回答用户的新问题。
            return _cancelled_tool_result(state)
        if decision != "approve":
            logger.warning("审批被拒绝: %s rule=%s%s", name, rule, where)
            # 拒绝也要回一条 ToolMessage:AI 的每个 tool_call 都必须有配对结果,
            # 否则下一轮请求模型 API 会返回 400
            return {
                "messages": [
                    ToolMessage(
                        content=REJECTED_TOOL_RESULT,
                        tool_call_id=tool_call["id"],
                        name=name,
                    )
                ]
            }
        logger.info("审批通过: %s rule=%s%s", name, rule, where)

    if name == "code_mode":
        # 脚本内的写入要分步落盘和审批,交给 code_node。
        code = str(tool_call["args"].get("code") or "")
        return {"pending_script": new_script(tool_call["id"], code)}

    tool = tools_by_name.get(name)
    discovered_groups: list[str] | None = None
    task_update: dict | None = None
    changed = None
    if tool is None:
        logger.warning("模型调用了不存在的工具: %s", name)
        observation = f"error: unknown tool: {name}"
    else:
        started = time.monotonic()
        try:
            # 传运行配置:research_task 据此隔离子图 thread_id 并累计本会话用量。
            if name == "bash" and tool_call["args"].get("result_code"):
                config = patch_config(config, configurable={"defer_bash_analysis": True})
            observation = tool.invoke(tool_call["args"], config=config)
            if name == "bash" and isinstance(observation, dict):
                return {"pending_analysis": {**observation, "tool_call_id": tool_call["id"]}}
            if name in {"write", "edit"} and isinstance(observation, dict):
                changed = observation["changed"]
                observation = observation["content"]
            elif name == "tool_search" and isinstance(observation, dict):
                # StructuredTool.invoke 会恢复 ContextVar,所以发现工具用结构化结果
                # 把选择交给外层节点,而不是依赖工具内部 set ContextVar 泄漏。
                discovered_groups = [str(group) for group in observation.get("tool_groups") or []]
                observation = str(observation.get("content") or "")
            elif name in {"task_write", "task_clear"} and isinstance(observation, dict):
                # 校验失败返回 task_list=None:保留旧清单,不能让半份非法输入覆盖状态。
                task_update = observation.get("task_list")
                observation = str(observation.get("content") or "")
            # bash 在拿到真实退出码时记录,不能靠命令输出猜状态。其他工具按回执约定判定。
            if name != "bash":
                status = "完成"
                if observation == CANCELLED_TOOL_RESULT:
                    status = "取消"
                elif isinstance(observation, str) and observation.startswith("error:"):
                    status = "失败"
                logger.info("工具 %s %.0fms %s", name, (time.monotonic() - started) * 1000, status)
        except Exception as err:
            # 单个工具失败也必须返回 ToolMessage,否则历史会缺少配对结果
            logger.warning("工具 %s 抛错", name, exc_info=True)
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

    update = {
        "messages": [
            ToolMessage(
                content=observation, tool_call_id=tool_call["id"], name=name,
                artifact={"changed": changed} if changed else None,
            )
        ]
    }
    if discovered_groups is not None:
        # 工具发现只更新运行时状态还不够:必须进 checkpoint,下一轮 llm_call 才会
        # 用同一组工具重建 schema;普通工具调用不扩大工具集。
        update["tool_groups"] = discovered_groups
    if task_update is not None:
        update["task_list"] = task_update
        # 沿用 worker 绑定的流,避免图反向导入 API 并再次查询会话表。
        publish_runtime({"type": "task_list", "task_list": task_update})
    return update


def analysis_node(state: MessagesState):
    """命令已完成。继续只重试脚本,插队也要给已执行的命令补齐真实回执。"""
    receipt = state["pending_analysis"]
    assert receipt is not None
    if should_abandon() or is_cancelled():
        decision = interrupt({"reason": "stopped by user", "node": "analysis_node"})
    else:
        decision = None
    content = receipt["header"] + "\n命令已执行，输出分析已取消。"
    if decision != "interrupt":
        result = finish_analysis(receipt)
        if result == CANCELLED_TOOL_RESULT:
            interrupt({"reason": "stopped by user", "node": "analysis_node"})
        else:
            content = result
    return {
        "pending_analysis": None,
        # 已显式请求处理命令输出,后续可以直接换脚本重试,无需额外一轮发现工具。
        "tool_groups": list(dict.fromkeys([*(state.get("tool_groups") or []), "artifacts"])),
        "messages": [ToolMessage(content=content, tool_call_id=receipt["tool_call_id"], name="bash")],
    }


def limit_node(state: dict):
    """阶段预算用尽时暂停;续期先重置计数,再执行原来的工具,不能把调用标记为跳过。

    interrupt 前的 AIMessage(tool_calls) 已写入 checkpoint。若此时先补「预算耗尽未执行」
    的 ToolMessage 再 END,就永久失去无损续跑的机会;恢复时也不能让 llm_call 消费普通
    用户消息,否则旧工具调用和排队输入会交错。只有用户明确停止时才补齐未执行结果。
    """
    budget = state.get("task_budget")
    if not budget:
        budget = new_budget()
        budget["total_calls"] = int(state.get("llm_calls", 0))
    decision = interrupt(
        {
            "reason": "budget_limit",
            "task_budget": budget,
            "node": "limit_node",
            "calls": int(state.get("llm_calls", 0)),
            "budget": MAX_LLM_CALLS,
        }
    )
    if decision in ("continue", "auto") or (isinstance(decision, str) and decision.startswith("extend:")):
        # llm_call 会在下一次模型调用时把它加为 1;这里必须先归零,否则路由又回 limit。
        return Command(
            update={"llm_calls": 0, "task_budget": next_segment(budget, decision)}, goto="tool_node"
        )
    last_message = state["messages"][-1]
    results = [
        ToolMessage(
            content=SKIPPED_TOOL_RESULT, tool_call_id=call["id"], name=call.get("name")
        )
        for call in last_message.tool_calls
    ]
    return Command(update={"messages": results}, goto=END)


# ---------------------------------------------------------------- 路由
def should_continue(state: MessagesState) -> Literal["tool_node", "limit_node", "__end__"]:
    """Decide if we should continue the loop or stop based upon whether the LLM made a tool call"""

    messages = state["messages"]
    last_message = messages[-1]

    # If the LLM makes a tool call, then perform an action
    if isinstance(last_message, AIMessage) and last_message.tool_calls:
        # 恰好在段尾停止也必须保留预算中断,否则恢复后能多跑一次模型。
        # 未到预算的停止仍由 tool_node 入口处理。
        # 用状态里的计数而不是数消息,压缩历史删掉消息也不会把预算清零
        if state.get("llm_calls", 0) >= MAX_LLM_CALLS:
            return "limit_node"
        return "tool_node"

    # Otherwise, we stop (reply to the user); END 的值即 "__end__"
    return "__end__"


def route_entry(state: MessagesState) -> Literal["compact_node", "llm_call"]:
    """图入口:需要压缩(手动请求或用量超阈值)就先压缩,否则直接调用模型

    运行期间攒下的插队/排队消息(user_input)在 llm_call 里消费 —— 不要单独加
    入口节点:恢复一条挂起的审批/停止时 LangGraph 从 tool_node 接着跑、不重新进
    图的入口,只有「每次要调模型前」这条路两种来源都会经过。
    """
    return "compact_node" if needs_compaction(state) else "llm_call"


def after_compact(state: MessagesState) -> Literal["llm_call", "__end__"]:
    """手动压缩是一次性操作,压完就结束;自动压缩则继续本轮对话"""
    compaction = state.get("compaction") or {}
    return "__end__" if compaction.get("manual") else "llm_call"


def changed_files(state: MessagesState) -> list[tuple[ToolMessage, str]]:
    """只取最近一次模型调用后写成功的文件,从回执恢复批次,不另维护跨轮队列。"""
    changes = []
    for msg in reversed(state["messages"]):
        if not isinstance(msg, ToolMessage):
            break
        if isinstance(msg.artifact, dict) and (changed := msg.artifact.get("changed")):
            # write/edit 给一个路径,code_mode 一个脚本可能改多个。
            for path in dict.fromkeys([changed] if isinstance(changed, str) else changed):
                # 工作区外的写入(如 /tmp 临时脚本)本来就查不了,别往回执里塞「未检查」。
                if Path(path).suffix in LANGUAGES and target_path(path).resolve().is_relative_to(
                    Path(workspace()).resolve()
                ):
                    changes.append((msg, path))
    return changes


def lsp_node(state: MessagesState):
    """写入已进 checkpoint。中途暂停只需重跑诊断,不重复执行已经生效的 edit。"""
    changes = changed_files(state)
    if should_abandon():
        # 插队时消费对应的 resume 值,保留上一批写入回执。
        interrupt({"reason": "stopped by user", "node": "lsp_node"})
        return {}
    if not changes:
        return {}
    try:
        report = check_paths([path for _, path in changes])
    except Exception as exc:
        report = f"LSP 未确认: {exc}"
    if is_cancelled() and report == CANCELLED_TOOL_RESULT:
        interrupt({"reason": "stopped by user", "node": "lsp_node"})
        return {}
    # 同 id 更新模型上下文中的工具结果,避免伪造调用或将不可信诊断升格为系统指令。
    receipt = changes[0][0]
    return {"messages": [receipt.model_copy(update={"content": f"{receipt.content}\n{report}"})]}


def after_tool_node(
    state: MessagesState,
) -> Literal["tool_node", "code_node", "analysis_node", "lsp_node", "compact_node", "llm_call"]:
    """还有未执行的 tool_call 就继续下一个;否则视上下文用量决定压缩或回到模型"""
    if state.get("pending_script"):
        return "code_node"
    if state.get("pending_analysis"):
        return "analysis_node"
    if pending_tool_call(state["messages"]) is not None:
        return "tool_node"
    if changed_files(state) and lsp_enabled():
        return "lsp_node"
    return route_entry(state)


# ---------------------------------------------------------------- 组图
def build_graph():
    # 注：下行 ignore 为 ty 误报——typing.TypedDict 运行时具备
    # __required_keys__/__optional_keys__，满足 StateGraph 的 StateLike bound
    builder = StateGraph(MessagesState)  # ty: ignore[invalid-argument-type]

    builder.add_node("llm_call", llm_call)
    builder.add_node("tool_node", tool_node)
    builder.add_node("analysis_node", analysis_node)
    builder.add_node("code_node", code_node)
    builder.add_node("lsp_node", lsp_node)
    builder.add_node("limit_node", limit_node)
    builder.add_node("compact_node", compact_node)

    builder.add_conditional_edges(START, route_entry, ["compact_node", "llm_call"])
    builder.add_conditional_edges("compact_node", after_compact, ["llm_call", END])
    builder.add_conditional_edges(
        "llm_call", should_continue, ["tool_node", "limit_node", END]
    )
    for source in ("tool_node", "analysis_node", "code_node"):
        builder.add_conditional_edges(
            source,
            after_tool_node,
            ["tool_node", "code_node", "analysis_node", "lsp_node", "compact_node", "llm_call"],
        )
    builder.add_conditional_edges("lsp_node", route_entry, ["compact_node", "llm_call"])
    builder.add_edge("limit_node", END)
    return builder


# checkpointer 来自 storage:SqliteSaver,按 thread_id 把每步状态写入
# SQLite(~/.graphcode/graphcode.db),进程重启后历史与中断点仍在,支持中断后续跑
agent = build_graph().compile(checkpointer=checkpointer)

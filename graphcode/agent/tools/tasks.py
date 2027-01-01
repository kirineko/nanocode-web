"""任务清单工具:返回状态快照,由主图工具节点原子写入 checkpoint。"""

from typing import Any

from langchain.tools import tool

from graphcode.agent.tasks import normalize_tasks, render_tasks, task_snapshot
from graphcode.common.runtime import is_cancelled
from graphcode.settings import CANCELLED_TOOL_RESULT


def _result(tasks: list[dict]) -> dict:
    # 与 tool_search 同理:不能靠 StructuredTool 内部 ContextVar 传状态,由 graph 写回。
    return {"content": render_tasks(tasks), "task_list": task_snapshot(tasks)}


@tool
def task_write(tasks: list[dict[str, Any]]) -> dict[str, object]:
    """Replace the lightweight task checklist for the current user request.

    Use only for multi-step work: record the remaining plan, mark the current step
    in_progress, and mark steps done only after their verification really finished.
    Pass the full checklist (not a diff); use [] to clear it. Keep at most 12 items,
    one in_progress item. This is not a project-management board or a place for logs.

    Args:
        tasks: Full list of {id, content, status, note}; status is pending/in_progress/done
    """
    if is_cancelled():
        return {"content": CANCELLED_TOOL_RESULT, "task_list": None}
    try:
        return _result(normalize_tasks(tasks))
    except ValueError as err:
        # 校验失败不改变旧清单:模型可修正后整体重交,而不是留下半份计划。
        return {"content": f"error: invalid task list: {err}", "task_list": None}


@tool
def task_clear() -> dict[str, object]:
    """Clear the session's lightweight task checklist after the work is complete or abandoned."""
    if is_cancelled():
        return {"content": CANCELLED_TOOL_RESULT, "task_list": None}
    return _result([])

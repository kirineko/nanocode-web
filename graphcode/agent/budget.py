"""主任务的分段授权。只在图节点提交时计数,恢复或重放不会另外扣一次。"""

from typing import TypedDict

from graphcode.settings import MAX_TASK_SEGMENTS


class TaskBudget(TypedDict):
    current_segment: int
    max_segments: int
    total_calls: int
    total_tokens: int
    # 用户是否一次授权过多段。段号会随手动继续递增,不能靠它判断。
    long_task: bool


def new_budget(segments: int = 1) -> TaskBudget:
    """每次授权包含首段,默认只跑一段。"""
    if not 1 <= segments <= MAX_TASK_SEGMENTS:
        raise ValueError("段数超出允许范围")
    return TaskBudget(
        current_segment=1, max_segments=segments, total_calls=0, total_tokens=0, long_task=segments > 1
    )


def can_continue(budget: TaskBudget | None) -> bool:
    """旧检查点没有授权。手动追加后段号继续递增,每次授权仍有上限。"""
    return bool(budget and 0 < budget["max_segments"] - budget["current_segment"] < MAX_TASK_SEGMENTS)


def next_segment(budget: TaskBudget, decision: str) -> TaskBudget:
    """自动续跑只消耗现有授权,手动继续按用户这一次选择的段数重新授权。"""
    current = budget["current_segment"]
    long_task = budget.get("long_task", False)
    if decision == "auto":
        if not can_continue(budget):
            raise ValueError("自动续跑预算不足")
        limit = budget["max_segments"]
    else:
        segments = 1 if decision == "continue" else int(decision.removeprefix("extend:"))
        if not 1 <= segments <= MAX_TASK_SEGMENTS:
            raise ValueError("追加段数超出允许范围")
        limit = current + segments
        long_task = long_task or segments > 1
    return {**budget, "current_segment": current + 1, "max_segments": limit, "long_task": long_task}

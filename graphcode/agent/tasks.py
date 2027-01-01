"""会话级轻量任务清单:校验、快照渲染,不做依赖图或自动调度。

放 checkpoint 而不是 messages 表:清单是当前状态,不是用户/助手发言;压缩历史后
仍能恢复未完成事项,界面流水也不会被每次状态更新刷屏。
"""

from typing import Any

from graphcode.settings import TASK_LIST_MAX_ITEMS, TASK_LIST_TEXT_MAX

VALID_TASK_STATUSES = {"pending", "in_progress", "done"}


def normalize_tasks(items: Any) -> list[dict]:
    """把模型输入收敛成小型、可序列化的任务快照;非法输入给可读错误。"""
    if not isinstance(items, list):
        raise ValueError("tasks 必须是数组")
    if len(items) > TASK_LIST_MAX_ITEMS:
        raise ValueError(f"任务清单最多 {TASK_LIST_MAX_ITEMS} 项,请合并或删除已完成细节")
    tasks: list[dict] = []
    active = 0
    seen: set[str] = set()
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 项必须是对象")
        task_id = str(item.get("id") or "").strip()
        content = str(item.get("content") or "").strip()
        status = str(item.get("status") or "pending")
        note = str(item.get("note") or "").strip()
        if not task_id or not content:
            raise ValueError(f"第 {index} 项必须有 id 和 content")
        if task_id in seen:
            raise ValueError(f"任务 id 重复: {task_id}")
        if status not in VALID_TASK_STATUSES:
            raise ValueError(f"任务 {task_id} 状态只能是 pending / in_progress / done")
        if len(content) > TASK_LIST_TEXT_MAX or len(note) > TASK_LIST_TEXT_MAX:
            raise ValueError(f"任务 {task_id} 的 content/note 各不能超过 {TASK_LIST_TEXT_MAX} 字符")
        if status == "in_progress":
            active += 1
        seen.add(task_id)
        tasks.append({"id": task_id, "content": content, "status": status, "note": note})
    if active > 1:
        raise ValueError("同一时间最多一个 in_progress 任务")
    return tasks


def task_snapshot(tasks: list[dict]) -> dict:
    """统一工具结果与 API 的快照形状,前端不需要推断完成数。"""
    done = sum(task["status"] == "done" for task in tasks)
    return {"items": tasks, "done": done, "total": len(tasks)}


def render_tasks(tasks: list[dict]) -> str:
    """给模型/工具的紧凑文本;每项一行,避免把清单变成第二份长篇计划。"""
    if not tasks:
        return "任务清单为空。多步骤任务可用 task_write 建立;完成后用 task_clear 清空。"
    marks = {"pending": "○", "in_progress": "→", "done": "✓"}
    lines = []
    for task in tasks:
        line = f"{marks[task['status']]} {task['id']} [{task['status']}] {task['content']}"
        if task.get("note"):
            line += f" — {task['note']}"
        lines.append(line)
    return "\n".join(lines)

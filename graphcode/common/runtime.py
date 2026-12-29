"""运行时上下文:按线程(worker)隔离的停止信号、审批开关、思考强度与工作区。

这些值用 ContextVar 存:web 端每次运行(worker 线程)设置一份,工具执行期间轮询它们,
CLI 不设置就走默认值。这样同一个进程能同时跑多个会话而互不干扰。
"""

import contextvars
import threading
from pathlib import Path

from graphcode.settings import DEFAULT_CWD, DEFAULT_REASONING_EFFORT, REASONING_EFFORTS

# 停止信号:工具执行期间轮询它,从而实现真正的取消;CLI 不设置(始终为 None)
_stop_event: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "graphcode_stop_event", default=None
)


class ApprovalSwitch:
    """人工审批开关。

    作为 ContextVar 的值按 worker 线程共享,而且是个可变对象——所以运行中途翻转
    也会立即生效(下一次工具调用走新策略),即「本轮生效」。
    """

    def __init__(self, enabled: bool = True):
        self.enabled = enabled

    def __repr__(self) -> str:  # 便于调试/日志
        return f"ApprovalSwitch(enabled={self.enabled})"


# None = 没有显式设置开关(CLI 场景),此时默认需要审批
_approval_switch: contextvars.ContextVar[ApprovalSwitch | None] = (
    contextvars.ContextVar("graphcode_approval_switch", default=None)
)

# 本次运行的思考强度(CLI 不设置,用默认值)
_reasoning_effort: contextvars.ContextVar[str] = contextvars.ContextVar(
    "graphcode_reasoning_effort", default=DEFAULT_REASONING_EFFORT
)

# 当前工作区(绝对路径);空串 = 用默认工作区
_workspace: contextvars.ContextVar[str] = contextvars.ContextVar(
    "graphcode_workspace", default=""
)


# ------------------------------------------------------------- 停止信号
def set_stop_event(event: threading.Event | None):
    return _stop_event.set(event)


def reset_stop_event(token) -> None:
    _stop_event.reset(token)


def is_cancelled() -> bool:
    event = _stop_event.get()
    return event is not None and event.is_set()


# ------------------------------------------------------------- 审批开关
def set_approval_switch(switch: ApprovalSwitch | None):
    return _approval_switch.set(switch)


def reset_approval_switch(token) -> None:
    _approval_switch.reset(token)


def is_approval_required() -> bool:
    """当前运行是否需要对 bash/write/edit 做人工审批。"""
    switch = _approval_switch.get()
    # 没设置开关(命令行)时保持询问;web 端会显式设置开关对象
    return True if switch is None else switch.enabled


# ------------------------------------------------------------- 思考强度
def set_reasoning_effort(effort: str | None):
    """设置本次运行的思考强度;不认识的值按默认处理。"""
    value = effort if effort in REASONING_EFFORTS else DEFAULT_REASONING_EFFORT
    return _reasoning_effort.set(value)


def reset_reasoning_effort(token) -> None:
    _reasoning_effort.reset(token)


def current_reasoning_effort() -> str:
    return _reasoning_effort.get()


# ------------------------------------------------------------- 工作区
def set_workspace(path: str | None):
    """设置本次运行的工作区(绝对路径);空值表示用默认工作区。"""
    return _workspace.set(path or "")


def reset_workspace(token) -> None:
    _workspace.reset(token)


def workspace() -> str:
    """当前工具/提示词使用的目录,没设置时回落到进程启动目录。"""
    return _workspace.get() or DEFAULT_CWD


def resolve_workspace(path: str | None) -> tuple[str, str]:
    """校验并规范化工作区路径,返回 (绝对路径, 错误信息)。

    空值表示"用默认工作区"(返回空串);路径不存在、不是目录时报错。
    """
    raw = (path or "").strip()
    if not raw:
        return "", ""
    try:
        resolved = Path(raw).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return "", f"工作区不存在: {raw}"
    if not resolved.is_dir():
        return "", f"不是目录: {raw}"
    return str(resolved), ""

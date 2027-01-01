"""运行时上下文:按线程(worker)隔离的停止信号、审批开关、思考强度与工作区。

这些值用 ContextVar 存:web 端每次运行(worker 线程)设置一份,工具执行期间轮询它们,
CLI 不设置就走默认值。这样同一个进程能同时跑多个会话而互不干扰。
"""

import contextvars
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from graphcode.settings import DEFAULT_CWD, DEFAULT_REASONING_EFFORT, REASONING_EFFORTS

if TYPE_CHECKING:
    from graphcode.common.capture import ImageCapture

# 当前会话 id:工具需要把子任务用量记到同一个会话,同时给子图一个隔离的 thread 前缀。
# 用 ContextVar 而不是工具参数,避免模型伪造 thread_id,也不需要把内部 id 暴露进 schema。
# 默认空串(不是 "cli"):空串表示「没人设置过」,日志那边才分得清 HTTP 请求线程没有会话,
# 不会把默认值当成真会话记进日志(见下面的 log_context)。current_session_id() 仍回 "cli"。
_session_id: contextvars.ContextVar[str] = contextvars.ContextVar("graphcode_session_id", default="")


def set_session_id(value: str | None):
    return _session_id.set(value or "")


def reset_session_id(token) -> None:
    _session_id.reset(token)


def current_session_id() -> str:
    """当前会话 id;没设置(CLI / HTTP 请求线程)时用 "cli"(artifacts 目录照它分)。"""
    return _session_id.get() or "cli"


# 本次运行的 run id:一次图执行(一条用户消息 / 一次恢复 / 一次压缩)一个。只给日志用 ——
# 一轮里模型调用、工具、压缩、审批会散成几十条日志,靠它串成一条线。
_run_id: contextvars.ContextVar[str] = contextvars.ContextVar("graphcode_run_id", default="")


def start_log_run() -> None:
    """每次新调用分配独立编号,同一会话的多轮日志才能区分。"""
    set_run_id(uuid.uuid4().hex[:6])


def set_run_id(value: str | None) -> None:
    _run_id.set(value or "")


def log_context() -> tuple[str, str]:
    """日志里的 (会话 id, run id);没显式设置就给 "-",不把默认的 cli 当成真会话。"""
    return _session_id.get() or "-", _run_id.get() or "-"


# 运行时提示事件(fallback / 后台任务通知):沿用本会话的 NDJSON 队列,不另建连接。
_events: contextvars.ContextVar[queue.Queue | None] = contextvars.ContextVar("graphcode_events", default=None)


def set_event_queue(events: queue.Queue | None):
    return _events.set(events)


def publish_runtime(event: dict) -> None:
    """发送运行时 UI 事件;需要模型感知的事件必须先显式进 notices。"""
    events = _events.get()
    if events is not None:
        events.put(event)


# 本轮的图片收集器(common/capture.py);CLI 不设置。对象按引用共享,工具线程里
# 的 show_image 和 worker 看到的是同一个。
_image_capture: contextvars.ContextVar[ImageCapture | None] = contextvars.ContextVar(
    "graphcode_image_capture", default=None
)


def set_image_capture(capture: ImageCapture | None):
    return _image_capture.set(capture)


def image_capture() -> ImageCapture | None:
    return _image_capture.get()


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

# 本会话绑定的模型服务(provider 名);空串 = 没绑,用配置里全局默认那家。
# 同一个进程里不同会话可以各用各的(worker 每次运行开始时按会话设置),
# `config.api_key()` / `model_name()` / `context_window()` 都按它解析。
_provider: contextvars.ContextVar[str] = contextvars.ContextVar(
    "graphcode_provider", default=""
)


# ------------------------------------------------------------- 停止信号
def set_stop_event(event: threading.Event | None):
    return _stop_event.set(event)


@dataclass
class StopSignal:
    """手动停止与插队加速共用一个取消通道,但分别记录请求来源。

    撤销最后一条插队时只撤销 queue_interrupt;若用户已经点了「停止」,manual 仍为
    True,不能把那次停止一起吃掉。锁同时覆盖查询、置位和收尾清理,避免清掉检查之后
    刚到的停止请求。
    """

    manual: bool = False
    queue_interrupt: bool = False
    event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def request(self, source: str) -> None:
        with self.lock:
            if source == "manual":
                self.manual = True
            elif source == "queue_interrupt":
                self.queue_interrupt = True
            else:
                raise ValueError(f"未知停止来源: {source}")
            self.event.set()

    def cancel_queue_interrupt(self) -> None:
        with self.lock:
            self.queue_interrupt = False
            if not self.manual:
                self.event.clear()

    def clear(self) -> bool:
        """原子地取走手动停止标记并重置本轮信号,避免查询与清理之间丢失请求。"""
        with self.lock:
            stopped = self.manual
            self.manual = self.queue_interrupt = False
            self.event.clear()
            return stopped


def wait_for_cancel(seconds: float) -> bool:
    """退避期间直接等停止信号,避免轮询开销和短延时超时。"""
    event = _stop_event.get()
    if event is not None:
        return event.wait(seconds)
    time.sleep(seconds)
    return False


def is_cancelled() -> bool:
    event = _stop_event.get()
    return event is not None and event.is_set()


# ------------------------------------------------------------- 插队续跑
# 「这次续跑是来消费用户插队的新消息」的一次性标记(见 api/worker.py 的
# enqueue_queued)。用可变盒子而不是 bool:节点在 LangGraph 的工作线程里跑,
# ContextVar 是按值拷贝过去的,盒子本身共享才能让「只生效一次」跨线程成立。
_abandon_box: contextvars.ContextVar[list[bool] | None] = contextvars.ContextVar(
    "graphcode_abandon_box", default=None
)


def set_abandon_box(box: list[bool] | None):
    return _abandon_box.set(box)


def should_abandon() -> bool:
    """这次续跑要不要把挂起的节点当作「作废」处理?只返回一次 True。

    插队续跑用 Command(resume="interrupt") 把挂起的节点顶回去:节点从入口重跑,
    第一个 interrupt() 会拿到这个 resume 值。谁先跑谁消费这个标记(tool_node /
    llm_call 的入口都查它),拿到之后后面的节点就恢复正常行为 —— 不然一个 run 里
    多个 interrupt() 调用会互相错位。
    """
    box = _abandon_box.get()
    if box and box[0]:
        box[0] = False
        return True
    return False


# ------------------------------------------------------------- 审批开关
def set_approval_switch(switch: ApprovalSwitch | None):
    return _approval_switch.set(switch)


def is_approval_required() -> bool:
    """当前运行是否需要对 bash/write/edit 做人工审批。"""
    switch = _approval_switch.get()
    # 没设置开关(命令行)时保持询问;web 端会显式设置开关对象
    return True if switch is None else switch.enabled


# 「这一次工具调用必须继续走审批闸门」(见下面 set_forced_approval)。
_forced_approval: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "graphcode_forced_approval", default=None
)


def set_forced_approval(request: dict | None):
    """标记一个**已经在等审批**的工具调用:恢复运行时它必须重新命中闸门。

    为什么需要它:恢复待审批的挂起时,LangGraph 会从 `interrupt()` 处重跑整个 tool_node,
    `interrupt()` 要被再调用一次才能把 resume 值消费掉。以前的做法是「有挂起就把审批开关
    整个强制打开」,结果**这条会话后面所有工具调用都被拦**(用户明明关着开关,批完一次
    之后 bash/write 全都要再批)。现在只认这一个 tool_call_id:别的调用照会话开关来。

    request 是挂在 checkpoint 里的那条审批请求(`{"id", "name", "rule", "target", ...}`),
    记下 rule/target 是为了恢复时把同一个闸门原样再判一次(rule=path 的情况判据本来
    就能重算出来,但工作区中途变了的话只有它还记得当初为什么拦)。
    """
    return _forced_approval.set(request)


def forced_approval(tool_call_id: str) -> dict | None:
    """这个 tool_call_id 是不是那条正在等审批的调用;是 → 返回它当初的审批请求。"""
    request = _forced_approval.get()
    if not request or not tool_call_id:
        return None
    return request if str(request.get("id") or "") == tool_call_id else None


# ------------------------------------------------------------- 模型服务
def set_provider(name: str | None) -> contextvars.Token[str]:
    """绑定本次运行的模型服务(worker 线程按会话设置);空值 = 回落到全局默认。"""
    return _provider.set(name or "")


def current_provider() -> str:
    """本次运行绑定的模型服务名(没绑就是空串)。"""
    return _provider.get()


# 显式 /skill 命令激活的可选工具组;ContextVar 按 worker 隔离,不写全局可变集合。
_skill_tools: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "graphcode_skill_tools", default=()
)


def set_skill_tools(groups: list[str] | tuple[str, ...] | None):
    return _skill_tools.set(tuple(groups or ()))


def active_skill_tools() -> tuple[str, ...]:
    return _skill_tools.get()


# 当前连续任务已经加载的可选工具组;不能跨会话共享,不能随历史工具调用无限累积。
_loaded_tool_groups: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "graphcode_loaded_tool_groups", default=()
)


def set_loaded_tool_groups(groups: list[str] | tuple[str, ...] | None):
    return _loaded_tool_groups.set(tuple(groups or ()))


def loaded_tool_groups() -> tuple[str, ...]:
    return _loaded_tool_groups.get()


# ------------------------------------------------------------- 思考强度
_code_mode: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "graphcode_code_mode", default=False
)


def set_code_mode(enabled: bool) -> contextvars.Token[bool]:
    return _code_mode.set(bool(enabled))


def reset_code_mode(token: contextvars.Token[bool]) -> None:
    _code_mode.reset(token)


def code_mode_enabled() -> bool:
    """本次运行是否用 code_mode 代替直接的文件与命令工具。"""
    return _code_mode.get()


def set_reasoning_effort(effort: str | None):
    """设置本次运行的思考强度;不认识的值按默认处理。"""
    value = effort if effort in REASONING_EFFORTS else DEFAULT_REASONING_EFFORT
    return _reasoning_effort.set(value)


def current_reasoning_effort() -> str:
    return _reasoning_effort.get()


# ------------------------------------------------------------- 工作区
def set_workspace(path: str | None):
    """设置本次运行的工作区(绝对路径);空值表示用默认工作区。"""
    return _workspace.set(path or "")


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

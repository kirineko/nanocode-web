"""API 层的运行时状态:进程内 Session 对象表、会话工作区、图配置。"""

import queue
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any

from langchain_core.runnables import RunnableConfig

from graphcode import config, storage
from graphcode.agent.graph import RECURSION_LIMIT
from graphcode.common.runtime import ApprovalSwitch, StopSignal
from graphcode.common.text import message_text
from graphcode.settings import AUTO_TITLE, DEFAULT_CWD


@dataclass
class Session:
    """进程内的运行时对象。持久化数据(历史/目录)全在 SQLite,这里只放锁和停止信号。"""

    session_id: str
    lock: threading.Lock = field(default_factory=threading.Lock)
    stop_signal: StopSignal = field(default_factory=StopSignal)
    deleted: bool = False
    # 人工审批开关:同一个对象被 worker 线程的 ContextVar 引用,所以运行中途
    # 翻转也会立即生效(本轮生效)
    approval_switch: ApprovalSwitch = field(
        default_factory=lambda: ApprovalSwitch(storage.DEFAULT_APPROVAL)
    )
    # 思考强度(每次运行开始时按它设置 agent 的 ContextVar)
    reasoning_effort: str = storage.DEFAULT_REASONING_EFFORT
    # 工作区(绝对路径;空串 = 用默认工作区),每次运行开始时设置
    workspace: str = ""
    # 这个会话绑定的模型服务(provider 名;空串 = 回落到全局默认那家)
    provider: str = ""
    # 运行期间用户发来、还没被消费的消息(插队 interrupt / 排队 enqueue):
    # 待消费队列与交接批次分离:批次一旦交给 worker 就不可撤销,新消息只能进下一批。
    # 所有条目按入队先后 FIFO 消费;interrupt 只加速整个批次,不重排、不饿死排队消息。
    queued: list[dict] = field(default_factory=list)
    handing_off: list[dict] = field(default_factory=list)
    queued_lock: threading.Lock = field(default_factory=threading.Lock)
    # 当前这条 NDJSON 流的事件队列(定义见 EventQueue 之后):worker 收尾时若有
    # 插队/排队消息,续跑的一轮复用这条活流推事件,前端无感衔接(见 worker.enqueue_queued)
    run_events: "EventQueue | None" = None
    # 是否允许用模型自动起标题(前端配置面板的开关,随 /api/chat 一起带上来;
    # 不落库:每次请求都会带,没带就沿用这里的默认值)
    auto_title: bool = AUTO_TITLE
    # 只由本次 /skill 命令设置;worker 收尾清空,不能跨普通用户消息残留。
    active_skill_tools: tuple[str, ...] = ()
    # 本次连续运行的可选工具组;下一条独立用户消息重新选择,避免历史无限累积。
    loaded_tool_groups: tuple[str, ...] = ()

    @property
    def has_waiting(self) -> bool:
        with self.queued_lock:
            return bool(self.queued)

    def is_cancelled(self) -> bool:
        return self.stop_signal.requested()


def queue_snapshot(session: Session) -> list[dict]:
    """给前端的等待/交接消息快照;调用方负责在 queued_lock 内保持顺序一致。"""
    return [
        {
            "id": item["id"],
            "text": message_text(item["content"]),
            "mode": item["mode"],
            "status": status,
            "position": position,
        }
        for status, items in (("handoff", session.handing_off), ("waiting", session.queued))
        for position, item in enumerate(items, start=1)
    ]


def publish_queue(session: Session) -> None:
    """入队、撤销、交接都走同一事件,前端无需自己推测后端是否已开始消费。"""
    with session.queued_lock:
        # handing_off 是 worker 内部状态:queue_consumed 会把这一批换成正式消息。
        # 若把整份快照又发回去,旧前端已经删掉占位后会被这份快照重新加回来。
        items = [item for item in queue_snapshot(session) if item["status"] == "waiting"]
    events = session.run_events
    if events is not None:
        events.put({"type": "queue_updated", "items": items})


class EventQueue(queue.Queue):
    """worker → 前端的事件队列(无界)。

    前端可能中途断开(切到另一个会话、关标签页),这时 worker 还会把这次运行跑完 ——
    没人读的队列如果不收手,每轮几万个 token chunk 会一直堆着(实测一次长回答约 3 万个
    事件)。所以流式生成器被关闭时置 `abandoned`,之后 `put` 全部丢弃:前端再连上是走
    「轮询 /status + 按 seq 取新消息」那条路,不依赖这些事件。
    """

    abandoned: bool = False

    def put(self, item: Any, block: bool = True, timeout: float | None = None) -> None:
        if self.abandoned:
            return
        super().put(item, block, timeout)


# 仅在当前进程内有效;重启后按 session_id 重新创建,历史由 checkpoint 提供
SESSIONS: dict[str, Session] = {}
SESSIONS_LOCK = threading.Lock()

# 进程正在退出(收到 SIGINT/SIGTERM):流式响应看到它就收尾返回,否则 uvicorn
# 的优雅关闭会一直等这条长连接结束,表现为 Ctrl+C 没反应。
SHUTDOWN = threading.Event()


def get_session(session_id: str) -> tuple[str, Session]:
    """取(或按 SQLite 里的会话设置新建)进程内 Session 对象。"""
    session_id = session_id or str(uuid.uuid4())
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
        if session is None:
            # session_id 直接作为 LangGraph 的 thread_id,历史由 checkpointer 管理
            session = Session(session_id=session_id)
            # 进程重启后按 SQLite 里存的开关/思考强度/工作区恢复
            meta = storage.get_session(session_id)
            if meta is not None:
                session.approval_switch.enabled = bool(meta["approval_required"])
                session.reasoning_effort = str(
                    meta.get("reasoning_effort") or storage.DEFAULT_REASONING_EFFORT
                )
                session.workspace = str(meta.get("workspace") or "")
                session.provider = str(meta.get("provider") or "")
            SESSIONS[session_id] = session
        return session_id, session


def session_provider(session_id: str) -> str:
    """会话绑定的模型服务名(没存过就用全局默认那家 —— 老会话 / 新会话都按它显示)。"""
    meta = storage.get_session(session_id)
    return str((meta or {}).get("provider") or "") or config.active_name()


def session_workspace(session_id: str) -> str:
    """会话实际使用的工作区(空值回落到默认工作区)。"""
    meta = storage.get_session(session_id)
    stored = str((meta or {}).get("workspace") or "")
    return stored or DEFAULT_CWD


def config_for(session_id: str) -> RunnableConfig:
    """LangGraph 的线程配置:session_id 就是 thread_id。"""
    return {
        "configurable": {"thread_id": session_id},
        "recursion_limit": RECURSION_LIMIT,
    }

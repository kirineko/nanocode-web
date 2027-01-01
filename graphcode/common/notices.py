"""会话级后台事件通知:有界、去重,主 Agent 在下一次模型调用前消费。

jobs 不直接 import api.runtime,避免「工具管理器 ↔ Web 会话」循环依赖;worker 每次
进模型前从这里取走通知。通知是系统事实,不是用户消息,不进入 user_input FIFO。
"""

import logging
import threading
from collections.abc import Callable

from graphcode.settings import MAX_NOTICES_PER_SESSION

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_NOTICES: dict[str, list[dict]] = {}
_SUBSCRIBERS: dict[str, tuple[int, Callable[[dict], None]]] = {}
_SUBSCRIBER_SEQ = 0


def publish(session_id: str, event: dict) -> None:
    """同一 job 的同一状态只保留一条,已消费的序号由调用方去重。"""
    if not session_id:
        return
    with _LOCK:
        pending = _NOTICES.setdefault(session_id, [])
        if any(item.get("id") == event.get("id") for item in pending):
            return
        pending.append(event)
        del pending[:-MAX_NOTICES_PER_SESSION]
        subscriber = _SUBSCRIBERS.get(session_id)
    if subscriber is not None:
        # 回调是 session.run_events.put,不按线程 ContextVar 找队列:job pump 是独立线程。
        try:
            subscriber[1](event)
        except Exception:
            # 通知已进入待消费缓存;前端断流不应拖死 job 读线程
            logger.debug("通知回调失败", exc_info=True)


def take(session_id: str) -> list[dict]:
    with _LOCK:
        return _NOTICES.pop(session_id, [])


def restore(session_id: str, events: list[dict]) -> None:
    """写 checkpoint 失败时归还,顺序不丢;期间新到的事件排在归还批次之后。"""
    if not events:
        return
    with _LOCK:
        restored = [*events, *_NOTICES.get(session_id, [])]
        _NOTICES[session_id] = restored[-MAX_NOTICES_PER_SESSION:]


def subscribe(session_id: str, callback: Callable[[dict], None]) -> int:
    """给 job 读线程注册当前活流;返回序号用于只解绑自己那条流。"""
    global _SUBSCRIBER_SEQ
    with _LOCK:
        _SUBSCRIBER_SEQ += 1
        _SUBSCRIBERS[session_id] = (_SUBSCRIBER_SEQ, callback)
        return _SUBSCRIBER_SEQ


def unsubscribe(session_id: str, subscriber_id: int) -> None:
    with _LOCK:
        current = _SUBSCRIBERS.get(session_id)
        if current is not None and current[0] == subscriber_id:
            _SUBSCRIBERS.pop(session_id, None)


def clear(session_id: str) -> None:
    with _LOCK:
        _NOTICES.pop(session_id, None)
        _SUBSCRIBERS.pop(session_id, None)

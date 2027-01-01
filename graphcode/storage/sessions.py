"""会话列表元数据(sessions 表)的读写:标题、时间、状态、会话级设置。"""

import logging
import sqlite3
import threading
import time

from graphcode.storage import history, usage
from graphcode.storage.db import (
    DEFAULT_APPROVAL,
    DEFAULT_REASONING_EFFORT,
    STATUS_IDLE,
    TITLE_MAX,
    _conn,
    checkpointer,
)

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_COLUMNS = (
    "session_id, title, created_at, updated_at, status, approval_required, "
    "reasoning_effort, workspace, provider, code_mode"
)


def derive_title(message: str) -> str:
    """用首条用户消息当标题:空白(含换行)压成单个空格,过长截断。"""
    text = " ".join(message.split())
    if len(text) <= TITLE_MAX:
        return text
    return text[:TITLE_MAX] + "…"


def touch_session(
    session_id: str,
    message: str | None = None,
    status: str | None = None,
    approval_required: bool | None = None,
    provider: str | None = None,
    reasoning_effort: str | None = None,
    workspace: str | None = None,
    code_mode: bool | None = None,
) -> None:
    """一条语句提交状态和设置,防止启动失败时只写入一半。None 表示保留已有设置。"""
    with _lock, _conn:
        _conn.execute(
            """
            INSERT INTO sessions (
                session_id, title, created_at, updated_at, status, approval_required,
                provider, reasoning_effort, workspace, code_mode
            ) VALUES (
                :id, :title, :now, :now, COALESCE(:status, :idle),
                COALESCE(:approval, :default_approval), COALESCE(:provider, ''),
                COALESCE(:effort, :default_effort), COALESCE(:workspace, ''),
                COALESCE(:code_mode, 0)
            )
            ON CONFLICT(session_id) DO UPDATE SET
                title = CASE WHEN title = '' THEN :title ELSE title END,
                updated_at = :now,
                status = COALESCE(:status, status),
                approval_required = COALESCE(:approval, approval_required),
                provider = COALESCE(:provider, provider),
                reasoning_effort = COALESCE(:effort, reasoning_effort),
                workspace = COALESCE(:workspace, workspace),
                code_mode = COALESCE(:code_mode, code_mode)
            """,
            {
                "id": session_id, "title": derive_title(message or ""), "now": time.time(),
                "status": status, "idle": STATUS_IDLE, "approval": approval_required,
                "default_approval": DEFAULT_APPROVAL, "provider": provider,
                "effort": reasoning_effort, "default_effort": DEFAULT_REASONING_EFFORT,
                "workspace": workspace, "code_mode": code_mode,
            },
        )


def set_approval_required(session_id: str, enabled: bool) -> None:
    """设置会话的人工审批开关(会话不存在时忽略)。"""
    _update(session_id, "approval_required", int(bool(enabled)))


def set_reasoning_effort(session_id: str, effort: str) -> None:
    """设置会话的思考强度(会话不存在时忽略)。"""
    _update(session_id, "reasoning_effort", effort)


def set_workspace(session_id: str, workspace: str) -> None:
    """设置会话的工作区(绝对路径;空串 = 用默认工作区)。会话不存在时忽略。"""
    _update(session_id, "workspace", workspace)


def set_code_mode(session_id: str, enabled: bool) -> None:
    """会话是否用 code_mode 脚本代替直接的文件与命令工具。"""
    _update(session_id, "code_mode", int(bool(enabled)))


def set_provider(session_id: str, provider: str) -> None:
    """设置会话绑定的模型服务(provider 名)。会话不存在时忽略。"""
    _update(session_id, "provider", provider)


def set_title(session_id: str, title: str) -> None:
    """改会话标题(模型自动命名的结果)。会话不存在时忽略(比如刚被删掉)。

    刻意不动 `updated_at`:那列是「最近活动时间」,侧栏按它排序 —— 命名只是补个名字,
    改它会让列表在第一轮回答还没结束时就跳一下。
    """
    _update(session_id, "title", title)


def _update(session_id: str, column: str, value) -> None:
    with _lock, _conn:
        _conn.execute(
            f"UPDATE sessions SET {column} = ? WHERE session_id = ?", (value, session_id)
        )


def list_sessions(limit: int = 200) -> list[dict]:
    """按最近活动时间倒序列出会话。"""
    with _lock:
        rows = _conn.execute(
            f"SELECT {_COLUMNS} FROM sessions ORDER BY updated_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_session_dict(row) for row in rows]


def get_session(session_id: str) -> dict | None:
    with _lock:
        row = _conn.execute(
            f"SELECT {_COLUMNS} FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
    return _session_dict(row) if row else None


def _session_dict(row: sqlite3.Row) -> dict:
    """sessions 行转字典:approval_required 在库里是 0/1,对外给 bool。"""
    data = dict(row)
    data["approval_required"] = bool(data.get("approval_required"))
    data["code_mode"] = bool(data.get("code_mode"))
    return data


def delete_session(session_id: str) -> bool:
    """删除会话元数据,同时清掉它在 checkpoint 里的状态与界面历史流水。"""
    existed = get_session(session_id) is not None
    with _lock, _conn:
        _conn.execute("DELETE FROM tool_artifacts WHERE session_id = ?", (session_id,))
        _conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
    try:
        checkpointer.delete_thread(session_id)
    except Exception:
        # checkpointer 侧没有该 thread 时可能报错,忽略
        logger.debug("删除 checkpoint 线程失败", exc_info=True)
    history.delete(session_id)
    usage.delete(session_id)
    from graphcode.common import notices

    notices.clear(session_id)  # 已删会话不能在下次复用 id 时收到旧后台事件
    try:
        from graphcode.common import artifacts

        artifacts.clear_session(session_id)  # 工具输出落盘的文件也随之清掉
    except Exception:
        logger.warning("清理会话输出目录失败", exc_info=True)
    return existed

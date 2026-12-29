"""SQLite 持久化层:LangGraph checkpoint + 会话列表元数据。

所有数据落在同一个 SQLite 文件(默认 .data/nanocode.db,可用 NANOCODE_DB 覆盖):

  checkpoints / writes / blobs  由 langgraph-checkpoint-sqlite(SqliteSaver)管理,
                                保存每个 thread_id 的 Agent 状态(消息历史、中断点)
  sessions                      本模块自建,供会话列表使用(标题 / 时间 / 状态)

两个连接分别服务 checkpointer 和 sessions 表:SqliteSaver 在内部对连接加了锁,
分开连接可以避免长事务互相阻塞;WAL 模式保证读写并发。
"""

import os
import sqlite3
import threading
import time

from langgraph.checkpoint.sqlite import SqliteSaver

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("NANOCODE_DB", os.path.join(BASE_DIR, ".data", "nanocode.db"))

os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)

TITLE_MAX = 60  # 列表里标题的最大字符数

# 会话状态: idle=空闲(已回复完) / running=后台运行中 / stopped=有挂起任务可恢复
STATUS_IDLE = "idle"
STATUS_STOPPED = "stopped"
STATUS_RUNNING = "running"

# 人工审批开关的默认值(新会话):默认关闭,不弹审批弹窗
DEFAULT_APPROVAL = False

# 思考强度的默认值(新会话):与 DeepSeek 的默认一致
DEFAULT_REASONING_EFFORT = "high"


def _connect(row_factory=None) -> sqlite3.Connection:
    """打开一个允许跨线程使用的连接,并启用 WAL 与忙等超时。"""
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    if row_factory is not None:
        conn.row_factory = row_factory
    return conn


# ---------------------------------------------------------------- checkpointer

# SqliteSaver 自己会锁连接,这里不再设 row_factory,避免影响它的内部取值方式
_ckpt_conn = _connect()
checkpointer = SqliteSaver(_ckpt_conn)
checkpointer.setup()  # 幂等:首次运行建 checkpoints/writes/blobs 表

# ------------------------------------------------------------- 会话列表元数据

_conn = _connect(row_factory=sqlite3.Row)
_conn.execute(
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY,
        title      TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        status     TEXT NOT NULL DEFAULT 'idle',
        approval_required INTEGER NOT NULL DEFAULT 0,
        reasoning_effort TEXT NOT NULL DEFAULT 'high',
        workspace  TEXT NOT NULL DEFAULT ''
    )
    """
)
_conn.execute(
    "CREATE INDEX IF NOT EXISTS idx_sessions_updated_at ON sessions (updated_at DESC)"
)
# 老库补列:approval_required(人工审批开关)、reasoning_effort(思考强度)、workspace(工作区)
_session_cols = {
    row["name"] for row in _conn.execute("PRAGMA table_info(sessions)").fetchall()
}
if "approval_required" not in _session_cols:
    _conn.execute(
        "ALTER TABLE sessions ADD COLUMN approval_required INTEGER NOT NULL DEFAULT 0"
    )
if "reasoning_effort" not in _session_cols:
    _conn.execute(
        "ALTER TABLE sessions ADD COLUMN reasoning_effort TEXT NOT NULL DEFAULT 'high'"
    )
if "workspace" not in _session_cols:
    _conn.execute("ALTER TABLE sessions ADD COLUMN workspace TEXT NOT NULL DEFAULT ''")
# 进程启动时不存在任何运行中的 worker;上次异常退出遗留的 running 标记改为 stopped,
# 由 checkpoint 的挂起任务状态决定是否真正可恢复。
_conn.execute(
    "UPDATE sessions SET status = ? WHERE status = ?",
    (STATUS_STOPPED, STATUS_RUNNING),
)
_conn.commit()

_lock = threading.Lock()


def derive_title(message: str) -> str:
    """取首条用户消息的第一行作为标题,过长截断。"""
    text = " ".join(message.split())
    if len(text) <= TITLE_MAX:
        return text
    return text[:TITLE_MAX] + "…"


def touch_session(
    session_id: str,
    message: str | None = None,
    status: str | None = None,
    approval_required: bool | None = None,
) -> None:
    """创建会话记录或刷新其 updated_at。

    message 只在标题为空时用来生成标题(即首条消息);status 为 None 时保持不变。
    approval_required 只在新建时生效(None 用默认值),之后由 set_approval_required 改。
    """
    now = time.time()
    with _lock, _conn:
        row = _conn.execute(
            "SELECT title FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            title = derive_title(message) if message else ""
            _conn.execute(
                "INSERT INTO sessions "
                "(session_id, title, created_at, updated_at, status, approval_required) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    title,
                    now,
                    now,
                    status or STATUS_IDLE,
                    int(DEFAULT_APPROVAL if approval_required is None else approval_required),
                ),
            )
            return
        title = row["title"] or (derive_title(message) if message else "")
        if status is None:
            _conn.execute(
                "UPDATE sessions SET title = ?, updated_at = ? WHERE session_id = ?",
                (title, now, session_id),
            )
        else:
            _conn.execute(
                "UPDATE sessions SET title = ?, updated_at = ?, status = ? "
                "WHERE session_id = ?",
                (title, now, status, session_id),
            )


def set_approval_required(session_id: str, enabled: bool) -> None:
    """设置会话的人工审批开关(会话不存在时忽略)。"""
    with _lock, _conn:
        _conn.execute(
            "UPDATE sessions SET approval_required = ? WHERE session_id = ?",
            (int(bool(enabled)), session_id),
        )


def set_reasoning_effort(session_id: str, effort: str) -> None:
    """设置会话的思考强度(会话不存在时忽略)。"""
    with _lock, _conn:
        _conn.execute(
            "UPDATE sessions SET reasoning_effort = ? WHERE session_id = ?",
            (effort, session_id),
        )


def set_workspace(session_id: str, workspace: str) -> None:
    """设置会话的工作区(绝对路径;空串 = 用默认工作区)。会话不存在时忽略。"""
    with _lock, _conn:
        _conn.execute(
            "UPDATE sessions SET workspace = ? WHERE session_id = ?",
            (workspace, session_id),
        )


def list_sessions(limit: int = 200) -> list[dict]:
    """按最近活动时间倒序列出会话。"""
    with _lock:
        rows = _conn.execute(
            "SELECT session_id, title, created_at, updated_at, status, approval_required, "
            "reasoning_effort, workspace FROM sessions ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_session_dict(row) for row in rows]


def get_session(session_id: str) -> dict | None:
    with _lock:
        row = _conn.execute(
            "SELECT session_id, title, created_at, updated_at, status, approval_required, "
            "reasoning_effort, workspace FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    return _session_dict(row) if row else None


def _session_dict(row: sqlite3.Row) -> dict:
    """sessions 行转字典:approval_required 在库里是 0/1,对外给 bool。"""
    data = dict(row)
    data["approval_required"] = bool(data.get("approval_required"))
    return data


def delete_session(session_id: str) -> bool:
    """删除会话元数据,同时清掉它在 checkpoint 里的全部状态。"""
    existed = get_session(session_id) is not None
    with _lock, _conn:
        _conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
    try:
        checkpointer.delete_thread(session_id)
    except Exception:
        pass  # checkpointer 侧没有该 thread 时可能报错,忽略
    return existed


# ------------------------------------------------------- checkpoint 状态查询


def has_thread(session_id: str) -> bool:
    """该 session 是否在 checkpoint 中留有状态(用于重启后判断能否恢复/续聊)。"""
    try:
        return checkpointer.get_tuple({"configurable": {"thread_id": session_id}}) is not None
    except Exception:
        return False

"""SQLite 持久化层:LangGraph checkpoint + 会话列表元数据。

所有数据落在同一个 SQLite 文件,默认 `~/.graphcode/graphcode.db`(与 `config.py` 的配置
同目录,`GRAPHCODE_DB` 可覆盖)。放在用户目录下是为了让数据跟项目目录解耦:重新 clone、
换工作区、清理仓库都不会丢会话历史。

  checkpoints / writes / blobs  由 langgraph-checkpoint-sqlite(SqliteSaver)管理,
                                保存每个 thread_id 的 Agent 状态(消息历史、中断点)
  sessions                      本模块自建,供会话列表使用(标题 / 时间 / 状态)

老版本留下的库会在启动时自动搬过来(含 -wal / -shm,同盘 rename 瞬间完成):
  `~/.graph_code/nanocode.db` → 旧数据目录里的库(品牌统一之前)
  `.data/nanocode.db`         → 更早版本写在项目目录里的库

两个连接分别服务 checkpointer 和 sessions 表:SqliteSaver 在内部对连接加了锁,
分开连接可以避免长事务互相阻塞;WAL 模式保证读写并发。
"""

import os
import shutil
import sqlite3
import sys
import threading
import time

import config
from langgraph.checkpoint.sqlite import SqliteSaver

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB_PATH = os.path.join(config.DATA_DIR, "graphcode.db")
# 旧位置(只用于一次性迁移,迁移完成后清干净):旧数据目录里的同名库、更早写在项目里的库
LEGACY_DB_PATHS = (
    os.path.join(config.LEGACY_DATA_DIR, "graphcode.db"),
    os.path.join(config.LEGACY_DATA_DIR, "nanocode.db"),
    os.path.join(config.DATA_DIR, "nanocode.db"),
    os.path.join(BASE_DIR, ".data", "nanocode.db"),
)
# 迁移完要顺手收拾的旧目录(删掉空目录,免得新旧两套路径都留着让人困惑)
LEGACY_DIRS = (config.LEGACY_DATA_DIR, os.path.join(BASE_DIR, ".data"))
# SQLite WAL 模式的附属文件,-wal 里可能有还没 checkpoint 的数据,必须一起搬
_DB_SUFFIXES = ("", "-wal", "-shm")


def _cleanup_legacy_dirs() -> None:
    """删掉空的旧数据目录(非空的不动:里面可能还有用户的 config.json)。"""
    for path in LEGACY_DIRS:
        try:
            if os.path.isdir(path) and not os.listdir(path):
                os.rmdir(path)
        except OSError:
            pass


def _migrate_legacy_db(target: str) -> bool:
    """把旧位置的 SQLite 文件搬到 target,成功返回 True。

    依次尝试 LEGACY_DB_PATHS,第一个存在的就搬。先 os.replace(同盘就是一次 rename,
    几 GB 也是瞬间),跨盘再退回 shutil.move。搬了一半失败会尽力搬回去,并返回 False
    —— 调用方继续用旧路径,不阻塞启动。
    """
    if os.path.exists(target):
        return False
    source = next((p for p in LEGACY_DB_PATHS if os.path.exists(p)), "")
    if not source:
        return False

    directory = os.path.dirname(target) or "."
    moved: list[tuple[str, str]] = []
    try:
        os.makedirs(directory, exist_ok=True)
        try:
            os.chmod(directory, 0o700)  # 里面是完整会话历史,只给当前用户
        except OSError:
            pass
        for suffix in _DB_SUFFIXES:
            src, dst = source + suffix, target + suffix
            if not os.path.exists(src):
                continue
            try:
                os.replace(src, dst)
            except OSError:
                shutil.move(src, dst)
            moved.append((src, dst))
        for suffix in _DB_SUFFIXES:
            path = target + suffix
            if os.path.exists(path):
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
        _cleanup_legacy_dirs()
        return True
    except OSError as err:
        print(
            f"[graphcode] 会话数据库迁移失败,继续使用旧位置 {source}: {err}",
            file=sys.stderr,
        )
        for src, dst in moved:  # 回滚已搬走的文件
            try:
                shutil.move(dst, src)
            except OSError:
                pass
        return False


# GRAPHCODE_DB 显式指定时尊重用户;否则默认新位置(必要时从旧位置迁移一次)
_custom_db = (
    os.environ.get("GRAPHCODE_DB") or os.environ.get("NANOCODE_DB") or ""
).strip()
if _custom_db:
    DB_PATH = _custom_db
    _cleanup_legacy_dirs()
elif os.path.exists(DEFAULT_DB_PATH):
    DB_PATH = DEFAULT_DB_PATH
    _cleanup_legacy_dirs()
elif _migrate_legacy_db(DEFAULT_DB_PATH):
    DB_PATH = DEFAULT_DB_PATH
else:
    # 没有旧库,或者迁移失败:有旧库就先用旧的,别启动不了
    _legacy = next((p for p in LEGACY_DB_PATHS if os.path.exists(p)), "")
    DB_PATH = _legacy or DEFAULT_DB_PATH

os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
if DB_PATH == DEFAULT_DB_PATH:
    try:
        os.chmod(os.path.dirname(DB_PATH), 0o700)
    except OSError:
        pass

TITLE_MAX = 60  # 列表里标题的最大字符数

# 每个会话保留多少个 checkpoint(更多见 prune_checkpoints 的说明):
# 每步都存整份状态,只留最近这些就够「看最新状态」和「恢复挂起点」用了。
# 留 10 个:一个 1.5MB 的状态 × 10 ≈ 15MB/会话,既够恢复也不会把库撑大
KEEP_CHECKPOINTS = 10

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


def prune_checkpoints(session_id: str | None = None, keep: int = KEEP_CHECKPOINTS) -> int:
    """删掉每个会话较早的 checkpoint(连同它们的 writes),返回删除的行数。

    为什么需要:LangGraph 每走一步(superstep)就把**整份状态**(全部消息)写成一个新的
    checkpoint 行,历史越长、步数越多,占用是平方级增长——实测一个 1600 条消息的会话
    存了 2000 多份快照,光这一个会话就占了 3GB。而我们只用到「最新状态」和「最新待恢复
    的挂起点」,老快照永远不会被读,所以只保留最近 keep 个。

    session_id 为 None 时处理所有会话(启动时做一次);writes 里指向已删 checkpoint 的
    行也一并清掉,不然那张表会留下孤儿记录。
    """
    if keep < 1:
        keep = 1
    deleted = 0
    with _lock:
        rows = _conn.execute(
            "SELECT thread_id, checkpoint_ns FROM checkpoints "
            "GROUP BY thread_id, checkpoint_ns"
        ).fetchall()
        for row in rows:
            thread, ns = row["thread_id"], row["checkpoint_ns"]
            if session_id is not None and thread != session_id:
                continue
            kept = [
                r["checkpoint_id"]
                for r in _conn.execute(
                    "SELECT checkpoint_id FROM checkpoints "
                    "WHERE thread_id = ? AND checkpoint_ns = ? "
                    "ORDER BY checkpoint_id DESC LIMIT ?",
                    (thread, ns, keep),
                ).fetchall()
            ]
            if not kept:
                continue
            newest = kept[-1]
            with _conn:
                cur = _conn.execute(
                    "DELETE FROM checkpoints WHERE thread_id = ? AND checkpoint_ns = ? "
                    "AND checkpoint_id < ?",
                    (thread, ns, newest),
                )
                deleted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                # 指向已删快照的 writes 记录也清掉
                _conn.execute(
                    "DELETE FROM writes WHERE thread_id = ? AND checkpoint_ns = ? "
                    "AND checkpoint_id < ?",
                    (thread, ns, newest),
                )
    return deleted


def auto_vacuum_if_new() -> None:
    """新建库时打开 auto_vacuum=INCREMENTAL,这样以后删数据能把空间还给文件系统。

    已有的库能否改这个设置取决于是否已设过(要 VACUUM 才生效),所以只在空库上设;
    非空的库靠 reclaim_space 在空闲页多时做一次 VACUUM 整理。
    """
    try:
        with _lock:
            pages = _conn.execute("PRAGMA page_count").fetchone()[0]
            if pages == 0:
                _conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
                _conn.execute("VACUUM")
            elif _conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0:
                _conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
    except Exception:
        pass  # 只是优化,失败不影响功能


def reclaim_space(threshold_mb: float = 32.0) -> int:
    """空闲页超过阈值时 VACUUM 把空间还给文件系统(返回整理前的空闲 MB 数)。

    删数据只是把页标成空闲,文件不会变小;WAL 下也是这样。VACUUM 需要独占锁、
    要额外一倍磁盘空间,耗时随库大小增长,所以只在启动时、且空闲页很多时才做。
    """
    try:
        with _lock:
            free = _conn.execute("PRAGMA freelist_count").fetchone()[0]
            size = _conn.execute("PRAGMA page_size").fetchone()[0]
            free_mb = free * size / 1e6
            if free_mb < threshold_mb:
                return 0
            _conn.execute("VACUUM")
            try:
                _conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
            return int(free_mb)
    except Exception:
        return 0


def startup_housekeeping() -> None:
    """启动时的一次性整理:清掉各会话的老 checkpoint,顺手把空出来的空间还给文件系统。

    老版本从没删过快照,一个长会话就能把库撑到几 GB;这里第一次启动时会把它缩回去。
    """
    try:
        auto_vacuum_if_new()
        prune_checkpoints()
        reclaim_space()
    except Exception:
        pass  # 整理失败不该拖垮启动


startup_housekeeping()


# ------------------------------------------------------- checkpoint 状态查询


def has_thread(session_id: str) -> bool:
    """该 session 是否在 checkpoint 中留有状态(用于重启后判断能否恢复/续聊)。"""
    try:
        return checkpointer.get_tuple({"configurable": {"thread_id": session_id}}) is not None
    except Exception:
        return False

"""SQLite 连接、表结构与 checkpoint 维护。

数据文件默认 `~/.graphcode/graphcode.db`(`GRAPHCODE_DB` 可覆盖)。放在用户目录下是
为了让数据跟项目目录解耦:重新 clone、换工作区、清理仓库都不会丢会话历史。

checkpointer 与 sessions 表各用一个连接:SqliteSaver 在内部对连接加了锁,分开连接
可以避免长事务互相阻塞;WAL 模式保证读写并发。

为什么还要清理 checkpoint:LangGraph 每走一步(superstep)就把**整份状态**写成一个新的
checkpoint 行,历史越长、步数越多占用是平方级增长(实测一个 1600 条消息的会话存了两千
多份快照,光它自己就占 3GB)。我们只用「最新状态」和「最新待恢复的挂起点」,所以每个
会话只保留最近 KEEP_CHECKPOINTS 个。

还有一层:写 checkpoint 前把消息里的**思考内容**剥掉(见 `strip_reasoning_content`)——
它只给界面看、从不发给模型,却跟着每一步的快照存 10 份。实测 45 行 checkpoint 有 43 行
带它,占消息内容的 26%(582KB 里 204KB、1.15MB 里 351KB),约 14MB 白占。
"""

import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from typing import Any, override

from langgraph.checkpoint.sqlite import SqliteSaver

from graphcode import config

logger = logging.getLogger(__name__)

DATA_DIR = config.DATA_DIR
DB_PATH = (os.environ.get("GRAPHCODE_DB") or "").strip() or os.path.join(
    DATA_DIR, "graphcode.db"
)

TITLE_MAX = 60  # 列表里标题的最大字符数
# 每个会话保留多少个 checkpoint(见 prune_checkpoints)。为什么是 3 而不是 10:
# 我们只用「最新状态」和「最新挂起点」(两者都在最新的那几个里),再留一份回溯余量就够。
# 实测 4 个会话的库 82.7MB 里 checkpoints 占 69MB(85%),每个会话 10 份、单份 2.35MB
# —— 从 10 降到 3 直接省掉约 70% 的快照占用,而功能上没有任何依赖更早快照的地方。
KEEP_CHECKPOINTS = 3

# 会话状态: idle=空闲(已回复完) / running=后台运行中 / stopped=有挂起任务可恢复
STATUS_IDLE = "idle"
STATUS_STOPPED = "stopped"
STATUS_RUNNING = "running"

DEFAULT_APPROVAL = False  # 人工审批开关默认关闭
DEFAULT_REASONING_EFFORT = "high"  # 思考强度默认值(与 DeepSeek 的默认一致)

# ---------------------------------------------------------------- schema 版本与迁移
# 为什么要有(而不是靠「先建表、缺列再 ALTER」):真实会话历史在用户 ~/.graphcode 里,
# 换一列就可能破坏它。现在还是开发/测试数据,正是把「版本号 + 有序迁移」这套地基打好
# 的时机 —— 等有正式用户再补,面对的是已经各自不同的库。
# 以后加字段/表:把 SCHEMA_VERSION 加 1,在 MIGRATIONS 里加同名序号的函数(旧 → 新)。
#
# 为什么不做迁移前整库备份:真实用户的库能到 5GB 级别,复制一份动辄几 GB、几十秒,
# 每次升级都留备份还会越攒越多。安全性靠「一步迁移一个事务 + 迁移幂等 + 只前向」
# 来保证(只回滚失败的那一步);想额外保险的用户自己在升级前停下服务手动备份即可
# (README「数据存在哪」里写了做法)。
SCHEMA_VERSION = 1


os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
if os.path.dirname(DB_PATH) == DATA_DIR:
    try:
        os.chmod(DATA_DIR, 0o700)  # 里面是完整会话历史,只给当前用户
    except OSError:
        pass


def connect(row_factory=None) -> sqlite3.Connection:
    """只设置连接级选项。WAL 会改动库文件,必须等版本检查通过后再启用。"""
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout=5000")
    if row_factory is not None:
        conn.row_factory = row_factory
    return conn


def strip_reasoning_content(messages: list[Any]) -> tuple[list[Any], bool]:
    """返回 (剥掉思考内容的消息列表, 有没有改)。没有 reasoning_content 时原样返回同一个列表。

    默认全剥(理由见模块 docstring:思考内容界面已进流水表,模型也不再需要)。
    **例外:当前还没封口的这一轮**(最后一个 user 消息之后)保留 —— DeepSeek 的 thinking
    模式要求把「当前 turn 里带 tool_calls 的 assistant」的 reasoning_content 原样回传,
    缺一条整个请求就 400(实测,见 agent/llm.py: _echo_reasoning_content)。那条回传读的
    就是 additional_kwargs 里的这份。等下一轮用户消息进来,这些思考内容就成了「上一轮」,
    下次写 checkpoint 时照旧剥掉 —— 所以只多占一个 turn 的空间(几十条 × 几 KB),不是
    原来那种整段历史 14MB 的浪费。
    """
    # 当前 turn 的起点:最后一个 human(用户)消息之后;没有就全剥(压缩后的保留段偶尔没有
    # human 消息,那种情况下回传走占位文案,不值得为此把整段历史的思考都留下来)
    keep_from = len(messages)
    for i, msg in enumerate(messages):
        if getattr(msg, "type", None) == "human":
            keep_from = i + 1
    changed = False
    out: list[Any] = []
    for i, msg in enumerate(messages):
        kwargs = getattr(msg, "additional_kwargs", None)
        if i >= keep_from:
            out.append(msg)
            continue
        if isinstance(kwargs, dict) and "reasoning_content" in kwargs:
            # model_copy 而不是原地删:同一个对象还在图的状态里跑,worker 也要从它读
            # reasoning 写进界面历史流水(流水表才是思考内容的归宿)
            out.append(
                msg.model_copy(
                    update={
                        "additional_kwargs": {
                            key: value
                            for key, value in kwargs.items()
                            if key != "reasoning_content"
                        }
                    }
                )
            )
            changed = True
        else:
            out.append(msg)
    return (out, True) if changed else (messages, False)


def strip_checkpoint(checkpoint: Any) -> Any:
    """写 checkpoint 前把 `messages` 通道里的思考内容剥掉(见模块 docstring)。"""
    if not isinstance(checkpoint, dict):
        return checkpoint
    values = checkpoint.get("channel_values")
    if not isinstance(values, dict):
        return checkpoint
    messages = values.get("messages")
    if not isinstance(messages, list):
        return checkpoint
    cleaned, changed = strip_reasoning_content(messages)
    if not changed:
        return checkpoint
    return {**checkpoint, "channel_values": {**values, "messages": cleaned}}


class ReasoningFreeSqliteSaver(SqliteSaver):
    """在落盘前剥掉消息里的思考内容。

    为什么在 checkpointer 这一层做:思考内容要留着给 worker 写界面流水(见
    `strip_reasoning_content` 的注释),所以不能在 `llm_call` 产出消息时就删;等真正
    要写进 SQLite 的那一刻才是合适的时机,这里正好是唯一的出口。
    """

    @override
    def put(self, config, checkpoint, metadata, new_versions):
        return super().put(config, strip_checkpoint(checkpoint), metadata, new_versions)


def _create_schema_v1(conn: sqlite3.Connection) -> None:
    """冻结 v1 基线。逐条执行 DDL,避免 executescript 隐式提交迁移事务。"""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            title      TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            status     TEXT NOT NULL DEFAULT 'idle',
            approval_required INTEGER NOT NULL DEFAULT 0,
            reasoning_effort TEXT NOT NULL DEFAULT 'high',
            workspace  TEXT NOT NULL DEFAULT '',
            provider   TEXT NOT NULL DEFAULT '',
            code_mode  INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_updated_at ON sessions (updated_at DESC)"
    )
    # 界面历史流水(见 storage/history.py):只追加的消息记录,压缩上下文不会删它。
    # seq 是会话内自增序号(从 1 开始连续),前端按 seq 分页/增量拉取;key 用来去重
    # (恢复运行时同一个节点可能被重放,消息会再次出现)。
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS messages (
            session_id TEXT NOT NULL,
            seq        INTEGER NOT NULL,
            key        TEXT NOT NULL,
            kind       TEXT NOT NULL,
            payload    TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (session_id, seq),
            UNIQUE (session_id, key)
        )
        """
    )
    # 只登记工具真正写出的产物。目录里还可能有压缩历史和手工放入的文件,不能按文件名授权。
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tool_artifacts (
            session_id TEXT NOT NULL,
            name TEXT NOT NULL,
            digest TEXT NOT NULL,
            PRIMARY KEY (session_id, name)
        )
        """
    )
    # 会话级模型用量累计(见 storage/usage.py):每次模型调用往上加,
    # 给界面显示「本会话的缓存命中率」。单独一张表是因为 checkpoint 里的 AIMessage
    # 带着 usage,但上下文压缩会把旧消息删掉,那些调用的用量就查不到了。
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS session_usage (
            session_id       TEXT PRIMARY KEY,
            calls            INTEGER NOT NULL DEFAULT 0,
            input_tokens     INTEGER NOT NULL DEFAULT 0,
            cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens    INTEGER NOT NULL DEFAULT 0,
            updated_at       REAL NOT NULL
        )
        """
    )


def _migrate_to_1(conn: sqlite3.Connection) -> None:
    """旧库可能缺整张表,也可能只缺 sessions 的两列,都在同一事务内补齐。"""
    _create_schema_v1(conn)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    if "provider" not in columns:
        conn.execute("ALTER TABLE sessions ADD COLUMN provider TEXT NOT NULL DEFAULT ''")
    if "code_mode" not in columns:
        conn.execute("ALTER TABLE sessions ADD COLUMN code_mode INTEGER NOT NULL DEFAULT 0")


# 序号 → 迁移函数(每个把库从 n-1 带到 n)。迁移必须幂等、可重入(崩了重跑不产生坏数据)。
MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {1: _migrate_to_1}

_TABLES = ("sessions", "messages", "tool_artifacts", "session_usage")


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row[0] for row in rows}


@contextmanager
def _migration_transaction(conn: sqlite3.Connection) -> Generator[None]:
    """先获得写锁再读版本。调用方的事务既不能替它提交,也不能替它回滚。"""
    if conn.in_transaction:
        raise RuntimeError("数据库迁移需要独立事务,请先结束当前事务")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        # 延迟约束可能直到提交才报错,此时仍需要回滚。
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def migrate_database(conn: sqlite3.Connection) -> None:
    """每步独立提交。进程间可能交替升级,下一步拿到锁后必须重新判断版本。"""
    while True:
        with _migration_transaction(conn):
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"数据库 schema 是 v{version},本版本只支持到 v{SCHEMA_VERSION};请升级 graphcode 后再打开"
                )
            if version == SCHEMA_VERSION:
                return

            step = version + 1
            if version == 0 and not set(_TABLES).intersection(_tables(conn)):
                # 新库直接建 v1,将来更高版本也走相同的增量迁移,避免维护两份最新结构。
                _create_schema_v1(conn)
            else:
                migration = MIGRATIONS.get(step)
                if migration is None:
                    raise RuntimeError(f"缺少 v{step} 的数据库迁移")
                migration(conn)
            conn.execute(f"PRAGMA user_version = {step}")
        logger.info("数据库迁移完成: v%d → v%d", version, step)
        if step == SCHEMA_VERSION:
            return


def _open_database() -> tuple[sqlite3.Connection, ReasoningFreeSqliteSaver]:
    """只有业务库迁移成功后才允许修改日志模式、初始化 LangGraph 和恢复会话状态。"""
    with ExitStack() as cleanup:
        conn = connect(row_factory=sqlite3.Row)
        cleanup.callback(conn.close)
        migrate_database(conn)
        conn.execute("PRAGMA journal_mode=WAL")

        # SqliteSaver 自己锁连接并建表,不能把它的 executescript 混进业务迁移。
        ckpt_conn = connect()
        cleanup.callback(ckpt_conn.close)
        saver = ReasoningFreeSqliteSaver(ckpt_conn)
        saver.setup()
        with conn:
            conn.execute(
                "UPDATE sessions SET status = ? WHERE status = ?",
                (STATUS_STOPPED, STATUS_RUNNING),
            )
        # 两个长连接由模块持有,只有初始化中途失败才在这里释放。
        cleanup.pop_all()
        return conn, saver


_lock = threading.Lock()
_conn, checkpointer = _open_database()


def register_artifact(session_id: str, name: str, digest: str) -> None:
    with _lock, _conn:
        _conn.execute(
            "INSERT OR REPLACE INTO tool_artifacts VALUES (?, ?, ?)", (session_id, name, digest)
        )


def artifact_digest(session_id: str, name: str) -> str | None:
    with _lock:
        row = _conn.execute(
            "SELECT digest FROM tool_artifacts WHERE session_id = ? AND name = ?",
            (session_id, name),
        ).fetchone()
    return row[0] if row else None


def prune_checkpoints(session_id: str | None = None, keep: int = KEEP_CHECKPOINTS) -> int:
    """删掉每个会话较早的 checkpoint(连同它们的 writes),返回删除的行数。

    session_id 为 None 时处理所有会话(启动时做一次);writes 里指向已删 checkpoint 的
    行也一并清掉,不然那张表会留下孤儿记录。
    """
    keep = max(1, keep)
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
                _conn.execute(
                    "DELETE FROM writes WHERE thread_id = ? AND checkpoint_ns = ? "
                    "AND checkpoint_id < ?",
                    (thread, ns, newest),
                )
    return deleted


def auto_vacuum_if_new() -> None:
    """打开 auto_vacuum=INCREMENTAL,让删数据后能直接回收空间(要 VACUUM 才生效)。"""
    try:
        with _lock:
            pages = _conn.execute("PRAGMA page_count").fetchone()[0]
            if pages == 0:
                _conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
                _conn.execute("VACUUM")
            elif _conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0:
                _conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
    except Exception:
        logger.debug("设置 auto_vacuum 失败", exc_info=True)  # 只是优化,失败不影响功能


def reclaim_space(threshold_mb: float = 32.0) -> int:
    """空闲页超过阈值时 VACUUM 把空间还给文件系统(返回整理前的空闲 MB 数)。

    删数据只是把页标成空闲,文件不会变小;VACUUM 需要独占锁和额外一倍磁盘空间,
    所以只在启动时、且空闲页很多时才做。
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
                logger.debug("wal_checkpoint 失败", exc_info=True)
            return int(free_mb)
    except Exception:
        logger.debug("回收空闲页失败", exc_info=True)
        return 0


def startup_housekeeping() -> None:
    """迁移与初始化已成功。清理失败只影响磁盘占用,允许继续启动。"""
    try:
        auto_vacuum_if_new()
        prune_checkpoints()
        reclaim_space()
    except Exception:
        # 整理失败不该拖垮启动,但库「越用越大」时这条日志能解释为什么没被清掉
        logger.warning("启动清理失败", exc_info=True)


def has_thread(session_id: str) -> bool:
    """该 session 是否在 checkpoint 中留有状态(用于重启后判断能否恢复/续聊)。"""
    try:
        return checkpointer.get_tuple({"configurable": {"thread_id": session_id}}) is not None
    except Exception:
        return False


startup_housekeeping()

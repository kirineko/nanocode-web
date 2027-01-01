"""数据库 schema 版本化与迁移(storage/db.py)。

真实用户的历史在 ~/.graphcode/graphcode.db,迁移必须是「宁可不动」:
只前向、一步一个事务(失败只回滚当前步骤)、迁移函数幂等。**不做整库备份** ——
真实库到 5GB 级别,复制一份太重(见 db.py 的说明)。
"""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from graphcode.storage import db


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    """指向一个全新数据库文件(不影响测试会话共用的临时库)。"""
    path = tmp_path / "fresh.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    return path


def make_legacy_db(path):
    """造一份「老库」:有 sessions 表但没有 provider / code_mode 列,user_version=0。"""
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE sessions (
            session_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'idle',
            approval_required INTEGER NOT NULL DEFAULT 0,
            reasoning_effort TEXT NOT NULL DEFAULT 'high',
            workspace TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        "INSERT INTO sessions (session_id, title, created_at, updated_at) "
        "VALUES ('old-session', '旧会话', 1.0, 1.0)"
    )
    conn.execute(
        "CREATE TABLE messages (session_id TEXT, seq INTEGER, key TEXT, kind TEXT, "
        "payload BLOB, created_at REAL, PRIMARY KEY (session_id, seq), UNIQUE (session_id, key))"
    )
    conn.execute("INSERT INTO messages VALUES ('old-session', 1, 'k', 'human', ?, 1.0)", (b"payload",))
    conn.execute("PRAGMA user_version = 0")
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- 迁移
def test_fresh_database_is_marked_current_version(fresh_db):
    conn = db.connect()
    db.migrate_database(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert {"sessions", "messages", "tool_artifacts", "session_usage"} <= db._tables(conn)
    assert "idx_sessions_updated_at" in {row[1] for row in conn.execute("PRAGMA index_list(sessions)")}
    conn.close()


def test_legacy_database_is_migrated_without_backup(fresh_db):
    make_legacy_db(fresh_db)
    conn = db.connect(row_factory=sqlite3.Row)
    db.migrate_database(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    assert "provider" in columns and "code_mode" in columns
    # 原有数据没丢
    row = conn.execute("SELECT title FROM sessions WHERE session_id='old-session'").fetchone()
    assert row[0] == "旧会话"
    assert conn.execute("SELECT payload FROM messages").fetchone()[0] == b"payload"
    assert {"tool_artifacts", "session_usage"} <= db._tables(conn)
    conn.close()
    # 不留备份目录:真实库 5GB 级,迁移不做整库复制
    assert not (fresh_db.parent / "backups").exists()


def test_migration_is_idempotent(fresh_db):
    make_legacy_db(fresh_db)
    conn = db.connect()
    db.migrate_database(conn)
    db.migrate_database(conn)  # 再跑一次:已是最新版本,什么都不做
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    columns = [row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()]
    assert columns.count("provider") == 1 and columns.count("code_mode") == 1
    conn.close()


def test_newer_database_is_rejected(fresh_db):
    conn = sqlite3.connect(fresh_db)
    conn.execute("CREATE TABLE sessions (session_id TEXT PRIMARY KEY)")
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    conn.commit()
    with pytest.raises(RuntimeError, match="schema"):
        db.migrate_database(conn)
    conn.close()


def test_failed_migration_rolls_back_and_keeps_version(fresh_db, monkeypatch):
    """某步迁移抛错:这一步的事务回滚,user_version 不前进,原数据还在。"""
    make_legacy_db(fresh_db)

    def broken(conn):
        conn.execute("ALTER TABLE sessions ADD COLUMN provider TEXT NOT NULL DEFAULT ''")
        raise RuntimeError("boom")

    monkeypatch.setitem(db.MIGRATIONS, 1, broken)
    conn = db.connect()
    with pytest.raises(RuntimeError, match="boom"):
        db.migrate_database(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    assert "provider" not in columns  # ALTER 也回滚了
    assert conn.execute("SELECT title FROM sessions").fetchone()[0] == "旧会话"
    conn.close()


def _start_storage(path):
    """单独导入存储模块才能覆盖建表、切 WAL 和启动恢复的真实顺序。"""
    return subprocess.run(
        [sys.executable, "-c", "from graphcode import storage"],
        env={**os.environ, "GRAPHCODE_DB": str(path)},
        text=True,
        capture_output=True,
        timeout=30,
    )


def test_newer_db_untouched_by_startup(fresh_db):
    make_legacy_db(fresh_db)
    with closing(sqlite3.connect(fresh_db)) as conn, conn:
        conn.execute("UPDATE sessions SET status='running'")
        conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    before = fresh_db.read_bytes()
    result = _start_storage(fresh_db)
    assert result.returncode != 0 and "请升级 graphcode" in result.stderr
    assert fresh_db.read_bytes() == before
    with closing(sqlite3.connect(fresh_db)) as conn:
        assert db._tables(conn) == {"sessions", "messages"}
        assert conn.execute("SELECT status FROM sessions").fetchone() == ("running",)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)


def test_legacy_startup_recovers_after_migration(fresh_db):
    make_legacy_db(fresh_db)
    with closing(sqlite3.connect(fresh_db)) as conn, conn:
        conn.execute("UPDATE sessions SET status='running'")
    result = _start_storage(fresh_db)
    assert result.returncode == 0, result.stderr
    with closing(sqlite3.connect(fresh_db)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (db.SCHEMA_VERSION,)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert {"writes", "checkpoints"} <= db._tables(conn)
        assert conn.execute("SELECT status, provider, code_mode FROM sessions").fetchone() == ("stopped", "", 0)
        assert conn.execute("SELECT payload FROM messages").fetchone() == (b"payload",)


@pytest.mark.parametrize("race_step", [1, 2])
def test_recheck_version_after_each_lock(fresh_db, monkeypatch, race_step):
    """在加锁前精确插入另一个连接的提交,不靠 sleep 猜线程调度。"""
    make_legacy_db(fresh_db)
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setitem(db.MIGRATIONS, 2, lambda _: pytest.fail("不能在 v3 上执行 v2"))
    with closing(db.connect()) as conn, closing(db.connect()) as other:
        locks = 0

        def before_statement(sql):
            nonlocal locks
            if sql == "BEGIN IMMEDIATE":
                locks += 1
                if locks == race_step:
                    other.execute("PRAGMA user_version = 3")

        conn.set_trace_callback(before_statement)
        with pytest.raises(RuntimeError, match="schema 是 v3"):
            db.migrate_database(conn)
        assert not conn.in_transaction
        assert other.execute("PRAGMA user_version").fetchone() == (3,)


def test_migration_leaves_callers_transaction_alone(fresh_db):
    make_legacy_db(fresh_db)
    with closing(db.connect()) as conn:
        conn.execute("UPDATE sessions SET title='尚未提交'")
        with pytest.raises(RuntimeError, match="独立事务"):
            db.migrate_database(conn)
        assert conn.in_transaction
        assert conn.execute("SELECT title FROM sessions").fetchone() == ("尚未提交",)
        conn.rollback()
        assert conn.execute("SELECT title FROM sessions").fetchone() == ("旧会话",)


def test_commit_failure_rolls_back_ddl_and_version(fresh_db, monkeypatch):
    def broken(conn):
        conn.execute("CREATE TABLE child (id TEXT REFERENCES sessions(session_id) DEFERRABLE INITIALLY DEFERRED)")
        conn.execute("INSERT INTO child VALUES ('missing')")

    make_legacy_db(fresh_db)
    monkeypatch.setitem(db.MIGRATIONS, 1, broken)
    with closing(db.connect()) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError):
            db.migrate_database(conn)
        assert not conn.in_transaction
        assert "child" not in db._tables(conn)
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)


def test_resume_at_failed_step(fresh_db, monkeypatch):
    def broken(conn):
        conn.execute("ALTER TABLE sessions ADD COLUMN note TEXT")
        raise RuntimeError("v2 failed")

    make_legacy_db(fresh_db)
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setitem(db.MIGRATIONS, 2, broken)
    with closing(db.connect()) as conn, pytest.raises(RuntimeError, match="v2 failed"):
        db.migrate_database(conn)
    with closing(db.connect()) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (1,)
        assert conn.execute("SELECT provider, code_mode FROM sessions").fetchone() == ("", 0)
        monkeypatch.setitem(db.MIGRATIONS, 1, lambda _: pytest.fail("不应重放 v1"))
        monkeypatch.setitem(db.MIGRATIONS, 2, lambda c: c.execute("ALTER TABLE sessions ADD COLUMN note TEXT"))
        db.migrate_database(conn)
        assert conn.execute("PRAGMA user_version").fetchone() == (2,)
        assert conn.execute("SELECT title, note FROM sessions").fetchone() == ("旧会话", None)


def test_fresh_schema_creation_is_atomic(fresh_db, monkeypatch):
    def broken(conn):
        conn.execute("CREATE TABLE sessions (session_id TEXT)")
        raise RuntimeError("建表失败")

    monkeypatch.setattr(db, "_create_schema_v1", broken)
    with closing(db.connect()) as conn:
        with pytest.raises(RuntimeError, match="建表失败"):
            db.migrate_database(conn)
        assert not db._tables(conn)
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)

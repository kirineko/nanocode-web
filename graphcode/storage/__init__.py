"""SQLite 持久化层:LangGraph checkpoint + 会话列表元数据 + 界面历史流水 + 用量累计。

  db.py          连接、表结构、常量、checkpoint 清理与空间回收(checkpointer 也在这里)
  sessions.py    sessions 表的读写(会话列表、标题、会话级设置)
  history.py     messages 表的读写(界面历史流水:只追加,不随上下文压缩消失)
  usage.py       session_usage 表的读写(会话级模型用量累计:缓存命中率用)

本文件只做统一出口:外部用 `from graphcode import storage` 然后 storage.xxx 即可。
"""

from graphcode.storage import history, usage
from graphcode.storage.db import (
    DB_PATH,
    DEFAULT_APPROVAL,
    DEFAULT_REASONING_EFFORT,
    KEEP_CHECKPOINTS,
    STATUS_IDLE,
    STATUS_RUNNING,
    STATUS_STOPPED,
    auto_vacuum_if_new,
    checkpointer,
    has_thread,
    prune_checkpoints,
    reclaim_space,
    startup_housekeeping,
)
from graphcode.storage.sessions import (
    delete_session,
    derive_title,
    get_session,
    list_sessions,
    set_approval_required,
    set_reasoning_effort,
    set_title,
    set_workspace,
    touch_session,
)

# 启动时的整理:把早期版本明文存的流水 payload 压成 zlib(没有老数据时只是一次空查询)
try:
    history.compress_legacy()
except Exception:
    pass  # 整理失败不该拖垮启动,老数据照旧能读(明文 TEXT 也支持)

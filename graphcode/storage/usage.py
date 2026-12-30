"""会话级模型用量累计(session_usage 表):界面上「本会话缓存命中率」的数据源。

为什么要单独一张表:每次模型调用的 usage(输入 / 缓存命中 / 输出)挂在 checkpoint 的
AIMessage 上,但**上下文压缩会把旧消息从 checkpoint 里删掉**(换成摘要),那些调用
的用量就查不到了。这里每调用一次往上累加,不受压缩影响,也不随界面历史流水增长
(一行一个会话)。

DeepSeek 的缓存命中来自响应里的 usage.prompt_cache_hit_tokens,
langchain_deepseek 把它映射进 usage_metadata.input_token_details.cache_read。
"""

import threading
import time
from typing import Any

from langchain_core.messages import BaseMessage

from graphcode.storage.db import _conn

_lock = threading.Lock()

# 对外字段(也是 get() 的返回键)
_COLUMNS = "calls, input_tokens, cache_hit_tokens, output_tokens"


def usage_numbers(usage: Any) -> tuple[int, int, int] | None:
    """从 LangChain 的 usage_metadata 里取出 (输入, 缓存命中, 输出);认不出就 None。"""
    if not isinstance(usage, dict):
        return None
    input_tokens = int(usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("output_tokens") or 0)
    if input_tokens <= 0 and output_tokens <= 0:
        return None
    details = usage.get("input_token_details") or {}
    cache_hit = int(details.get("cache_read") or 0)
    return input_tokens, max(0, min(cache_hit, input_tokens)), output_tokens


def record(session_id: str, usage: Any) -> None:
    """累计一次模型调用的用量(字段缺失按 0 计)。写失败不该打断这一轮对话。"""
    numbers = usage_numbers(usage)
    if not session_id or numbers is None:
        return
    input_tokens, cache_hit, output_tokens = numbers
    try:
        with _lock, _conn:
            _conn.execute(
                "INSERT INTO session_usage "
                "(session_id, calls, input_tokens, cache_hit_tokens, output_tokens, updated_at) "
                "VALUES (?, 1, ?, ?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "calls = calls + 1, "
                "input_tokens = input_tokens + excluded.input_tokens, "
                "cache_hit_tokens = cache_hit_tokens + excluded.cache_hit_tokens, "
                "output_tokens = output_tokens + excluded.output_tokens, "
                "updated_at = excluded.updated_at",
                (session_id, input_tokens, cache_hit, output_tokens, time.time()),
            )
    except Exception:
        pass  # 统计只是展示用,失败不影响对话


def get(session_id: str) -> dict:
    """会话累计用量(没有记录时全 0)。

    hit_rate 是本会话所有模型调用的「命中 tokens / 输入 tokens」——
    命中价 0.02 元/M、未命中价 1 元/M,所以这个比例直接决定这一会话花了多少钱。
    """
    with _lock:
        row = _conn.execute(
            f"SELECT {_COLUMNS} FROM session_usage WHERE session_id = ?", (session_id,)
        ).fetchone()
    return _summary(row)


def _summary(row: Any) -> dict:
    if row is None:
        return {
            "calls": 0,
            "input_tokens": 0,
            "cache_hit_tokens": 0,
            "output_tokens": 0,
            "hit_rate": 0.0,
        }
    input_tokens = int(row["input_tokens"] or 0)
    cache_hit = int(row["cache_hit_tokens"] or 0)
    return {
        "calls": int(row["calls"] or 0),
        "input_tokens": input_tokens,
        "cache_hit_tokens": cache_hit,
        "output_tokens": int(row["output_tokens"] or 0),
        "hit_rate": round(cache_hit / input_tokens * 100, 1) if input_tokens else 0.0,
    }


def seed(session_id: str, messages: list[BaseMessage]) -> None:
    """该会话还没有累计记录时,用 checkpoint 里现存消息的 usage 补一份。

    升级前就存在的会话没有累计记录;checkpoint 里的 AIMessage 带着每次调用的
    usage_metadata,按它们累加能得到一份可用的数字。已经压缩过的会话只补得回
    「保留下来的那段」——更早的消息不在 checkpoint 里了(但之后会继续累加)。
    只在库里一行都没有时生效,不会有重复计数。
    """
    if not session_id or not messages:
        return
    try:
        # 已经有记录就直接返回:这条路径每次读会话状态都会走,先做一次廉价的查询,
        # 别为了「要不要补」把整段消息扫一遍(几千条消息的会话在轮询时会很浪费)
        with _lock:
            exists = _conn.execute(
                "SELECT 1 FROM session_usage WHERE session_id = ? LIMIT 1", (session_id,)
            ).fetchone()
        if exists is not None:
            return
        rows = [
            n
            for n in (usage_numbers(getattr(m, "usage_metadata", None)) for m in messages)
            if n is not None
        ]
        if not rows:
            return
        with _lock, _conn:
            # 上面查过之后可能有别的线程(或另一次请求)已经插了:再确认一次
            exists = _conn.execute(
                "SELECT 1 FROM session_usage WHERE session_id = ? LIMIT 1", (session_id,)
            ).fetchone()
            if exists is not None:
                return
            _conn.execute(
                "INSERT INTO session_usage "
                "(session_id, calls, input_tokens, cache_hit_tokens, output_tokens, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    len(rows),
                    sum(r[0] for r in rows),
                    sum(r[1] for r in rows),
                    sum(r[2] for r in rows),
                    time.time(),
                ),
            )
    except Exception:
        pass  # 补历史同样只是展示用


def delete(session_id: str) -> None:
    """删除会话时清掉它的用量累计。"""
    with _lock, _conn:
        _conn.execute("DELETE FROM session_usage WHERE session_id = ?", (session_id,))

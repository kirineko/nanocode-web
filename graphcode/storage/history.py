"""界面历史流水(messages 表):只追加,不随上下文压缩消失。

checkpoint 里存的是「模型的上下文」——压缩会把旧消息换成摘要,那些消息就真的没了;
这里存的是「用户看到的历史」——按产出顺序一条条追加,压缩只影响 checkpoint,不影响回看。

每条记录是一个小 dict(不是 LangChain 消息对象),存在 payload 列里:

  human  {"text": "...", "images": ["data:image/...", ...]}
  ai     {"text": "...", "reasoning": "...", "tool_calls": [{"id","name","args"}, ...]}
  tool   {"tool_call_id": "...", "name": "...", "result": "..."}

payload 进库前先 zlib 压缩(存成 BLOB):文本类内容能压到原来的 1/3 左右(中文/代码重复度高),
图片 data URL 只能压掉 base64 带来的膨胀(约 1/4)。读的时候按存储类型区分:
BLOB = zlib 压缩过的,明文 TEXT = 早期版本写的老行(compress_legacy 会把它们压掉)。

写入按「去重键」幂等:恢复运行时同一个节点可能被重放,同一条消息会再次送进来。
前端按 seq(会话内从 1 开始连续自增)分页 / 增量拉取。
"""

import hashlib
import json
import sqlite3
import threading
import time
import zlib
from typing import Any

from langchain.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.messages import BaseMessage

from graphcode.common.text import image_urls, message_text
from graphcode.storage.db import _conn

HUMAN = "human"
AI = "ai"
TOOL = "tool"

# zlib 档位:6 与 1 的体积几乎一样(实测真实数据 48% vs 51%),6 更省空间、速度也够
ZLEVEL = 6

_lock = threading.Lock()


# ---------------------------------------------------------------- payload 编解码
def _compress(text: str) -> bytes:
    """payload 文本 → zlib 压缩后的字节(入库用)"""
    return zlib.compress(text.encode("utf-8"), ZLEVEL)


def _decompress(raw: Any) -> str:
    """入库的 payload → 原始 JSON 文本(兼容明文 TEXT 与压缩后的 BLOB 两种存法)"""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return zlib.decompress(raw).decode("utf-8")
    return str(raw)


# ---------------------------------------------------------------- 序列化
def _dedup_key(record: dict) -> str:
    """去重键:同一条消息无论重放多少次都得到同一个 key。

    - 用户消息:带着自己生成的 id(补历史时用消息 id),天然唯一;
    - AI 消息:优先用消息 id(实测流式 chunk 带的 lc_run--<uuid> 每条都不同,重放时
      还是同一个);没有 id 时才退回内容哈希——否则「两轮都回答 ok」会把第二次当成重放;
    - 工具结果:tool_call_id 本身就是唯一的。
    """
    kind = record["kind"]
    if kind == HUMAN:
        return f"h:{record.get('id') or ''}"
    if kind == TOOL:
        return f"t:{record.get('tool_call_id') or ''}"
    if record.get("id"):
        return f"a:{record['id']}"
    body = json.dumps(
        [record.get("text") or "", record.get("reasoning") or "", record.get("tool_calls") or []],
        ensure_ascii=False,
        sort_keys=True,
    )
    return "a:#" + hashlib.sha1(body.encode("utf-8")).hexdigest()


def serialize(message: BaseMessage) -> dict | None:
    """LangChain 消息 → 流水记录(不认识的消息类型返回 None)。"""
    if isinstance(message, HumanMessage):
        return {
            "kind": HUMAN,
            "id": message.id,
            "text": message_text(message.content),
            "images": image_urls(message.content),
        }
    if isinstance(message, AIMessage):
        calls = [
            {"id": call.get("id") or "", "name": call.get("name") or "", "args": call.get("args") or {}}
            for call in message.tool_calls
        ]
        reasoning = (message.additional_kwargs or {}).get("reasoning_content") or ""
        text = message_text(message.content)
        if not text and not calls and not reasoning:
            return None
        return {
            "kind": AI,
            "id": message.id,
            "text": text,
            "reasoning": str(reasoning),
            "tool_calls": calls,
        }
    if isinstance(message, ToolMessage):
        return {
            "kind": TOOL,
            "tool_call_id": message.tool_call_id,
            "name": message.name or "",
            "result": str(message.content),
        }
    return None


# ---------------------------------------------------------------- 写入
def append(session_id: str, messages: list[BaseMessage]) -> int:
    """把消息追加进流水(已存在的按 key 跳过),返回新增条数。"""
    records = [r for r in (serialize(m) for m in messages) if r is not None]
    return append_records(session_id, records)


def append_records(session_id: str, records: list[dict]) -> int:
    """追加已经是记录形态的消息(补历史、测试用),返回新增条数。"""
    if not session_id or not records:
        return 0
    with _lock:
        row = _conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS last FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        seq = int(row["last"] or 0)
        added = 0
        with _conn:
            for record in records:
                payload = {k: v for k, v in record.items() if k != "kind"}
                cursor = _conn.execute(
                    "INSERT OR IGNORE INTO messages (session_id, seq, key, kind, payload, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        session_id,
                        seq + 1,
                        _dedup_key(record),
                        record["kind"],
                        _compress(json.dumps(payload, ensure_ascii=False)),
                        time.time(),
                    ),
                )
                if cursor.rowcount:
                    seq += 1
                    added += 1
    return added


def backfill(session_id: str, messages: list[BaseMessage]) -> int:
    """用 checkpoint 里的消息补齐流水(升级前就存在的会话第一次被读写时调用)。

    只在流水为空时生效:有数据说明已经在记了,再补会重复。
    """
    if has_records(session_id):
        return 0
    return append(session_id, messages)


def has_records(session_id: str) -> bool:
    with _lock:
        row = _conn.execute(
            "SELECT 1 FROM messages WHERE session_id = ? LIMIT 1", (session_id,)
        ).fetchone()
    return row is not None


def delete(session_id: str) -> None:
    """删除会话时清掉它的流水。"""
    with _lock, _conn:
        _conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))


# ---------------------------------------------------------------- 读取
def bounds(session_id: str) -> dict:
    """流水的边界:{"total": 条数, "first_seq": 最早 seq, "last_seq": 最新 seq}。"""
    with _lock:
        row = _conn.execute(
            "SELECT COUNT(*) AS total, COALESCE(MIN(seq), 0) AS first_seq, "
            "COALESCE(MAX(seq), 0) AS last_seq FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    return {
        "total": int(row["total"] or 0),
        "first_seq": int(row["first_seq"] or 0),
        "last_seq": int(row["last_seq"] or 0),
    }


def page(
    session_id: str,
    *,
    limit: int,
    turns: int = 0,
    before_seq: int = 0,
    from_seq: int = 0,
) -> list[dict]:
    """取一页记录(按 seq 升序返回)。

    - 默认(before_seq=0, from_seq=0):最新的一页;
    - before_seq=N:seq < N 里最新的一页(「加载更早的消息」);
    - from_seq=N:seq >= N 的全部记录(流结束后对齐已加载的窗口)。

    分页单位由 turns 决定:
    - turns > 0:按「提问」分页 —— 取最近 turns 个用户提问(human 记录)连同它们的
      全部后续内容。精简模式的显示单位是一问一答,按条数会翻出一页却没多出任何提问
      (实测一个提问平均 100 条记录,80 条/页有 1/3 的页是「点了没反应」)。一个提问可能
      很长,所以再用 limit 兜底:超了就丢掉最老的提问,至少保留一个完整的提问;
    - turns == 0:按记录条数分页(详细模式),limit 条,并补齐被截断的消息组
      (带 tool_calls 的 AI 消息 + 它的工具结果必须在同一页)。
    """
    if from_seq > 0:
        rows = _fetch(session_id, "seq >= ?", (from_seq,), order="ASC", limit=None)
        return rows
    if turns > 0:
        return _page_by_turns(
            session_id, turns=turns, limit=limit, before_seq=before_seq
        )
    where = "seq < ?" if before_seq > 0 else "1 = 1"
    params: tuple[Any, ...] = (before_seq,) if before_seq > 0 else ()
    rows = _fetch(session_id, where, params, order="DESC", limit=max(1, limit))
    # 往回补全被截断的那一组:最早的记录若是工具结果(只有 AI 消息能拥有它),
    # 就一直往前把它的 AI 消息查出来,否则这一页会缺调用方
    while rows and rows[-1]["kind"] == TOOL:
        previous = _fetch(session_id, "seq < ?", (rows[-1]["seq"],), order="DESC", limit=1)
        if not previous:
            break
        rows.extend(previous)
    rows.reverse()
    return rows


def _page_by_turns(
    session_id: str, *, turns: int, limit: int, before_seq: int
) -> list[dict]:
    """按提问分页:最近 turns 个提问及其全部内容(seq 升序)。"""
    # 最近的 turns 个提问(human 记录)的 seq,从新到旧
    sql = "SELECT seq FROM messages WHERE session_id = ? AND kind = ?"
    args: list[Any] = [session_id, HUMAN]
    if before_seq > 0:
        sql += " AND seq < ?"
        args.append(before_seq)
    sql += " ORDER BY seq DESC LIMIT ?"
    args.append(max(1, turns))
    with _lock:
        starts = [int(row["seq"]) for row in _conn.execute(sql, args).fetchall()]
    if not starts:
        return []  # 窗口前面没有更早的提问了
    start = starts[-1]  # 这一页最早的那个提问
    if before_seq > 0:
        records = _fetch(
            session_id, "seq >= ? AND seq < ?", (start, before_seq), order="ASC", limit=None
        )
    else:
        records = _fetch(session_id, "seq >= ?", (start,), order="ASC", limit=None)
    # 条数兜底:一个提问可能几百条记录,超了就从最老的提问开始丢,
    # 至少保留一个完整的提问(否则那个提问的用户消息会不见)
    if limit > 0 and len(records) > limit:
        humans = [i for i, record in enumerate(records) if record["kind"] == HUMAN]
        keep_from = humans[-1] if humans else 0
        for i in range(len(humans) - 2, -1, -1):
            if len(records) - humans[i] <= limit:
                keep_from = humans[i]
            else:
                break
        records = records[keep_from:]
    return records


def count_turns(session_id: str, before_seq: int = 0) -> int:
    """提问(human 记录)的条数;before_seq > 0 时只数 seq < before_seq 的。

    「加载更早的消息」按钮用它显示还剩多少个提问。
    """
    sql = "SELECT COUNT(*) AS n FROM messages WHERE session_id = ? AND kind = ?"
    args: list[Any] = [session_id, HUMAN]
    if before_seq > 0:
        sql += " AND seq < ?"
        args.append(before_seq)
    with _lock:
        row = _conn.execute(sql, args).fetchone()
    return int(row["n"] or 0)


def after(session_id: str, after_seq: int, limit: int | None = None) -> list[dict]:
    """seq > after_seq 的记录(轮询时拉增量用,通常只有几条)。

    `limit` 是给轮询兜底的:窗口是空的会话(例如直接点开一个后台在跑的老会话,
    after_seq 还是 0)一次会把整条流水(几千条)全读出来,1.5s 一次的轮询顶不住。
    被截断时调用方据 `len(records) >= limit` 判断并让前端走一次整体对齐。
    """
    return _fetch(session_id, "seq > ?", (after_seq,), order="ASC", limit=limit)


def _fetch(
    session_id: str,
    where: str,
    params: tuple[Any, ...],
    *,
    order: str,
    limit: int | None,
) -> list[dict]:
    """按条件查记录(内部用;调用方负责排序方向)。"""
    sql = (
        "SELECT seq, kind, payload FROM messages WHERE session_id = ? AND " + where
    )
    sql += f" ORDER BY seq {order}"
    args: tuple[Any, ...] = (session_id, *params)
    if limit is not None:
        sql += " LIMIT ?"
        args = (*args, limit)
    with _lock:
        rows = _conn.execute(sql, args).fetchall()
    return [_record(row) for row in rows]


def _record(row: sqlite3.Row) -> dict:
    """数据库行 → 记录(seq + kind + payload 里的字段)。"""
    record = {"seq": int(row["seq"]), "kind": row["kind"]}
    try:
        payload = json.loads(_decompress(row["payload"]))
    except (TypeError, ValueError, zlib.error):
        payload = {}
    if isinstance(payload, dict):
        record.update(payload)
    return record


def compress_legacy(batch: int = 200) -> int:
    """把早期版本以明文 TEXT 存的 payload 压成 BLOB(幂等,返回压了多少行)。

    启动时跑一次(`storage/__init__.py`):老库里的行都是明文,压完能省掉一半以上空间。
    分批做,避免一次性把整个表读进内存;压过的行 typeof 变成 'blob',不会再被选中。
    """
    total = 0
    while True:
        with _lock:
            rows = _conn.execute(
                "SELECT session_id, seq, payload FROM messages "
                "WHERE typeof(payload) = 'text' LIMIT ?",
                (batch,),
            ).fetchall()
            if not rows:
                return total
            with _conn:
                for row in rows:
                    _conn.execute(
                        "UPDATE messages SET payload = ? WHERE session_id = ? AND seq = ?",
                        (_compress(str(row["payload"])), row["session_id"], row["seq"]),
                    )
        total += len(rows)

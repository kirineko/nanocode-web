#!/usr/bin/env python3
"""FastAPI 服务端,基于 agent.py 的 LangGraph Agent Loop。

启动: uv run uvicorn web_server:app --host 127.0.0.1 --port 8001
开发联调: 前端 vite dev server 将 /api 代理到本服务(见 frontend/vite.config.ts)。

流式事件协议 (NDJSON, 每行一个事件):
  meta       {"type":"meta","session_id","model","cwd"}
  token      {"type":"token","content"}          # 助手文本增量
  tool_start {"type":"tool_start","id","name","args"}
  tool_end   {"type":"tool_end","id","result"}
  context    {"type":"context","context":{...}}  # 上下文占用(tokens/百分比/条数)
  compacting {"type":"compacting","manual":bool,"focus":str}  # 开始压缩历史
  compaction {"type":"compaction",...}           # 压缩完成(前后 token、保留条数)
  stopped    {"type":"stopped"}                  # 用户停止,状态已保存在 checkpoint
  error      {"type":"error","content"}
  done       {"type":"done"}

持久化: 基于 SQLite(storage.py 中的 SqliteSaver),数据文件默认 .data/nanocode.db。
  - checkpoint 保存每个 session(即 thread_id)的消息历史与中断点,进程重启后可续聊/续跑
  - sessions 表保存会话列表(标题、时间、状态)
停止/恢复: /api/stop 暂停当前运行(通过 LangGraph interrupt 保存挂起点,正在执行的工具进程会被中止,
未完成的 tool_call 不会写入结果);/api/resume 以 input=None 从挂起任务继续执行,
无挂起任务时返回错误「没有可恢复的中断点」。
上下文压缩: 用量达到 agent.CONTEXT_WINDOW * agent.AUTO_COMPACT_RATIO 时由图内 compact_node
自动压缩;/api/compact 触发主动压缩(可带 focus 提示)。压缩把旧消息换成摘要(存 state.summary,
拼进系统提示词),只保留最近若干条原文。

会话列表接口:
  GET    /api/sessions              -> {"sessions":[{session_id,title,created_at,updated_at,status}]}
  GET    /api/sessions/{id}         -> {"session_id","title","status","turns":[...],
                                        "context":{...},"summary":str,"compaction":{...}}
  DELETE /api/sessions/{id}         -> {"ok":true}   (同时清空其 checkpoint)
"""

import json
import os
import queue
import threading
import uuid
from typing import Any, cast
from dataclasses import dataclass, field

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from langchain.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.messages import BaseMessage
from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphRecursionError
from pydantic import BaseModel, Field

import agent
import storage

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DIST_DIR = os.path.join(BASE_DIR, "frontend", "dist")
# 兜底保护,不是主控制手段:main loop 由 agent.MAX_LLM_CALLS 在 limit_node 处收尾。
# 该值跟着 MAX_LLM_CALLS 一起放大(见 agent.RECURSION_LIMIT),不至于主控制还没到
# 就先撞上 LangGraph 的递归上限。
RECURSION_LIMIT = agent.RECURSION_LIMIT

app = FastAPI(title="coding-agent Web")

# vite dev server (5173) 等本地前端跨域调试用;生产走同域/代理
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@dataclass
class Session:
    """进程内的运行时对象。持久化数据(历史/目录)全在 SQLite,这里只放锁和停止信号。"""

    session_id: str
    lock: threading.Lock = field(default_factory=threading.Lock)
    stop_event: threading.Event = field(default_factory=threading.Event)
    deleted: bool = False


# 仅在当前进程内有效;重启后按 session_id 重新创建,历史由 checkpoint 提供
SESSIONS: dict[str, Session] = {}
SESSIONS_LOCK = threading.Lock()


def get_session(session_id: str) -> tuple[str, Session]:
    session_id = session_id or str(uuid.uuid4())
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
        if session is None:
            # session_id 直接作为 LangGraph 的 thread_id,历史由 checkpointer 管理
            session = Session(session_id=session_id)
            SESSIONS[session_id] = session
        return session_id, session


def chunk_text(content) -> str:
    """提取消息 content 中的文本(LangChain content 可能是 str 或 content-block 列表)"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "") for block in content if isinstance(block, dict)
        )
    return ""


def _config_for(session_id: str) -> RunnableConfig:
    return {
        "configurable": {"thread_id": session_id},
        "recursion_limit": RECURSION_LIMIT,
    }


def get_snapshot(session_id: str):
    if not storage.has_thread(session_id):
        return None
    return agent.agent.get_state(_config_for(session_id))


def has_pending_work(session_id: str) -> bool:
    """checkpoint 里是否还有未完成的挂起任务(可被 /api/resume 继续)。"""
    snapshot = get_snapshot(session_id)
    if snapshot is None:
        return False
    tasks = tuple(getattr(snapshot, "tasks", ()) or ())
    return bool(snapshot.next or snapshot.interrupts or tasks)


def load_messages(session_id: str) -> list[BaseMessage]:
    """从 checkpoint 读取该会话的消息历史(重启后依然可用)。"""
    snapshot = get_snapshot(session_id)
    return list(snapshot.values.get("messages", [])) if snapshot and snapshot.values else []


def load_context(session_id: str) -> dict:
    """该会话的上下文占用(供 /api/sessions/{id} 与 meta 事件使用)"""
    values = _state_values(session_id)
    return agent.context_usage(
        list(values.get("messages", [])),
        str(values.get("summary") or ""),
        values.get("compaction"),
    )


def _state_values(session_id: str) -> dict:
    """checkpoint 里的 state(消息、摘要、压缩记录都在这里)"""
    snapshot = get_snapshot(session_id)
    return (snapshot.values if snapshot and snapshot.values else {}) or {}


def snapshot_summary(session_id: str) -> str:
    """压缩后的历史摘要(空串 = 还没压缩过)"""
    return str(_state_values(session_id).get("summary") or "")


def snapshot_compaction(session_id: str) -> dict | None:
    """最近一次压缩的信息(tokens 前后、保留条数、是否手动)"""
    compaction = _state_values(session_id).get("compaction")
    return compaction if isinstance(compaction, dict) else None


def context_brief(context: dict) -> dict:
    """精简版上下文信息,放进流式事件里(避免每个事件都带一长串字段)"""
    return {
        "tokens": context["tokens"],
        "percent": context["percent"],
        "messages": context["messages"],
        "has_summary": context["has_summary"],
        "window": context["window"],
        "auto_compact_percent": context["auto_compact_percent"],
    }


def messages_to_turns(
    messages: list[BaseMessage],
    mark_running: bool = False,
    mark_paused: bool = False,
) -> list[dict]:
    """把 checkpoint 里的消息还原成前端渲染用的 turns/parts 结构。

    HumanMessage -> 用户回合;AIMessage -> 助手回合(文本 + tool 卡片);
    ToolMessage -> 回填到对应 tool 卡片的 result 字段。
    mark_running=True 时未完成工具保持运行中;mark_paused=True 时标为已暂停(可续跑)。
    """
    turns: list[dict] = []
    # tool_call_id -> 已放入 turns 的 tool part,便于回填结果
    tool_parts: dict[str, dict] = {}

    for msg in messages:
        if isinstance(msg, HumanMessage):
            turns.append(
                {
                    "role": "user",
                    "parts": [{"kind": "text", "text": chunk_text(msg.content)}],
                }
            )
        elif isinstance(msg, AIMessage):
            parts: list[dict] = []
            text = chunk_text(msg.content)
            if text:
                parts.append({"kind": "text", "text": text})
            for call in msg.tool_calls:
                part = {
                    "kind": "tool",
                    "id": call["id"],
                    "name": call["name"],
                    "args": call["args"],
                    "running": False,
                }
                if call["id"]:
                    tool_parts[call["id"]] = part
                parts.append(part)
            if parts:
                turns.append({"role": "assistant", "parts": parts})
        elif isinstance(msg, ToolMessage):
            part = tool_parts.get(msg.tool_call_id)
            if part is not None:
                result = str(msg.content)
                part["result"] = result
                if result == agent.CANCELLED_TOOL_RESULT:
                    part["cancelled"] = True
    for part in tool_parts.values():
        if "result" in part:
            continue
        if mark_running:
            part["running"] = True
        elif mark_paused:
            part["paused"] = True
        else:
            # 会话已空闲但没有结果(例如暂停后放弃任务直接发新消息)
            part["cancelled"] = True
            part["result"] = agent.INTERRUPTED_TOOL_RESULT
    return turns


def _emit_compaction(events: queue.Queue, update: dict) -> None:
    """把 compact_node 的结果转成 compaction 事件(供前端提示与刷新上下文条)"""
    compaction = update.get("compaction")
    if isinstance(compaction, dict):
        events.put(
            {
                "type": "compaction",
                "manual": bool(compaction.get("manual")),
                "skipped": bool(compaction.get("skipped")),
                "summarized": int(compaction.get("summarized") or 0),
                "kept": int(compaction.get("kept") or 0),
                "tokens_before": int(compaction.get("tokens_before") or 0),
                "tokens_after": int(compaction.get("tokens_after") or 0),
                "focus": str(compaction.get("focus") or ""),
            }
        )


def agent_worker(
    session: Session,
    events: queue.Queue,
    user_message: str | None,
    compact_request: dict | None = None,
):
    """在后台线程运行 LangGraph agent,把流式事件推入队列。

    取消语义:stop_event 由工具执行期间轮询(bash 会杀进程组),节点观察到后
    返回 cancelled 的 ToolMessage 并自然收尾;本循环不再中途 break/close stream,
    这样取消结果、完整 token 输出都会写入 checkpoint 且不会丢失。
    user_message 为 None 时是"恢复"运行:input 传 None,从最后一个 checkpoint 继续。
    compact_request 非 None 时是主动压缩:input 只带这个请求,图入口路由到 compact_node。
    """
    stopped = False
    interrupted = False
    compacting_notified = False
    token = agent.set_stop_event(session.stop_event)
    try:
        # 恢复时重放已完成节点会再次产出旧 AI 消息的 token/tool_start,
        # 这些内容前端已经从 checkpoint 历史里拿到了,按消息 id 跳过避免重复。
        replay_ai_ids = {
            msg.id
            for msg in load_messages(session.session_id)
            if isinstance(msg, AIMessage) and getattr(msg, "id", None)
        }
        config = _config_for(session.session_id)
        if compact_request is not None:
            input_state: dict | None = {"compact_request": compact_request}
        elif user_message is not None:
            input_state = {"messages": [HumanMessage(content=user_message)]}
        else:
            input_state = None
        stream = agent.agent.stream(
            input_state, stream_mode=["messages", "updates"], config=config
        )
        try:
            for mode, payload in stream:
                if mode == "messages":
                    # ty 对 LangGraph 多模式 stream 的联合类型识别不全,手动收窄
                    msg, metadata = cast("tuple[Any, dict]", payload)
                    node = metadata.get("langgraph_node")
                    if node == "llm_call":
                        # llm_call 节点的文本增量 -> token 事件
                        if getattr(msg, "id", None) in replay_ai_ids:
                            continue
                        text = chunk_text(msg.content)
                        if text:
                            events.put({"type": "token", "content": text})
                    elif node == "compact_node" and not compacting_notified:
                        # 摘要调用产生的第一个 chunk:广播「开始压缩」
                        compacting_notified = True
                        events.put(
                            {
                                "type": "compacting",
                                "manual": compact_request is not None,
                                "focus": str((compact_request or {}).get("focus") or ""),
                            }
                        )
                elif mode == "updates":
                    for node_name, update in cast("dict[str, Any]", payload).items():
                        if node_name == "__interrupt__":
                            interrupted = True
                            continue
                        if node_name.startswith("__") or not isinstance(update, dict):
                            continue
                        new_messages = update.get("messages", [])
                        if node_name == "llm_call":
                            # LLM 决定调用工具时,先广播 tool_start(参数已完整)
                            for msg in new_messages:
                                if isinstance(msg, AIMessage):
                                    if getattr(msg, "id", None) in replay_ai_ids:
                                        continue
                                    for call in msg.tool_calls:
                                        events.put(
                                            {
                                                "type": "tool_start",
                                                "id": call["id"],
                                                "name": call["name"],
                                                "args": call["args"],
                                            }
                                        )
                            # 每次模型调用后刷新上下文占用(usage 是最准的锚点)
                            events.put(
                                {
                                    "type": "context",
                                    "context": context_brief(
                                        load_context(session.session_id)
                                    ),
                                }
                            )
                        elif node_name == "compact_node":
                            _emit_compaction(events, update)
                            events.put(
                                {
                                    "type": "context",
                                    "context": context_brief(
                                        load_context(session.session_id)
                                    ),
                                }
                            )
                        elif node_name in ("tool_node", "limit_node"):
                            for msg in new_messages:
                                if isinstance(msg, ToolMessage):
                                    result = str(msg.content)
                                    events.put(
                                        {
                                            "type": "tool_end",
                                            "id": msg.tool_call_id,
                                            "result": result,
                                            "cancelled": result
                                            == agent.CANCELLED_TOOL_RESULT,
                                        }
                                    )
                                elif node_name == "limit_node" and isinstance(
                                    msg, AIMessage
                                ):
                                    # 步数用尽:回显说明文字
                                    text = chunk_text(msg.content)
                                    if text:
                                        events.put({"type": "token", "content": text})
        finally:
            close = getattr(stream, "close", None)
            if close:
                close()
    except GraphRecursionError:
        # 正常不会走到:步数由 agent.MAX_LLM_CALLS 在 limit_node 处优雅收尾。
        # 兜底提示比 LangGraph 的原始报错可读一些
        events.put(
            {
                "type": "error",
                "content": (
                    f"执行步数超出上限(recursion_limit={RECURSION_LIMIT})。"
                    "可以调大 web_server.RECURSION_LIMIT 或把任务拆小后重试。"
                ),
            }
        )
    except Exception as err:
        events.put({"type": "error", "content": f"{type(err).__name__}: {err}"})
    finally:
        agent.reset_stop_event(token)
        stopped = session.stop_event.is_set()
        pending = False
        deleted = session.deleted
        try:
            if deleted:
                # 会话已被删除:绝不能 touch_session 把记录写回来;
                # 运行中的图可能刚把 checkpoint 写回,收尾时再清一次
                storage.delete_session(session.session_id)
            else:
                pending = has_pending_work(session.session_id)
                status = storage.STATUS_STOPPED if pending else storage.STATUS_IDLE
                storage.touch_session(session.session_id, status=status)
        except Exception:
            pass
        finally:
            if deleted:
                with SESSIONS_LOCK:
                    if SESSIONS.get(session.session_id) is session:
                        SESSIONS.pop(session.session_id, None)
            # 先释放锁再发终止事件,避免前端收到 done 后立刻点恢复时撞上 409
            session.lock.release()
        if stopped or interrupted:
            events.put({"type": "stopped", "resumable": pending})
        events.put({"type": "done"})
        events.put(None)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=20000)
    session_id: str = Field(default="", max_length=100)


class SessionRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)


class CompactRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    focus: str = Field(default="", max_length=2000)  # 压缩重点提示(可空)


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "model": agent.MODEL,
        "cwd": agent.CWD,
        "has_api_key": bool(os.environ.get("DEEPSEEK_API_KEY")),
    }


@app.get("/api/sessions")
def sessions():
    """会话列表:按最近活动时间倒序,数据来自 SQLite sessions 表"""
    return {"sessions": storage.list_sessions()}


@app.get("/api/sessions/{session_id}")
def session_detail(session_id: str):
    """读取某个会话的元数据 + 从 checkpoint 还原出的完整对话历史"""
    meta = storage.get_session(session_id)
    if meta is None:
        return {"error": "会话不存在"}
    can_resume = (
        meta["status"] != storage.STATUS_RUNNING and has_pending_work(session_id)
    )
    messages = load_messages(session_id)
    running = meta["status"] == storage.STATUS_RUNNING
    paused = can_resume and not running
    return {
        **meta,
        "can_resume": can_resume,
        "turns": messages_to_turns(messages, mark_running=running, mark_paused=paused),
        "context": load_context(session_id),
        "summary": str(snapshot_summary(session_id)),
        "compaction": snapshot_compaction(session_id),
    }


def _delete_session_safely(session_id: str) -> bool:
    """删除会话记录与 checkpoint,避免运行中的 worker 收尾时把记录写回来。

    worker 持有 session.lock 直到收尾完成。正在运行时先标记 deleted 并请求停止,
    等待它退出后由本函数统一清理;若等待超时则先删库,worker 的 finally 会再清一次。
    """
    existed = storage.get_session(session_id) is not None
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)

    if session is not None and session.lock.locked():
        session.deleted = True
        session.stop_event.set()
        acquired = session.lock.acquire(timeout=5.0)
        if acquired:
            try:
                should_cleanup = False
                with SESSIONS_LOCK:
                    # 若 worker 已清理并移除了自己,这里可能已是新会话或不存在,
                    # 不能再删一次,否则会误删同 id 的新会话。
                    if SESSIONS.get(session_id) is session:
                        SESSIONS.pop(session_id, None)
                        should_cleanup = True
                if should_cleanup:
                    storage.delete_session(session_id)
            finally:
                session.lock.release()
            return existed
        # 等待超时:先删库保证列表立刻消失;worker 退出时 finally 会再清 checkpoint
        storage.delete_session(session_id)
        return existed

    with SESSIONS_LOCK:
        if SESSIONS.get(session_id) is session:
            SESSIONS.pop(session_id, None)
    return storage.delete_session(session_id)


@app.delete("/api/sessions/{session_id}")
def delete_session(session_id: str):
    """删除会话:先通知正在运行的 worker 停止,再清掉记录与 checkpoint 状态"""
    return {"ok": True, "existed": _delete_session_safely(session_id)}


@app.post("/api/reset")
def reset(req: SessionRequest):
    """等价于删除会话(旧前端按钮仍走这个接口)"""
    session_id = req.session_id.strip()
    _delete_session_safely(session_id)
    return {"ok": True}


@app.post("/api/stop")
def stop(req: SessionRequest):
    """停止当前运行:置位 stop_event,工具会尽快中止并由 worker 收尾"""
    with SESSIONS_LOCK:
        session = SESSIONS.get(req.session_id.strip())
    if session:
        session.stop_event.set()
    return {"ok": True}


def _stream_response(session_id: str, events: queue.Queue) -> StreamingResponse:
    def stream():
        meta = {
            "type": "meta",
            "session_id": session_id,
            "model": agent.MODEL,
            "cwd": agent.CWD,
        }
        yield json.dumps(meta, ensure_ascii=False) + "\n"
        while True:
            event = events.get()
            if event is None:
                break
            yield json.dumps(event, ensure_ascii=False) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson")


def _error_stream(message: str) -> StreamingResponse:
    return StreamingResponse(
        iter(
            [
                json.dumps({"type": "error", "content": message}, ensure_ascii=False)
                + "\n",
                '{"type":"done"}\n',
            ]
        ),
        media_type="application/x-ndjson",
    )


def _conflict_response() -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"error": "该会话正在后台运行，请先停止或等待完成"},
    )


def _spawn_worker_locked(
    session: Session,
    events: queue.Queue,
    user_message: str | None,
    message: str | None = None,
    compact_request: dict | None = None,
) -> None:
    """在已持有 session.lock 的前提下启动 worker;启动失败会释放锁。"""
    session.stop_event.clear()
    storage.touch_session(
        session.session_id, message=message, status=storage.STATUS_RUNNING
    )
    thread = threading.Thread(
        target=agent_worker,
        args=(session, events, user_message, compact_request),
        daemon=True,
    )
    try:
        thread.start()
    except Exception:
        storage.touch_session(session.session_id, status=storage.STATUS_IDLE)
        session.lock.release()
        raise


@app.post("/api/chat")
def chat(req: ChatRequest):
    session_id, session = get_session(req.session_id.strip())
    message = req.message.strip()
    if not message:
        return _error_stream("消息不能为空")

    if not session.lock.acquire(blocking=False):
        return _conflict_response()
    events: queue.Queue = queue.Queue()
    try:
        # 落库:不存在则新建(标题取首条消息),存在则刷新 updated_at
        _spawn_worker_locked(session, events, message, message=message)
    except Exception as err:
        return _error_stream(f"{type(err).__name__}: {err}")
    return _stream_response(session_id, events)


@app.post("/api/compact")
def compact(req: CompactRequest):
    """主动压缩上下文:把旧消息换成摘要,只保留最近几条原文(流式返回进度)"""
    session_id = req.session_id.strip()
    if not session_id or not storage.has_thread(session_id):
        return _error_stream("会话不存在")
    session_id, session = get_session(session_id)

    if not session.lock.acquire(blocking=False):
        return _conflict_response()
    try:
        if has_pending_work(session_id):
            # 有挂起任务时压缩会与 checkpoint 里的中断点交错,先让用户恢复或停止
            session.lock.release()
            return _error_stream("该会话有未完成的任务,请先继续运行或停止后再压缩")
        events: queue.Queue = queue.Queue()
        _spawn_worker_locked(session, events, None, compact_request={"focus": req.focus})
    except Exception as err:
        if session.lock.locked():
            session.lock.release()
        return _error_stream(f"{type(err).__name__}: {err}")
    return _stream_response(session_id, events)


@app.post("/api/resume")
def resume(req: SessionRequest):
    """从最后一个 checkpoint 继续被停止的运行(进程重启后仍可用)"""
    session_id = req.session_id.strip()
    if not session_id or not storage.has_thread(session_id):
        return _error_stream("会话不存在")
    session_id, session = get_session(session_id)

    if not session.lock.acquire(blocking=False):
        return _conflict_response()
    try:
        if not has_pending_work(session_id):
            session.lock.release()
            return _error_stream("没有可恢复的中断点")
        events: queue.Queue = queue.Queue()
        _spawn_worker_locked(session, events, None)
    except Exception as err:
        if session.lock.locked():
            session.lock.release()
        return _error_stream(f"{type(err).__name__}: {err}")
    return _stream_response(session_id, events)


# 生产模式:若前端已构建(frontend/dist),直接由本服务托管
if os.path.exists(os.path.join(DIST_DIR, "index.html")):
    assets_dir = os.path.join(DIST_DIR, "assets")
    if os.path.isdir(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/")
    def index():
        return FileResponse(os.path.join(DIST_DIR, "index.html"))

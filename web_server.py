#!/usr/bin/env python3
"""FastAPI 服务端,基于 agent.py 的 LangGraph Agent Loop。

启动: uv run uvicorn web_server:app --host 127.0.0.1 --port 8001
开发联调: 前端 vite dev server 将 /api 代理到本服务(见 frontend/vite.config.ts)。

流式事件协议 (NDJSON, 每行一个事件):
  meta       {"type":"meta","session_id","model","cwd"}
  token      {"type":"token","content"}          # 助手文本增量
  tool_start {"type":"tool_start","id","name","args"}
  tool_end   {"type":"tool_end","id","result"}
  stopped    {"type":"stopped"}                  # 用户停止,状态已保存在 checkpoint
  error      {"type":"error","content"}
  done       {"type":"done"}

持久化: 基于 SQLite(storage.py 中的 SqliteSaver),数据文件默认 .data/nanocode.db。
  - checkpoint 保存每个 session(即 thread_id)的消息历史与中断点,进程重启后可续聊/续跑
  - sessions 表保存会话列表(标题、时间、状态)
停止/恢复: /api/stop 中断流式迭代后,已完成步骤的状态仍在 checkpoint 中;
/api/resume 以 input=None 从最后一个 checkpoint 继续运行。

会话列表接口:
  GET    /api/sessions              -> {"sessions":[{session_id,title,created_at,updated_at,status}]}
  GET    /api/sessions/{id}         -> {"session_id","title","status","turns":[...]}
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
from fastapi.responses import FileResponse, StreamingResponse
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
# 一次 llm_call + 一次 tool_node 算 2 步,40 次 LLM 调用最坏约 81 步,这里给足余量。
RECURSION_LIMIT = 200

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


def load_messages(session_id: str) -> list[BaseMessage]:
    """从 checkpoint 读取该会话的消息历史(重启后依然可用)。"""
    if not storage.has_thread(session_id):
        return []
    snapshot = agent.agent.get_state(
        {"configurable": {"thread_id": session_id}}
    )
    return list(snapshot.values.get("messages", [])) if snapshot.values else []


def messages_to_turns(messages: list[BaseMessage]) -> list[dict]:
    """把 checkpoint 里的消息还原成前端渲染用的 turns/parts 结构。

    HumanMessage -> 用户回合;AIMessage -> 助手回合(文本 + tool 卡片);
    ToolMessage -> 回填到对应 tool 卡片的 result 字段。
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
                part["result"] = str(msg.content)
    return turns


def agent_worker(session: Session, events: queue.Queue, user_message: str | None):
    """在后台线程运行 LangGraph agent,把流式事件推入队列。

    user_message 为 None 时是"恢复"运行:input 传 None,从最后一个 checkpoint 继续。
    """
    stopped = False
    try:
        session.stop_event.clear()
        config: RunnableConfig = {
            "configurable": {"thread_id": session.session_id},
            "recursion_limit": RECURSION_LIMIT,
        }
        input_state = (
            {"messages": [HumanMessage(content=user_message)]}
            if user_message is not None
            else None
        )
        stream = agent.agent.stream(
            input_state, stream_mode=["messages", "updates"], config=config
        )
        try:
            for mode, payload in stream:
                if session.stop_event.is_set():
                    # 中断迭代即停止运行,已完成步骤的状态已在 checkpoint 中
                    stopped = True
                    storage.touch_session(
                        session.session_id, status=storage.STATUS_STOPPED
                    )
                    events.put({"type": "stopped"})
                    break
                if mode == "messages":
                    # ty 对 LangGraph 多模式 stream 的联合类型识别不全,手动收窄
                    msg, metadata = cast("tuple[Any, dict]", payload)
                    # llm_call 节点的文本增量 -> token 事件
                    if metadata.get("langgraph_node") == "llm_call":
                        text = chunk_text(msg.content)
                        if text:
                            events.put({"type": "token", "content": text})
                elif mode == "updates":
                    for node_name, update in cast("dict[str, dict]", payload).items():
                        new_messages = update.get("messages", [])
                        if node_name == "llm_call":
                            # LLM 决定调用工具时,先广播 tool_start(参数已完整)
                            for msg in new_messages:
                                if isinstance(msg, AIMessage):
                                    for call in msg.tool_calls:
                                        events.put(
                                            {
                                                "type": "tool_start",
                                                "id": call["id"],
                                                "name": call["name"],
                                                "args": call["args"],
                                            }
                                        )
                        elif node_name == "tool_node":
                            for msg in new_messages:
                                if isinstance(msg, ToolMessage):
                                    events.put(
                                        {
                                            "type": "tool_end",
                                            "id": msg.tool_call_id,
                                            "result": str(msg.content),
                                        }
                                    )
                        elif node_name == "limit_node":
                            # 步数用尽:把未执行的工具标为结束,并回显说明文字
                            for msg in new_messages:
                                if isinstance(msg, ToolMessage):
                                    events.put(
                                        {
                                            "type": "tool_end",
                                            "id": msg.tool_call_id,
                                            "result": str(msg.content),
                                        }
                                    )
                                elif isinstance(msg, AIMessage):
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
        if not stopped:
            # 正常跑完(或报错):会话回到空闲态,列表里不再显示"继续运行"
            storage.touch_session(session.session_id, status=storage.STATUS_IDLE)
        events.put({"type": "done"})
        events.put(None)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=20000)
    session_id: str = Field(default="", max_length=100)


class SessionRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)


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
    messages = load_messages(session_id)
    return {**meta, "turns": messages_to_turns(messages)}


@app.delete("/api/sessions/{session_id}")
def delete_session(session_id: str):
    """删除会话:清掉 sessions 记录与其 checkpoint 状态"""
    with SESSIONS_LOCK:
        SESSIONS.pop(session_id, None)
    return {"ok": True, "existed": storage.delete_session(session_id)}


@app.post("/api/reset")
def reset(req: SessionRequest):
    """等价于删除会话(旧前端按钮仍走这个接口)"""
    session_id = req.session_id.strip()
    with SESSIONS_LOCK:
        SESSIONS.pop(session_id, None)
    storage.delete_session(session_id)
    return {"ok": True}


@app.post("/api/stop")
def stop(req: SessionRequest):
    """停止当前运行:置位 stop_event,工作线程在下一个事件处退出并保留 checkpoint"""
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


@app.post("/api/chat")
def chat(req: ChatRequest):
    session_id, session = get_session(req.session_id.strip())
    message = req.message.strip()
    if not message:
        return StreamingResponse(
            iter(['{"type":"error","content":"消息不能为空"}\n', '{"type":"done"}\n']),
            media_type="application/x-ndjson",
        )

    # 落库:不存在则新建(标题取首条消息),存在则刷新 updated_at
    storage.touch_session(session_id, message=message)

    events: queue.Queue = queue.Queue()
    thread = threading.Thread(
        target=agent_worker, args=(session, events, message), daemon=True
    )
    thread.start()
    return _stream_response(session_id, events)


@app.post("/api/resume")
def resume(req: SessionRequest):
    """从最后一个 checkpoint 继续被停止的运行(进程重启后仍可用)"""
    session_id = req.session_id.strip()
    if not session_id or not storage.has_thread(session_id):
        return StreamingResponse(
            iter(['{"type":"error","content":"会话不存在"}\n', '{"type":"done"}\n']),
            media_type="application/x-ndjson",
        )
    session_id, session = get_session(session_id)
    storage.touch_session(session_id, status=storage.STATUS_STOPPED)

    events: queue.Queue = queue.Queue()
    thread = threading.Thread(
        target=agent_worker, args=(session, events, None), daemon=True
    )
    thread.start()
    return _stream_response(session_id, events)


# 生产模式:若前端已构建(frontend/dist),直接由本服务托管
if os.path.exists(os.path.join(DIST_DIR, "index.html")):
    assets_dir = os.path.join(DIST_DIR, "assets")
    if os.path.isdir(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/")
    def index():
        return FileResponse(os.path.join(DIST_DIR, "index.html"))

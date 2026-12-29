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

停止/恢复: 基于 LangGraph checkpointer(agent.py 中的 MemorySaver)。
/api/stop 中断流式迭代后,已完成步骤的状态仍在 checkpoint 中;
/api/resume 以 input=None 从最后一个 checkpoint 继续运行。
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
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field

import agent

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DIST_DIR = os.path.join(BASE_DIR, "frontend", "dist")
RECURSION_LIMIT = 100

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
    session_id: str
    lock: threading.Lock = field(default_factory=threading.Lock)
    stop_event: threading.Event = field(default_factory=threading.Event)


SESSIONS: dict[str, Session] = {}
SESSIONS_LOCK = threading.Lock()


def get_session(session_id: str) -> tuple[str, Session]:
    session_id = session_id or str(uuid.uuid4())
    with SESSIONS_LOCK:
        if session_id not in SESSIONS:
            # session_id 直接作为 LangGraph 的 thread_id,历史由 checkpointer 管理
            SESSIONS[session_id] = Session(session_id=session_id)
        return session_id, SESSIONS[session_id]


def chunk_text(content) -> str:
    """提取消息 content 中的文本(LangChain content 可能是 str 或 content-block 列表)"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "") for block in content if isinstance(block, dict)
        )
    return ""


def agent_worker(session: Session, events: queue.Queue, user_message: str | None):
    """在后台线程运行 LangGraph agent,把流式事件推入队列。

    user_message 为 None 时是"恢复"运行:input 传 None,从最后一个 checkpoint 继续。
    """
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
        finally:
            close = getattr(stream, "close", None)
            if close:
                close()
    except Exception as err:
        events.put({"type": "error", "content": f"{type(err).__name__}: {err}"})
    finally:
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


@app.post("/api/reset")
def reset(req: SessionRequest):
    with SESSIONS_LOCK:
        SESSIONS.pop(req.session_id.strip(), None)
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

    events: queue.Queue = queue.Queue()
    thread = threading.Thread(
        target=agent_worker, args=(session, events, message), daemon=True
    )
    thread.start()
    return _stream_response(session_id, events)


@app.post("/api/resume")
def resume(req: SessionRequest):
    """从最后一个 checkpoint 继续被停止的运行"""
    session_id = req.session_id.strip()
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if session is None:
        return StreamingResponse(
            iter(['{"type":"error","content":"会话不存在"}\n', '{"type":"done"}\n']),
            media_type="application/x-ndjson",
        )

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

#!/usr/bin/env python3
"""FastAPI web UI for nanocode. Run: uvicorn web_server:app --reload"""

import json
import os
import queue
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

import nanocode

BASE_DIR = Path(__file__).resolve().parent
MAX_AGENT_STEPS = 20

app = FastAPI(title="nanocode Web")


@dataclass
class Session:
    messages: list = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)


SESSIONS = {}
SESSIONS_LOCK = threading.Lock()


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=20000)
    session_id: str = Field(default="", max_length=100)


class ResetRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=100)


def get_session(session_id):
    session_id = session_id or str(uuid.uuid4())
    with SESSIONS_LOCK:
        if session_id not in SESSIONS:
            SESSIONS[session_id] = Session()
        return session_id, SESSIONS[session_id]


def agent_worker(message, session, events):
    """Run the same tool-calling loop as nanocode.main, publishing UI events."""
    try:
        with session.lock:
            system_prompt = f"Concise coding assistant. cwd: {os.getcwd()}"
            session.messages.append({"role": "user", "content": message})

            for _ in range(MAX_AGENT_STEPS):
                msg = nanocode.call_api(session.messages, system_prompt)["choices"][0]["message"]
                text = msg.get("content") or ""
                tool_calls = msg.get("tool_calls") or []

                if text:
                    events.put({"type": "assistant", "content": text})

                assistant = {"role": "assistant", "content": text or None}
                if tool_calls:
                    assistant["tool_calls"] = tool_calls
                session.messages.append(assistant)

                if not tool_calls:
                    break

                for call in tool_calls:
                    call_id = call["id"]
                    name = call["function"]["name"]
                    try:
                        args = json.loads(call["function"]["arguments"] or "{}")
                    except json.JSONDecodeError:
                        args = {"raw": call["function"]["arguments"]}

                    events.put({"type": "tool_start", "id": call_id, "name": name, "args": args})
                    result = nanocode.run_tool(
                        name,
                        args,
                        on_output=lambda line, cid=call_id: events.put(
                            {"type": "tool_output", "id": cid, "data": line}
                        ),
                    )
                    events.put({"type": "tool_end", "id": call_id, "result": result})
                    session.messages.append(
                        {"role": "tool", "tool_call_id": call_id, "content": result}
                    )
            else:
                events.put({"type": "notice", "content": f"已达到最大工具调用轮数（{MAX_AGENT_STEPS}）"})
    except Exception as err:
        events.put({"type": "error", "content": f"{type(err).__name__}: {err}"})
    finally:
        events.put({"type": "done"})
        events.put(None)


@app.get("/")
def index():
    return FileResponse(BASE_DIR / "templates" / "index.html")


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "model": nanocode.MODEL,
        "cwd": os.getcwd(),
        "has_api_key": bool(nanocode.API_KEY),
    }


@app.post("/api/reset")
def reset(req: ResetRequest):
    with SESSIONS_LOCK:
        session = SESSIONS.get(req.session_id)
    if session:
        with session.lock:
            session.messages.clear()
    return {"ok": True}


@app.post("/api/chat")
def chat(req: ChatRequest):
    session_id, session = get_session(req.session_id.strip())
    message = req.message.strip()
    if not message:
        return StreamingResponse(
            iter(['{"type":"error","content":"消息不能为空"}\n', '{"type":"done"}\n']),
            media_type="application/x-ndjson",
        )

    events = queue.Queue()
    thread = threading.Thread(target=agent_worker, args=(message, session, events), daemon=True)
    thread.start()

    def stream():
        first = json.dumps({"type": "meta", "session_id": session_id}, ensure_ascii=False)
        yield first + "\n"
        while True:
            event = events.get()
            if event is None:
                break
            yield json.dumps(event, ensure_ascii=False) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson")

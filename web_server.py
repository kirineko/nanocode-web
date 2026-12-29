#!/usr/bin/env python3
"""FastAPI 服务端,基于 agent.py 的 LangGraph Agent Loop。

启动: uv run uvicorn web_server:app --host 127.0.0.1 --port 8001
开发联调: 前端 vite dev server 将 /api 代理到本服务(见 frontend/vite.config.ts)。

流式事件协议 (NDJSON, 每行一个事件):
  meta       {"type":"meta","session_id","model","cwd"}
  reasoning  {"type":"reasoning","content"}      # 思考模式的思维链增量
  token      {"type":"token","content"}          # 助手文本增量
  tool_start {"type":"tool_start","id","name","args"}
  tool_end   {"type":"tool_end","id","result"}
  context    {"type":"context","context":{...}}  # 上下文占用(tokens/百分比/条数)
  compacting {"type":"compacting","manual":bool,"focus":str}  # 开始压缩历史
  compaction {"type":"compaction",...}           # 压缩完成(前后 token、保留条数)
  approval_request {"type":"approval_request","id","name","args"}  # bash/write/edit 待人工审批
  stopped    {"type":"stopped"}                  # 用户停止,状态已保存在 checkpoint
  error      {"type":"error","content"}
  done       {"type":"done"}

持久化: 基于 SQLite(storage.py 中的 SqliteSaver),数据文件默认 ~/.graphcode/graphcode.db
(可用 GRAPHCODE_DB 覆盖;旧位置的库会在启动时自动搬过去)。
  - checkpoint 保存每个 session(即 thread_id)的消息历史与中断点,进程重启后可续聊/续跑
  - sessions 表保存会话列表(标题、时间、状态)
停止/恢复: /api/stop 暂停当前运行(通过 LangGraph interrupt 保存挂起点,正在执行的工具进程会被中止,
未完成的 tool_call 不会写入结果);/api/resume 以 input=None 从挂起任务继续执行,
无挂起任务时返回错误「没有可恢复的中断点」。
上下文压缩: 用量达到 agent.CONTEXT_WINDOW * agent.AUTO_COMPACT_RATIO 时由图内 compact_node
自动压缩;/api/compact 触发主动压缩(可带 focus 提示)。压缩把旧消息换成摘要(存 state.summary,
拼进系统提示词),只保留最近若干条原文。
人工审计: bash/write/edit 的执行前会被 agent.tool_node 的 approval 闸门 interrupt 挂起,
广播 approval_request 事件;/api/approve 以 Command(resume="approve"|"reject") 恢复,
批准才真正执行,拒绝则回一条 rejected 的 ToolMessage 让模型换个做法。
图片输入: /api/chat 的 images 是 data URL 列表(JPEG/PNG/GIF/WebP),会以 OpenAI 兼容的
content-block 形式挂进 HumanMessage;模型输出的思维链以 reasoning 事件流给前端。
思考强度: /api/chat 或 /api/reasoning-effort 设置,取值 none/low/high/max(none=关闭思考),
存在 sessions.reasoning_effort,由 agent 的 ContextVar 传给 llm_call。
工作区: 每个会话可以有自己的工作区目录(存在 sessions.workspace,空串 = 默认工作区
agent.DEFAULT_CWD),由 /api/workspace 或随 /api/chat 一起设置,下一轮生效;
worker 启动时把它设进 agent 的 ContextVar,bash/read/write/edit/grep/glob 与系统提示词
都按它解析相对路径。/api/fs/dirs 列出目录,供前端逐级选择。
后台任务(服务): jobs.JOBS 维护 Agent 用 job_start/job_stop/job_logs/job_list 启动的常驻
进程(npm run dev、uvicorn 之类,不会被 BASH_TIMEOUT 掐掉,输出收在有界缓冲里)。
  GET    /api/jobs?session_id=        -> {"jobs":[...]}            # 列表(空 session_id = 全部)
  POST   /api/jobs                    -> {"ok","job"}              # 手动启动 {"session_id","cmd","name"}
  POST   /api/jobs/{id}/stop          -> {"ok","job"}              # 杀整个进程组
  POST   /api/jobs/{id}/restart       -> {"ok","job"}              # 按原 cmd/cwd 重启
  GET    /api/jobs/{id}/logs?lines=   -> {"ok","job","logs"}       # 最近输出
  DELETE /api/jobs/{id}               -> {"ok"}                    # 移除(在跑的会先停)
前端顶栏「▶ 服务」按钮打开右侧抽屉管理;删除会话时会一并停掉该会话的 job。
配置(API Key): config.py 持久化在 ~/.graphcode/config.json(权限 600),优先级 本地保存 >
环境变量 DEEPSEEK_API_KEY。
  GET    /api/config                  -> 配置概览(是否就绪、来源 saved/env/none、脱敏提示)
  POST   /api/config/api-key          -> {"api_key"} 先用 GET /models 校验再保存
  DELETE /api/config/api-key          -> 清除本地保存的 key(回退到环境变量)
  POST   /api/config/detect           -> 检测环境变量 DEEPSEEK_API_KEY 是否存在

会话列表接口:
  GET    /api/sessions              -> {"sessions":[{session_id,title,created_at,updated_at,status}]}
  GET    /api/sessions/{id}         -> {"session_id","title","status","turns":[...],
                                        "context":{...},"summary":str,"compaction":{...}}
  DELETE /api/sessions/{id}         -> {"ok":true}   (同时清空其 checkpoint)

审批接口:
  POST   /api/approve               -> NDJSON 流  {"session_id","decision","tool_call_id"}
  POST   /api/workspace             -> {"ok":true,"workspace":"/abs/path","is_default":bool}
  GET    /api/fs/dirs?path=         -> {"ok":true,"path","parent","dirs":[{name,path}]}
  POST   /api/reasoning-effort      -> {"ok":true,"reasoning_effort":"high"}  {"session_id","effort"}
"""

import json
import os
import queue
import threading
import uuid
from typing import Any, cast
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from langchain.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.messages import BaseMessage
from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphRecursionError
from langgraph.types import Command
from pydantic import BaseModel, Field

import agent
import config
import jobs
import storage

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DIST_DIR = os.path.join(BASE_DIR, "frontend", "dist")
# 兜底保护,不是主控制手段:main loop 由 agent.MAX_LLM_CALLS 在 limit_node 处收尾。
# 该值跟着 MAX_LLM_CALLS 一起放大(见 agent.RECURSION_LIMIT),不至于主控制还没到
# 就先撞上 LangGraph 的递归上限。
RECURSION_LIMIT = agent.RECURSION_LIMIT

# 图片输入:DeepSeek 的 deepseek-flash 支持 JPEG/PNG/GIF/WebP 的 data URL 内联
MAX_IMAGES = 6  # 一条消息最多带几张图
MAX_IMAGE_CHARS = 12_000_000  # 单张 data URL 的字符上限(约 9MB 原图)
IMAGE_PREFIXES = (
    "data:image/jpeg;base64,",
    "data:image/png;base64,",
    "data:image/gif;base64,",
    "data:image/webp;base64,",
)


def validate_images(images: list[str]) -> str | None:
    """校验图片 data URL;通过返回 None,否则返回错误说明。"""
    if len(images) > MAX_IMAGES:
        return f"一条消息最多带 {MAX_IMAGES} 张图片"
    for idx, url in enumerate(images, start=1):
        if not isinstance(url, str) or not url.startswith(IMAGE_PREFIXES):
            return f"第 {idx} 张图片格式不支持(只支持 JPEG/PNG/GIF/WebP 的 data URL)"
        if len(url) > MAX_IMAGE_CHARS:
            return f"第 {idx} 张图片太大(上限约 9MB)"
    return None


app = FastAPI(title="graphcode Web")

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
    # 人工审批开关:同一个对象被 worker 线程的 ContextVar 引用,所以运行中途
    # 翻转也会立即生效(本轮生效)
    approval_switch: agent.ApprovalSwitch = field(
        default_factory=lambda: agent.ApprovalSwitch(storage.DEFAULT_APPROVAL)
    )
    # 思考强度(每次运行开始时按它设置 agent 的 ContextVar)
    reasoning_effort: str = storage.DEFAULT_REASONING_EFFORT
    # 工作区(绝对路径;空串 = 用默认工作区 agent.DEFAULT_CWD),每次运行开始时设置
    workspace: str = ""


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
            # 进程重启后按 SQLite 里存的开关/思考强度/工作区恢复
            meta = storage.get_session(session_id)
            if meta is not None:
                session.approval_switch.enabled = bool(meta["approval_required"])
                session.reasoning_effort = str(
                    meta.get("reasoning_effort") or storage.DEFAULT_REASONING_EFFORT
                )
                session.workspace = str(meta.get("workspace") or "")
            SESSIONS[session_id] = session
        return session_id, session


def session_workspace(session_id: str) -> str:
    """会话实际使用的工作区(空值回落到默认工作区)。"""
    meta = storage.get_session(session_id)
    stored = str((meta or {}).get("workspace") or "")
    return stored or agent.DEFAULT_CWD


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


def pending_approval(session_id: str) -> dict | None:
    """当前挂起的「人工审批」请求(来自 bash/write/edit 的 interrupt),没有则 None。"""
    snapshot = get_snapshot(session_id)
    if snapshot is None:
        return None
    for intr in getattr(snapshot, "interrupts", ()) or ():
        value = getattr(intr, "value", None)
        if isinstance(value, dict) and value.get("reason") == "approval":
            return {
                "id": str(value.get("tool_call_id") or ""),
                "name": str(value.get("name") or ""),
                "args": value.get("args") or {},
            }
    return None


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
    awaiting_id: str = "",
) -> list[dict]:
    """把 checkpoint 里的消息还原成前端渲染用的 turns/parts 结构。

    HumanMessage -> 用户回合(文本 + 图片);AIMessage -> 助手回合(思考过程 + 文本 + 工具卡片);
    ToolMessage -> 回填到对应 tool 卡片的 result 字段。
    mark_running=True 时未完成工具保持运行中;mark_paused=True 时标为已暂停(可续跑);
    awaiting_id 是等待人工审批的 tool_call_id,该卡片标为待审批。
    """
    turns: list[dict] = []
    # tool_call_id -> 已放入 turns 的 tool part,便于回填结果
    tool_parts: dict[str, dict] = {}

    for msg in messages:
        if isinstance(msg, HumanMessage):
            user_parts: list[dict] = []
            text = chunk_text(msg.content)
            if text:
                user_parts.append({"kind": "text", "text": text})
            for url in agent.image_urls(msg.content):
                user_parts.append({"kind": "image", "url": url})
            turns.append(
                {"role": "user", "parts": user_parts or [{"kind": "text", "text": ""}]}
            )
        elif isinstance(msg, AIMessage):
            parts: list[dict] = []
            # 思考模式的思维链(存在 additional_kwargs.reasoning_content)
            reasoning = (msg.additional_kwargs or {}).get("reasoning_content")
            if reasoning:
                parts.append({"kind": "reasoning", "text": str(reasoning)})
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
        if awaiting_id and part.get("id") == awaiting_id:
            part["awaiting"] = True
        elif mark_running:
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
    approval: str | None = None,
    images: list[str] | None = None,
):
    """在后台线程运行 LangGraph agent,把流式事件推入队列。

    取消语义:stop_event 由工具执行期间轮询(bash 会杀进程组),节点观察到后
    返回 cancelled 的 ToolMessage 并自然收尾;本循环不再中途 break/close stream,
    这样取消结果、完整 token 输出都会写入 checkpoint 且不会丢失。
    user_message 为 None 时是"恢复"运行:input 传 None,从最后一个 checkpoint 继续。
    compact_request 非 None 时是主动压缩:input 只带这个请求,图入口路由到 compact_node。
    approval 为 "approve"/"reject" 时是回应 bash/write/edit 的人工审批挂起。
    images 是随用户消息一起发的图片(data URL 列表),以 content-block 形式挂进
    HumanMessage。
    人工审批开关来自 session.approval_switch(同一对象,运行中途翻转本轮即生效);
    若 checkpoint 里已有待审批的挂起,则本次运行强制开启闸门——否则那个
    resume 值没有 interrupt() 去消费,用户的「拒绝」会被悄悄丢弃。
    思考强度来自 session.reasoning_effort,设置在 ContextVar 上供 llm_call 取用。
    工作区来自 session.workspace(空值 = 默认工作区),同样设置在 ContextVar 上,
    bash/read/write/edit/grep/glob 与系统提示词都从它取当前目录。
    """
    stopped = False
    interrupted = False
    compacting_notified = False
    token = agent.set_stop_event(session.stop_event)
    switch = session.approval_switch
    if pending_approval(session.session_id) is not None:
        switch = agent.ApprovalSwitch(True)
    switch_token = agent.set_approval_switch(switch)
    effort_token = agent.set_reasoning_effort(session.reasoning_effort)
    workspace_token = agent.set_workspace(session.workspace)
    # job_start 产生的后台任务记在这个会话名下(抽屉按会话过滤)
    jobs_token = jobs.set_session(session.session_id)
    try:
        # 恢复时重放已完成节点会再次产出旧 AI 消息的 token/tool_start,
        # 这些内容前端已经从 checkpoint 历史里拿到了,按消息 id 跳过避免重复。
        replay_ai_ids = {
            msg.id
            for msg in load_messages(session.session_id)
            if isinstance(msg, AIMessage) and getattr(msg, "id", None)
        }
        config = _config_for(session.session_id)
        if approval is not None:
            # 人工审批:resume 值就是这个 ToolMessage 该不该执行的结论
            input_state: Any = Command(resume=approval)
        elif compact_request is not None:
            input_state = {"compact_request": compact_request}
        elif user_message is not None:
            # 用户消息可能带图片(content 是 content-block 数组)
            input_state = {
                "messages": [
                    HumanMessage(content=agent.user_content(user_message, images))
                ]
            }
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
                        # 思考模式下的思维链:单独的 reasoning 事件,前端展示成可折叠块
                        reasoning = (getattr(msg, "additional_kwargs", None) or {}).get(
                            "reasoning_content"
                        )
                        if reasoning:
                            events.put({"type": "reasoning", "content": reasoning})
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
                            # 人工审批挂起:把待批准的工具调用广播给前端弹窗
                            for intr in update or ():
                                value = getattr(intr, "value", None)
                                if isinstance(value, dict) and value.get("reason") == "approval":
                                    events.put(
                                        {
                                            "type": "approval_request",
                                            "id": str(value.get("tool_call_id") or ""),
                                            "name": str(value.get("name") or ""),
                                            "args": value.get("args") or {},
                                        }
                                    )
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
        # 每轮结束清掉该会话较早的 checkpoint(每步都存整份状态,留着会涨到几 GB)
        storage.prune_checkpoints(session.session_id)
        agent.reset_approval_switch(switch_token)
        agent.reset_reasoning_effort(effort_token)
        agent.reset_workspace(workspace_token)
        jobs.reset_session(jobs_token)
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
    # 允许空文本:只发图片时 message 为空串
    message: str = Field(default="", max_length=20000)
    session_id: str = Field(default="", max_length=100)
    # 人工审批开关(可空):新会话第一条消息时一起带上,决定本会话是否弹审批
    approval_required: bool | None = None
    # 思考强度(可空):none/low/high/max,同样可在会话上单独切换
    reasoning_effort: str | None = None
    # 随消息一起发的图片:data URL 列表(data:image/png;base64,...)
    # 数量/格式/大小由 validate_images 校验并返回可读的错误事件(不用 pydantic 的
    # max_length,那样会变成 422 JSON 而不是流式的 error 事件)
    images: list[str] = Field(default_factory=list)
    # 工作区目录(可空):空串 = 默认工作区,不给 = 沿用会话当前值
    workspace: str | None = None


class SessionRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)


class CompactRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    focus: str = Field(default="", max_length=2000)  # 压缩重点提示(可空)


class ApproveRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    decision: str = Field(default="reject", max_length=20)  # approve / reject
    tool_call_id: str = Field(default="", max_length=200)  # 可选:防止批错对象


class ApprovalModeRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    enabled: bool = False  # True = 执行 bash/write/edit 前需要人工审批


class ReasoningEffortRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    effort: str = Field(default="high", max_length=10)  # none / low / high / max


class WorkspaceRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    workspace: str = Field(default="", max_length=4096)  # 空串 = 默认工作区


class JobStartRequest(BaseModel):
    session_id: str = Field(default="", max_length=100)
    cmd: str = Field(min_length=1, max_length=4000)
    name: str = Field(default="", max_length=100)


class ApiKeyRequest(BaseModel):
    api_key: str = Field(min_length=1, max_length=400)


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "model": agent.MODEL,
        "cwd": agent.DEFAULT_CWD,
        # 网页端配置面板保存的 key 优先,其次环境变量 DEEPSEEK_API_KEY
        "has_api_key": bool(config.effective_api_key()),
        "api_key_source": config.api_key_source(),
    }


def config_view() -> dict:
    """配置概览:key 是否就绪、来自哪里、脱敏后的样子(绝不返回明文)"""
    key = config.effective_api_key()
    return {
        "model": agent.MODEL,
        "api_base": config.api_base(),
        "api_key_set": bool(key),
        "api_key_source": config.api_key_source(),  # saved / env / none
        "api_key_hint": config.mask_api_key(key),
        "env_key_set": bool(config.env_api_key()),
        "env_key_hint": config.mask_api_key(config.env_api_key()),
        "saved_key_set": bool(config.saved_api_key()),
        "saved_key_hint": config.mask_api_key(config.saved_api_key()),
        "config_path": config.CONFIG_PATH,
    }


@app.get("/api/config")
def get_config():
    """读取当前配置(API Key 是否就绪 / 来源 / 脱敏提示)"""
    return config_view()


@app.post("/api/config/api-key")
def set_api_key(req: ApiKeyRequest):
    """保存用户输入的 API Key:先调 DeepSeek /models 校验,无效则拒绝保存。

    校验时网络不通(无法判断)则照样保存,但返回 warning 提示用户。
    """
    key = req.api_key.strip()
    if not key:
        return {"ok": False, "error": "API Key 不能为空"}
    verdict, message = config.verify_api_key(key)
    if verdict is False:
        return {"ok": False, "error": message}
    config.set_api_key(key)
    return {
        "ok": True,
        "config": config_view(),
        "warning": "" if verdict else message,
    }


@app.delete("/api/config/api-key")
def delete_api_key():
    """清除网页端保存的 API Key(环境变量里的仍然生效)"""
    config.clear_api_key()
    return {"ok": True, "config": config_view()}


@app.post("/api/config/detect")
def detect_env_key():
    """检测环境变量 DEEPSEEK_API_KEY(返回是否检测到、脱敏提示、当前生效来源)"""
    env_key = config.env_api_key()
    return {
        "ok": True,
        "detected": bool(env_key),
        "hint": config.mask_api_key(env_key),
        "env_key_name": config.ENV_KEY,
        "config": config_view(),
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
    approval = pending_approval(session_id)
    return {
        **meta,
        "can_resume": can_resume,
        "approval_required": bool(meta["approval_required"]),
        # 实际工作区:库里存的为空时回落到默认工作区
        "workspace": str(meta.get("workspace") or "") or agent.DEFAULT_CWD,
        "pending_approval": approval,
        "turns": messages_to_turns(
            messages,
            mark_running=running,
            mark_paused=paused,
            awaiting_id=(approval or {}).get("id", ""),
        ),
        "context": load_context(session_id),
        "summary": str(snapshot_summary(session_id)),
        "compaction": snapshot_compaction(session_id),
    }


def stop_session_jobs(session_id: str) -> None:
    """会话被删除时,把它名下的后台任务一起停掉并移除(不然会留下孤儿进程)。"""
    if not session_id:
        return
    for job in jobs.JOBS.list(session_id):
        try:
            jobs.JOBS.remove(job.id)
        except Exception:
            pass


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
    existed = _delete_session_safely(session_id)
    stop_session_jobs(session_id)
    return {"ok": True, "existed": existed}


@app.post("/api/reset")
def reset(req: SessionRequest):
    """等价于删除会话(旧前端按钮仍走这个接口)"""
    session_id = req.session_id.strip()
    _delete_session_safely(session_id)
    stop_session_jobs(session_id)
    return {"ok": True}


@app.post("/api/stop")
def stop(req: SessionRequest):
    """停止当前运行:置位 stop_event,工具会尽快中止并由 worker 收尾"""
    with SESSIONS_LOCK:
        session = SESSIONS.get(req.session_id.strip())
    if session:
        session.stop_event.set()
    return {"ok": True}


def _stream_response(
    session_id: str, events: queue.Queue, workspace: str | None = None
) -> StreamingResponse:
    def stream():
        meta = {
            "type": "meta",
            "session_id": session_id,
            "model": agent.MODEL,
            # 该会话实际使用的工作区(空值回落默认工作区)
            "cwd": workspace if workspace is not None else session_workspace(session_id),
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
    approval: str | None = None,
    images: list[str] | None = None,
) -> None:
    """在已持有 session.lock 的前提下启动 worker;启动失败会释放锁。"""
    session.stop_event.clear()
    storage.touch_session(
        session.session_id, message=message, status=storage.STATUS_RUNNING
    )
    thread = threading.Thread(
        target=agent_worker,
        args=(session, events, user_message, compact_request, approval, images),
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
    images = [url for url in req.images if url]
    if not message and not images:
        return _error_stream("消息不能为空")
    image_error = validate_images(images)
    if image_error:
        return _error_stream(image_error)
    # 工作区:前端选好的目录随消息一起带上来;校验放在拿锁之前,失败直接返回
    workspace = session.workspace
    if req.workspace is not None:
        workspace, workspace_error = agent.resolve_workspace(req.workspace)
        if workspace_error:
            return _error_stream(workspace_error)

    if not session.lock.acquire(blocking=False):
        return _conflict_response()
    events: queue.Queue = queue.Queue()
    try:
        # 人工审批开关:请求里带了就以它为准(前端开关的状态),没有就沿用会话当前值
        if req.approval_required is not None:
            session.approval_switch.enabled = bool(req.approval_required)
        # 思考强度:同上
        if req.reasoning_effort:
            session.reasoning_effort = (
                req.reasoning_effort
                if req.reasoning_effort in agent.REASONING_EFFORTS
                else storage.DEFAULT_REASONING_EFFORT
            )
        # 工作区:同上(空串 = 用默认工作区)
        session.workspace = workspace
        # 落库:不存在则新建(标题取首条消息),存在则刷新 updated_at
        _spawn_worker_locked(
            session, events, message, message=message, images=images or None
        )
        # 新会话的默认值在建库时写入,这里把最终状态同步到库里(新建/更新都生效)
        storage.set_approval_required(session_id, session.approval_switch.enabled)
        storage.set_reasoning_effort(session_id, session.reasoning_effort)
        storage.set_workspace(session_id, session.workspace)
    except Exception as err:
        if session.lock.locked():
            session.lock.release()
        return _error_stream(f"{type(err).__name__}: {err}")
    # meta 事件里带上该会话实际使用的工作区
    return _stream_response(session_id, events, session.workspace or agent.DEFAULT_CWD)


@app.post("/api/workspace")
def workspace(req: WorkspaceRequest):
    """切换会话的工作区:下一轮生效,持久化到 sessions 表。

    空串表示回到默认工作区(进程启动目录);目录不存在/不是目录时报错。
    """
    session_id = req.session_id.strip()
    if not session_id or storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    resolved, error = agent.resolve_workspace(req.workspace)
    if error:
        return {"ok": False, "error": error}
    session_id, session = get_session(session_id)
    session.workspace = resolved
    storage.set_workspace(session_id, resolved)
    return {
        "ok": True,
        "session_id": session_id,
        "workspace": resolved or agent.DEFAULT_CWD,
        "is_default": not resolved,
    }


@app.get("/api/fs/dirs")
def fs_dirs(path: str = ""):
    """目录浏览:列出某个目录下的子目录(给前端的「选择工作区」用)。

    不给 path 时列默认工作区;返回 path/parent/dirs,前端据此逐级点进去。
    """
    raw = path.strip() or agent.DEFAULT_CWD
    resolved, error = agent.resolve_workspace(raw)
    if error:
        return {"ok": False, "error": error}
    try:
        entries = sorted(
            (entry for entry in Path(resolved).iterdir() if entry.is_dir()),
            key=lambda entry: entry.name.lower(),
        )
        dirs = [
            {"name": entry.name, "path": str(entry)}
            for entry in entries
            if entry.name not in agent.IGNORE_DIRS
            and not entry.name.startswith(".")
        ]
    except OSError as err:
        return {"ok": False, "error": f"读取目录失败: {err}"}
    parent = str(Path(resolved).parent)
    return {
        "ok": True,
        "path": resolved,
        "parent": "" if parent == resolved else parent,
        "dirs": dirs,
    }


@app.post("/api/reasoning-effort")
def reasoning_effort(req: ReasoningEffortRequest):
    """会话级思考强度:立即生效(下一轮就用新值),持久化到 sessions 表。"""
    session_id = req.session_id.strip()
    if not session_id or storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    if req.effort not in agent.REASONING_EFFORTS:
        return {"ok": False, "error": f"不支持的思考强度: {req.effort}"}
    session_id, session = get_session(session_id)
    session.reasoning_effort = req.effort
    storage.set_reasoning_effort(session_id, req.effort)
    return {"ok": True, "session_id": session_id, "reasoning_effort": req.effort}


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


# 后台任务(服务)管理:抽屉里的列表 / 日志 / 停止 / 重启。
# job 本身由 jobs.JobManager 维护(进程级单例,agent 的 job_* 工具与这里共用)。
@app.get("/api/jobs")
def jobs_list(session_id: str = ""):
    """列出后台任务;给 session_id 时只列该会话的(否则列全部)"""
    items = jobs.JOBS.list(session_id.strip())
    return {"jobs": [job.to_dict() for job in items]}


@app.post("/api/jobs")
def jobs_start(req: JobStartRequest):
    """手动启动一个后台任务(与 Agent 的 job_start 工具等价)"""
    session_id = req.session_id.strip()
    if session_id and storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    cwd = session_workspace(session_id) if session_id else agent.DEFAULT_CWD
    job, error = jobs.JOBS.start(
        req.cmd, cwd=cwd, session_id=session_id, name=req.name
    )
    if job is None:
        return {"ok": False, "error": error or "启动失败"}
    return {"ok": True, "job": job.to_dict()}


@app.post("/api/jobs/{job_id}/stop")
def jobs_stop(job_id: str):
    job, error = jobs.JOBS.stop(job_id)
    if job is None:
        return {"ok": False, "error": error or "job 不存在"}
    return {"ok": True, "job": job.to_dict()}


@app.post("/api/jobs/{job_id}/restart")
def jobs_restart(job_id: str):
    job, error = jobs.JOBS.restart(job_id)
    if job is None:
        return {"ok": False, "error": error or "job 不存在"}
    return {"ok": True, "job": job.to_dict()}


@app.get("/api/jobs/{job_id}/logs")
def jobs_logs(job_id: str, lines: int = 200):
    """读取某个 job 最近的输出(抽屉展开日志时轮询这个)"""
    job = jobs.JOBS.get(job_id)
    if job is None:
        return {"ok": False, "error": "job 不存在"}
    return {
        "ok": True,
        "job": job.to_dict(),
        "logs": jobs.JOBS.logs(job_id, max(1, min(2000, lines))),
    }


@app.delete("/api/jobs/{job_id}")
def jobs_remove(job_id: str):
    """从列表里移除(还在跑的会先停掉)"""
    return {"ok": jobs.JOBS.remove(job_id)}


@app.post("/api/approval-mode")
def approval_mode(req: ApprovalModeRequest):
    """会话级人工审批开关:开启后 bash/write/edit/job_start 执行前需弹窗批准。

    立即生效(本轮也生效):开关对象被正在运行的 worker 共享,翻转后下一个
    工具调用就走新策略。持久化到 sessions 表,重开会话/重启服务后保持。
    """
    session_id = req.session_id.strip()
    if not session_id or storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    session_id, session = get_session(session_id)
    if not req.enabled and pending_approval(session_id) is not None:
        # 已经有挂起的待审批:闸门必须保持开启,否则那个 interrupt 的 resume 值
        # 没地方消费(用户点「拒绝」会被悄悄丢弃) —— 先处理完再关
        return {"ok": False, "error": "有工具调用等待人工审批，请先批准或拒绝"}
    session.approval_switch.enabled = bool(req.enabled)
    storage.set_approval_required(session_id, bool(req.enabled))
    return {
        "ok": True,
        "session_id": session_id,
        "approval_required": bool(session.approval_switch.enabled),
    }


@app.post("/api/approve")
def approve(req: ApproveRequest):
    """人工审批:批准或拒绝 bash/write/edit 的工具调用,批准后继续运行"""
    session_id = req.session_id.strip()
    if not session_id or not storage.has_thread(session_id):
        return _error_stream("会话不存在")
    session_id, session = get_session(session_id)

    if not session.lock.acquire(blocking=False):
        return _conflict_response()
    try:
        pending = pending_approval(session_id)
        if pending is None:
            session.lock.release()
            return _error_stream("没有待审批的工具调用")
        if req.tool_call_id and pending["id"] != req.tool_call_id:
            # 前端点的是旧的弹窗(会话已被别的窗口处理过),不要误批当前这一个
            session.lock.release()
            return _error_stream("待审批的工具调用已变化,请刷新会话后重试")
        events: queue.Queue = queue.Queue()
        decision = "approve" if req.decision == "approve" else "reject"
        _spawn_worker_locked(session, events, None, approval=decision)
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

    # 站点图标由 vite 从 frontend/public 复制到 dist 根目录;只挂了 /assets,
    # 这里单独把它暴露出来,否则生产模式下 /favicon.svg 会 404
    @app.get("/favicon.svg")
    def favicon():
        path = os.path.join(DIST_DIR, "favicon.svg")
        if not os.path.exists(path):
            return JSONResponse(status_code=404, content={"error": "favicon not found"})
        return FileResponse(path, media_type="image/svg+xml")

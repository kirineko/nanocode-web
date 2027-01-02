"""worker:在后台线程里跑 LangGraph agent,把图的流式事件翻译成前端协议事件。

  emit_* 把 updates / messages 两种流翻成 NDJSON 事件;run_stream 跑一遍图;
  agent_worker 是线程入口(设置 ContextVar、兜异常、收尾释放会话锁)。
"""

import logging
import queue
import threading
import time
import uuid
from contextvars import Context
from typing import Any, cast

from langchain.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphRecursionError
from langgraph.graph import START
from langgraph.types import Command

from graphcode import config, storage
from graphcode.agent import agent as agent_graph, naming
from graphcode.agent.budget import can_continue, new_budget
from graphcode.agent.codemode import interrupted_receipt
from graphcode.agent.graph import RECURSION_LIMIT
from graphcode.agent.history import pending_tool_call
from graphcode.api.runtime import SESSIONS, SESSIONS_LOCK, SHUTDOWN, EventQueue, Session, config_for, publish_queue
from graphcode.api.snapshot import (
    approval_payload,
    context_brief,
    has_pending_work,
    load_context,
    load_messages,
    pending_approval,
    pending_budget_limit,
    task_progress,
)
from graphcode.common.capture import ImageCapture
from graphcode.common.mentions import mention_attachments, with_mentions
from graphcode.common.notices import subscribe, unsubscribe
from graphcode.common.runtime import (
    image_capture,
    set_abandon_box,
    set_approval_switch,
    set_code_mode,
    set_event_queue,
    set_forced_approval,
    set_image_capture,
    set_loaded_tool_groups,
    set_provider,
    set_reasoning_effort,
    set_session_id,
    set_skill_tools,
    set_stop_event,
    set_workspace,
    start_log_run,
    workspace,
)
from graphcode.common.skills import expand_command, strip_command
from graphcode.common.text import image_urls, message_text, user_content
from graphcode.settings import AUTO_TITLE_JOIN_TIMEOUT, CANCELLED_TOOL_RESULT

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------- 事件翻译
def emit_compaction(events: queue.Queue, update: dict) -> None:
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


def emit_context(events: queue.Queue, session_id: str) -> None:
    """刷新上下文占用(模型 usage 是最准的锚点)+ 本会话累计用量(缓存命中率)

    每次 llm_call / compact_node 之后都会发一次,所以前端的命中率是实时更新的。
    """
    events.put(
        {
            "type": "context",
            "context": context_brief(load_context(session_id)),
            "usage": storage.usage.get(session_id),
        }
    )


def emit_tool_starts(
    events: queue.Queue, messages: list[Any], announced_ai_ids: set[str | None]
) -> None:
    """LLM 决定调用工具时,先广播 tool_start(参数已完整)。

    跳过 `announced_ai_ids` 里的消息(本次运行已经广播过的 + 运行开始时 checkpoint 里已有的),
    并把这次广播的消息记进去。为什么必须记:
    - 重放的历史消息(resume 会重放已完成节点)不该再发一遍;
    - `llm_call` 的 update 里**不只是**新回复 —— 旧工具参数截短 / 工具结果替身会把被改过的
      **旧消息**一起写回状态(同 id 原位替换)。那些旧消息的 tool_start 早就发过了,再发一遍
      会把前端那张已经跑完的卡片重新标成 running(并且永远等不到 tool_end),折叠块标题就
      一直显示那个旧工具(实测:标题卡在「工具调用中 write」而预览行全是 bash)。
    """
    for msg in messages:
        if not isinstance(msg, AIMessage):
            continue
        msg_id = getattr(msg, "id", None)
        if msg_id in announced_ai_ids:
            continue
        if msg_id:
            announced_ai_ids.add(msg_id)
        for call in msg.tool_calls:
            events.put(
                {
                    "type": "tool_start",
                    "id": call["id"],
                    "name": call["name"],
                    "args": call["args"],
                }
            )


def emit_tool_ends(events: queue.Queue, messages: list[Any]) -> None:
    """工具结果广播给前端(tool_end);步数用尽时把说明文字也回显"""
    for msg in messages:
        if isinstance(msg, ToolMessage):
            result = str(msg.content)
            event = {
                "type": "tool_end",
                "id": msg.tool_call_id,
                "result": result,
                "cancelled": result == CANCELLED_TOOL_RESULT,
            }
            if isinstance(msg.artifact, dict) and msg.artifact.get("calls"):
                event["calls"] = msg.artifact["calls"]
            events.put(event)
        elif isinstance(msg, AIMessage):
            text = message_text(msg.content)
            if text:
                events.put({"type": "token", "content": text})


def emit_chunk(events: queue.Queue, msg: Any, replay_ai_ids: set[str | None]) -> None:
    """llm_call 节点的流式增量:正文 → token,思维链 → reasoning"""
    if getattr(msg, "id", None) in replay_ai_ids:
        return
    text = message_text(msg.content)
    if text:
        events.put({"type": "token", "content": text})
    reasoning = (getattr(msg, "additional_kwargs", None) or {}).get("reasoning_content")
    if reasoning:
        events.put({"type": "reasoning", "content": reasoning})


def emit_interrupt(events: queue.Queue, update: Any) -> str | None:
    """翻译挂起类型;预算暂停不是错误,也不是等待审批的工具弹窗。

    budget_limit 不在这里发:要等 worker 收尾时在队列锁内确认不会自动续跑,
    否则界面会先弹出人工确认又自己消失。
    """
    interrupted_reason: str | None = None
    for intr in update or ():
        value = getattr(intr, "value", None)
        if not isinstance(value, dict):
            interrupted_reason = interrupted_reason or "stopped"
            continue
        reason = str(value.get("reason") or "stopped")
        if reason == "approval":
            events.put({"type": "approval_request", **approval_payload(value)})
        interrupted_reason = reason
    return interrupted_reason


# ---------------------------------------------------------------- 界面历史流水
def log_messages(session_id: str, messages: list[Any]) -> None:
    """把新产出的消息追加进界面历史流水(messages 表)。

    和 checkpoint 的区别:压缩上下文会把 checkpoint 里的旧消息换成摘要,而这里只追加、
    永不删除,所以「聊久了往前翻还能看到」。写失败不该打断这一轮对话,直接忽略。
    """
    try:
        storage.history.append(session_id, messages)
    except Exception:
        # 写失败不该打断对话,但用户「翻不到刚才那轮」时这条日志解释了原因
        logger.warning("写界面历史流水失败", exc_info=True)


def publish_images(events: queue.Queue, session: Session, capture: ImageCapture | None) -> None:
    """把新产生的图片记进流水并推给前端。只是展示功能,出错不能打断对话。"""
    if capture is None or session.deleted:
        return
    try:
        images, skipped = capture.collect()
        if not images and not skipped:
            return
        record = {"images": images, "skipped": skipped}
        storage.history.append_records(
            session.session_id,
            [{"kind": storage.history.IMAGES, "id": uuid.uuid4().hex, **record}],
        )
        events.put({"type": "images", **record})
    except Exception:
        logger.warning("发布图片失败", exc_info=True)


def observe_results(capture: ImageCapture | None, messages: list[Any]) -> None:
    """工具输出和脚本内调用摘要里常带图片路径(「已保存到 /tmp/x.png」)。"""
    if capture is None:
        return
    for msg in messages:
        if isinstance(msg, ToolMessage):
            calls = msg.artifact.get("calls") if isinstance(msg.artifact, dict) else None
            capture.note(msg.name or "", [str(msg.content), calls or []])


def abandoned_script(session_id: str) -> list[ToolMessage]:
    """脚本停在半路时用户发了新消息:补一条回执,说清哪些写入和命令已经生效。

    不补的话 ensure_tool_results 只会填「被中断」,模型可能把已经执行过的命令再跑一遍。
    """
    from graphcode.api.snapshot import state_values

    values = state_values(session_id)
    script = values.get("pending_script")
    call = pending_tool_call(list(values.get("messages", [])))
    if not script or call is None or call.get("id") != script["id"]:
        return []
    return [interrupted_receipt(script)]


# ---------------------------------------------------------------- 跑一遍图
def run_stream(
    session: Session,
    events: queue.Queue,
    user_message: str | None,
    compact_request: dict | None,
    resume_value: str | None,
    images: list[str] | None,
    max_segments: int = 1,
) -> str | None:
    """跑一遍图并把事件翻译进队列;返回挂起原因。"""
    from graphcode.agent.tool_selection import select_tool_groups

    if user_message is None:
        # 恢复和队列续跑沿用 checkpoint 的工具组,新消息等技能展开后再选择一次。
        from graphcode.api.snapshot import state_values

        set_loaded_tool_groups(state_values(session.session_id).get("tool_groups"))
    # 恢复时重放已完成节点会再次产出旧 AI 消息的 token/tool_start,
    # 这些内容前端已经从 checkpoint 历史里拿到了,按消息 id 跳过避免重复。
    replay_ai_ids = {
        msg.id
        for msg in load_messages(session.session_id)
        if isinstance(msg, AIMessage) and getattr(msg, "id", None)
    }
    # tool_start 的「已经广播过」集合:从 checkpoint 里已有的 AI 消息打底(重放的不发),
    # 之后每广播一条就加进去 —— llm_call 的 update 会带回被改过的旧消息,见 emit_tool_starts
    announced_ai_ids: set[str | None] = set(replay_ai_ids)
    input_state: Any = None
    if resume_value is not None:
        # 同一个 Command 承载审批(approve/reject)、插队(interrupt)、停止/预算恢复
        # (continue/stop)。预算暂停必须传 continue 重置计数;传 None 会再次立刻暂停。
        input_state = Command(resume=resume_value)
    elif compact_request is not None:
        input_state = {"compact_request": compact_request}
    elif user_message is not None:
        # 用户消息可能带图片(content 是 content-block 数组);自己给 id,流水按它去重
        #
        # `/skill-name …` 开头的消息:把那份 SKILL.md 的正文展开进**给模型的内容**(见
        # common/skills.py: expand_command)。**界面流水里记的仍是用户打的那行字** ——
        # 否则历史回放一屏都是技能正文。两条消息共用同一个 id,按 id 去重不会多出一条。
        message_id = uuid.uuid4().hex
        expanded, skill = expand_command(user_message, session.workspace or None)
        # 显式命令才激活可选工具组;普通「读一下 SKILL.md」不会突然增加工具 schema。
        set_skill_tools(tuple(skill.tools) if skill is not None else ())
        groups = select_tool_groups(user_message)
        set_loaded_tool_groups(groups)
        content = expanded if skill is not None else user_message
        # `@路径` 只从用户打的字里找,技能正文里的 `@README.md` 之类不算他点名的
        attachments = mention_attachments(user_message, session.workspace or None)
        if attachments:
            content = f"{content}\n\n{attachments}"
        receipts = abandoned_script(session.session_id)
        log_messages(session.session_id, receipts)
        emit_tool_ends(events, receipts)
        input_state = {
            "llm_calls": 0,
            "task_budget": new_budget(max_segments),
            "messages": [
                *receipts,
                HumanMessage(content=user_content(content, images), id=message_id),
            ],
            # 新用户任务是新的工具选择边界;恢复/压缩不写此字段,沿用 checkpoint。
            "tool_groups": list(groups),
            "pending_script": None,
        }
        log_messages(
            session.session_id,
            [HumanMessage(content=user_content(user_message, images), id=message_id)],
        )

    if user_message is not None and max_segments > 1:
        events.put({"type": "task_progress", "progress": task_progress(input_state)})
    capture = image_capture()
    interrupted_reason: str | None = None
    compacting_notified = False
    stream = agent_graph.stream(
        input_state, stream_mode=["messages", "updates"], config=config_for(session.session_id)
    )
    try:
        for mode, payload in stream:
            if mode == "messages":
                # ty 对 LangGraph 多模式 stream 的联合类型识别不全,手动收窄
                msg, metadata = cast("tuple[Any, dict]", payload)
                node = metadata.get("langgraph_node")
                if node == "llm_call":
                    emit_chunk(events, msg, replay_ai_ids)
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
            else:
                for node_name, update in cast("dict[str, Any]", payload).items():
                    if node_name == "__interrupt__":
                        interrupted_reason = emit_interrupt(events, update)
                        continue
                    if node_name.startswith("__") or not isinstance(update, dict):
                        continue
                    progress = task_progress(update)
                    if progress:
                        events.put({
                            "type": "segment_continue" if node_name == "limit_node" else "task_progress",
                            "progress": progress,
                        })
                    new_messages = update.get("messages", [])
                    if node_name == "llm_call":
                        if capture is not None:
                            # 改写过的旧消息也在这批里,只认本轮新发起的调用
                            for msg in new_messages:
                                if isinstance(msg, AIMessage) and msg.id not in announced_ai_ids:
                                    capture.note_calls(msg.tool_calls)
                        emit_tool_starts(events, new_messages, announced_ai_ids)
                        log_messages(session.session_id, new_messages)
                        emit_context(events, session.session_id)
                    elif node_name == "compact_node":
                        # 压缩只改模型上下文(把旧消息换成摘要),不改界面历史流水
                        emit_compaction(events, update)
                        emit_context(events, session.session_id)
                    elif node_name in ("tool_node", "code_node", "analysis_node", "limit_node"):
                        log_messages(session.session_id, new_messages)
                        emit_tool_ends(events, new_messages)
                        if new_messages:
                            observe_results(capture, new_messages)
                            publish_images(events, session, capture)
    finally:
        close = getattr(stream, "close", None)
        if close:
            close()
        # 超时、停止、审批挂起或出错的工具没有结果消息,已经写出的图在这里补收。
        publish_images(events, session, capture)
    return interrupted_reason


# ---------------------------------------------------------------- 自动命名标题
def start_title_task(session: Session, events: queue.Queue, user_message: str | None):
    """第一轮对话开始时,另起线程让模型给会话起个短标题(和本轮生成并行)。

    只在「刚建的会话」上做:建会话时 `touch_session` 已经把标题设成首条消息的截断版,
    所以这里判断 `title == derive_title(user_message)` —— 用户手动改过名、模型已经
    命过名、或者这根本不是首轮(比如恢复运行 user_message=None),都不动。

    为什么用线程而不是在这一轮里同步调:命名要发一次模型请求(实测 0.4~0.9s),
    同步做会给首屏回答凭空加近一秒延迟;并行跑的话答案还没吐完标题就已经回来了。
    返回线程(没触发就 None),收尾时 join 一下即可。
    """
    message = (user_message or "").strip()
    if not session.auto_title or not message:
        return None
    # `/skill-name 帮我…` 这种:标题取用户真正说的那句(跟 routes_chat 里 touch_session
    # 写入的截断版保持一致,否则下面那行「标题还是截断版吗」的判断永远不成立)
    message = strip_command(message)
    meta = storage.get_session(session.session_id)
    if meta is None:
        return None
    derived = storage.derive_title(message)
    if not derived or meta.get("title") != derived:
        return None  # 标题已经不是「首条消息截断版」了:不是第一轮 / 用户改过名

    def work() -> None:
        # 另起的线程不继承 ContextVar:得自己把 provider 绑到会话那家(否则命名的
        # aux_model 会打到全局默认那家)
        with config.bound_provider(session.provider):
            try:
                title = naming.generate_title(message)
            except Exception:
                # 命名只是锦上添花:失败就保留截断标题,不打扰用户;日志里留一条供排查
                logger.debug("自动命名会话失败", exc_info=True)
                return
            if not title:
                return
            # 这段时间里会话可能被删了、或标题被改过:只在还等于截断版时才覆盖
            cur = storage.get_session(session.session_id)
            if cur is None or cur.get("title") != derived:
                return
            storage.set_title(session.session_id, title)
            # 立刻推给前端:侧栏在新会话的答案还没吐完时就换成新标题了
            events.put({"type": "title", "session_id": session.session_id, "title": title})

    thread = threading.Thread(target=work, name="auto-title", daemon=True)
    thread.start()
    return thread


# ---------------------------------------------------------------- 线程入口
def _run_round(
    session: Session,
    events: EventQueue,
    user_message: str | None,
    compact_request: dict | None,
    resume_value: str | None,
    images: list[str] | None,
    max_segments: int = 1,
) -> str | None:
    """每轮在独立 Context 中执行,异常退出也不会把工具组、审批或停止信号带到下一轮。"""
    set_session_id(session.session_id)
    # 一次图执行一个 run id:这一轮里模型调用/工具/压缩/审批的日志靠它串起来(见 logging_setup)
    start_log_run()
    started = time.monotonic()
    kind = "恢复" if resume_value is not None else ("压缩" if compact_request is not None else "新消息")
    logger.info("本轮开始(%s%s)", kind, f", resume={resume_value}" if resume_value else "")
    set_event_queue(events)
    set_stop_event(session.stop_signal.event)
    set_approval_switch(session.approval_switch)
    # 只强制重放挂起的那一次审批,用户关闭开关也不能让拒绝决定失效。
    set_forced_approval(pending_approval(session.session_id))
    set_abandon_box([True] if resume_value == "interrupt" else None)
    set_reasoning_effort(session.reasoning_effort)
    set_workspace(session.workspace)
    set_provider(session.provider)
    set_code_mode(session.code_mode)
    if compact_request is None:
        if user_message is not None or session.capture is None:
            session.capture = ImageCapture(session.session_id, workspace())
        else:
            session.capture.resume()
        set_image_capture(session.capture)
    interrupted_reason = None
    # 第一轮就顺带起个线程让模型命名会话(和本轮生成并行,不占首屏时间)。
    # 命名失败不应阻止正常对话。
    title_thread = None
    try:
        title_thread = start_title_task(session, events, user_message)
    except Exception:
        logger.debug("启动自动命名线程失败", exc_info=True)
    try:
        interrupted_reason = run_stream(
            session, events, user_message, compact_request, resume_value, images, max_segments
        )
    except GraphRecursionError:
        # 正常不会走到:阶段预算在 limit_node 暂停,recursion_limit 只防路由死循环
        logger.error("图步数超出 recursion_limit=%d", RECURSION_LIMIT)
        events.put(
            {
                "type": "error",
                "content": (
                    f"执行步数超出上限(recursion_limit={RECURSION_LIMIT})。"
                    "把任务拆小后重试,或调大 settings.MAX_LLM_CALLS。"
                ),
            }
        )
    except Exception as err:
        # 前端只看到一行错误文案;日志保留异常类型和调用位置
        logger.exception("本轮执行出错")
        events.put({"type": "error", "content": f"{type(err).__name__}: {err}"})
    finally:
        # 命名线程通常在答案还没吐完时就结束了;这里等一会儿,让 title 事件排在 done 前,
        # 也让「流结束后前端刷新会话列表」能拿到新标题(超时就先收尾,标题下次刷新再出现)
        if title_thread is not None:
            title_thread.join(timeout=AUTO_TITLE_JOIN_TIMEOUT)
        logger.info(
            "本轮结束(%s): %.1fs%s",
            kind,
            time.monotonic() - started,
            f", 挂起={interrupted_reason}" if interrupted_reason else "",
        )
        try:
            storage.prune_checkpoints(session.session_id)
        except Exception:
            # 清理只是省空间,失败不影响对话
            logger.debug("清理旧 checkpoint 失败", exc_info=True)
    return interrupted_reason


def agent_worker(
    session: Session,
    events: EventQueue,
    user_message: str | None,
    compact_request: dict | None = None,
    resume_value: str | None = None,
    images: list[str] | None = None,
    max_segments: int = 1,
) -> None:
    """整条流共用一个 worker 和会话锁,避免续跑线程和新请求抢同一个 checkpoint。"""
    subscription = None
    reason = None
    stopped = False
    pending = None
    # 这一层也在 worker 线程里跑,自己设一次会话 id:下面 except / 收尾的日志才对得上会话
    set_session_id(session.session_id)
    logger.info(
        "worker 启动: 审批=%s 思考=%s 工作区=%s 模型服务=%s code_mode=%s",
        "开" if session.approval_switch.enabled else "关",
        session.reasoning_effort,
        session.workspace or "(默认)",
        session.provider or "(默认)",
        "开" if session.code_mode else "关",
    )
    # 只有人工续期需要处理暂停期间攒下的消息;"auto" 和审批续跑不算重新授权。
    reauthorizing = resume_value is not None and (resume_value == "continue" or resume_value.startswith("extend:"))
    try:
        subscription = subscribe(session.session_id, events.put)
        while True:
            try:
                if reauthorizing:
                    reauthorizing = False
                    take_queued_on_resume(session, events)
                if session.handing_off:
                    # 迟到的插队可能碰上自然结束的图。只有实际挂起时才有 interrupt 可恢复。
                    resume_value = enqueue_queued(session, events, reason)
                    user_message = compact_request = images = None
                reason = Context().run(
                    _run_round, session, events, user_message, compact_request, resume_value, images, max_segments
                )
                # 在会话锁内读取唯一的持久化中断,读库失败也走 worker 的错误收尾。
                limit = pending_budget_limit(session.session_id) if reason == "budget_limit" and not session.deleted else None
            except Exception as err:
                logger.exception("worker 出错")
                events.put({"type": "error", "content": f"{type(err).__name__}: {err}"})
                with session.queued_lock:
                    session.queued = [*session.handing_off, *session.queued]
                    session.handing_off = []
                publish_queue(session)
                break
            with session.queued_lock:
                stopped = session.stop_signal.clear()
                if limit and not session.deleted:
                    # 浏览器断流只关闭事件投递。停止决定和用户还没看过的等待消息优先于自动续期。
                    unseen = any(not item.get("acknowledged") for item in session.queued)
                    if not stopped and not unseen and not SHUTDOWN.is_set() and can_continue(limit.get("task_budget")):
                        user_message = compact_request = images = None
                        resume_value = "auto"
                        continue
                    events.put({"type": "budget_limit", "calls": limit["calls"], "budget": limit["budget"]})
                # 等审批时普通排队不能替用户作决定。只有显式插队才作废挂起的调用。
                wait_approval = reason == "approval" and not any(
                    item["mode"] == "interrupt" for item in session.queued
                )
                if (
                    stopped or wait_approval or reason == "budget_limit"
                    or events.abandoned or session.deleted or not session.queued
                ):
                    # 和 chat 的尝试拿锁/入队互斥,避免消息排到已结束的流里。
                    pending = finish_session(session)
                    break
                session.handing_off, session.queued = session.queued, []
    finally:
        if subscription is not None:
            unsubscribe(session.session_id, subscription)
        if pending is None:
            with session.queued_lock:
                pending = finish_session(session)
        if stopped or reason:
            events.put({"type": "stopped", "resumable": pending})
        events.put({"type": "done"})
        events.put(None)


def take_queued_on_resume(session: Session, events: EventQueue) -> None:
    """预算暂停后用户选择继续时,处理暂停期间仍在队列里的消息。

    「优先处理」的消息(连同整批,保持 FIFO)并入当前任务,沿用预算且不取消挂起的工具;
    只有「稍后处理」时继续排队,但标记为用户已看过,否则它会让刚追加的段数在下一个段末就暂停。
    """
    if pending_budget_limit(session.session_id) is None:
        return
    with session.queued_lock:
        if not any(item["mode"] == "interrupt" for item in session.queued):
            for item in session.queued:
                item["acknowledged"] = True
            return
        session.handing_off, session.queued = session.queued, []
    # 传挂起原因是为了保留挂起节点和预算;返回的插队暗号不用,续跑仍按用户的选择。
    enqueue_queued(session, events, "budget_limit")


def enqueue_queued(session: Session, events: EventQueue, reason: str | None) -> str | None:
    """先提交 checkpoint 再记流水。写失败由外层把整批放回队首,仍可撤销。"""
    queued = session.handing_off
    logger.info("排队/插队消息入队: %d 条%s", len(queued), f"(挂起原因 {reason})" if reason else "")
    # 和直接发送一样:给模型的带附件,界面流水与队列事件仍用原文。文件在交接时读,拿到的是
    # 上一轮改完之后的内容。
    messages = [HumanMessage(content=item["content"], id=item["id"]) for item in queued]
    enriched = [
        message.model_copy(update={"content": with_mentions(message.content, session.workspace)})
        for message in messages
    ]
    cfg = config_for(session.session_id)
    snapshot = agent_graph.get_state(cfg)
    existing = snapshot.values.get("user_input") or []
    # 自然结束时从图入口重新路由;挂起时保留原节点,让它补齐被取消的工具结果。
    changes: dict[str, Any] = {"user_input": [*existing, *enriched]}
    if not reason:
        # 自然结束后消费的排队消息是独立任务,不能继承上一轮的长任务授权。
        changes.update(llm_calls=0, task_budget=new_budget())
    agent_graph.update_state(cfg, changes, as_node=START if not reason else None)
    log_messages(session.session_id, messages)
    session.capture = None  # 排队消息是新的一轮
    with session.queued_lock:
        session.handing_off = []
    publish_queue(session)
    # 图片仅随正式消息传一次,避免每次队列快照都重复传输整批 data URL。
    events.put({
        "type": "queue_consumed",
        "items": [
            {"id": msg.id, "text": message_text(msg.content), "images": image_urls(msg.content)}
            for msg in messages
        ],
    })
    if not reason:
        # 首次模型调用返回前界面不能一直挂着上一个任务的进度。
        events.put({"type": "task_progress", "progress": task_progress(changes)})
    return "interrupt" if reason else None


def finish_session(session: Session) -> bool:
    """整条流结束才落库并释放锁,避免前端在批次之间误判为空闲。"""
    session.run_events = None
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
        # 状态没写回:侧栏会一直显示「运行中」,这条日志是唯一线索
        logger.warning("收尾写会话状态失败", exc_info=True)
    finally:
        if deleted:
            with SESSIONS_LOCK:
                if SESSIONS.get(session.session_id) is session:
                    SESSIONS.pop(session.session_id, None)
        # 先释放锁再发终止事件,避免前端收到 done 后立刻点恢复时撞上 409
        try:
            session.lock.release()
        except RuntimeError:
            # 锁状态异常(锁不在本 worker 手里)不能让收尾抛错:那句话会把后面的
            # `done` 一起带走,前端那条 NDJSON 流就一直挂着(只能等进程退出)。
            logger.debug("释放会话锁失败(锁不在本 worker 手里)", exc_info=True)
    return pending

"""worker:在后台线程里跑 LangGraph agent,把图的流式事件翻译成前端协议事件。

  emit_* 把 updates / messages 两种流翻成 NDJSON 事件;run_stream 跑一遍图;
  agent_worker 是线程入口(设置 ContextVar、兜异常、收尾释放会话锁)。
"""

import queue
import threading
import uuid
from typing import Any, cast

from langchain.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphRecursionError
from langgraph.types import Command

from graphcode import config, jobs, storage
from graphcode.agent import agent as agent_graph
from graphcode.agent import naming
from graphcode.agent.graph import RECURSION_LIMIT
from graphcode.api.runtime import SESSIONS, SESSIONS_LOCK, Session, config_for
from graphcode.api.snapshot import (
    approval_payload,
    context_brief,
    has_pending_work,
    load_context,
    load_messages,
    pending_approval,
)
from graphcode.common.runtime import (
    reset_approval_switch,
    reset_forced_approval,
    reset_provider,
    reset_reasoning_effort,
    reset_stop_event,
    reset_workspace,
    set_approval_switch,
    set_forced_approval,
    set_provider,
    set_reasoning_effort,
    set_stop_event,
    set_workspace,
)
from graphcode.common.skills import expand_command, strip_command
from graphcode.common.text import message_text, user_content
from graphcode.settings import AUTO_TITLE_JOIN_TIMEOUT, CANCELLED_TOOL_RESULT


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
            events.put(
                {
                    "type": "tool_end",
                    "id": msg.tool_call_id,
                    "result": result,
                    "cancelled": result == CANCELLED_TOOL_RESULT,
                }
            )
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


def emit_interrupt(events: queue.Queue, update: Any) -> bool:
    """__interrupt__ 更新:人工审批挂起时把待批准的工具调用广播给前端弹窗。"""
    for intr in update or ():
        value = getattr(intr, "value", None)
        if isinstance(value, dict) and value.get("reason") == "approval":
            events.put({"type": "approval_request", **approval_payload(value)})
    return True


# ---------------------------------------------------------------- 界面历史流水
def log_messages(session_id: str, messages: list[Any]) -> None:
    """把新产出的消息追加进界面历史流水(messages 表)。

    和 checkpoint 的区别:压缩上下文会把 checkpoint 里的旧消息换成摘要,而这里只追加、
    永不删除,所以「聊久了往前翻还能看到」。写失败不该打断这一轮对话,直接忽略。
    """
    try:
        storage.history.append(session_id, list(messages))
    except Exception:
        pass


# ---------------------------------------------------------------- 跑一遍图
def run_stream(
    session: Session,
    events: queue.Queue,
    user_message: str | None,
    compact_request: dict | None,
    approval: str | None,
    images: list[str] | None,
) -> bool:
    """跑一遍图并把事件翻译进队列;返回是否被 interrupt 打断。"""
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
    if approval is not None:
        input_state: Any = Command(resume=approval)
    elif compact_request is not None:
        input_state = {"compact_request": compact_request}
    elif user_message is not None:
        # 用户消息可能带图片(content 是 content-block 数组);自己给 id,流水按它去重
        #
        # `/skill-name …` 开头的消息:把那份 SKILL.md 的正文展开进**给模型的内容**(见
        # common/skills.py: expand_command)。**界面流水里记的仍是用户打的那行字** ——
        # 否则历史回放一屏都是技能正文。两条消息共用同一个 id,按 id 去重不会多出一条。
        message_id = uuid.uuid4().hex
        expanded, skill = expand_command(user_message)
        content = expanded if skill is not None else user_message
        input_state = {
            "messages": [
                HumanMessage(content=user_content(content, images), id=message_id)
            ]
        }
        log_messages(
            session.session_id,
            [HumanMessage(content=user_content(user_message, images), id=message_id)],
        )
    else:
        input_state = None

    interrupted = False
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
                        interrupted = emit_interrupt(events, update)
                        continue
                    if node_name.startswith("__") or not isinstance(update, dict):
                        continue
                    new_messages = update.get("messages", [])
                    if node_name == "llm_call":
                        emit_tool_starts(events, new_messages, announced_ai_ids)
                        log_messages(session.session_id, new_messages)
                        emit_context(events, session.session_id)
                    elif node_name == "compact_node":
                        # 压缩只改模型上下文(把旧消息换成摘要),不改界面历史流水
                        emit_compaction(events, update)
                        emit_context(events, session.session_id)
                    elif node_name in ("tool_node", "limit_node"):
                        log_messages(session.session_id, new_messages)
                        emit_tool_ends(events, new_messages)
    finally:
        close = getattr(stream, "close", None)
        if close:
            close()
    return interrupted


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
                return  # 命名只是锦上添花:失败就保留截断标题,不打扰用户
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
def agent_worker(
    session: Session,
    events: queue.Queue,
    user_message: str | None,
    compact_request: dict | None = None,
    approval: str | None = None,
    images: list[str] | None = None,
):
    """在后台线程运行 LangGraph agent,把流式事件推入队列。

    取消语义:stop_event 由工具执行期间轮询(bash 会杀进程组),节点观察到后返回
    cancelled 的 ToolMessage 并自然收尾;本循环不再中途 break/close stream,这样取消结果、
    完整 token 输出都会写入 checkpoint 且不会丢失。
    user_message 为 None 时是"恢复"运行;compact_request 非 None 时是主动压缩;
    approval 为 "approve"/"reject" 时是回应人工审批挂起。
    人工审批开关来自 session.approval_switch(运行中途翻转本轮即生效);若 checkpoint 里
    已有待审批的挂起,则本次运行强制开启闸门——否则那个 resume 值没有 interrupt() 去
    消费,用户的「拒绝」会被悄悄丢弃。
    """
    # 审批开关始终是会话自己那个(运行中途翻转本轮即生效)。
    # 只有「这次是来恢复一条正在等审批的挂起」时,才把**那一条**工具调用标成必须过闸门
    # (`forced_approval`):恢复时 LangGraph 要重跑整个 tool_node、闸门得再成立一次才能
    # 消费 resume 值。以前这里是「有挂起就把开关整个强制打开」——批完一次之后这条会话
    # 所有工具调用都要审批,用户明明关着开关也逃不掉。
    tokens = [
        set_stop_event(session.stop_event),
        set_approval_switch(session.approval_switch),
        set_forced_approval(pending_approval(session.session_id)),
        set_reasoning_effort(session.reasoning_effort),
        set_workspace(session.workspace),
        # 本会话绑定的模型服务:config.api_key() / model_name() / context_window() 都按它
        # (空串 = 回落到全局默认那家)
        set_provider(session.provider),
        # job_start 产生的后台任务记在这个会话名下(抽屉按会话过滤)
        jobs.set_session(session.session_id),
    ]
    interrupted = False
    # 第一轮就顺带起个线程让模型命名会话(和本轮生成并行,不占首屏时间)。
    # 这里在 try 之前,所以自己兜住异常:要是抛出去,finally 里的解锁就不会执行,
    # 这个会话会永远卡在「正在运行」。
    title_thread = None
    try:
        title_thread = start_title_task(session, events, user_message)
    except Exception:
        pass
    try:
        interrupted = run_stream(
            session, events, user_message, compact_request, approval, images
        )
    except GraphRecursionError:
        # 正常不会走到:步数由 settings.MAX_LLM_CALLS 在 limit_node 处优雅收尾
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
        events.put({"type": "error", "content": f"{type(err).__name__}: {err}"})
    finally:
        reset_stop_event(tokens[0])
        # 每轮结束清掉该会话较早的 checkpoint(每步都存整份状态,留着会涨到几 GB)
        try:
            storage.prune_checkpoints(session.session_id)
        except Exception:
            pass  # 清理只是省空间,不能因此把后面的收尾(尤其是 done 事件)一起带走
        reset_approval_switch(tokens[1])
        reset_forced_approval(tokens[2])
        reset_reasoning_effort(tokens[3])
        reset_workspace(tokens[4])
        reset_provider(tokens[5])
        jobs.reset_session(tokens[6])
        # 命名线程通常在答案还没吐完时就结束了;这里等一会儿,让 title 事件排在 done 前,
        # 也让「流结束后前端刷新会话列表」能拿到新标题(超时就先收尾,标题下次刷新再出现)
        if title_thread is not None:
            title_thread.join(timeout=AUTO_TITLE_JOIN_TIMEOUT)
        stopped = session.stop_event.is_set()
        pending = finish_session(session)
        if stopped or interrupted:
            events.put({"type": "stopped", "resumable": pending})
        events.put({"type": "done"})
        events.put(None)


# ---------------------------------------------------------------- 收尾
def finish_session(session: Session) -> bool:
    """收尾:落库会话状态并释放 session.lock。返回是否还有挂起任务(可恢复)。"""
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
        try:
            session.lock.release()
        except RuntimeError:
            # 锁状态异常(锁不在本 worker 手里)不能让收尾抛错:那句话会把后面的
            # `done` 一起带走,前端那条 NDJSON 流就一直挂着(只能等进程退出)。
            pass
    return pending

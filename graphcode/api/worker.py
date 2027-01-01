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
from graphcode.api.runtime import SESSIONS, SESSIONS_LOCK, Session, config_for, publish_queue
from graphcode.api.snapshot import (
    approval_payload,
    context_brief,
    has_pending_work,
    load_context,
    load_messages,
    pending_approval,
    pending_budget_limit,
)
from graphcode.common.runtime import (
    reset_approval_switch,
    reset_forced_approval,
    reset_event_queue,
    reset_provider,
    reset_abandon_box,
    reset_reasoning_effort,
    reset_loaded_tool_groups,
    reset_session_id,
    reset_skill_tools,
    reset_stop_event,
    reset_workspace,
    set_abandon_box,
    set_approval_switch,
    set_forced_approval,
    set_event_queue,
    set_provider,
    set_reasoning_effort,
    set_loaded_tool_groups,
    set_session_id,
    set_skill_tools,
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


def emit_interrupt(events: queue.Queue, update: Any) -> str | None:
    """翻译挂起类型;预算暂停不是错误,也不是等待审批的工具弹窗。"""
    interrupted_reason: str | None = None
    for intr in update or ():
        value = getattr(intr, "value", None)
        if not isinstance(value, dict):
            interrupted_reason = interrupted_reason or "stopped"
            continue
        reason = str(value.get("reason") or "stopped")
        if reason == "approval":
            events.put({"type": "approval_request", **approval_payload(value)})
        elif reason == "budget_limit":
            events.put(
                {
                    "type": "budget_limit",
                    "calls": int(value.get("calls") or 0),
                    "budget": int(value.get("budget") or 0),
                }
            )
        interrupted_reason = reason
    return interrupted_reason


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
    resume_value: str | None,
    images: list[str] | None,
    queued: list[Any] | None = None,
) -> str | None:
    """跑一遍图并把事件翻译进队列;返回挂起原因(budget_limit/stopped/approval)。

    queued 非 None = 这一轮是来消费运行期间攒下的插队/排队消息的(见 enqueue_queued):
    把它当本轮输入写进状态的 user_input,由 llm_call 在调模型前并进历史。
    """
    # 每条独立用户消息重新选择可选工具;queued 是同一连续任务的插队,沿用已加载组。
    from graphcode.agent.tool_selection import select_tool_groups

    if user_message is not None:
        session.loaded_tool_groups = select_tool_groups(user_message)
    else:
        # 进程重启后的 Session 是空的;恢复/压缩必须沿用 checkpoint 的组。
        from graphcode.api.snapshot import state_values

        session.loaded_tool_groups = tuple(state_values(session.session_id).get("tool_groups") or ())
    set_loaded_tool_groups(session.loaded_tool_groups)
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
    if queued:
        # 不放在 user_message 里:那条路会按「新的一轮提问」处理(重置标题、记流水),
        # 而插队消息要的是「并进当前这轮,模型下一句话就回答它」。
        # messages 给个空列表是图输入 schema 的要求(add_messages 收到空列表 = 不改动)
        input_state: Any = {"messages": [], "user_input": list(queued)}
    elif resume_value is not None:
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
        session.active_skill_tools = tuple(skill.tools) if skill is not None else ()
        set_skill_tools(session.active_skill_tools)
        session.loaded_tool_groups = select_tool_groups(user_message)
        set_loaded_tool_groups(session.loaded_tool_groups)
        content = expanded if skill is not None else user_message
        input_state = {
            "messages": [
                HumanMessage(content=user_content(content, images), id=message_id)
            ],
            # 新用户任务是新的工具选择边界;恢复/压缩不写此字段,沿用 checkpoint。
            "tool_groups": list(session.loaded_tool_groups),
        }
        log_messages(
            session.session_id,
            [HumanMessage(content=user_content(user_message, images), id=message_id)],
        )
    else:
        input_state = None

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
    resume_value: str | None = None,
    images: list[str] | None = None,
    queued: list[Any] | None = None,
):
    """在后台线程运行 LangGraph agent,把流式事件推入队列。

    取消语义:stop_event 由工具执行期间轮询(bash 会杀进程组),节点观察到后返回
    cancelled 的 ToolMessage 并自然收尾;本循环不再中途 break/close stream,这样取消结果、
    完整 token 输出都会写入 checkpoint 且不会丢失。
    user_message 为 None 时是"恢复"运行;compact_request 非 None 时是主动压缩;
    resume_value 为 "approve"/"reject" 时回应人工审批,"interrupt" 是插队续跑;
    "continue"/"stop" 用于普通停止或阶段预算恢复(见 enqueue_queued)。
    queued 非 None 时是消费运行期间攒下的插队/排队消息。
    人工审批开关来自 session.approval_switch(运行中途翻转本轮即生效);若 checkpoint 里
    已有待审批的挂起,则本次运行强制开启闸门——否则那个 resume 值没有 interrupt() 去
    消费,用户的「拒绝」会被悄悄丢弃。
    """
    # 审批开关始终是会话自己那个(运行中途翻转本轮即生效)。
    # 只有「这次是来恢复一条正在等审批的挂起」时,才把**那一条**工具调用标成必须过闸门
    # (`forced_approval`):恢复时 LangGraph 要重跑整个 tool_node、闸门得再成立一次才能
    # 消费 resume 值。以前这里是「有挂起就把开关整个强制打开」——批完一次之后这条会话
    # 所有工具调用都要审批,用户明明关着开关也逃不掉。
    # 命名保存 token:此前新增 event_queue 后,按数字 reset 会把 stop/workspace 恢复错;
    # 上下文越来越多,不能再靠人肉维护索引。
    session_token = set_session_id(session.session_id)
    loaded_groups_token = set_loaded_tool_groups(session.loaded_tool_groups)
    skill_tools_token = set_skill_tools(getattr(session, "active_skill_tools", ()))
    events_token = set_event_queue(events)
    stop_token = set_stop_event(session.stop_signal.event)
    approval_token = set_approval_switch(session.approval_switch)
    forced_token = set_forced_approval(pending_approval(session.session_id))
    effort_token = set_reasoning_effort(session.reasoning_effort)
    workspace_token = set_workspace(session.workspace)
    provider_token = set_provider(session.provider)
    jobs_token = jobs.set_session(session.session_id)
    interrupted_reason: str | None = None
    # 第一轮就顺带起个线程让模型命名会话(和本轮生成并行,不占首屏时间)。
    # 这里在 try 之前,所以自己兜住异常:要是抛出去,finally 里的解锁就不会执行,
    # 这个会话会永远卡在「正在运行」。
    title_thread = None
    try:
        title_thread = start_title_task(session, events, user_message)
    except Exception:
        pass
    try:
        interrupted_reason = run_stream(
            session, events, user_message, compact_request, resume_value, images, queued
        )
    except GraphRecursionError:
        # 正常不会走到:阶段预算在 limit_node 暂停,recursion_limit 只防路由死循环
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
        # 命名线程通常在答案还没吐完时就结束了;这里等一会儿,让 title 事件排在 done 前,
        # 也让「流结束后前端刷新会话列表」能拿到新标题(超时就先收尾,标题下次刷新再出现)
        if title_thread is not None:
            title_thread.join(timeout=AUTO_TITLE_JOIN_TIMEOUT)
        # 只把「手动停止」记为 stopped:插队只是加速交接,不是用户取消整个任务。
        # 必须在清 stop_event 之前取,清晚了手动停止会被当成自然跑完。
        stopped = session.stop_signal.manual_requested()
        # 本轮的交接批次已写入 checkpoint;清空内部标记,避免下一轮把它当成待处理消息。
        # 自然排队批次不会经过 handing_off,这里只会清掉本轮已完成交接的那一份。
        discard_queued_batch(session)
        # 清掉本轮的停止信号:用户按停止 / 插队 interrupt 置的位不能带给下一轮 ——
        # 图里的 is_cancelled() 读的是 worker 线程 ContextVar 绑定的那个 Event 对象,
        # 收尾续跑(handoff)继承的也是它,stop_event 还置着的话,续跑会在节点入口
        # 直接 interrupt 挂起,插队消息永远消费不掉(实测:插队后续跑只发 token 就
        # stopped)。ContextVar 绑定由上面的 reset_stop_event 恢复,清的是 Event 对象
        # 本身。正常路径由 spawn_worker_locked 的 clear 兜着,但收尾续跑不走那条路,
        # 必须在这里清。
        session.stop_signal.clear()
        # 每轮结束清掉该会话较早的 checkpoint(每步都存整份状态,留着会涨到几 GB)
        try:
            storage.prune_checkpoints(session.session_id)
        except Exception:
            pass  # 清理只是省空间,不能因此把后面的收尾(尤其是 done 事件)一起带走
        reset_event_queue(events_token)
        reset_skill_tools(skill_tools_token)
        reset_loaded_tool_groups(loaded_groups_token)
        session.active_skill_tools = ()
        session.loaded_tool_groups = ()
        reset_session_id(session_token)
        reset_stop_event(stop_token)
        reset_approval_switch(approval_token)
        reset_forced_approval(forced_token)
        reset_reasoning_effort(effort_token)
        reset_workspace(workspace_token)
        reset_provider(provider_token)
        jobs.reset_session(jobs_token)
        # 运行期间用户发了新消息(插队 interrupt / 排队 enqueue,入队逻辑在
        # routes_chat.chat):接着自动续跑一轮消费它们。插队(被打断)和排队(自然跑完)
        # 走同一条路,区别只在「有没有把当前这轮打断」:那种情况不重发 stopped 事件,
        # 前端看到的是一条无缝衔接的流。
        if session.deleted:
            # 删除优先于交接:已删会话不能再写历史或启动下一条 worker。
            discard_queued_batch(session)
            pending_msgs = []
        else:
            pending_msgs = take_queued_batch(session)
        seamless = False
        live = session.run_events
        # 预算等待必须先让用户决定续期/停止;否则排队消息会立刻恢复图,200 次后再次
        # 暂停,用户根本看不到预算提示,队列也无法撤销。审批暂停维持原有排队交接行为。
        budget_paused = interrupted_reason == "budget_limit"
        if pending_msgs and not session.deleted and live is not None and not budget_paused:
            seamless = enqueue_queued(session, live)
        elif pending_msgs:
            # 没有活着的流时不烧模型调用,原批次退回等待队列,仍可撤销。
            restore_queued_batch(session)
        pending = finish_session(session, following=seamless)
        if not seamless:
            # 放锁之后再确认一次:消息可能是在「取完批次之后、放锁之前」进来的。
            # 不续跑会让它永远停在前端队列里。
            late = take_queued_batch(session)
            live_after = session.run_events
            if late and not session.deleted and live_after is not None and not budget_paused:
                seamless = enqueue_queued(session, live_after)
            elif late:
                restore_queued_batch(session)
        if not seamless:
            # 接上了续跑的话,这条流的 done/None 由续跑那一轮收尾时发:现在发的话
            # 前端收到 None 就把流关了(stream_response 的 finally 还会把队列标成
            # abandoned),续跑的结果一个都送不出去。
            if stopped or interrupted_reason:
                events.put({"type": "stopped", "resumable": pending})
            events.put({"type": "done"})
            events.put(None)


# ---------------------------------------------------------------- 运行期间攒下的消息
def take_queued_batch(session: Session) -> list[dict]:
    """原子地取出一批 FIFO 消息;返回空列表表示当前没有等待消息。"""
    with session.queued_lock:
        if not session.queued:
            return []
        session.handing_off, session.queued = session.queued, []
        return list(session.handing_off)


def restore_queued_batch(session: Session) -> None:
    """交接失败时按原顺序归还;这期间新来的消息留在它们后面,不能插队。"""
    with session.queued_lock:
        restored, session.handing_off = session.handing_off, []
        session.queued = [*restored, *session.queued]
    if restored:
        publish_queue(session)


def discard_queued_batch(session: Session) -> None:
    """会话删除时丢弃待交接批次,避免已删除会话的前端状态复活。"""
    with session.queued_lock:
        session.handing_off = []
    session.stop_signal.clear_queue_interrupt()


def enqueue_queued(session: Session, events: queue.Queue) -> bool:
    """接上一轮收尾,立刻续跑一轮消费运行期间攒下的插队/排队消息;返回是否接上了。

    为什么把消息写进状态的 user_input 而不是起一个普通的新 run:
    - 插队点可能停在「AI 发起了工具调用但结果还没回来」或「等人工审批」,这时 checkpoint
      里有挂起的 interrupt;普通输入进不去那条路,得用 Command(resume="interrupt") 把
      挂起节点顶回去(tool_node 看到这个 resume 值就把那个工具调用作废;llm_call 看到
      就直接往下走、把 user_input 并进历史);
    - 消息落在 checkpoint 里,进程重启后也不丢(和「停止」后 /api/resume 同一条路);
    - 续跑复用调用方那条 NDJSON 流(session.run_events),前端无感衔接。

    锁的交接:调用方(agent_worker 收尾)此刻还持有 session.lock —— finish_session
    随后才放。所以续跑线程先阻塞 acquire 拿到它、再进 agent_worker(它假定调用方已持锁,
    收尾时由 finish_session 释放)。不这么交接会和一个新请求抢锁,两个 worker 同时写
    同一份 checkpoint。
    """
    with session.queued_lock:
        queued = list(session.handing_off)
        interrupted = session.stop_signal.queue_requested()
    if not queued:
        return False
    # 加速信号只属于当前交接批次;取走后才启动下一轮,不能误停后续正常对话。
    session.stop_signal.clear_queue_interrupt()
    messages = [HumanMessage(content=item["content"], id=item["id"]) for item in queued]
    # 界面历史流水只追加、不删:用户消息在这里就入账(不等下一轮跑完),
    # 这样运行中刷新页面 / 轮询 status 也能立刻看到自己刚发的那条
    log_messages(session.session_id, list(messages))
    # 告诉前端:这几条排队/插队的消息**现在**才真正被消费(轮到这个回合里了)。
    # 前端据此把「排队中」的占位气泡换成正式对话回合,并另起一个助手回合接后续
    # token —— 否则新答案会续写进上一轮那个助手气泡里(同一条流的 token 都往那里写)
    try:
        if interrupted:
            # 被打断收尾:把消息写进状态的 user_input(和挂起的 checkpoint 一起),
            # 再用 resume 值 "interrupt" 续跑 —— 这个值是「这次是来消费插队消息的」
            # 暗号,见 agent/graph.py: tool_node
            snapshot = agent_graph.get_state(config_for(session.session_id))
            existing = list(snapshot.values.get("user_input") or [])
            agent_graph.update_state(
                config_for(session.session_id),
                {"user_input": [*existing, *messages]},
            )
        # checkpoint 已收下这批消息,从这一刻起才真正不可撤销;若上面的写入失败,
        # 下面不会发 queue_consumed,而是退回等待队列。
        with session.queued_lock:
            session.handing_off = []
        publish_queue(session)
        events.put(
            {
                "type": "queue_consumed",
                "items": [
                    {"id": item["id"], "text": message_text(item["content"])}
                    for item in queued
                ],
            }
        )
        # 插队的续跑要作废那个被打断的工具调用:盒子只生效一次(见 common/runtime.py)
        abandon_box = [True] if interrupted else None
    except Exception:
        # 没写入 checkpoint 就按未消费处理:退回等待队列,保留撤销能力;
        # 不能继续起一个空 run,否则历史流水会保留一条模型从没见过的消息。
        session.stop_signal.clear_queue_interrupt()
        restore_queued_batch(session)
        return False

    def handoff() -> None:
        # finish_session 释放锁 → 这里拿到 → 进 agent_worker;收尾时 finish_session
        # 再释放,循环衔接(再来的排队消息由那一轮的收尾继续消费)
        session.lock.acquire()
        token = set_abandon_box(abandon_box)
        try:
            agent_worker(
                session,
                events,
                None,
                resume_value="interrupt" if interrupted else None,
                queued=None if interrupted else messages,
            )
        finally:
            reset_abandon_box(token)

    # 挂起原因换成「消费插队消息」:续跑不带用户消息,由 llm_call 消费 user_input
    storage.touch_session(session.session_id, status=storage.STATUS_RUNNING)
    try:
        threading.Thread(target=handoff, daemon=True).start()
    except Exception:
        # 线程没起来:消息尚未被模型看到,退回队列等待下一次发送/恢复。
        session.stop_signal.clear_queue_interrupt()
        restore_queued_batch(session)
        storage.touch_session(session.session_id, status=storage.STATUS_STOPPED)
        return False
    return True


# ---------------------------------------------------------------- 收尾
def finish_session(session: Session, following: bool = False) -> bool:
    """收尾:落库会话状态并释放 session.lock。返回是否还有挂起任务(可恢复)。

    following=True 表示收尾前刚把排队/插队消息接上、另一条 worker 马上就要跑
    (见 enqueue_queued):这时状态要留在 running —— 否则前端(侧栏圆点、后台会话
    的轮询)会以为这一轮已经结束,刚要续跑的那一条就在「没在跑」的显示下跑完了。
    """
    pending = False
    deleted = session.deleted
    try:
        if deleted:
            # 会话已被删除:绝不能 touch_session 把记录写回来;
            # 运行中的图可能刚把 checkpoint 写回,收尾时再清一次
            storage.delete_session(session.session_id)
        elif following:
            storage.touch_session(session.session_id, status=storage.STATUS_RUNNING)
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

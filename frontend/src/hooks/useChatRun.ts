/** 跑一轮对话:把后端流式事件增量应用到当前助手回合(发消息也在这里)。 */

import { cancelQueuedMessage, chatStream } from "../api";
import type { AgentEvent, QueuedAck } from "../api";
import { AUTO_TITLE_KEY, CANCELLED_RESULT, DEFAULT_CONTEXT, TOKEN_FLUSH_MS, readFlag } from "../constants";
import { isDraftKey } from "./useChatStore";
import type { ChatSlice, ChatStore } from "./useChatStore";
import type { Part, ToolPart } from "../types";
import type { PendingImage } from "./useAttachments";
import {
  cancelRunningParts,
  cancelRunningTurns,
  findToolPart,
  markAwaitingTurns,
  pauseRunningParts,
  pauseRunningTurns,
  updateToolTurns,
  upsertCall,
} from "../utils/turns";

// 直接发送与排队交接共用同一渲染路径,纯图片消息也要在历史刷新前显示。
function userParts(text: string, urls: string[] = []): Part[] {
  const parts: Part[] = [];
  if (text) parts.push({ kind: "text", text });
  for (const url of urls) parts.push({ kind: "image", url });
  return parts;
}

/**
 * 生成事件处理函数:同一轮的所有事件共用一个 parts 数组(即当前助手回合)。
 * token 节流:模型每秒会推几十个 token 事件(平均每个只有 2 个字符),每个都 setState
 * 会让整段 Markdown 重新解析几十次。这里先累加到 pending*,最多每 TOKEN_FLUSH_MS 提交一次。
 *
 * `slice` 是**发起这一轮的那个会话的桶**(不是"当前激活的会话"):同屏多路流下用户可能
 * 中途切走,事件必须照旧写回它自己的会话 —— 所以这里所有读写都走 slice,只有全局的
 * `refreshSessions` 走 store。
 */
export function createEventHandler(store: ChatStore, slice: ChatSlice, parts: Part[]) {
  // queue_consumed 之前的入队快照可能稍后才被前端处理;已被正式消费的消息不能
  // 因那份旧快照重新出现。只过滤本批 id,不掩掉交接期间新来的下一批消息。
  const consumedIds = new Set<string>();
  const appendSystemNotice = (id: string, text: string) => {
    const existing = slice.turnsRef.current.find((turn) =>
      turn.role === "system" && turn.parts.some((part) => part.kind === "notice" && part.id === id),
    );
    if (existing) return;
    slice.applyTurns([
      ...slice.turnsRef.current,
      { role: "system", parts: [{ kind: "notice", id, text }] },
    ]);
  };
  const commit = () => {
    const prev = slice.turnsRef.current;
    slice.applyTurns([...prev.slice(0, -1), { role: "assistant", parts: [...parts] }]);
  };

  let pendingText = "";
  let pendingReasoning = "";
  let flushTimer: number | null = null;

  const flushTokens = () => {
    if (flushTimer !== null) {
      window.clearTimeout(flushTimer);
      flushTimer = null;
    }
    if (!pendingText && !pendingReasoning) return;
    // 思考在回答之前:先落地 reasoning,再落地正文
    if (pendingReasoning) {
      const lastR = parts[parts.length - 1];
      if (lastR?.kind === "reasoning") lastR.text += pendingReasoning;
      else parts.push({ kind: "reasoning", text: pendingReasoning });
      pendingReasoning = "";
    }
    if (pendingText) {
      const last = parts[parts.length - 1];
      if (last?.kind === "text") last.text += pendingText;
      else parts.push({ kind: "text", text: pendingText });
      pendingText = "";
    }
    commit();
  };

  const queueToken = (kind: "text" | "reasoning", content: string) => {
    if (kind === "text") pendingText += content;
    else pendingReasoning += content;
    if (flushTimer === null) {
      flushTimer = window.setTimeout(() => {
        flushTimer = null;
        flushTokens();
      }, TOKEN_FLUSH_MS);
    }
  };

  const findOrReplayTool = (id: string): ToolPart | undefined =>
    parts.find((p): p is ToolPart => p.kind === "tool" && p.id === id) ??
    findToolPart(slice.turnsRef.current, id);

  let lspStatus = "";

  return (event: AgentEvent) => {
    // 其他事件先落地待提交的内容,保证显示顺序不打乱
    if (event.type !== "token" && event.type !== "reasoning") flushTokens();
    switch (event.type) {
      case "meta":
        // 草稿会话拿到真实 id:把这一轮的桶搬到 session_id 上
        slice.rebind(event.session_id);
        // 后端回的是这一轮真正用的那家 provider(没选过的会话回全局默认):对齐显示
        if (event.provider) slice.setProvider(event.provider);
        // 后端建库发生在请求开始时,这里刷新一次让新会话立刻出现在侧栏
        void store.refreshSessions();
        break;
      case "provider_fallback": {
        const text = `⚠ 已从「${event.from_label}」切换到备用服务「${event.to_label}」（${event.to_model}）。`;
        parts.push({ kind: "text", text });
        commit();
        slice.setBanner(text);
        break;
      }
      case "token":
        queueToken("text", event.content);
        break;
      case "reasoning":
        queueToken("reasoning", event.content);
        break;
      case "tool_start": {
        // resume 可能重放已有工具调用:按 id 去重,更新原卡片而不是新建
        const tool = findOrReplayTool(event.id);
        if (tool) {
          tool.name = event.name;
          tool.args = event.args;
          tool.running = true;
          tool.paused = false;
          tool.awaiting = false;
          tool.cancelled = false;
          delete tool.result;
        } else {
          parts.push({
            kind: "tool",
            id: event.id,
            name: event.name,
            args: event.args,
            running: true,
          });
        }
        commit();
        break;
      }
      case "tool_end": {
        const tool = findOrReplayTool(event.id);
        if (tool) {
          tool.result = event.result;
          if (event.calls) tool.calls = event.calls;
          tool.running = false;
          tool.paused = false;
          tool.awaiting = false;
          tool.cancelled = Boolean(event.cancelled || event.result === CANCELLED_RESULT);
          commit();
        }
        break;
      }
      case "images":
        parts.push({ kind: "images", images: event.images, skipped: event.skipped });
        commit();
        break;
      case "script_call": {
        const update = (part: ToolPart) => ({ ...part, calls: upsertCall(part.calls, event.call) });
        const index = parts.findIndex((p) => p.kind === "tool" && p.id === event.id);
        if (index >= 0) {
          parts[index] = update(parts[index] as ToolPart);
          commit();
        } else {
          // 批准后续跑时卡片在更早的回合里
          slice.applyTurns(updateToolTurns(slice.turnsRef.current, event.id, update));
        }
        break;
      }
      case "approval_request": {
        // 工具被审批闸门挂住:卡片标成待审批(不再转圈),弹出审批窗口。
        // 脚本里的调用挂在脚本那张卡片上。
        const cardId = event.parent_id ?? event.id;
        const tool = parts.find((p): p is ToolPart => p.kind === "tool" && p.id === cardId);
        if (tool) {
          tool.running = false;
          tool.paused = false;
          tool.awaiting = true;
          commit();
        } else {
          slice.applyTurns(markAwaitingTurns(slice.turnsRef.current, cardId));
        }
        slice.setApproval({
          id: event.id,
          name: event.name,
          args: event.args,
          rule: event.rule,
          target: event.target,
          parent_id: event.parent_id,
        });
        break;
      }
      case "job_notice": {
        // 后台事件不是助手正文:独立系统回合,后续历史按同一 id 去重。
        const text = `后台任务 · ${event.message}`;
        appendSystemNotice(event.id, text);
        slice.setBanner(text);
        break;
      }
      case "segment_continue":
      case "task_progress":
        slice.setTaskProgress(event.progress);
        break;
      case "budget_limit":
        slice.setBudgetLimit({ calls: event.calls, budget: event.budget });
        slice.setCanResume(true);
        pauseRunningParts(parts);
        commit();
        break;
      case "stopped": {
        const resumable = Boolean(event.resumable);
        if (resumable) pauseRunningParts(parts);
        else cancelRunningParts(parts);
        const prev = resumable
          ? pauseRunningTurns(slice.turnsRef.current)
          : cancelRunningTurns(slice.turnsRef.current);
        slice.applyTurns([...prev.slice(0, -1), { role: "assistant", parts: [...parts] }]);
        if (event.resumable !== undefined) slice.setCanResume(event.resumable);
        break;
      }
      case "task_list":
        slice.setTaskList(event.task_list);
        break;
      case "lsp_status": {
        const previous = lspStatus;
        lspStatus = event.text;
        // 结束时只撤掉自己那条,期间出现的其他提示保留。
        slice.setBanner((current) => event.text || (current === previous ? null : current));
        break;
      }
      case "context":
        // 后端估算的上下文占用:每次模型调用/压缩后更新
        slice.setContext((prev) => ({ ...(prev ?? DEFAULT_CONTEXT), ...event.context }));
        // 同一事件里带着「本会话累计用量」(缓存命中率),每次模型调用后都会变
        if (event.usage) slice.setUsage(event.usage);
        break;
      case "compacting":
        slice.setCompacting(true);
        slice.setBanner(event.manual ? "正在压缩上下文…" : "上下文接近上限，正在自动压缩历史…");
        break;
      case "compaction":
        slice.setCompacting(false);
        if (event.skipped) {
          slice.setBanner("历史太短，没有可压缩的内容");
        } else {
          slice.setBanner(
            `已压缩 ${event.summarized} 条旧消息，保留最近 ${event.kept} 条` +
              `（上下文 ${event.tokens_before} → ${event.tokens_after} tokens）`,
          );
          void store.refreshSessions();
        }
        break;
      case "error":
        slice.setCompacting(false);
        slice.setBanner(event.content);
        break;
      case "title":
        // 模型给这个会话起好标题了:直接改侧栏列表里的那一行(不用等列表刷新)
        store.setSessions((cur) =>
          cur.map((s) =>
            s.session_id === event.session_id ? { ...s, title: event.title } : s,
          ),
        );
        break;
      case "queue_updated":
        slice.setQueued(event.items.filter((item) => !consumedIds.has(item.id)));
        break;
      case "queue_consumed": {
        // 排队/插队的消息轮到被处理了:撤掉「排队中」占位气泡,把这几条用户消息
        // 正式放回对话里,再另起一个空的助手回合接后续 token —— 不另起的话
        // 新答案会接着写进上一轮那个助手气泡里(同一条流的 token 都往那儿写)
        flushTokens();
        // 续跑时先垫的空助手回合还没写进内容,留着会在插入的用户消息上方多一块空白
        const turns = slice.turnsRef.current;
        const tail = turns[turns.length - 1];
        const prev = tail?.role === "assistant" && tail.parts.length === 0 ? turns.slice(0, -1) : turns;
        const items = event.items;
        for (const item of items) consumedIds.add(item.id);
        slice.setQueued((cur) => cur.filter((q) => !items.some((i) => i.id === q.id)));
        slice.applyTurns([
          ...prev,
          ...items.map((item) => ({
            role: "user" as const,
            parts: userParts(item.text, item.images),
          })),
          { role: "assistant" as const, parts: [] },
        ]);
        parts.length = 0; // 上一轮的内容已经 commit 进 turns 了
        break;
      }
      case "done":
        slice.setCompacting(false);
        break;
    }
  };
}

/** 撤销等待中的消息:先等后端确认;交接竞态下保留气泡并同步为处理中。 */
export async function cancelQueued(store: ChatStore, queuedId: string) {
  const slice = store.slice();
  const sessionId = slice.sessionId;
  if (!sessionId || slice.cancellingQueued.has(queuedId)) return;
  slice.setCancellingQueued((cur) => new Set(cur).add(queuedId));
  try {
    const result = await cancelQueuedMessage(sessionId, queuedId);
    // 成功和 409 都会带回最新队列:后者说明已开始处理,不能假装撤回。
    slice.setQueued(result.items);
    if (!result.ok) {
      slice.setBanner(result.error || "消息已开始处理，无法撤销");
      await slice.syncFromServer();
    }
  } catch (err) {
    slice.setBanner(`撤销失败: ${(err as Error).message}`);
  } finally {
    slice.setCancellingQueued((cur) => {
      const next = new Set(cur);
      next.delete(queuedId);
      return next;
    });
  }
}

/** 建出 send(mode):乐观追加回合 → 流式接收事件 → 收尾对齐 checkpoint。
 *
 *  mode 只在会话正在运行时有用:"enqueue" = 排队(等当前这轮跑完,默认),
 *  "interrupt" = 插队(尽快停下当前执行,新消息接着跑)。会话没在跑时后端忽略它。
 */
export function useChatRun(
  store: ChatStore,
  images: PendingImage[],
  setImages: (updater: (cur: PendingImage[]) => PendingImage[]) => void,
  scrollToBottom: () => void,
): (mode?: "enqueue" | "interrupt") => Promise<void> {
  return async (mode = "enqueue") => {
    // 整轮都绑在"发起这一刻的会话桶"上:用户中途切走,这一轮的事件也写回它自己
    const slice = store.slice();
    const message = slice.input.trim();
    const attached = images;
    if (!message && attached.length === 0) return;
    if (slice.approval) {
      // 有待审批的工具调用:继续发消息会让挂起的审批失效,先确认
      if (!window.confirm("有操作在等待你确认，放弃这次操作并发送新消息？")) return;
      slice.setApproval(null);
    } else if (slice.canResume && !window.confirm("仍有未完成的中断点，放弃它并发送新消息？")) {
      return;
    }
    slice.setInput(() => "");
    setImages(() => []);
    slice.setBanner(null);
    slice.setCanResume(false);
    slice.setBudgetLimit(null);
    // 会话正在跑时不动 streaming / stopping:后端会回 202(排队/插队),当前那条流
    // (或轮询)还在推事件,状态归它管 —— 这里改了就会卡在「运行中」出不来
    const localStream = slice.streaming;
    const alreadyRunning = localStream || slice.remoteRunning;
    if (!alreadyRunning) {
      slice.setStopping(false);
      slice.setTaskProgress(null);
      slice.setStreaming(true);
    }
    // 用户主动发消息:即使刚才翻过历史,也重新跟随到底部
    scrollToBottom();

    // 清理上一轮可能残留的 running 卡片,追加用户消息 + 空的助手回合。
    // 会话正在跑时不加:那条流还在往当前回合里写事件,这里把 running 卡片标成
    // cancelled / 塞一条空助手回合都会和它打架;这条消息由后端排进队列,等它被
    // 消费时自然出现在历史流水里(见下面的 202 分支)。
    const before = slice.turnsRef.current;
    if (!alreadyRunning) {
      const cleaned = cancelRunningTurns(before);
      slice.applyTurns([
        ...cleaned,
        { role: "user", parts: userParts(message, attached.map((image) => image.url)) },
        { role: "assistant", parts: [] },
      ]);
    }

    const parts: Part[] = [];
    const abort = new AbortController();
    // 会话正在跑时**不抢** abortRef:那条流还归原来那个请求管,由它收尾时
    // 复位 streaming / 拉历史。抢过来的话,原来那条流收尾时发现 abortRef 已不是
    // 自己,就不复位 streaming 了,而这次请求又回 202 直接 return —— streaming
    // 永远停在 true,输入框一直是「运行中」、写不了新消息(这是踩过一次的 bug)。
    if (!alreadyRunning) slice.abortRef.current = abort;

    // 一个事件都没收到 = 请求根本没被受理(校验失败等)
    let gotEvent = false;
    const handle = createEventHandler(store, slice, parts);
    // 会话正在运行,消息被后端受理为排队/插队(202,不是流):这条请求的生命周期到此为止
    let ack: QueuedAck | null = null;
    try {
      ack = await chatStream(
        {
          message,
          // 草稿会话报空串(后端据此新建);`meta` 事件回来后会 rebind 成真实 id
          sessionId: isDraftKey(slice.id) ? "" : slice.id,
          images: attached.map((image) => image.url),
          approvalRequired: slice.approvalRequired,
          codeMode: slice.codeMode,
          maxSegments: alreadyRunning ? 1 : slice.maxSegments,
          reasoningEffort: slice.reasoningEffort,
          workspace: slice.workspace,
          provider: slice.provider,
          // 配置面板里的开关(全局偏好,所以每次发消息都现读一次)
          autoTitle: readFlag(AUTO_TITLE_KEY),
          // 会话正在运行时:插队还是排队(默认排队,和后端 ChatRequest.mode 一致)
          mode,
        },
        (event) => {
          // 只授权本次发送。请求未被接受时保留选择,便于重试。
          if (event.type === "meta") slice.setMaxSegments(1);
          gotEvent = true;
          handle(event);
        },
        abort.signal,
      );
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        slice.setBanner(`请求失败: ${(err as Error).message}`);
        if (!gotEvent) {
          // 回滚乐观追加的回合(会话本来没在跑才有得回滚),并把输入还给用户,
          // 避免白打一遍字
          if (!alreadyRunning) slice.applyTurns(before);
          slice.setInput((cur) => cur || message);
          setImages((cur) => (cur.length ? cur : attached));
        }
      }
    }
    if (ack) {
      // 排进队列了:刚乐观追加的那个回合要撤掉 —— 这条消息的先后顺序由历史流水
      // 决定(它得排在当前这轮回答的**后面**),等被消费时自然出现
      if (!alreadyRunning) slice.applyTurns(before);
      // 但要在界面上看得见「我已经发了」:记进排队占位列表,由 ChatArea 画成
      // 带「排队中 / 插队中」标记的气泡;等它进了历史流水(消费掉)自动撤掉
      // 本地流按顺序推送队列变更。迟到的 202 快照可能比已消费事件旧,不能覆盖它。
      if (!localStream) slice.setQueued(ack.items);
      // 受理结果直接写在气泡下面:不再复用红色错误横幅(正常排队不是错误)。
      // React 提交后再滚一次,否则这里量到的 scrollHeight 还没有新气泡的高度。
      if (alreadyRunning) {
        window.requestAnimationFrame(() => {
          if (store.activeKey === slice.id) scrollToBottom();
        });
      }
      // 当前那条流还在跑时不改 streaming / 不拉历史(会把正在流的那一轮冲掉),
      // 由它自己收尾时对齐;会话没在跑时(比如别的窗口抢先起了 worker)才自己收尾
      if (!alreadyRunning) {
        // 别处抢先起了运行:排队消息不带段数授权,要说清楚,也别让选择套到下一条上
        if (slice.maxSegments > 1) {
          slice.setMaxSegments(1);
          slice.setBanner("这个会话已在运行，消息已排队；本次选择的长任务段数没有生效。");
        }
        if (slice.abortRef.current === abort) slice.abortRef.current = null;
        slice.setStreaming(false);
        slice.setStopping(false);
        await slice.syncFromServer();
      }
      void store.refreshSessions();
      return;
    }
    // 正常流:收尾只收拾自己这一轮 —— 若已经被新的请求接管(同一个桶里重发了),
    // 别覆盖新请求的状态
    if (slice.abortRef.current === abort) {
      slice.abortRef.current = null;
      slice.setStreaming(false);
      slice.setStopping(false);
      // 新会话落库 / updated_at 变化 / 完整历史与可恢复状态对齐
      await slice.syncFromServer();
      void store.refreshSessions();
    }
  };
}

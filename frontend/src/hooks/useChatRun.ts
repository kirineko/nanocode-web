/** 跑一轮对话:把后端流式事件增量应用到当前助手回合(发消息也在这里)。 */

import { chatStream } from "../api";
import type { AgentEvent } from "../api";
import { CANCELLED_RESULT, DEFAULT_CONTEXT, TOKEN_FLUSH_MS } from "../constants";
import type { ChatStore } from "./useChatStore";
import type { Part, ToolPart } from "../types";
import type { PendingImage } from "./useAttachments";
import {
  cancelRunningParts,
  cancelRunningTurns,
  findToolPart,
  markAwaitingTurns,
  pauseRunningParts,
  pauseRunningTurns,
} from "../utils/turns";

/**
 * 生成事件处理函数:同一轮的所有事件共用一个 parts 数组(即当前助手回合)。
 * token 节流:模型每秒会推几十个 token 事件(平均每个只有 2 个字符),每个都 setState
 * 会让整段 Markdown 重新解析几十次。这里先累加到 pending*,最多每 TOKEN_FLUSH_MS 提交一次。
 */
export function createEventHandler(store: ChatStore, parts: Part[]) {
  const commit = () => {
    const prev = store.turnsRef.current;
    store.applyTurns([...prev.slice(0, -1), { role: "assistant", parts: [...parts] }]);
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
    findToolPart(store.turnsRef.current, id);

  return (event: AgentEvent) => {
    // 其他事件先落地待提交的内容,保证显示顺序不打乱
    if (event.type !== "token" && event.type !== "reasoning") flushTokens();
    switch (event.type) {
      case "meta":
        store.sessionIdRef.current = event.session_id;
        store.setSessionId(event.session_id);
        // 后端建库发生在请求开始时,这里刷新一次让新会话立刻出现在侧栏
        void store.refreshSessions();
        break;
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
          tool.running = false;
          tool.paused = false;
          tool.awaiting = false;
          tool.cancelled = Boolean(event.cancelled || event.result === CANCELLED_RESULT);
          commit();
        }
        break;
      }
      case "approval_request": {
        // 工具被审批闸门挂住:卡片标成待审批(不再转圈),弹出审批窗口
        const tool = parts.find((p): p is ToolPart => p.kind === "tool" && p.id === event.id);
        if (tool) {
          tool.running = false;
          tool.paused = false;
          tool.awaiting = true;
          commit();
        } else {
          store.applyTurns(markAwaitingTurns(store.turnsRef.current, event.id));
        }
        store.setApproval({
          id: event.id,
          name: event.name,
          args: event.args,
          rule: event.rule,
          target: event.target,
        });
        break;
      }
      case "stopped": {
        const resumable = Boolean(event.resumable);
        if (resumable) pauseRunningParts(parts);
        else cancelRunningParts(parts);
        const prev = resumable
          ? pauseRunningTurns(store.turnsRef.current)
          : cancelRunningTurns(store.turnsRef.current);
        store.applyTurns([...prev.slice(0, -1), { role: "assistant", parts: [...parts] }]);
        if (event.resumable !== undefined) store.setCanResume(event.resumable);
        break;
      }
      case "context":
        // 后端估算的上下文占用:每次模型调用/压缩后更新
        store.setContext((prev) => ({ ...(prev ?? DEFAULT_CONTEXT), ...event.context }));
        // 同一事件里带着「本会话累计用量」(缓存命中率),每次模型调用后都会变
        if (event.usage) store.setUsage(event.usage);
        break;
      case "compacting":
        store.setCompacting(true);
        store.setBanner(event.manual ? "正在压缩上下文…" : "上下文接近上限，正在自动压缩历史…");
        break;
      case "compaction":
        store.setCompacting(false);
        if (event.skipped) {
          store.setBanner("历史太短，没有可压缩的内容");
        } else {
          store.setBanner(
            `已压缩 ${event.summarized} 条旧消息，保留最近 ${event.kept} 条` +
              `（上下文 ${event.tokens_before} → ${event.tokens_after} tokens）`,
          );
          void store.refreshSessions();
        }
        break;
      case "error":
        store.setCompacting(false);
        store.setBanner(event.content);
        break;
      case "done":
        store.setCompacting(false);
        break;
    }
  };
}

/** 建出 send():乐观追加回合 → 流式接收事件 → 收尾对齐 checkpoint */
export function useChatRun(
  store: ChatStore,
  images: PendingImage[],
  setImages: (updater: (cur: PendingImage[]) => PendingImage[]) => void,
  scrollToBottom: () => void,
): () => Promise<void> {
  return async () => {
    const message = store.input.trim();
    const attached = images;
    if ((!message && attached.length === 0) || store.streaming || store.remoteRunning) return;
    if (store.approval) {
      // 有待审批的工具调用:继续发消息会让挂起的审批失效,先确认
      if (!window.confirm("有工具调用等待人工审批，放弃它并发送新消息？")) return;
      store.setApproval(null);
    } else if (store.canResume && !window.confirm("仍有未完成的中断点，放弃它并发送新消息？")) {
      return;
    }
    store.setInput(() => "");
    setImages(() => []);
    store.setBanner(null);
    store.setCanResume(false);
    store.setStopping(false);
    store.setStreaming(true);
    // 用户主动发消息:即使刚才翻过历史,也重新跟随到底部
    scrollToBottom();

    // 清理上一轮可能残留的 running 卡片,追加用户消息 + 空的助手回合
    const before = store.turnsRef.current;
    const cleaned = cancelRunningTurns(before);
    const userParts: Part[] = [];
    if (message) userParts.push({ kind: "text", text: message });
    for (const image of attached) userParts.push({ kind: "image", url: image.url });
    store.applyTurns([
      ...cleaned,
      { role: "user", parts: userParts.length ? userParts : [{ kind: "text", text: "" }] },
      { role: "assistant", parts: [] },
    ]);

    const parts: Part[] = [];
    const abort = new AbortController();
    store.abortRef.current = abort;

    // 一个事件都没收到 = 请求根本没被受理(如 409 该会话正在后台运行)
    let gotEvent = false;
    const handle = createEventHandler(store, parts);
    try {
      await chatStream(
        {
          message,
          sessionId: store.sessionIdRef.current,
          images: attached.map((image) => image.url),
          approvalRequired: store.approvalRequired,
          reasoningEffort: store.reasoningEffort,
          workspace: store.workspace,
        },
        (event) => {
          gotEvent = true;
          handle(event);
        },
        abort.signal,
      );
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        store.setBanner(`请求失败: ${(err as Error).message}`);
        if (!gotEvent) {
          // 回滚乐观追加的回合,并把输入还给用户,避免白打一遍字
          store.applyTurns(before);
          store.setInput((cur) => cur || message);
          setImages((cur) => (cur.length ? cur : attached));
        }
      }
    } finally {
      // 若用户已切到新会话并发了新请求,不要覆盖新请求的状态
      if (store.abortRef.current === abort) {
        store.abortRef.current = null;
        store.setStreaming(false);
        store.setStopping(false);
        // 新会话落库 / updated_at 变化 / 完整历史与可恢复状态对齐
        await store.syncActiveSession(store.sessionIdRef.current);
        void store.refreshSessions();
      }
    }
  };
}

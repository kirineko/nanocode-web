/** 跑一轮对话:把后端流式事件增量应用到当前助手回合(发消息也在这里)。 */

import { chatStream } from "../api";
import type { AgentEvent } from "../api";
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
} from "../utils/turns";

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
          slice.applyTurns(markAwaitingTurns(slice.turnsRef.current, event.id));
        }
        slice.setApproval({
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
          ? pauseRunningTurns(slice.turnsRef.current)
          : cancelRunningTurns(slice.turnsRef.current);
        slice.applyTurns([...prev.slice(0, -1), { role: "assistant", parts: [...parts] }]);
        if (event.resumable !== undefined) slice.setCanResume(event.resumable);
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
      case "done":
        slice.setCompacting(false);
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
    // 整轮都绑在"发起这一刻的会话桶"上:用户中途切走,这一轮的事件也写回它自己
    const slice = store.slice();
    const message = slice.input.trim();
    const attached = images;
    if ((!message && attached.length === 0) || slice.streaming || slice.remoteRunning) return;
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
    slice.setStopping(false);
    slice.setStreaming(true);
    // 用户主动发消息:即使刚才翻过历史,也重新跟随到底部
    scrollToBottom();

    // 清理上一轮可能残留的 running 卡片,追加用户消息 + 空的助手回合
    const before = slice.turnsRef.current;
    const cleaned = cancelRunningTurns(before);
    const userParts: Part[] = [];
    if (message) userParts.push({ kind: "text", text: message });
    for (const image of attached) userParts.push({ kind: "image", url: image.url });
    slice.applyTurns([
      ...cleaned,
      { role: "user", parts: userParts.length ? userParts : [{ kind: "text", text: "" }] },
      { role: "assistant", parts: [] },
    ]);

    const parts: Part[] = [];
    const abort = new AbortController();
    slice.abortRef.current = abort;

    // 一个事件都没收到 = 请求根本没被受理(如 409 该会话正在后台运行)
    let gotEvent = false;
    const handle = createEventHandler(store, slice, parts);
    try {
      await chatStream(
        {
          message,
          // 草稿会话报空串(后端据此新建);`meta` 事件回来后会 rebind 成真实 id
          sessionId: isDraftKey(slice.id) ? "" : slice.id,
          images: attached.map((image) => image.url),
          approvalRequired: slice.approvalRequired,
          reasoningEffort: slice.reasoningEffort,
          workspace: slice.workspace,
          provider: slice.provider,
          // 配置面板里的开关(全局偏好,所以每次发消息都现读一次)
          autoTitle: readFlag(AUTO_TITLE_KEY),
        },
        (event) => {
          gotEvent = true;
          handle(event);
        },
        abort.signal,
      );
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        slice.setBanner(`请求失败: ${(err as Error).message}`);
        if (!gotEvent) {
          // 回滚乐观追加的回合,并把输入还给用户,避免白打一遍字
          slice.applyTurns(before);
          slice.setInput((cur) => cur || message);
          setImages((cur) => (cur.length ? cur : attached));
        }
      }
    } finally {
      // 只收拾自己这一轮:若已经被新的请求接管(同一个桶里重发了),别覆盖新请求的状态
      if (slice.abortRef.current === abort) {
        slice.abortRef.current = null;
        slice.setStreaming(false);
        slice.setStopping(false);
        // 新会话落库 / updated_at 变化 / 完整历史与可恢复状态对齐
        await slice.syncFromServer();
        void store.refreshSessions();
      }
    }
  };
}

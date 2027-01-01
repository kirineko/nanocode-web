/** 会话相关的动作:新建/打开/删除、历史往前翻页、切换工作区、会话级开关 / 思考强度 / 模型服务。 */

import { useState } from "react";
import {
  deleteSession,
  fetchHistory,
  fetchSession,
  saveWorkspace,
  setApprovalMode,
  setCodeMode,
  setReasoningEffort,
  setSessionProvider,
} from "../api";
import { HISTORY_PAGE_MESSAGES, HISTORY_PAGE_TURNS } from "../constants";
import type { HistoryQuery } from "../api";
import type { ChatStore } from "./useChatStore";
import type { ContextUsage, ReasoningEffort, Turn } from "../types";

/** 一页历史取多少:精简模式按提问数(3 个提问),详细模式按记录条数(80 条) */
function pageQuery(compact: boolean): HistoryQuery {
  return compact ? { turns: HISTORY_PAGE_TURNS } : { limit: HISTORY_PAGE_MESSAGES };
}

export function useSessions(
  store: ChatStore,
  clearImages: () => void,
  scrollToBottom: () => void,
  /** 在窗口前面插入更早的回合(useAppShell 提供:会保持视口停在原来的消息上) */
  prependTurns: (older: Turn[]) => void,
  /** 当前是否精简模式(决定历史按提问还是按记录条数分页) */
  compactMode: boolean,
) {
  const [showWorkspace, setShowWorkspace] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);

  /** 开启全新会话:切到空草稿(有没发出去的就接着用,没有才开一个)。
   *
   *  别的会话(包括还在流式接收的)完全不碰:它们的桶和流都还在,切回去接着看。
   */
  const newSession = async (workspace?: string) => {
    const before = store.activeKey;
    // 附件是全局的(不属于某个会话):换了会话时清掉,免得串到别的会话里发出去
    if (store.newDraft(workspace) !== before) clearImages();
    // 发出首条消息后会话会出现在这个分组里:分组收着的话就看不见它
    if (workspace) store.setCollapsedGroups((cur) => ({ ...cur, [workspace]: false }));
    scrollToBottom();
    // 上一个会话可能还在后台跑:刷新列表让侧栏的运行圆点出现
    void store.refreshSessions();
  };

  /** 切换到某个历史会话。
   *
   *  本地还活着一条流(`streaming`)时内容就是最新的,直接切过去、不重新拉 ——
   *  重新拉会覆盖掉正在流式接收的内容。其余情况(第一次打开、只靠后端在跑、上次跑完了)
   *  都拉一次详情,把历史与状态对齐。
   */
  const openSession = async (id: string) => {
    if (id === store.sessionId) return;
    const slice = store.slice(id);
    const live = slice.streaming; // 本地有活着的流:内容就是最新的
    store.setActive(id);
    clearImages(); // 附件是全局的,别带给另一个会话
    scrollToBottom();

    if (live) {
      // 展开它所在的工作区分组(否则当前会话被藏在收起的分组里)
      const meta = store.sessions.find((s) => s.session_id === id);
      const path = meta?.workspace || "";
      if (path) {
        store.setCollapsedGroups((cur) => (cur[path] ? { ...cur, [path]: false } : cur));
      }
      return;
    }

    try {
      const detail = await fetchSession(id, pageQuery(compactMode));
      // 等接口的这段时间用户可能已经切到别的会话了:别把结果写过去(桶是按 id 取的,不影响)
      slice.applyTurns(detail.turns);
      slice.setHistory(detail.history);
      slice.applyDetail(detail);
      slice.setCanResume(detail.can_resume);
      slice.setApproval(detail.pending_approval ?? null);
      slice.setCompacting(false);
      slice.setStopping(false);
      // 后端在跑、本地没有流的会话:由 useAppShell 的 /status 轮询跟进
      slice.setRemoteRunning(detail.status === "running");
      // 该会话所在的工作区分组如果是收起的,展开它(否则当前会话被藏起来)
      if (detail.workspace) {
        store.setCollapsedGroups((cur) =>
          cur[detail.workspace] ? { ...cur, [detail.workspace]: false } : cur,
        );
      }
    } catch (err) {
      slice.setBanner(`加载会话失败: ${(err as Error).message}`);
      void store.refreshSessions();
    }
  };

  const removeSession = async (id: string) => {
    // 正在流式接收的那个会话不让删(流还在往它自己的桶里写);别的会话(哪怕在后台跑)
    // 可以删,后端会先置 deleted 再请求停止,收尾时不会把记录写回来
    if (store.slice(id).streaming) return;
    const title = store.sessions.find((s) => s.session_id === id)?.title || "新会话";
    if (!window.confirm(`删除会话「${title}」？\n对话记录删除后无法恢复。`)) return;
    await deleteSession(id).catch(() => {});
    if (id === store.sessionId) void newSession();
    void store.refreshSessions();
  };

  /** 「加载更早的消息」:往前翻一页,插到窗口前面 */
  const loadOlder = async () => {
    // 钉住发起这一刻的会话桶:中途切走,错误横幅也不该写到刚切过去那个会话里
    const slice = store.slice();
    const id = slice.sessionId;
    const firstSeq = store.historyRef.current.first_seq;
    if (!id || firstSeq <= 1 || loadingOlder) return;
    setLoadingOlder(true);
    try {
      const page = await fetchHistory(id, {
        beforeSeq: firstSeq,
        ...pageQuery(compactMode),
      });
      if (store.sessionIdRef.current !== id) return;
      prependTurns(page.turns);
      store.setHistory((cur) => ({
        ...cur,
        total: page.history.total,
        first_seq: page.history.first_seq || cur.first_seq,
        last_seq: cur.last_seq || page.history.last_seq,
        earlier_turns: page.history.earlier_turns ?? 0,
      }));
    } catch (err) {
      slice.setBanner(`加载更早的消息失败: ${(err as Error).message}`);
    } finally {
      setLoadingOlder(false);
    }
  };

  /** 选择工作区:没有会话时只是本地选择(随首条消息带给后端),
   *  已有会话则立刻保存,下一轮生效 */
  const pickWorkspace = async (path: string) => {
    const slice = store.slice(); // 钉住发起这一刻的会话:中途切走也不会写错
    const id = slice.sessionId;
    // 目标分组如果被收起过,选完之后展开它,免得看不到当前会话
    const expand = (target: string) =>
      store.setCollapsedGroups((cur) => ({ ...cur, [target]: false }));
    if (!id) {
      slice.setWorkspacePath(path);
      expand(path);
      setShowWorkspace(false);
      return;
    }
    try {
      const saved = await saveWorkspace(id, path);
      const next = saved.workspace || path;
      slice.setWorkspacePath(next);
      expand(next);
      setShowWorkspace(false);
      slice.setBanner(
        saved.is_default
          ? "已切回默认工作区（下一轮生效）"
          : `工作区已切换到 ${saved.workspace}（下一轮生效）`,
      );
      // 会话换了工作区,侧栏分组要跟着动
      void store.refreshSessions();
    } catch (err) {
      slice.setBanner(`切换工作区失败: ${(err as Error).message}`);
    }
  };

  /** 切换人工审批开关(会话级,立即生效——本轮也生效) */
  const toggleApproval = async () => {
    const slice = store.slice();
    const id = slice.sessionId;
    const next = !slice.approvalRequired;
    // 还没有会话(首条消息未发出)时只改本地状态,发消息时随 /api/chat 一起带上
    if (!id) {
      slice.setApprovalRequired(next);
      return;
    }
    slice.setApprovalRequired(next); // 乐观更新,失败再回滚
    try {
      await setApprovalMode(id, next);
    } catch (err) {
      slice.setApprovalRequired(!next);
      slice.setBanner(`切换审批开关失败: ${(err as Error).message}`);
    }
  };

  /** 切换脚本模式(会话级,下一轮生效;新会话随 /api/chat 带上) */
  const toggleCodeMode = async () => {
    const slice = store.slice();
    const id = slice.sessionId;
    const next = !slice.codeMode;
    slice.setCodeMode(next);
    if (!id) return;
    try {
      await setCodeMode(id, next);
    } catch (err) {
      slice.setCodeMode(!next);
      slice.setBanner(`切换脚本模式失败: ${(err as Error).message}`);
    }
  };

  /** 切换思考强度:会话级,下一轮生效(新会话随 /api/chat 带上) */
  const changeReasoning = async (next: ReasoningEffort) => {
    const slice = store.slice();
    const id = slice.sessionId;
    const previous = slice.reasoningEffort;
    slice.setReasoning(next); // 乐观更新
    if (!id) return;
    try {
      await setReasoningEffort(id, next);
    } catch (err) {
      slice.setReasoning(previous);
      slice.setBanner(`切换思考强度失败: ${(err as Error).message}`);
    }
  };

  /** 切换会话绑定的模型服务:会话级,下一轮生效。

   *  换的是一家服务,不是单个字段:模型名、上下文窗口(用量条 / 自动压缩阈值)都跟着那家走
   *  —— 后端切完会把按新 provider 重算的上下文占用一起回来,这里写进桶里立刻刷新。
   *  草稿会话还没建库:只改本地状态,发消息时随 /api/chat 一起带上去。
   */
  const changeProvider = async (next: string) => {
    const slice = store.slice();
    const id = slice.sessionId;
    const previous = slice.provider;
    if (next === previous) return;
    slice.setProvider(next); // 乐观更新
    if (!id) return;
    try {
      const res = await setSessionProvider(id, next);
      if (res.context) slice.setContext(res.context as ContextUsage);
    } catch (err) {
      slice.setProvider(previous);
      slice.setBanner(`切换模型服务失败: ${(err as Error).message}`);
    }
  };

  return {
    newSession,
    openSession,
    removeSession,
    loadOlder,
    loadingOlder,
    pickWorkspace,
    showWorkspace,
    setShowWorkspace,
    toggleApproval,
    toggleCodeMode,
    changeReasoning,
    changeProvider,
  };
}

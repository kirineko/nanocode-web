/** 会话相关的动作:新建/打开/删除、历史往前翻页、切换工作区、会话级开关与思考强度。 */

import { useState } from "react";
import {
  deleteSession,
  fetchHistory,
  fetchSession,
  saveWorkspace,
  setApprovalMode,
  setReasoningEffort,
} from "../api";
import {
  EMPTY_HISTORY,
  HISTORY_PAGE_MESSAGES,
  HISTORY_PAGE_TURNS,
  NEW_SESSION_APPROVAL,
  NEW_SESSION_EFFORT,
} from "../constants";
import type { HistoryQuery } from "../api";
import type { ChatStore } from "./useChatStore";
import type { ReasoningEffort, Turn } from "../types";

/** 一页历史取多少:精简模式按提问数(3 个提问),详细模式按记录条数(80 条) */
function pageQuery(compact: boolean): HistoryQuery {
  return compact ? { turns: HISTORY_PAGE_TURNS } : { limit: HISTORY_PAGE_MESSAGES };
}

/** 断开当前前端流,但**不**通知后端停止:worker 线程会继续把这一轮跑完(多会话并行)。
 *
 *  为什么先摘掉 abortRef:useChatRun / useRunControl 的收尾都靠「abortRef.current === 我自己」
 *  判断自己还是不是最新的那个请求;把 abortRef 置空后旧流的 finally 会静默跳过,不会拿
 *  上一个会话的收尾逻辑去覆盖刚切过来的会话状态。后端那边照常跑,切回来时由
 *  「轮询 /status + 按 seq 取新消息」接上(useAppShell 里的 remoteRunning 轮询)。
 */
function detachStream(store: ChatStore): void {
  const abort = store.abortRef.current;
  if (!abort) return;
  store.abortRef.current = null;
  abort.abort();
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

  /** 开启全新会话:只断开前端流,上一个会话在后台继续跑(不再 stopRun) */
  const newSession = async () => {
    detachStream(store);
    store.setSessionId("");
    store.sessionIdRef.current = "";
    store.applyTurns([]);
    store.setHistory(EMPTY_HISTORY);
    store.setBanner(null);
    store.setCanResume(false);
    store.setStopping(false);
    store.setStreaming(false);
    store.setRemoteRunning(false);
    store.setApproval(null);
    store.setApprovalRequired(NEW_SESSION_APPROVAL);
    store.setReasoning(NEW_SESSION_EFFORT);
    // 工作区不重置:新会话开在当前工作区里(侧栏按工作区归拢会话)
    clearImages();
    store.setContext(null);
    store.setUsage(null);
    store.setSummary("");
    store.setCompaction(null);
    store.setCompacting(false);
    scrollToBottom();
    // 上一个会话还在后台跑:刷新列表让侧栏的运行圆点出现
    // (useAppShell 的 2.5s 轮询只在列表里已经有 running 会话时才启动)
    void store.refreshSessions();
  };

  /** 从 SQLite 加载历史会话(先只取最新一页,更早的用「加载更早的消息」往前翻)。 */
  const openSession = async (id: string) => {
    if (id === store.sessionIdRef.current) return;
    // 正在流式接收别的会话也允许切走:只断开前端连接,后端 worker 继续跑
    // (这就是「多会话并行」——多个会话各自在自己的 worker 线程里跑,互不阻塞)
    detachStream(store);
    store.setStreaming(false);
    store.setStopping(false);
    store.setBanner(null);
    try {
      const detail = await fetchSession(id, pageQuery(compactMode));
      store.setSessionId(detail.session_id);
      store.sessionIdRef.current = detail.session_id;
      store.applyTurns(detail.turns);
      store.setHistory(detail.history);
      store.applyDetail(detail);
      store.setCanResume(detail.can_resume);
      store.setApproval(detail.pending_approval ?? null);
      store.setCompacting(false);
      store.setStopping(false);
      store.setRemoteRunning(detail.status === "running");
      // 该会话所在的工作区分组如果是收起的,展开它(否则当前会话被藏起来)
      if (detail.workspace) {
        store.setCollapsedGroups((cur) =>
          cur[detail.workspace] ? { ...cur, [detail.workspace]: false } : cur,
        );
      }
      // 切到另一个会话:清掉上一会话里还没发出去的图片附件,并重新跟随到底部
      clearImages();
      scrollToBottom();
      if (detail.status === "running") {
        store.setBanner("该会话正在运行，下面会实时刷新（多个会话可以同时跑）。");
      }
      // 刚离开的那个会话可能还在后台跑:刷新一次列表,让侧栏的运行圆点立刻出现
      void store.refreshSessions();
    } catch (err) {
      store.setBanner(`加载会话失败: ${(err as Error).message}`);
      void store.refreshSessions();
    }
  };

  const removeSession = async (id: string) => {
    // 正在前台流式接收的那个会话不让删(流还在往界面上写);别的会话(哪怕在后台跑)可以删,
    // 后端会先置 deleted 再请求停止,收尾时不会把记录写回来
    if (store.streaming && id === store.sessionIdRef.current) return;
    await deleteSession(id).catch(() => {});
    if (id === store.sessionIdRef.current) void newSession();
    void store.refreshSessions();
  };

  /** 「加载更早的消息」:往前翻一页,插到窗口前面 */
  const loadOlder = async () => {
    const id = store.sessionIdRef.current;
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
      store.setBanner(`加载更早的消息失败: ${(err as Error).message}`);
    } finally {
      setLoadingOlder(false);
    }
  };

  /** 选择工作区:没有会话时只是本地选择(随首条消息带给后端),
   *  已有会话则立刻保存,下一轮生效 */
  const pickWorkspace = async (path: string) => {
    const id = store.sessionIdRef.current;
    // 目标分组如果被收起过,选完之后展开它,免得看不到当前会话
    const expand = (target: string) =>
      store.setCollapsedGroups((cur) => ({ ...cur, [target]: false }));
    if (!id) {
      store.setWorkspacePath(path);
      expand(path);
      setShowWorkspace(false);
      return;
    }
    try {
      const saved = await saveWorkspace(id, path);
      const next = saved.workspace || path;
      store.setWorkspacePath(next);
      expand(next);
      setShowWorkspace(false);
      store.setBanner(
        saved.is_default
          ? "已切回默认工作区（下一轮生效）"
          : `工作区已切换到 ${saved.workspace}（下一轮生效）`,
      );
      // 会话换了工作区,侧栏分组要跟着动
      void store.refreshSessions();
    } catch (err) {
      store.setBanner(`切换工作区失败: ${(err as Error).message}`);
    }
  };

  /** 切换人工审批开关(会话级,立即生效——本轮也生效) */
  const toggleApproval = async () => {
    const id = store.sessionIdRef.current;
    const next = !store.approvalRequired;
    // 还没有会话(首条消息未发出)时只改本地状态,发消息时随 /api/chat 一起带上
    if (!id) {
      store.setApprovalRequired(next);
      return;
    }
    store.setApprovalRequired(next); // 乐观更新,失败再回滚
    try {
      await setApprovalMode(id, next);
    } catch (err) {
      store.setApprovalRequired(!next);
      store.setBanner(`切换审批开关失败: ${(err as Error).message}`);
    }
  };

  /** 切换思考强度:会话级,下一轮生效(新会话随 /api/chat 带上) */
  const changeReasoning = async (next: ReasoningEffort) => {
    const id = store.sessionIdRef.current;
    const previous = store.reasoningEffort;
    store.setReasoning(next); // 乐观更新
    if (!id) return;
    try {
      await setReasoningEffort(id, next);
    } catch (err) {
      store.setReasoning(previous);
      store.setBanner(`切换思考强度失败: ${(err as Error).message}`);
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
    changeReasoning,
  };
}

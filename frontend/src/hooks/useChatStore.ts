/** 聊天页的状态容器:所有会话相关的 state / ref 集中在这里,动作 hook 通过它读写。 */

import { useRef, useState } from "react";
import type { Dispatch, MutableRefObject, SetStateAction } from "react";
import { fetchSession, fetchSessions } from "../api";
import { EMPTY_HISTORY, NEW_SESSION_EFFORT } from "../constants";
import { markAwaitingTurns, mergeIncrement } from "../utils/turns";
import type {
  ApprovalRequest,
  CompactionInfo,
  ContextUsage,
  HistoryWindow,
  ReasoningEffort,
  SessionDetail,
  SessionMeta,
  SessionUsage,
  ToolResultUpdate,
  Turn,
} from "../types";

export type ChatStore = {
  // 对话内容与状态
  turns: Turn[];
  turnsRef: MutableRefObject<Turn[]>;
  /** 用后端返回的整页历史替换当前窗口 */
  applyTurns: (next: Turn[]) => void;
  /** 在窗口前面插入更早的回合(「加载更早的消息」) */
  prependTurns: (older: Turn[]) => void;
  /** 合并一轮增量(新回合 + 回填到已有卡片的工具结果);没有变化就不动 state */
  applyIncrement: (increment: { turns?: Turn[]; tool_results?: ToolResultUpdate[] }) => void;
  /** 把某个工具卡片标成待审批(同一次挂起重复调用不会触发重渲染) */
  markAwaiting: (toolCallId: string) => void;
  /** 已加载的历史窗口(seq 范围)+ 会话消息总数 */
  history: HistoryWindow;
  historyRef: MutableRefObject<HistoryWindow>;
  setHistory: Dispatch<SetStateAction<HistoryWindow>>;
  sessionId: string;
  setSessionId: Dispatch<SetStateAction<string>>;
  sessionIdRef: MutableRefObject<string>;
  streaming: boolean;
  setStreaming: Dispatch<SetStateAction<boolean>>;
  stopping: boolean;
  setStopping: Dispatch<SetStateAction<boolean>>;
  canResume: boolean;
  setCanResume: Dispatch<SetStateAction<boolean>>;
  remoteRunning: boolean;
  setRemoteRunning: Dispatch<SetStateAction<boolean>>;
  approval: ApprovalRequest | null;
  setApproval: Dispatch<SetStateAction<ApprovalRequest | null>>;
  banner: string | null;
  setBanner: Dispatch<SetStateAction<string | null>>;
  // 上下文 / 压缩
  context: ContextUsage | null;
  setContext: Dispatch<SetStateAction<ContextUsage | null>>;
  /** 本会话累计用量(缓存命中率):后端的 session_usage 累计,压缩不影响它 */
  usage: SessionUsage | null;
  setUsage: Dispatch<SetStateAction<SessionUsage | null>>;
  summary: string;
  setSummary: Dispatch<SetStateAction<string>>;
  compaction: CompactionInfo | null;
  setCompaction: Dispatch<SetStateAction<CompactionInfo | null>>;
  compacting: boolean;
  setCompacting: Dispatch<SetStateAction<boolean>>;
  // 会话设置
  approvalRequired: boolean;
  setApprovalRequired: Dispatch<SetStateAction<boolean>>;
  reasoningEffort: ReasoningEffort;
  setReasoning: Dispatch<SetStateAction<ReasoningEffort>>;
  workspace: string;
  setWorkspacePath: Dispatch<SetStateAction<string>>;
  collapsedGroups: Record<string, boolean>;
  setCollapsedGroups: Dispatch<SetStateAction<Record<string, boolean>>>;
  // 会话列表
  sessions: SessionMeta[];
  setSessions: Dispatch<SetStateAction<SessionMeta[]>>;
  refreshSessions: () => Promise<void>;
  // 输入与附件
  input: string;
  setInput: Dispatch<SetStateAction<string>>;
  // 其他 ref
  abortRef: MutableRefObject<AbortController | null>;
  // 公共动作
  applyDetail: (detail: SessionDetail) => void;
  /** 轮询返回的状态里和上下文相关的那部分(不含历史与设置) */
  applyStatus: (status: {
    context: ContextUsage;
    summary: string;
    compaction: CompactionInfo | null;
  }) => void;
  syncActiveSession: (expectedId: string) => Promise<void>;
};

/** 建出聊天页的状态容器(组件顶层调用一次) */
export function useChatStore(): ChatStore {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [sessionId, setSessionId] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [canResume, setCanResume] = useState(false);
  const [remoteRunning, setRemoteRunning] = useState(false);
  const [approval, setApproval] = useState<ApprovalRequest | null>(null);
  const [banner, setBanner] = useState<string | null>(null);
  const [sessions, setSessions] = useState<SessionMeta[]>([]);
  const [approvalRequired, setApprovalRequired] = useState(false);
  const [reasoningEffort, setReasoning] = useState<ReasoningEffort>(NEW_SESSION_EFFORT);
  const [workspace, setWorkspacePath] = useState("");
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>({});
  const [input, setInput] = useState("");
  const [context, setContext] = useState<ContextUsage | null>(null);
  const [usage, setUsage] = useState<SessionUsage | null>(null);
  const [summary, setSummary] = useState("");
  const [compaction, setCompaction] = useState<CompactionInfo | null>(null);
  const [compacting, setCompacting] = useState(false);
  const [history, setHistory] = useState<HistoryWindow>(EMPTY_HISTORY);

  const sessionIdRef = useRef("");
  const turnsRef = useRef<Turn[]>([]);
  const abortRef = useRef<AbortController | null>(null);
  const historyRef = useRef<HistoryWindow>(EMPTY_HISTORY);
  turnsRef.current = turns;
  sessionIdRef.current = sessionId;
  historyRef.current = history;

  const applyTurns = (next: Turn[]) => {
    turnsRef.current = next;
    setTurns(next);
  };

  const prependTurns = (older: Turn[]) => {
    if (older.length === 0) return;
    applyTurns([...older, ...turnsRef.current]);
  };

  const applyIncrement = (increment: {
    turns?: Turn[];
    tool_results?: ToolResultUpdate[];
  }) => {
    const next = mergeIncrement(turnsRef.current, increment);
    if (next !== null) applyTurns(next);
  };

  const markAwaiting = (toolCallId: string) => {
    const next = markAwaitingTurns(turnsRef.current, toolCallId);
    if (next !== turnsRef.current) applyTurns(next);
  };

  const refreshSessions = async () => {
    await fetchSessions().then(setSessions).catch(() => {});
  };

  /** 用会话详情里的上下文/摘要/压缩记录刷新本地状态 */
  const applyDetail = (detail: SessionDetail) => {
    setContext(detail.context ?? null);
    setUsage(detail.usage ?? null);
    setSummary(detail.summary ?? "");
    setCompaction(detail.compaction ?? null);
    setApprovalRequired(Boolean(detail.approval_required));
    if (detail.reasoning_effort) setReasoning(detail.reasoning_effort);
    if (detail.workspace) setWorkspacePath(detail.workspace);
  };

  /** 轮询返回的状态:只刷上下文/摘要/压缩记录,不动历史(历史走增量) */
  const applyStatus = (status: {
    context: ContextUsage;
    summary: string;
    compaction: CompactionInfo | null;
    usage?: SessionUsage;
  }) => {
    setContext(status.context ?? null);
    if (status.usage) setUsage(status.usage);
    setSummary(status.summary ?? "");
    setCompaction(status.compaction ?? null);
  };

  /** 流结束后用后端流水对齐已加载的窗口(从窗口第一条开始取,不重传没加载的部分) */
  const syncActiveSession = async (expectedId: string) => {
    if (!expectedId || sessionIdRef.current !== expectedId) return;
    try {
      const firstSeq = historyRef.current.first_seq;
      const detail = await fetchSession(
        expectedId,
        firstSeq > 0 ? { fromSeq: firstSeq } : {},
      );
      if (sessionIdRef.current !== expectedId) return;
      applyTurns(detail.turns);
      setHistory((cur) => ({
        ...cur,
        total: detail.history.total,
        first_seq: detail.history.first_seq || cur.first_seq,
        last_seq: detail.history.last_seq || cur.last_seq,
      }));
      applyDetail(detail);
      setCanResume(detail.can_resume);
      setApproval(detail.pending_approval ?? null);
      setRemoteRunning(detail.status === "running");
    } catch {
      // 会话可能已被删除或网络异常,保留当前界面内容
    }
  };

  return {
    turns, turnsRef, applyTurns, prependTurns, applyIncrement, markAwaiting,
    history, historyRef, setHistory,
    sessionId, setSessionId, sessionIdRef,
    streaming, setStreaming, stopping, setStopping,
    canResume, setCanResume, remoteRunning, setRemoteRunning,
    approval, setApproval, banner, setBanner,
    context, setContext, usage, setUsage, summary, setSummary, compaction, setCompaction,
    compacting, setCompacting,
    approvalRequired, setApprovalRequired, reasoningEffort, setReasoning,
    workspace, setWorkspacePath, collapsedGroups, setCollapsedGroups,
    sessions, setSessions, refreshSessions,
    input, setInput, abortRef,
    applyDetail, applyStatus, syncActiveSession,
  };
}

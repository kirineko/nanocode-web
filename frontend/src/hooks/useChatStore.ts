/** 聊天页的状态容器:所有会话相关的 state / ref 集中在这里,动作 hook 通过它读写。 */

import { useRef, useState } from "react";
import type { Dispatch, MutableRefObject, SetStateAction } from "react";
import { fetchSession, fetchSessions } from "../api";
import { NEW_SESSION_EFFORT } from "../constants";
import type {
  ApprovalRequest,
  CompactionInfo,
  ContextUsage,
  ReasoningEffort,
  SessionDetail,
  SessionMeta,
  Turn,
} from "../types";

export type ChatStore = {
  // 对话内容与状态
  turns: Turn[];
  turnsRef: MutableRefObject<Turn[]>;
  applyTurns: (next: Turn[]) => void;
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
  const [summary, setSummary] = useState("");
  const [compaction, setCompaction] = useState<CompactionInfo | null>(null);
  const [compacting, setCompacting] = useState(false);

  const sessionIdRef = useRef("");
  const turnsRef = useRef<Turn[]>([]);
  const abortRef = useRef<AbortController | null>(null);
  turnsRef.current = turns;
  sessionIdRef.current = sessionId;

  const applyTurns = (next: Turn[]) => {
    turnsRef.current = next;
    setTurns(next);
  };

  const refreshSessions = async () => {
    await fetchSessions().then(setSessions).catch(() => {});
  };

  /** 用会话详情里的上下文/摘要/压缩记录刷新本地状态 */
  const applyDetail = (detail: SessionDetail) => {
    setContext(detail.context ?? null);
    setSummary(detail.summary ?? "");
    setCompaction(detail.compaction ?? null);
    setApprovalRequired(Boolean(detail.approval_required));
    if (detail.reasoning_effort) setReasoning(detail.reasoning_effort);
    if (detail.workspace) setWorkspacePath(detail.workspace);
  };

  /** 流结束后从 checkpoint 对齐真实历史与可恢复状态 */
  const syncActiveSession = async (expectedId: string) => {
    if (!expectedId || sessionIdRef.current !== expectedId) return;
    try {
      const detail = await fetchSession(expectedId);
      if (sessionIdRef.current !== expectedId) return;
      applyTurns(detail.turns);
      applyDetail(detail);
      setCanResume(detail.can_resume);
      setApproval(detail.pending_approval ?? null);
      setRemoteRunning(detail.status === "running");
    } catch {
      // 会话可能已被删除或网络异常,保留当前界面内容
    }
  };

  return {
    turns, turnsRef, applyTurns,
    sessionId, setSessionId, sessionIdRef,
    streaming, setStreaming, stopping, setStopping,
    canResume, setCanResume, remoteRunning, setRemoteRunning,
    approval, setApproval, banner, setBanner,
    context, setContext, summary, setSummary, compaction, setCompaction,
    compacting, setCompacting,
    approvalRequired, setApprovalRequired, reasoningEffort, setReasoning,
    workspace, setWorkspacePath, collapsedGroups, setCollapsedGroups,
    sessions, setSessions, refreshSessions,
    input, setInput, abortRef,
    applyDetail, syncActiveSession,
  };
}

import { useEffect, useRef, useState } from "react";
import {
  approveStream,
  chatStream,
  compactStream,
  deleteSession,
  fetchHealth,
  fetchSession,
  fetchSessions,
  resumeStream,
  setApprovalMode,
  stopRun,
} from "./api";
import type { AgentEvent } from "./api";
import { ApprovalModal } from "./ApprovalModal";
import { ApprovalToggle } from "./ApprovalToggle";
import { ContextBar } from "./ContextBar";
import { Markdown } from "./Markdown";
import { ToolCard } from "./ToolCard";
import type {
  ApprovalRequest,
  CompactionInfo,
  ContextUsage,
  Health,
  Part,
  SessionDetail,
  SessionMeta,
  TextPart,
  ToolPart,
  Turn,
} from "./types";

const CANCELLED_RESULT = "error: cancelled by user";

/** token 事件的合并间隔(毫秒):模型每秒会推几十个 token,逐个 setState 会把渲染打满 */
const TOKEN_FLUSH_MS = 80;
/** 距底部多少像素以内算"贴底"(超过就不自动跟随滚动) */
const BOTTOM_THRESHOLD = 60;

/** 路径只保留最后两段(顶栏空间有限),完整路径放在 title 里 */
function shortenPath(path: string, keep = 2): string {
  const parts = path.split("/").filter(Boolean);
  if (parts.length <= keep) return path;
  return `…/${parts.slice(-keep).join("/")}`;
}

/** 后端尚未返回 context 事件时的占位(字段会被事件里的实际值覆盖) */
const DEFAULT_CONTEXT: ContextUsage = {
  tokens: 0,
  window: 1_000_000,
  percent: 0,
  auto_compact_percent: 40,
  messages: 0,
  has_summary: false,
  exact: false,
  input_tokens: 0,
  output_tokens: 0,
  cache_read: 0,
};

/** 会话列表里的时间显示:今天只显示时分,更早显示月日 */
function formatTime(seconds: number): string {
  const date = new Date(seconds * 1000);
  const sameDay = date.toDateString() === new Date().toDateString();
  return sameDay
    ? date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleDateString("zh-CN", { month: "2-digit", day: "2-digit" });
}

/** 把仍是 running / paused / 待审批 的工具卡片标记为已取消(放弃任务/发送新消息前清理) */
function cancelRunningTurns(turns: Turn[]): Turn[] {
  return turns.map((turn) => ({
    ...turn,
    parts: turn.parts.map((part) =>
      part.kind === "tool" && (part.running || part.paused || part.awaiting)
        ? {
            ...part,
            running: false,
            paused: false,
            awaiting: false,
            cancelled: true,
            result: part.result ?? CANCELLED_RESULT,
          }
        : part,
    ),
  }));
}

function cancelRunningParts(parts: Part[]) {
  for (const part of parts) {
    if (part.kind === "tool" && (part.running || part.paused || part.awaiting)) {
      part.running = false;
      part.paused = false;
      part.awaiting = false;
      part.cancelled = true;
      if (part.result === undefined) part.result = CANCELLED_RESULT;
    }
  }
}

/** 把某个工具卡片标成「待审批」(不再转圈,等待用户在弹窗里决定) */
function markAwaitingTurns(turns: Turn[], id: string): Turn[] {
  return turns.map((turn) => ({
    ...turn,
    parts: turn.parts.map((part) =>
      part.kind === "tool" && part.id === id
        ? { ...part, running: false, paused: false, awaiting: true }
        : part,
    ),
  }));
}

function pauseRunningParts(parts: Part[]) {
  for (const part of parts) {
    if (part.kind === "tool" && part.running) {
      part.running = false;
      part.paused = true;
    }
  }
}

function pauseRunningTurns(turns: Turn[]): Turn[] {
  return turns.map((turn) => ({
    ...turn,
    parts: turn.parts.map((part) =>
      part.kind === "tool" && part.running
        ? { ...part, running: false, paused: true }
        : part,
    ),
  }));
}

/** 恢复运行前把已暂停的卡片切回运行中,等待 tool_end 回填真实结果 */
function resumePausedTurns(turns: Turn[]): Turn[] {
  return turns.map((turn) => ({
    ...turn,
    parts: turn.parts.map((part) =>
      part.kind === "tool" && part.paused
        ? { ...part, running: true, paused: false }
        : part,
    ),
  }));
}

function findToolPart(turns: Turn[], id: string): ToolPart | undefined {
  for (const turn of turns) {
    for (const part of turn.parts) {
      if (part.kind === "tool" && part.id === id) return part;
    }
  }
  return undefined;
}

export default function App() {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [canResume, setCanResume] = useState(false);
  const [remoteRunning, setRemoteRunning] = useState(false);
  const [health, setHealth] = useState<Health | null>(null);
  const [banner, setBanner] = useState<string | null>(null);
  const [sessions, setSessions] = useState<SessionMeta[]>([]);
  const [sessionId, setSessionId] = useState("");
  const [approval, setApproval] = useState<ApprovalRequest | null>(null);
  const [approvalRequired, setApprovalRequired] = useState(false);
  const [context, setContext] = useState<ContextUsage | null>(null);
  const [summary, setSummary] = useState("");
  const [compaction, setCompaction] = useState<CompactionInfo | null>(null);
  const [compacting, setCompacting] = useState(false);
  const [showSummary, setShowSummary] = useState(false);

  const sessionIdRef = useRef("");
  const turnsRef = useRef<Turn[]>([]);
  const chatRef = useRef<HTMLElement>(null);
  const atBottomRef = useRef(true);
  const abortRef = useRef<AbortController | null>(null);

  turnsRef.current = turns;
  sessionIdRef.current = sessionId;

  const applyTurns = (next: Turn[]) => {
    turnsRef.current = next;
    setTurns(next);
  };

  const refreshSessions = async () => {
    await fetchSessions()
      .then(setSessions)
      .catch(() => {});
  };

  /** 用会话详情里的上下文/摘要/压缩记录刷新本地状态 */
  const applyDetail = (detail: SessionDetail) => {
    setContext(detail.context ?? null);
    setSummary(detail.summary ?? "");
    setCompaction(detail.compaction ?? null);
    setApprovalRequired(Boolean(detail.approval_required));
  };

  useEffect(() => {
    fetchHealth()
      .then(setHealth)
      .catch(() => setBanner("无法连接后端服务"));
    void refreshSessions();
  }, []);

  /** 记录用户是否停在底部:上翻看历史时不要被强行拉回底部 */
  const onChatScroll = () => {
    const el = chatRef.current;
    if (!el) return;
    atBottomRef.current =
      el.scrollHeight - el.scrollTop - el.clientHeight < BOTTOM_THRESHOLD;
  };

  // 内容增长时自动跟随到底部。
  // 这里用瞬时滚动(scrollTop)而不是 scrollIntoView({behavior:"smooth"}):
  // 流式期间内容每几十毫秒就增长一次,平滑滚动动画会被反复打断、重新发起,
  // 视口一直处于"追不上又被打断"的状态,看起来就是抖动。
  useEffect(() => {
    const el = chatRef.current;
    if (!el || !atBottomRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [turns]);

  // 打开的历史会话仍在后台运行时,轮询同步进度,结束后自动对齐完整历史
  useEffect(() => {
    if (!remoteRunning || !sessionId) return;
    const timer = window.setInterval(() => {
      const id = sessionIdRef.current;
      if (!id) return;
      fetchSession(id)
        .then((detail) => {
          if (sessionIdRef.current !== id) return;
          applyTurns(detail.turns);
          applyDetail(detail);
          if (detail.status !== "running") {
            setRemoteRunning(false);
            setCanResume(detail.can_resume);
            setApproval(detail.pending_approval ?? null);
            setBanner(null);
            void refreshSessions();
          }
        })
        .catch(() => {});
    }, 1500);
    return () => window.clearInterval(timer);
  }, [remoteRunning, sessionId]);

  // 侧栏里有后台运行的会话时,定时刷新列表状态
  useEffect(() => {
    if (streaming || !sessions.some((s) => s.status === "running")) return;
    const timer = window.setInterval(() => void refreshSessions(), 2500);
    return () => window.clearInterval(timer);
  }, [sessions, streaming]);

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

  /** 事件流 -> 助手回合 parts 的增量应用 */
  const eventHandler = (parts: Part[]) => {
    const commit = () => {
      const prev = turnsRef.current;
      applyTurns([
        ...prev.slice(0, -1),
        { role: "assistant", parts: [...parts] },
      ]);
    };

    // token 节流:模型每秒会推几十个 token 事件(平均每个只有 2 个字符),
    // 每个都 setState 会让整段 Markdown 重新解析几十次、滚动也重启几十次。
    // 这里先累加到 pendingText,最多每 TOKEN_FLUSH_MS 提交一次。
    let pendingText = "";
    let flushTimer: number | null = null;
    const flushTokens = () => {
      if (flushTimer !== null) {
        window.clearTimeout(flushTimer);
        flushTimer = null;
      }
      if (!pendingText) return;
      const last = parts[parts.length - 1];
      if (last?.kind === "text") last.text += pendingText;
      else parts.push({ kind: "text", text: pendingText });
      pendingText = "";
      commit();
    };

    return (event: AgentEvent) => {
      // 其他事件(token 之外)先落地待提交的文本,保证显示顺序不打乱
      if (event.type !== "token") flushTokens();
      switch (event.type) {
        case "meta":
          sessionIdRef.current = event.session_id;
          setSessionId(event.session_id);
          // 后端建库发生在请求开始时,这里刷新一次让新会话立刻出现在侧栏
          void refreshSessions();
          break;
        case "token": {
          pendingText += event.content;
          if (flushTimer === null) {
            flushTimer = window.setTimeout(() => {
              flushTimer = null;
              flushTokens();
            }, TOKEN_FLUSH_MS);
          }
          break;
        }
        case "tool_start": {
          let tool = parts.find(
            (p): p is ToolPart => p.kind === "tool" && p.id === event.id,
          );
          // resume 可能重放已有工具调用:按 id 去重,更新原卡片而不是新建
          if (!tool) tool = findToolPart(turnsRef.current, event.id);
          if (tool) {
            tool.name = event.name;
            tool.args = event.args;
            tool.running = true;
            tool.paused = false;
            tool.awaiting = false;
            tool.cancelled = false;
            delete tool.result;
          } else {
            tool = {
              kind: "tool",
              id: event.id,
              name: event.name,
              args: event.args,
              running: true,
            };
            parts.push(tool);
          }
          commit();
          break;
        }
        case "tool_end": {
          let tool = parts.find(
            (p): p is ToolPart => p.kind === "tool" && p.id === event.id,
          );
          if (!tool) tool = findToolPart(turnsRef.current, event.id);
          if (tool) {
            tool.result = event.result;
            tool.running = false;
            tool.paused = false;
            tool.awaiting = false;
            tool.cancelled = Boolean(
              event.cancelled || event.result === CANCELLED_RESULT,
            );
            commit();
          }
          break;
        }
        case "approval_request": {
          // 工具被审批闸门挂住:卡片标成待审批(不再转圈),弹出审批窗口
          const tool = parts.find(
            (p): p is ToolPart => p.kind === "tool" && p.id === event.id,
          );
          if (tool) {
            tool.running = false;
            tool.paused = false;
            tool.awaiting = true;
            commit();
          } else {
            applyTurns(markAwaitingTurns(turnsRef.current, event.id));
          }
          setApproval({ id: event.id, name: event.name, args: event.args });
          break;
        }
        case "stopped": {
          if (event.resumable) {
            pauseRunningParts(parts);
            const prev = pauseRunningTurns(turnsRef.current);
            applyTurns([
              ...prev.slice(0, -1),
              { role: "assistant", parts: [...parts] },
            ]);
          } else {
            cancelRunningParts(parts);
            const prev = cancelRunningTurns(turnsRef.current);
            applyTurns([
              ...prev.slice(0, -1),
              { role: "assistant", parts: [...parts] },
            ]);
          }
          if (event.resumable !== undefined) setCanResume(event.resumable);
          break;
        }
        case "context":
          // 后端估算的上下文占用:每次模型调用/压缩后更新
          setContext((prev) => ({ ...(prev ?? DEFAULT_CONTEXT), ...event.context }));
          break;
        case "compacting":
          setCompacting(true);
          setBanner(
            event.manual
              ? "正在压缩上下文…"
              : "上下文接近上限，正在自动压缩历史…",
          );
          break;
        case "compaction": {
          setCompacting(false);
          if (event.skipped) {
            setBanner("历史太短，没有可压缩的内容");
          } else {
            setBanner(
              `已压缩 ${event.summarized} 条旧消息，保留最近 ${event.kept} 条` +
                `（上下文 ${event.tokens_before} → ${event.tokens_after} tokens）`,
            );
            void refreshSessions();
          }
          break;
        }
        case "error":
          setCompacting(false);
          setBanner(event.content);
          break;
        case "done":
          setCompacting(false);
          break;
      }
    };
  };

  const send = async () => {
    const message = input.trim();
    if (!message || streaming || remoteRunning) return;
    if (approval) {
      // 有待审批的工具调用:继续发消息会让挂起的审批失效,先确认
      if (!window.confirm("有工具调用等待人工审批，放弃它并发送新消息？")) return;
      setApproval(null);
    } else if (
      canResume &&
      !window.confirm("仍有未完成的中断点，放弃它并发送新消息？")
    ) {
      return;
    }
    setInput("");
    setBanner(null);
    setCanResume(false);
    setStopping(false);
    setStreaming(true);
    // 用户主动发消息:即使刚才翻过历史,也重新跟随到底部
    atBottomRef.current = true;

    // 清理上一轮可能残留的 running 卡片,追加用户消息 + 空的助手回合
    const before = turnsRef.current;
    const cleaned = cancelRunningTurns(turnsRef.current);
    applyTurns([
      ...cleaned,
      { role: "user", parts: [{ kind: "text", text: message }] },
      { role: "assistant", parts: [] },
    ]);

    const parts: Part[] = [];
    const abort = new AbortController();
    abortRef.current = abort;

    // 一个事件都没收到 = 请求根本没被受理(如 409 该会话正在后台运行)
    let gotEvent = false;
    const handle = eventHandler(parts);
    try {
      await chatStream(
        message,
        sessionIdRef.current,
        approvalRequired,
        (event) => {
          gotEvent = true;
          handle(event);
        },
        abort.signal,
      );
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        setBanner(`请求失败: ${(err as Error).message}`);
        if (!gotEvent) {
          // 回滚乐观追加的回合,并把输入还给用户,避免白打一遍字
          applyTurns(before);
          setInput((cur) => cur || message);
        }
      }
    } finally {
      // 若用户已切到新会话并发了新请求,不要覆盖新请求的状态
      if (abortRef.current === abort) {
        abortRef.current = null;
        setStreaming(false);
        setStopping(false);
        // 新会话落库 / updated_at 变化 / 完整历史与可恢复状态对齐
        await syncActiveSession(sessionIdRef.current);
        void refreshSessions();
      }
    }
  };

  /** 人工审批:批准或拒绝待审批的工具调用(bash / write / edit) */
  const decide = async (approved: boolean) => {
    const id = sessionIdRef.current;
    const request = approval;
    if (!id || !request || streaming || remoteRunning) return;
    setApproval(null);
    setBanner(null);
    setCanResume(false);
    setStopping(false);
    setStreaming(true);
    atBottomRef.current = true; // 用户主动操作:重新跟随到底部

    // 审批通过后工具才真正执行,后端会继续这一轮的后续步骤(新的助手回合)。
    // 待审批的卡片不清理:tool_end 会回来更新它的结果
    applyTurns([...turnsRef.current, { role: "assistant", parts: [] }]);

    const parts: Part[] = [];
    const abort = new AbortController();
    abortRef.current = abort;

    try {
      await approveStream(
        id,
        approved ? "approve" : "reject",
        request.id,
        eventHandler(parts),
        abort.signal,
      );
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        setBanner(`审批失败: ${(err as Error).message}`);
      }
    } finally {
      if (abortRef.current === abort) {
        abortRef.current = null;
        setStreaming(false);
        setStopping(false);
        await syncActiveSession(id);
        void refreshSessions();
      }
    }
  };

  /** 从 checkpoint 恢复被停止的运行 */
  const resume = async () => {
    if (streaming || remoteRunning || !canResume || approval) return;
    const id = sessionIdRef.current;
    if (!id) return;
    setBanner(null);
    setCanResume(false);
    setStopping(false);
    setStreaming(true);
    atBottomRef.current = true; // 用户主动操作:重新跟随到底部

    try {
      // 继续前先用 checkpoint 的真实历史对齐(补齐半截回答、避免重复卡片)
      const detail = await fetchSession(id);
      if (sessionIdRef.current !== id) return;
      if (!detail.can_resume) {
        applyTurns(detail.turns);
        applyDetail(detail);
        setCanResume(false);
        setStreaming(false);
        setBanner("没有可恢复的中断点");
        return;
      }
      if (detail.pending_approval) {
        // 挂起的是人工审批:交给弹窗处理,不要用 input=None 空转
        applyTurns(detail.turns);
        applyDetail(detail);
        setApproval(detail.pending_approval);
        setCanResume(true);
        setStreaming(false);
        return;
      }
      applyTurns([
        ...resumePausedTurns(detail.turns),
        { role: "assistant", parts: [] },
      ]);
      applyDetail(detail);
    } catch (err) {
      setStreaming(false);
      setBanner(`恢复失败: ${(err as Error).message}`);
      return;
    }

    const parts: Part[] = [];
    const abort = new AbortController();
    abortRef.current = abort;

    try {
      await resumeStream(id, eventHandler(parts), abort.signal);
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        setBanner(`恢复失败: ${(err as Error).message}`);
      }
    } finally {
      if (abortRef.current === abort) {
        abortRef.current = null;
        setStreaming(false);
        setStopping(false);
        await syncActiveSession(id);
        void refreshSessions();
      }
    }
  };

  const stop = async () => {
    if (stopping) return;
    setStopping(true);
    try {
      await stopRun(sessionIdRef.current);
    } catch (err) {
      setStopping(false);
      setBanner(`停止失败: ${(err as Error).message}`);
    }
  };

  /** 切换人工审批开关(会话级,立即生效——本轮也生效) */
  const toggleApproval = async () => {
    const id = sessionIdRef.current;
    const next = !approvalRequired;
    // 还没有会话(首条消息未发出)时只改本地状态,发消息时随 /api/chat 一起带上
    if (!id) {
      setApprovalRequired(next);
      return;
    }
    setApprovalRequired(next); // 乐观更新,失败再回滚
    try {
      await setApprovalMode(id, next);
    } catch (err) {
      setApprovalRequired(!next);
      setBanner(`切换审批开关失败: ${(err as Error).message}`);
    }
  };

  /** 主动压缩上下文:把旧消息换成摘要(可填压缩重点,留空则整体压缩) */
  const compact = async () => {
    const id = sessionIdRef.current;
    if (!id || streaming || remoteRunning || compacting) return;
    if (canResume) {
      setBanner("该会话有未完成的任务，请先继续运行或停止后再压缩");
      return;
    }
    const focus = window.prompt(
      "压缩重点（可留空）：例如「只保留与登录相关的改动」",
      "",
    );
    if (focus === null) return; // 用户取消

    setBanner(null);
    setCompacting(true);
    const abort = new AbortController();
    abortRef.current = abort;
    try {
      await compactStream(
        id,
        focus.trim(),
        (event) => {
          switch (event.type) {
            case "context":
              setContext((prev) => ({
                ...(prev ?? DEFAULT_CONTEXT),
                ...event.context,
              }));
              break;
            case "compacting":
              setBanner("正在压缩上下文…");
              break;
            case "compaction":
              setCompacting(false);
              if (event.skipped) {
                setBanner("历史太短，没有可压缩的内容");
              } else {
                setBanner(
                  `已压缩 ${event.summarized} 条旧消息，保留最近 ${event.kept} 条` +
                    `（上下文 ${event.tokens_before} → ${event.tokens_after} tokens）`,
                );
              }
              break;
            case "error":
              setBanner(event.content);
              break;
          }
        },
        abort.signal,
      );
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        setBanner(`压缩失败: ${(err as Error).message}`);
      }
    } finally {
      if (abortRef.current === abort) {
        abortRef.current = null;
        setCompacting(false);
        // 压缩改写了 checkpoint 里的历史(删除旧消息),刷新界面与上下文条
        await syncActiveSession(id);
        void refreshSessions();
      }
    }
  };

  /** 开启全新会话:先让后台停止,再断开前端流 */
  const newSession = async () => {
    const id = sessionIdRef.current;
    if (id) {
      await stopRun(id).catch(() => {});
    }
    abortRef.current?.abort();
    setSessionId("");
    sessionIdRef.current = "";
    applyTurns([]);
    setBanner(null);
    setCanResume(false);
    setStopping(false);
    setStreaming(false);
    setRemoteRunning(false);
    setApproval(null);
    setApprovalRequired(false); // 新会话默认不审批(与后端 storage.DEFAULT_APPROVAL 一致)
    setContext(null);
    setSummary("");
    setCompaction(null);
    setCompacting(false);
    setShowSummary(false);
    atBottomRef.current = true;
  };

  /** 从 SQLite 加载历史会话 */
  const openSession = async (id: string) => {
    if (streaming || id === sessionIdRef.current) return;
    setBanner(null);
    try {
      const detail = await fetchSession(id);
      setSessionId(detail.session_id);
      sessionIdRef.current = detail.session_id;
      applyTurns(detail.turns);
      applyDetail(detail);
      setCanResume(detail.can_resume);
      setApproval(detail.pending_approval ?? null);
      setCompacting(false);
      setShowSummary(false);
      setStopping(false);
      setRemoteRunning(detail.status === "running");
      // 切到另一个会话:重新跟随到底部
      atBottomRef.current = true;
      if (detail.status === "running") {
        setBanner("该会话正在后台运行，完成后会自动刷新历史。");
      }
    } catch (err) {
      setBanner(`加载会话失败: ${(err as Error).message}`);
      void refreshSessions();
    }
  };

  const removeSession = async (id: string) => {
    if (streaming) return;
    await deleteSession(id).catch(() => {});
    if (id === sessionIdRef.current) void newSession();
    void refreshSessions();
  };

  return (
    <div className="app">
      <aside className="sidebar">
        <button className="new-chat-btn" onClick={() => void newSession()}>
          ＋ 新会话
        </button>
        <div className="session-list">
          {sessions.length === 0 && <div className="session-empty">暂无历史会话</div>}
          {sessions.map((s) => (
            <div
              key={s.session_id}
              className={`session-item ${s.session_id === sessionId ? "active" : ""}`}
              onClick={() => void openSession(s.session_id)}
            >
              <div className="session-title">{s.title || "新会话"}</div>
              <div className="session-meta">
                <span>{formatTime(s.updated_at)}</span>
                {s.status === "running" && (
                  <span className="tag running">运行中</span>
                )}
                {s.status === "stopped" && <span className="tag">待恢复</span>}
                <button
                  className="session-del"
                  title="删除会话"
                  onClick={(e) => {
                    e.stopPropagation();
                    void removeSession(s.session_id);
                  }}
                  disabled={streaming}
                >
                  ×
                </button>
              </div>
            </div>
          ))}
        </div>
      </aside>

      <div className="main">
        <header className="header">
          <div className="header-title">
            <span className="logo">⏺</span> coding-agent
            {health && (
              <span
                className="badge"
                title={`${health.model} · ${health.cwd}`}
              >
                {health.model} · {shortenPath(health.cwd)}
                {!health.has_api_key && <em className="warn"> · 缺少 API Key</em>}
              </span>
            )}
          </div>
          <div className="header-right">
            {sessionId && (
              <ContextBar
                context={context}
                compacting={compacting}
                compaction={compaction}
                summary={summary}
                showSummary={showSummary}
                onToggleSummary={() => setShowSummary((v) => !v)}
                onCompact={() => void compact()}
                disabled={streaming || remoteRunning}
              />
            )}
            <ApprovalToggle
              enabled={approvalRequired}
              onToggle={() => void toggleApproval()}
              disabled={approval !== null}
              hint={
                approval
                  ? "请先批准或拒绝等待中的工具调用"
                  : sessionId
                    ? undefined
                    : "发送第一条消息时会带上当前开关状态"
              }
            />
          </div>
        </header>

        <main className="chat" ref={chatRef} onScroll={onChatScroll}>
          {turns.length === 0 && (
            <div className="empty">
              向 Agent 提问,它可以读写文件、执行命令来帮你完成编码任务。
            </div>
          )}
          {turns.map((turn, i) => (
            <div key={i} className={`turn ${turn.role}`}>
              {turn.role === "user" ? (
                <div className="user-bubble">{(turn.parts[0] as TextPart).text}</div>
              ) : (
                <div className="assistant-parts">
                  {turn.parts.map((part, j) =>
                    part.kind === "text" ? (
                      part.text ? (
                        <div
                          key={j}
                          className={`assistant-text ${
                            streaming &&
                            i === turns.length - 1 &&
                            j === turn.parts.length - 1
                              ? "streaming"
                              : ""
                          }`}
                        >
                          <Markdown text={part.text} />
                        </div>
                      ) : null
                    ) : (
                      <ToolCard key={part.id || j} part={part} />
                    ),
                  )}
                </div>
              )}
            </div>
          ))}
          {canResume && !streaming && !remoteRunning && !approval && (
            <div className="resume-hint">
              检测到上次运行有未完成的步骤,可从检查点继续。
              <button className="resume-btn" onClick={() => void resume()}>
                ▶ 继续运行
              </button>
            </div>
          )}
          {banner && <div className="banner">{banner}</div>}
        </main>

        <footer className="composer">
          <textarea
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                void send();
              }
            }}
            placeholder={
              remoteRunning
                ? "该会话正在后台运行…"
                : "输入消息,Enter 发送,Shift+Enter 换行"
            }
            rows={2}
            disabled={streaming || remoteRunning}
          />
          {streaming ? (
            <button
              className="stop-btn"
              onClick={() => void stop()}
              disabled={stopping}
            >
              {stopping ? "正在停止…" : "■ 停止"}
            </button>
          ) : (
            <button
              className="send-btn"
              onClick={() => void send()}
              disabled={!input.trim() || remoteRunning}
            >
              发送
            </button>
          )}
        </footer>
      </div>

      {approval && (
        <ApprovalModal
          request={approval}
          busy={streaming}
          onDecide={(approved) => void decide(approved)}
        />
      )}
    </div>
  );
}

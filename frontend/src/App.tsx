import { useEffect, useMemo, useRef, useState } from "react";
import type { ClipboardEvent, DragEvent } from "react";
import {
  approveStream,
  chatStream,
  compactStream,
  deleteSession,
  fetchConfig,
  fetchHealth,
  fetchSession,
  fetchSessions,
  resumeStream,
  saveWorkspace,
  setApprovalMode,
  setReasoningEffort,
  stopRun,
} from "./api";
import type { AgentEvent } from "./api";
import { ApprovalModal } from "./ApprovalModal";
import { ApprovalToggle } from "./ApprovalToggle";
import { ConfigPanel } from "./ConfigPanel";
import { ContextBar } from "./ContextBar";
import { JobsDrawer } from "./JobsDrawer";
import { Logo } from "./Logo";
import { Markdown } from "./Markdown";
import { ReasoningBlock } from "./ReasoningBlock";
import { ToolCard } from "./ToolCard";
import { WorkspacePicker } from "./WorkspacePicker";
import type {
  ApprovalRequest,
  CompactionInfo,
  ConfigView,
  ContextUsage,
  Health,
  Part,
  ReasoningEffort,
  SessionDetail,
  SessionMeta,
  ToolPart,
  Turn,
} from "./types";

const CANCELLED_RESULT = "error: cancelled by user";

/** token 事件的合并间隔(毫秒):模型每秒会推几十个 token,逐个 setState 会把渲染打满 */
const TOKEN_FLUSH_MS = 80;
/** 距底部多少像素以内算"贴底"(超过就不自动跟随滚动) */
const BOTTOM_THRESHOLD = 60;

/** 一张待发送的图片 */
type PendingImage = {
  id: string;
  /** data URL */
  url: string;
  name: string;
};

/** 前端先按这个上限压缩图片,避免把几十 MB 的原图塞进请求体和 checkpoint */
const MAX_IMAGE_EDGE = 1600; // 最长边像素
const MAX_IMAGE_BYTES = 1_500_000; // 超过这个体积就重新编码
const MAX_ATTACHMENTS = 6; // 一条消息最多带几张图

// 选项文案尽量短:原生 select 的宽度由最长选项决定,写「关闭思考」会把整个胶囊撑宽
const EFFORT_LABELS: Record<ReasoningEffort, string> = {
  none: "关",
  low: "低",
  high: "高",
  max: "最高",
};

const EFFORT_HINTS: Record<ReasoningEffort, string> = {
  none: "关闭思考:直接回答,最快",
  low: "低强度思考",
  high: "高强度思考(默认)",
  max: "最高强度思考:最慢也最准",
};

/** 读文件为 data URL */
function readAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(new Error("读取图片失败"));
    reader.readAsDataURL(file);
  });
}

/** 把图片压到最长边 MAX_IMAGE_EDGE、JPEG 质量 0.85(体积大或尺寸超限时才做) */
function compressImage(dataUrl: string): Promise<string> {
  return new Promise((resolve) => {
    const img = new Image();
    img.onload = () => {
      const scale = Math.min(1, MAX_IMAGE_EDGE / Math.max(img.width, img.height));
      const width = Math.max(1, Math.round(img.width * scale));
      const height = Math.max(1, Math.round(img.height * scale));
      const canvas = document.createElement("canvas");
      canvas.width = width;
      canvas.height = height;
      const ctx = canvas.getContext("2d");
      if (!ctx) {
        resolve(dataUrl);
        return;
      }
      // 透明 PNG 转 JPEG 会发黑,先铺一层白底
      ctx.fillStyle = "#fff";
      ctx.fillRect(0, 0, width, height);
      ctx.drawImage(img, 0, 0, width, height);
      resolve(canvas.toDataURL("image/jpeg", 0.85));
    };
    img.onerror = () => resolve(dataUrl);
    img.src = dataUrl;
  });
}

/** 把用户选的图片文件变成可以直接发给后端的 data URL */
async function prepareImage(file: File): Promise<string> {
  if (!file.type.startsWith("image/")) {
    throw new Error("只能添加图片文件");
  }
  const dataUrl = await readAsDataUrl(file);
  if (file.size <= MAX_IMAGE_BYTES) return dataUrl;
  return compressImage(dataUrl);
}


/** 工作区的短名字:取路径最后一段(完整路径放在 title 里) */
function workspaceLabel(path: string): string {
  const parts = path.split("/").filter(Boolean);
  return parts.length ? parts[parts.length - 1] : path || "默认工作区";
}

/** 一个工作区分组(侧栏按工作区归拢会话) */
type WorkspaceGroup = {
  /** 绝对路径(空串代表默认工作区) */
  path: string;
  /** 短名字(路径最后一段) */
  label: string;
  sessions: SessionMeta[];
};

/** 把会话按工作区归拢:当前工作区排最前,其余按最近活动时间排 */
function groupByWorkspace(
  sessions: SessionMeta[],
  current: string,
  defaultPath: string,
): WorkspaceGroup[] {
  const groups = new Map<string, SessionMeta[]>();
  for (const session of sessions) {
    const key = session.workspace || defaultPath || "";
    const list = groups.get(key);
    if (list) list.push(session);
    else groups.set(key, [session]);
  }
  // 当前工作区即使还没有会话也列出来,方便在这里开第一个会话
  if (current && !groups.has(current)) groups.set(current, []);
  return [...groups.entries()]
    .map(([path, items]) => ({
      path,
      label: workspaceLabel(path),
      sessions: items,
    }))
    .sort((a, b) => {
      if (a.path === current) return -1;
      if (b.path === current) return 1;
      // 后端已按 updated_at 倒序,组内第一条就是该组最新的会话
      return (b.sessions[0]?.updated_at ?? 0) - (a.sessions[0]?.updated_at ?? 0);
    });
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
  const [reasoningEffort, setReasoning] = useState<ReasoningEffort>("high");
  const [workspace, setWorkspacePath] = useState("");
  const [showWorkspace, setShowWorkspace] = useState(false);
  // 侧栏里被收起的工作区分组(不在表里 = 展开)
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>({});
  const [images, setImages] = useState<PendingImage[]>([]);
  const [context, setContext] = useState<ContextUsage | null>(null);
  const [summary, setSummary] = useState("");
  const [compaction, setCompaction] = useState<CompactionInfo | null>(null);
  const [compacting, setCompacting] = useState(false);
  const [showSummary, setShowSummary] = useState(false);
  // 后台任务(服务)抽屉:开关 + 角标计数(总数/运行中)
  const [showJobs, setShowJobs] = useState(false);
  const [jobCounts, setJobCounts] = useState({ total: 0, running: 0 });
  // 运行配置(API Key 是否就绪 / 来源):侧栏「配置」面板维护
  const [config, setConfig] = useState<ConfigView | null>(null);
  const [showConfig, setShowConfig] = useState(false);

  const sessionIdRef = useRef("");
  const turnsRef = useRef<Turn[]>([]);
  const chatRef = useRef<HTMLElement>(null);
  const atBottomRef = useRef(true);
  const abortRef = useRef<AbortController | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  turnsRef.current = turns;
  sessionIdRef.current = sessionId;

  const applyTurns = (next: Turn[]) => {
    turnsRef.current = next;
    setTurns(next);
  };

  /** 默认工作区(后端启动目录):会话没存工作区时用它 */
  const defaultWorkspace = health?.cwd ?? "";
  /** 侧栏显示、新会话使用的当前工作区 */
  const currentWorkspace = workspace || defaultWorkspace;
  /** 侧栏的会话按工作区归拢(当前工作区排最前) */
  const groups = useMemo(
    () => groupByWorkspace(sessions, currentWorkspace, defaultWorkspace),
    [sessions, currentWorkspace, defaultWorkspace],
  );

  /** 收起/展开某个工作区分组 */
  const toggleGroup = (path: string) => {
    setCollapsedGroups((cur) => ({ ...cur, [path]: !cur[path] }));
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
    if (detail.reasoning_effort) setReasoning(detail.reasoning_effort);
    if (detail.workspace) setWorkspacePath(detail.workspace);
  };

  useEffect(() => {
    fetchHealth()
      .then((value) => {
        setHealth(value);
        // 还没有会话时,工作区先按后端默认工作区显示
        setWorkspacePath((cur) => cur || value.cwd);
      })
      .catch(() => setBanner("无法连接后端服务"));
    fetchConfig()
      .then(setConfig)
      .catch(() => {});
    void refreshSessions();
  }, []);

  /** 选择工作区:没有会话时只是本地选择(随首条消息带给后端),
   *  已有会话则立刻保存,下一轮生效 */
  const pickWorkspace = async (path: string) => {
    const id = sessionIdRef.current;
    // 目标分组如果被收起过,选完之后展开它,免得看不到当前会话
    const expand = (target: string) =>
      setCollapsedGroups((cur) => ({ ...cur, [target]: false }));
    if (!id) {
      setWorkspacePath(path);
      expand(path);
      setShowWorkspace(false);
      return;
    }
    try {
      const saved = await saveWorkspace(id, path);
      const next = saved.workspace || path;
      setWorkspacePath(next);
      expand(next);
      setShowWorkspace(false);
      setBanner(
        saved.is_default
          ? "已切回默认工作区（下一轮生效）"
          : `工作区已切换到 ${saved.workspace}（下一轮生效）`,
      );
      // 会话换了工作区,侧栏分组要跟着动
      void refreshSessions();
    } catch (err) {
      setBanner(`切换工作区失败: ${(err as Error).message}`);
    }
  };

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
    // 这里先累加到 pendingText / pendingReasoning,最多每 TOKEN_FLUSH_MS 提交一次。
    // 思考内容(思维链)的 chunk 更碎(max 强度下能有几百段),同样走这个合并。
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

    return (event: AgentEvent) => {
      // 其他事件先落地待提交的内容,保证显示顺序不打乱
      if (event.type !== "token" && event.type !== "reasoning") flushTokens();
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
        case "reasoning": {
          pendingReasoning += event.content;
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
    const attached = images;
    if ((!message && attached.length === 0) || streaming || remoteRunning) return;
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
    setImages([]);
    setBanner(null);
    setCanResume(false);
    setStopping(false);
    setStreaming(true);
    // 用户主动发消息:即使刚才翻过历史,也重新跟随到底部
    atBottomRef.current = true;

    // 清理上一轮可能残留的 running 卡片,追加用户消息 + 空的助手回合
    const before = turnsRef.current;
    const cleaned = cancelRunningTurns(turnsRef.current);
    const userParts: Part[] = [];
    if (message) userParts.push({ kind: "text", text: message });
    for (const image of attached) {
      userParts.push({ kind: "image", url: image.url });
    }
    applyTurns([
      ...cleaned,
      {
        role: "user",
        parts: userParts.length ? userParts : [{ kind: "text", text: "" }],
      },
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
        {
          message,
          sessionId: sessionIdRef.current,
          images: attached.map((image) => image.url),
          approvalRequired,
          reasoningEffort,
          workspace,
        },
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
          setImages((cur) => (cur.length ? cur : attached));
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

  /** 切换思考强度:会话级,下一轮生效(新会话随 /api/chat 带上) */
  const changeReasoning = async (next: ReasoningEffort) => {
    const id = sessionIdRef.current;
    const previous = reasoningEffort;
    setReasoning(next); // 乐观更新
    if (!id) return;
    try {
      await setReasoningEffort(id, next);
    } catch (err) {
      setReasoning(previous);
      setBanner(`切换思考强度失败: ${(err as Error).message}`);
    }
  };

  /** 把选中的图片文件加入待发送列表(前端先压缩,限制张数) */
  const addFiles = async (files: File[]) => {
    const room = MAX_ATTACHMENTS - images.length;
    if (room <= 0) {
      setBanner(`一条消息最多带 ${MAX_ATTACHMENTS} 张图片`);
      return;
    }
    const picked = files.slice(0, room);
    if (files.length > room) {
      setBanner(`一条消息最多带 ${MAX_ATTACHMENTS} 张图片,多余的已忽略`);
    }
    for (const file of picked) {
      try {
        const url = await prepareImage(file);
        setImages((cur) =>
          cur.length >= MAX_ATTACHMENTS
            ? cur
            : [
                ...cur,
                {
                  id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
                  url,
                  name: file.name,
                },
              ],
        );
      } catch (err) {
        setBanner(`添加图片失败: ${(err as Error).message}`);
      }
    }
  };

  const removeImage = (id: string) => {
    setImages((cur) => cur.filter((image) => image.id !== id));
  };

  /** 粘贴图片(Ctrl/Cmd+V)直接变成附件 */
  const onPaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const files = Array.from(e.clipboardData.files).filter((file) =>
      file.type.startsWith("image/"),
    );
    if (files.length === 0) return;
    e.preventDefault();
    void addFiles(files);
  };

  /** 拖拽图片到输入区 */
  const onDrop = (e: DragEvent<HTMLElement>) => {
    const files = Array.from(e.dataTransfer.files).filter((file) =>
      file.type.startsWith("image/"),
    );
    if (files.length === 0) return;
    e.preventDefault();
    void addFiles(files);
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
    setReasoning("high"); // 新会话默认思考强度(与 storage.DEFAULT_REASONING_EFFORT 一致)
    // 工作区不重置:新会话开在当前工作区里(侧栏按工作区归拢会话),要换用侧栏的工作区选择器
    setShowWorkspace(false);
    setImages([]);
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
      // 该会话所在的工作区分组如果是收起的,展开它(否则当前会话被藏起来)
      if (detail.workspace) {
        setCollapsedGroups((cur) =>
          cur[detail.workspace] ? { ...cur, [detail.workspace]: false } : cur,
        );
      }
      // 切到另一个会话:清掉上一会话里还没发出去的图片附件,并重新跟随到底部
      setImages([]);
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
        {/* 工作区 + 新会话:当前工作区常驻,完整路径只在悬停时提示 */}
        <div className="workspace-block">
          <button
            className="workspace-pick"
            onClick={() => setShowWorkspace(true)}
            disabled={streaming || remoteRunning}
            title={`工作区: ${currentWorkspace}\n点击切换工作区`}
          >
            <span className="workspace-pick-icon">📁</span>
            <span className="workspace-pick-name">
              {currentWorkspace ? workspaceLabel(currentWorkspace) : "默认工作区"}
            </span>
            <span className="workspace-pick-arrow">▾</span>
          </button>
          <button
            className="new-chat-btn"
            onClick={() => void newSession()}
            title="在当前工作区里新建会话"
          >
            <span className="new-chat-plus">＋</span> 新会话
          </button>
        </div>

        <div className="session-list">
          {sessions.length === 0 && <div className="session-empty">暂无历史会话</div>}
          {sessions.length > 0 &&
            groups.map((group) => {
              const collapsed = Boolean(collapsedGroups[group.path]);
              const isCurrent = group.path === currentWorkspace;
              return (
                <div
                  className={`workspace-group ${isCurrent ? "current" : ""}`}
                  key={group.path}
                >
                  <button
                    className="workspace-group-head"
                    onClick={() => toggleGroup(group.path)}
                    title={`${group.path}\n点击${collapsed ? "展开" : "收起"}`}
                  >
                    <span className="group-chevron">{collapsed ? "▸" : "▾"}</span>
                    <span className="group-name">{group.label}</span>
                    <span className="group-count">{group.sessions.length}</span>
                  </button>
                  {!collapsed && group.sessions.length === 0 && (
                    <div className="group-empty">这个工作区还没有会话</div>
                  )}
                  {!collapsed &&
                    group.sessions.map((s) => (
                      <div
                        key={s.session_id}
                        className={`session-item ${
                          s.session_id === sessionId ? "active" : ""
                        }`}
                        onClick={() => void openSession(s.session_id)}
                      >
                        <div className="session-title">{s.title || "新会话"}</div>
                        <div className="session-meta">
                          <span>{formatTime(s.updated_at)}</span>
                          {s.status === "running" && (
                            <span className="tag running">运行中</span>
                          )}
                          {s.status === "stopped" && (
                            <span className="tag">待恢复</span>
                          )}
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
              );
            })}
        </div>

        <ConfigPanel
          config={config}
          open={showConfig}
          onToggle={() => setShowConfig((v) => !v)}
          onChange={setConfig}
        />
      </aside>

      <div className="main">
        <header className="header">
          <div className="header-title">
            <span className="brand">
              <Logo size={22} />
              <span className="brand-name">graphcode</span>
            </span>
            {config && !config.api_key_set && (
              <button
                className="key-missing"
                onClick={() => setShowConfig(true)}
                title="在左侧「配置」面板填写 DeepSeek API Key,或设置环境变量 DEEPSEEK_API_KEY"
              >
                ⚠ 缺少 API Key
              </button>
            )}
          </div>
          <div className="header-right">
            <button
              className={`jobs-btn ${jobCounts.running > 0 ? "active" : ""}`}
              onClick={() => setShowJobs((v) => !v)}
              title="后台服务:查看/停止/重启 Agent 启动的常驻进程"
            >
              ▶ 服务
              {jobCounts.total > 0 && (
                <span className="jobs-badge">
                  {jobCounts.running > 0
                    ? `${jobCounts.running}/${jobCounts.total}`
                    : jobCounts.total}
                </span>
              )}
            </button>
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
            <label
              className="effort-select"
              title={`思考强度:${EFFORT_HINTS[reasoningEffort]}(下一轮生效)`}
            >
              <span>思考</span>
              <select
                value={reasoningEffort}
                onChange={(e) =>
                  void changeReasoning(e.target.value as ReasoningEffort)
                }
                disabled={remoteRunning}
                aria-label="思考强度"
              >
                {(Object.keys(EFFORT_LABELS) as ReasoningEffort[]).map((key) => (
                  <option key={key} value={key} title={EFFORT_HINTS[key]}>
                    {EFFORT_LABELS[key]}
                  </option>
                ))}
              </select>
            </label>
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
                <div className="user-bubble">
                  {turn.parts.map((part, j) =>
                    part.kind === "image" ? (
                      <img key={j} className="user-image" src={part.url} alt="附图" />
                    ) : part.kind === "text" && part.text ? (
                      <div key={j} className="user-text">
                        {part.text}
                      </div>
                    ) : null,
                  )}
                </div>
              ) : (
                <div className="assistant-parts">
                  {turn.parts.map((part, j) => {
                    const isLast = j === turn.parts.length - 1;
                    const live = streaming && i === turns.length - 1 && isLast;
                    if (part.kind === "reasoning") {
                      return (
                        <ReasoningBlock key={j} text={part.text} live={live} />
                      );
                    }
                    if (part.kind === "text") {
                      return part.text ? (
                        <div
                          key={j}
                          className={`assistant-text ${live ? "streaming" : ""}`}
                        >
                          <Markdown text={part.text} />
                        </div>
                      ) : null;
                    }
                    // 图片只出现在用户回合里
                    if (part.kind === "image") return null;
                    return <ToolCard key={part.id || j} part={part} />;
                  })}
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

        <footer className="composer" onDrop={onDrop} onDragOver={(e) => e.preventDefault()}>
          {images.length > 0 && (
            <div className="attachments">
              {images.map((image) => (
                <div className="attachment" key={image.id}>
                  <img src={image.url} alt={image.name} title={image.name} />
                  <button
                    className="attachment-remove"
                    onClick={() => removeImage(image.id)}
                    title="移除这张图片"
                    disabled={streaming}
                  >
                    ×
                  </button>
                </div>
              ))}
            </div>
          )}
          <div className="composer-main">
            <textarea
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onPaste={onPaste}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  void send();
                }
              }}
              placeholder={
                remoteRunning
                  ? "该会话正在后台运行…"
                  : images.length > 0
                    ? "给图片补充说明(可留空),Enter 发送"
                    : "输入消息,Enter 发送,Shift+Enter 换行;可粘贴/拖拽图片"
              }
              rows={2}
              disabled={streaming || remoteRunning}
            />
            <button
              className="attach-btn"
              onClick={() => fileInputRef.current?.click()}
              disabled={streaming || remoteRunning || images.length >= MAX_ATTACHMENTS}
              title={`添加图片(JPEG/PNG/GIF/WebP,最多 ${MAX_ATTACHMENTS} 张)`}
            >
              📎
            </button>
            <input
              ref={fileInputRef}
              type="file"
              accept="image/jpeg,image/png,image/gif,image/webp"
              multiple
              hidden
              onChange={(e) => {
                const files = Array.from(e.target.files ?? []);
                e.target.value = ""; // 允许再次选同一个文件
                void addFiles(files);
              }}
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
                disabled={(!input.trim() && images.length === 0) || remoteRunning}
              >
                发送
              </button>
            )}
          </div>
        </footer>
      </div>

      {approval && (
        <ApprovalModal
          request={approval}
          busy={streaming}
          onDecide={(approved) => void decide(approved)}
        />
      )}

      {showWorkspace && (
        <WorkspacePicker
          current={currentWorkspace}
          defaultPath={health?.cwd ?? ""}
          target={sessionId ? "session" : "new"}
          busy={streaming || remoteRunning}
          onPick={(path) => void pickWorkspace(path)}
          onClose={() => setShowWorkspace(false)}
        />
      )}

      <JobsDrawer
        open={showJobs}
        sessionId={sessionId}
        onCounts={setJobCounts}
        onClose={() => setShowJobs(false)}
      />
    </div>
  );
}

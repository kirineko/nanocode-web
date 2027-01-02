// 空间受限时 sessionStorage 可能不可用,仍应清掉地址栏并保留当前页面的凭据。
const API_TOKEN_KEY = "graphcode.api.token";

function readApiToken(): string {
  if (typeof window === "undefined") return "";
  const url = new URL(window.location.href);
  const fromUrl = url.searchParams.get("token");
  if (fromUrl !== null) {
    url.searchParams.delete("token");
    window.history.replaceState(window.history.state, "", url.toString());
  }
  try {
    if (fromUrl !== null) sessionStorage.setItem(API_TOKEN_KEY, fromUrl);
    return fromUrl ?? sessionStorage.getItem(API_TOKEN_KEY) ?? "";
  } catch {
    return fromUrl ?? "";
  }
}

const apiToken = readApiToken();

/** 限制请求和跳转都在本站,避免会话中的路径把凭据带到其他站点。 */
async function apiFetch(url: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers);
  if (apiToken) headers.set("X-Graphcode-Token", apiToken);
  return fetch(url, { ...init, headers, mode: "same-origin" });
}

/** WebSocket 握手设不了请求头,token 放进子协议;放查询串会进服务端日志。 */
export function openSocket(path: string): WebSocket {
  const url = new URL(path, window.location.href);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  const protocols = ["graphcode"];
  if (apiToken) {
    const encoded = btoa(String.fromCharCode(...new TextEncoder().encode(apiToken)));
    protocols.push(`token.${encoded.replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "")}`);
  }
  return new WebSocket(url, protocols);
}

/** img 无法设置凭据头,用与历史接口相同的请求方式读取会话图片。 */
export async function fetchSessionImage(src: string, signal: AbortSignal): Promise<Blob> {
  const response = await apiFetch(src, { signal, redirect: "error" });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.blob();
}

import type {
  ApprovalRule,
  ConfigView,
  ContextUsage,
  Health,
  HistoryPage,
  JobInfo,
  ModelOption,
  QueuedInput,
  ReasoningEffort,
  ScriptCall,
  SessionDetail,
  SessionMeta,
  SessionStatus,
  SessionUsage,
  SlashCommand,
  TaskList,
  TaskProgress,
  TranscriptImage,
} from "./types";

/** 后端流式事件(NDJSON,每行一个);与 graphcode/api/__init__.py 的协议对应 */
export type AgentEvent =
  | { type: "meta"; session_id: string; provider?: string; model: string; cwd: string }
  | {
      type: "provider_fallback";
      from_provider: string;
      to_provider: string;
      from_label: string;
      to_label: string;
      to_model: string;
      reason: string;
    }
  | { type: "token"; content: string }
  /** 思考模式下模型输出的思维链增量 */
  | { type: "reasoning"; content: string }
  | { type: "tool_start"; id: string; name: string; args: Record<string, unknown> }
  | { type: "tool_end"; id: string; result: string; cancelled?: boolean; calls?: ScriptCall[] }
  /** code_mode 脚本里的一次调用(开始或结束) */
  | { type: "script_call"; id: string; call: ScriptCall }
  /** 本轮新产生的图片(或 show_image 指定的) */
  | { type: "images"; images: TranscriptImage[]; skipped: number }
  | { type: "context"; context: Partial<ContextUsage>; usage?: SessionUsage }
  | { type: "task_list"; task_list: TaskList }
  /** 语言服务的慢操作提示;text 为空串表示结束 */
  | { type: "lsp_status"; text: string }
  | { type: "compacting"; manual: boolean; focus: string }
  | {
      type: "compaction";
      manual: boolean;
      skipped: boolean;
      summarized: number;
      kept: number;
      tokens_before: number;
      tokens_after: number;
      focus: string;
    }
  | {
      type: "approval_request";
      id: string;
      name: string;
      args: Record<string, unknown>;
      /** "path" = 路径级守卫拦下来的(目标在工作区外);"tool" = 会话的人工审批开关 */
      rule: ApprovalRule;
      /** rule === "path" 时的解析后绝对路径 */
      target?: string;
      /** 脚本里的调用:对应的 code_mode 卡片 */
      parent_id?: string;
    }
  | { type: "task_progress" | "segment_continue"; progress: TaskProgress }
  | { type: "budget_limit"; calls: number; budget: number }
  | { type: "stopped"; resumable?: boolean }
  | {
      type: "job_notice";
      id: string;
      job_id: string;
      name: string;
      status: "ready" | "exited" | "failed" | "stopped";
      message: string;
      exit_code?: number;
      port?: number;
    }
  | { type: "error"; content: string }
  /** 模型给会话自动起好了标题(侧栏里那一行直接换掉,不用等列表刷新) */
  | { type: "title"; session_id: string; title: string }
  /** 队列快照:入队、撤销、交接都发同一份,前端不自行推断处理顺序 */
  | { type: "queue_updated"; items: QueuedInput[] }
  /** 运行中排队/插队的消息被消费了:前端把「排队中」占位换成正式回合 */
  | { type: "queue_consumed"; items: { id: string; text: string; images?: string[] }[] }
  | { type: "done" };

// ------------------------------------------------------------------ 通用请求

/** 从非 2xx 响应里取可读的错误信息(后端可能返回 {error} 或 {detail}) */
async function errorMessage(res: Response): Promise<string> {
  let message = `HTTP ${res.status}`;
  try {
    const data = (await res.json()) as { error?: string; detail?: string };
    message = data.error || data.detail || message;
  } catch {
    // 忽略非 JSON 错误体
  }
  return message;
}

/** 流式 POST,逐行解析 NDJSON 事件(resume / approve / compact 用;/api/chat 有自己的 202 分支) */
async function streamNdjson(
  url: string,
  body: unknown,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await apiFetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!res.ok || !res.body) throw new Error(await errorMessage(res));
  await readNdjson(res, onEvent);
}

/** 普通 JSON POST;后端返回 {ok:false,error} 时抛出该错误 */
async function postJson<T>(url: string, body: unknown): Promise<T> {
  const res = await apiFetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = (await res.json()) as T & { error?: string };
  if (data.error) throw new Error(data.error);
  return data;
}

/** 会话正在运行时发送消息的受理结果(后端返回 202):interrupt=插队 / enqueue=排队 */
export type QueuedAck = {
  queued: true;
  mode: "interrupt" | "enqueue";
  id: string;
  session_id: string;
  position: number;
  items: QueuedInput[];
};

/** 普通 JSON GET(非 2xx 抛错) */
async function getJson<T>(url: string): Promise<T> {
  const res = await apiFetch(url);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return (await res.json()) as T;
}

// ------------------------------------------------------------------ 运行一轮对话

/** 发送一条用户消息（可带图片） */
export type ChatPayload = {
  message: string;
  sessionId: string;
  /** 随消息一起发的图片（data URL 列表） */
  images: string[];
  approvalRequired: boolean;
  codeMode: boolean;
  maxSegments: number;
  reasoningEffort: ReasoningEffort;
  /** 工作区目录(绝对路径;空串 = 默认工作区) */
  workspace: string;
  /** 这个会话用的模型服务(空串 = 沿用会话当前绑定的 / 新会话用全局默认) */
  provider: string;
  /** 是否允许用模型给这个会话自动起标题(配置面板里的开关) */
  autoTitle: boolean;
  /** 会话正在运行时的行为:interrupt=插队(尽快停下当前执行)/ enqueue=排队(等跑完再处理) */
  mode: "interrupt" | "enqueue";
};

/** 发起一轮对话(后端流式返回事件)。
 *  会话正在运行且消息被排队/插队时后端返回 202 JSON(不发流),resolve 为 QueuedAck。 */
export async function chatStream(
  payload: ChatPayload,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<QueuedAck | null> {
  const body = {
    message: payload.message,
    session_id: payload.sessionId,
    images: payload.images,
    approval_required: payload.approvalRequired,
    code_mode: payload.codeMode,
    max_segments: payload.maxSegments,
    reasoning_effort: payload.reasoningEffort,
    workspace: payload.workspace,
    auto_title: payload.autoTitle,
    provider: payload.provider || undefined,
    mode: payload.mode,
  };
  const res = await apiFetch("/api/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  // 202 也是 res.ok,而且 JSON 响应同样有 body:必须先于普通流判断。
  // 否则排队回执会被 readNdjson 当成一整行 NDJSON 静默丢掉,前端拿不到 ack,
  // 「排队中 / 插队中」占位气泡也就永远不会创建。
  if (res.status === 202) {
    return (await res.json()) as QueuedAck;
  }
  if (res.ok && res.body) {
    await readNdjson(res, onEvent);
    return null;
  }
  if (!res.ok) throw new Error(await errorMessage(res));
  return null;
}

/** 读一条 NDJSON 流,逐行解析成事件(一行一个坏行跳过) */
async function readNdjson(
  res: Response,
  onEvent: (event: AgentEvent) => void,
): Promise<void> {
  const reader = res.body!.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  /** 一行 NDJSON → 事件。坏行跳过:后端 json.dumps 本来就保证合法,
   *  这里只是不拿一整轮对话去赌「有一行没解析出来」。 */
  const emitLine = (line: string) => {
    const trimmed = line.trim();
    if (!trimmed) return;
    try {
      onEvent(JSON.parse(trimmed) as AgentEvent);
    } catch {
      // 忽略这一行
    }
  };

  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let newline: number;
    while ((newline = buffer.indexOf("\n")) >= 0) {
      emitLine(buffer.slice(0, newline));
      buffer = buffer.slice(newline + 1);
    }
  }
  // 收尾:冲掉多字节字符的残留,并处理「最后一行没有换行符」的情况
  // (流被截断时它会留在 buffer 里,以前就这么被静默丢掉了)
  buffer += decoder.decode();
  emitLine(buffer);
}

/** 输入框的幽灵补全:把已经打的草稿交给后端续写一段(失败一律当没有) */
/** 当前工作区能用的 skill(输入框斜杠命令菜单的候选)。
 *
 *  失败一律当「没有技能」—— 菜单不弹就是了,不该让输入框报错。 */
export async function fetchSkills(workspace: string): Promise<SlashCommand[]> {
  const query = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
  const data = await getJson<{ skills?: SlashCommand[] }>(`/api/skills${query}`);
  return data.skills ?? [];
}

/** 输入框的幽灵补全:把已经打的草稿交给后端续写一段(失败一律当没有) */
export async function fetchSuggestion(
  sessionId: string,
  draft: string,
  provider: string,
  signal?: AbortSignal,
): Promise<string> {
  const res = await apiFetch("/api/suggest", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, draft, provider: provider || undefined }),
    signal,
  });
  if (!res.ok) return "";
  const data = (await res.json()) as { suggestion?: string };
  return data.suggestion ?? "";
}

/** 恢复停止/预算暂停;stop 只用于明确放弃预算挂起,未执行工具会合法收尾。 */
export async function resumeStream(
  sessionId: string,
  action: "continue" | "stop",
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
  additionalSegments?: number,
): Promise<void> {
  return streamNdjson("/api/resume", { session_id: sessionId, action, additional_segments: additionalSegments }, onEvent, signal);
}

/** 人工审批:批准或拒绝一个 bash/write/edit 工具调用,批准后后端继续执行 */
export async function approveStream(
  sessionId: string,
  decision: "approve" | "reject",
  toolCallId: string,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return streamNdjson(
    "/api/approve",
    { session_id: sessionId, decision, tool_call_id: toolCallId },
    onEvent,
    signal,
  );
}

/** 主动压缩上下文(旧消息换成摘要),focus 为可选的压缩重点 */
export async function compactStream(
  sessionId: string,
  focus: string,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return streamNdjson("/api/compact", { session_id: sessionId, focus }, onEvent, signal);
}

/** 请求后端停止当前运行 */
export async function stopRun(sessionId: string): Promise<void> {
  await apiFetch("/api/stop", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId }),
  });
}

/** 撤销仍在等待的消息。409 表示已交接/已撤销,返回最新快照供界面原位更新。 */
export async function cancelQueuedMessage(
  sessionId: string,
  queuedId: string,
): Promise<{ ok: boolean; items: QueuedInput[]; error?: string }> {
  const res = await apiFetch("/api/chat/queued/cancel", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, queued_id: queuedId }),
  });
  const data = (await res.json()) as { items?: QueuedInput[]; error?: string };
  return {
    ok: res.ok,
    items: data.items ?? [],
    error: res.ok ? undefined : data.error || `HTTP ${res.status}`,
  };
}

// ------------------------------------------------------------------ 会话

/** 目录列表的某一项 */
export type DirEntry = { name: string; path: string };

export async function fetchSessions(): Promise<SessionMeta[]> {
  const data = await getJson<{ sessions?: SessionMeta[] }>("/api/sessions");
  return data.sessions ?? [];
}

/** 历史分页的参数:limit 按记录条数分页,turns 按提问数分页(两者同时给时以提问为准) */
export type HistoryQuery = {
  beforeSeq?: number;
  fromSeq?: number;
  limit?: number;
  turns?: number;
};

function historyQueryString(opts: HistoryQuery): string {
  const query = new URLSearchParams();
  if (opts.limit) query.set("limit", String(opts.limit));
  if (opts.turns) query.set("turns", String(opts.turns));
  if (opts.beforeSeq) query.set("before_seq", String(opts.beforeSeq));
  if (opts.fromSeq) query.set("from_seq", String(opts.fromSeq));
  return query.toString() ? `?${query}` : "";
}

/** 读取会话元数据 + 一页历史(默认最新一页;fromSeq>0 时取该序号之后的全部,用于对齐已加载窗口) */
export async function fetchSession(
  sessionId: string,
  opts: HistoryQuery = {},
): Promise<SessionDetail> {
  const data = await getJson<SessionDetail & { error?: string }>(
    `/api/sessions/${encodeURIComponent(sessionId)}${historyQueryString(opts)}`,
  );
  if (data.error) throw new Error(data.error);
  return data;
}

/** 往前翻一页更早的历史(「加载更早的消息」):取 beforeSeq 之前的一页 */
export async function fetchHistory(
  sessionId: string,
  opts: HistoryQuery = {},
): Promise<HistoryPage> {
  const data = await getJson<HistoryPage & { error?: string }>(
    `/api/sessions/${encodeURIComponent(sessionId)}/history${historyQueryString(opts)}`,
  );
  if (data.error) throw new Error(data.error);
  return data;
}

/** 轻量轮询:会话状态 + afterSeq 之后的新消息(不重传整个历史) */
export async function fetchSessionStatus(
  sessionId: string,
  afterSeq: number,
): Promise<SessionStatus> {
  const data = await getJson<SessionStatus & { error?: string }>(
    `/api/sessions/${encodeURIComponent(sessionId)}/status?after_seq=${afterSeq}`,
  );
  if (data.error) throw new Error(data.error);
  return data;
}

export async function deleteSession(sessionId: string): Promise<void> {
  await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
}

/** 切换会话的工作区(下一轮生效) */
export async function saveWorkspace(
  sessionId: string,
  workspace: string,
): Promise<{ workspace: string; is_default: boolean }> {
  const data = await postJson<{ workspace?: string; is_default?: boolean }>("/api/workspace", {
    session_id: sessionId,
    workspace,
  });
  return { workspace: data.workspace ?? "", is_default: Boolean(data.is_default) };
}

/** 列出某个目录下的子目录(给工作区选择器用) */
export async function listDirs(
  path: string,
): Promise<{ path: string; parent: string; dirs: DirEntry[] }> {
  const query = path ? `?path=${encodeURIComponent(path)}` : "";
  const data = await getJson<{ path?: string; parent?: string; dirs?: DirEntry[] }>(
    `/api/fs/dirs${query}`,
  );
  return { path: data.path ?? path, parent: data.parent ?? "", dirs: data.dirs ?? [] };
}

/** 切换会话的人工审批开关(立即生效,本轮也生效) */
export async function setApprovalMode(sessionId: string, enabled: boolean): Promise<void> {
  await postJson("/api/approval-mode", { session_id: sessionId, enabled });
}

/** 切换会话的脚本模式(下一轮生效) */
export async function setCodeMode(sessionId: string, enabled: boolean): Promise<void> {
  await postJson("/api/code-mode", { session_id: sessionId, enabled });
}

/** 切换会话的思考强度(none/low/high/max,下一轮生效) */
export async function setReasoningEffort(
  sessionId: string,
  effort: ReasoningEffort,
): Promise<void> {
  await postJson("/api/reasoning-effort", { session_id: sessionId, effort });
}

/** 切换会话绑定的模型服务(下一轮生效;模型与上下文窗口跟着这家走) */
export async function setSessionProvider(
  sessionId: string,
  provider: string,
): Promise<{ context?: ContextUsage; model?: string }> {
  return postJson<{ ok?: boolean; context?: ContextUsage; model?: string }>("/api/provider", {
    session_id: sessionId,
    provider,
  });
}

// ------------------------------------------------------------------ 配置(模型服务 / API Key)

export async function fetchHealth(): Promise<Health> {
  return getJson<Health>("/api/health");
}

/** 读取配置概览(当前模型服务 + 每个服务各一份,都脱敏) */
export async function fetchConfig(): Promise<ConfigView> {
  return getJson<ConfigView>("/api/config");
}

/** 切换当前生效的模型服务(下一轮对话生效) */
export async function setActiveProvider(
  provider: string,
): Promise<{ ok: boolean; config?: ConfigView; error?: string }> {
  return postJson<{ ok: boolean; config?: ConfigView }>("/api/config/active", { provider });
}

/** 保存全局自动压缩阈值;服务端只接受返回的整十档位 */
export async function saveAutoCompactPercent(
  percent: number,
): Promise<{ ok: boolean; config?: ConfigView; error?: string }> {
  return postJson<{ ok: boolean; config?: ConfigView }>("/api/config/auto-compact", {
    percent,
  });
}

export async function saveFallback(
  provider: string,
  enabled: boolean,
): Promise<{ ok: boolean; config?: ConfigView; error?: string }> {
  return postJson<{ ok: boolean; config?: ConfigView; error?: string }>("/api/config/fallback", {
    provider,
    enabled,
  });
}

/** 保存某个模型服务的设置(只传要改的字段;api_key 传空串 = 清除保存值) */
export async function saveProvider(
  name: string,
  patch: {
    api_key?: string;
    base_url?: string;
    model?: string;
    /** 模型列表里带回来的窗口(0 = 清掉,回落到 provider 兜底) */
    context_window?: number;
  },
): Promise<{ ok: boolean; config?: ConfigView; error?: string; warning?: string }> {
  return postJson<{ ok: boolean; config?: ConfigView; warning?: string }>(
    `/api/config/providers/${encodeURIComponent(name)}`,
    patch,
  );
}

/** 清除某个模型服务本地保存的 API Key(环境变量里的仍然生效) */
export async function clearProviderKey(
  name: string,
): Promise<{ ok: boolean; config?: ConfigView; error?: string }> {
  const res = await apiFetch(`/api/config/providers/${encodeURIComponent(name)}/api-key`, {
    method: "DELETE",
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

/** 拉某个模型服务的模型列表(配置弹窗的「模型」下拉);baseUrl 用于还没保存的新地址 */
export async function fetchProviderModels(
  name: string,
  baseUrl = "",
): Promise<{ ok: boolean; models?: ModelOption[]; error?: string }> {
  const query = baseUrl ? `?base_url=${encodeURIComponent(baseUrl)}` : "";
  return getJson<{ ok: boolean; models?: ModelOption[] }>(
    `/api/config/providers/${encodeURIComponent(name)}/models${query}`,
  );
}

/** 保存搜索设置:开不开联网(enabled)+ 那套跟模型共用的 DeepSeek Key(给了 key 会先校验) */
export async function saveSearchProvider(
  name: string,
  patch: { api_key?: string; enabled?: boolean },
): Promise<{ ok: boolean; config?: ConfigView; error?: string; warning?: string }> {
  return postJson<{ ok: boolean; config?: ConfigView; warning?: string }>(
    `/api/config/search/${encodeURIComponent(name)}`,
    patch,
  );
}

/** 清除搜索用的 Key(跟 DeepSeek 模型服务共用一份,所以两边会一起清;环境变量不受影响) */
export async function clearSearchProviderKey(
  name: string,
): Promise<{ ok: boolean; config?: ConfigView; error?: string }> {
  const res = await apiFetch(`/api/config/search/${encodeURIComponent(name)}/api-key`, {
    method: "DELETE",
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

/** 保存代码补全开关和 DeepSeek Key(给了 key 会先校验) */
export async function saveCompletion(
  patch: { api_key?: string; enabled?: boolean },
): Promise<{ ok: boolean; config?: ConfigView; error?: string; warning?: string }> {
  return postJson<{ ok: boolean; config?: ConfigView; warning?: string }>("/api/config/completion", patch);
}

/** 灰字补全。取消(用户又敲了字)时后端会连带中断对 DeepSeek 的请求 */
export async function completeCode(
  body: { workspace: string; path: string; prefix: string; suffix: string; explicit: boolean },
  signal: AbortSignal,
): Promise<{ ok: boolean; text?: string; disabled?: boolean; error?: string }> {
  const res = await apiFetch("/api/code/complete", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

// ------------------------------------------------------------------ 后台任务(服务)

/** 后台任务(服务)列表:sessionId 为空 = 列全部 */
export async function fetchJobs(sessionId: string): Promise<JobInfo[]> {
  const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : "";
  const data = await getJson<{ jobs?: JobInfo[] }>(`/api/jobs${query}`);
  return data.jobs ?? [];
}

/** 启动一个后台任务(命令在会话工作区里跑) */
export async function startJob(
  sessionId: string,
  cmd: string,
  name = "",
): Promise<{ ok: boolean; job?: JobInfo; error?: string }> {
  const res = await apiFetch("/api/jobs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, cmd, name }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function stopJob(jobId: string): Promise<{ ok: boolean; error?: string }> {
  const res = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}/stop`, { method: "POST" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function restartJob(
  jobId: string,
): Promise<{ ok: boolean; job?: JobInfo; error?: string }> {
  const res = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}/restart`, { method: "POST" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function removeJob(jobId: string): Promise<void> {
  await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}`, { method: "DELETE" });
}

/** 读取 job 最近的输出(抽屉里展开日志时轮询) */
export async function fetchJobLogs(
  jobId: string,
  lines = 200,
): Promise<{ logs: string; job?: JobInfo }> {
  const data = await getJson<{ logs?: string; job?: JobInfo }>(
    `/api/jobs/${encodeURIComponent(jobId)}/logs?lines=${lines}`,
  );
  return { logs: data.logs ?? "", job: data.job };
}

// ------------------------------------------------------------------ 代码查看器

export type CodeEntry = { name: string; path: string; dir: boolean };

export type CodeFileResponse = {
  missing?: boolean;
  ok: boolean;
  error?: string;
  /** 工作区内是相对路径,依赖库等外部文件是绝对路径 */
  path: string;
  version: string;
  external: boolean;
  content?: string;
  /** 只随 content 一起返回:依赖库、工作区外和非 UTF-8 文件只读 */
  editable?: boolean;
  unchanged?: boolean;
  /** 只有 .py / .pyi 带:ruff 会采用的项目配置,空串表示没有 */
  ruff_config?: string;
};

export type LspPosition = { line: number; character: number };
export type LspRange = { start: LspPosition; end: LspPosition };
export type CodeLocation = { path: string; range: LspRange };

export type PythonFeature =
  | "tokens"
  | "symbols"
  | "definition"
  | "references"
  | "hover"
  | "highlights"
  | "completion"
  | "signature"
  | "diagnostics"
  | "typedef"
  | "inlay"
  | "actions";

export type LspCompletion = {
  label: string;
  labelDetails?: { detail?: string; description?: string };
  kind?: number;
  detail?: string;
  documentation?: string | { value: string };
  sortText?: string;
  filterText?: string;
  insertText?: string;
  /** 2 = 片段(带 `$0` 光标位置),函数补全带括号时用 */
  insertTextFormat?: number;
  tags?: number[];
  /** 自动导入:选中后在文件顶部补一行 import */
  additionalTextEdits?: { range: LspRange; newText: string }[];
};

export type PythonResponse = {
  ok: boolean;
  error?: string;
  /** 传去的版本号已经过期,要先重新读文件 */
  stale?: boolean;
  data?: number[];
  legend?: { tokenTypes: string[]; tokenModifiers: string[] };
  locations?: CodeLocation[];
  result?: unknown;
  items?: LspCompletion[];
  /** 候选没给全,继续敲字时要重新请求 */
  incomplete?: boolean;
};

function codeQuery(params: Record<string, string>): string {
  return new URLSearchParams(params).toString();
}

export function fetchCodeTree(
  workspace: string,
  path: string,
): Promise<{ ok: boolean; error?: string; entries?: CodeEntry[] }> {
  return getJson(`/api/code/tree?${codeQuery({ workspace, path })}`);
}

export function fetchCodeFiles(
  workspace: string,
  mentions = false,
): Promise<{ ok: boolean; error?: string; files?: string[]; truncated?: boolean }> {
  return getJson(`/api/code/files?${codeQuery({ workspace, mentions: String(mentions) })}`);
}

export function fetchCodeFile(
  workspace: string,
  path: string,
  known = "",
): Promise<CodeFileResponse> {
  return getJson(`/api/code/file?${codeQuery({ workspace, path, known })}`);
}

export function resolveCodePath(
  workspace: string,
  path: string,
): Promise<{ ok: true; path: string } | { ok: false; error: string }> {
  return getJson(`/api/code/file?${codeQuery({ workspace, path, resolve_only: "true" })}`);
}

export type CodeImageResponse =
  | { kind: "same" }
  | { kind: "image"; blob: Blob; version: string }
  | { kind: "error"; error: string; missing: boolean };

/** 图片原始字节;要带 token 头,所以不能直接拿地址当 img 的 src */
export async function fetchCodeImage(
  workspace: string,
  path: string,
  known: string,
  signal: AbortSignal,
): Promise<CodeImageResponse> {
  const res = await apiFetch(`/api/code/image?${codeQuery({ workspace, path, known })}`, { signal });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  if (res.status === 204) return { kind: "same" };
  if (res.headers.get("content-type")?.startsWith("application/json")) {
    const body = (await res.json()) as { error?: string; missing?: boolean };
    return { kind: "error", error: body.error || "读取失败", missing: Boolean(body.missing) };
  }
  return {
    kind: "image",
    blob: await res.blob(),
    version: res.headers.get("x-graphcode-version") ?? "",
  };
}

export type PythonQuery = {
  workspace: string;
  path: string;
  version: string;
  /** 编辑器里没保存的内容;不传表示以磁盘为准 */
  content?: string;
  line?: number;
  character?: number;
  /** 行内提示和代码操作的范围终点 */
  end_line?: number;
  end_character?: number;
  trigger?: string;
  retrigger?: boolean;
};

export type LintDiagnostic = {
  range: LspRange;
  code: string;
  message: string;
  url: string;
  ignore: { range: LspRange; newText: string } | null;
  fix: { title: string; safe: boolean; edits: { range: LspRange; newText: string }[] } | null;
};

/** ruff 检查编辑器内容 */
export async function lintCode(
  body: { workspace: string; path: string; content: string },
): Promise<{ ok: boolean; result?: LintDiagnostic[]; error?: string }> {
  const res = await apiFetch("/api/code/lint", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export type CodeSymbol = {
  name: string;
  kind: number;
  container: string;
  path: string;
  range: LspRange;
};

/** 全项目符号搜索 */
export async function fetchCodeSymbols(
  workspace: string,
  query: string,
): Promise<{ ok: boolean; symbols?: CodeSymbol[]; error?: string }> {
  return getJson(`/api/code/symbols?workspace=${encodeURIComponent(workspace)}&query=${encodeURIComponent(query)}`);
}

/** 代码查看器的 POST:{ok:false} 是正常结果(版本冲突、语义功能关闭),交给调用方处理 */
async function postCode<T>(url: string, body: unknown, init: RequestInit = {}): Promise<T> {
  const res = await apiFetch(url, {
    ...init,
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return (await res.json()) as T;
}

export function fetchPython(
  feature: PythonFeature,
  query: PythonQuery,
  signal?: AbortSignal,
): Promise<PythonResponse> {
  return postCode(`/api/code/python/${feature}`, query, { signal });
}

export function saveCodeFile(
  workspace: string,
  path: string,
  content: string,
  base: string,
): Promise<{ ok: boolean; error?: string; conflict?: boolean; version?: string }> {
  return postCode("/api/code/file", { workspace, path, content, base });
}

/** 用 ruff 整理内容,只返回结果不写盘 */
export function formatCode(body: {
  workspace: string;
  path: string;
  content: string;
  imports?: boolean;
  layout?: boolean;
  /** 含首尾的行号,只格式化这几行 */
  lines?: [number, number];
}): Promise<{ ok: boolean; error?: string; content?: string }> {
  return postCode("/api/code/format", body);
}

export function createCodeEntry(
  workspace: string,
  parent: string,
  name: string,
  directory: boolean,
): Promise<{ ok: boolean; error?: string; path?: string }> {
  return postCode("/api/code/create", { workspace, parent, name, directory });
}

/** 放弃未保存的修改。keepalive:关页面时也要发得出去 */
export function releaseCodeFile(workspace: string, path: string): Promise<{ ok: boolean }> {
  return postCode("/api/code/release", { workspace, path }, { keepalive: true });
}

export type PyEnvInfo = {
  id: string;
  kind: "venv" | "conda" | "python";
  label: string;
  version: string;
  manager: string;
  path: string;
  /** 环境目录在工作区里面 */
  local: boolean;
};

export type EnvSource = "manual" | "config" | "project" | "environment.yml" | "activated" | "system" | "none";

export type EnvResponse = {
  ok: boolean;
  error?: string;
  envs: PyEnvInfo[];
  /** 当前生效的;auto 是不做手动选择时会用的那个 */
  active: (PyEnvInfo & { source: EnvSource }) | null;
  auto: (PyEnvInfo & { source: EnvSource }) | null;
  manual: boolean;
  /** 之前选的环境没了、environment.yml 指的环境不存在等 */
  note: string;
  warning: string;
};

export function fetchEnvironments(workspace: string, refresh: boolean): Promise<EnvResponse> {
  return getJson(`/api/code/env?${codeQuery({ workspace, refresh: String(refresh) })}`);
}

/** id 传空串表示回到自动选择 */
export function selectEnvironment(workspace: string, id: string): Promise<EnvResponse> {
  return postCode("/api/code/env", { workspace, id });
}

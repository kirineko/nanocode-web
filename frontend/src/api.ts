import type {
  ConfigView,
  ContextUsage,
  Health,
  JobInfo,
  ReasoningEffort,
  SessionDetail,
  SessionMeta,
} from "./types";

export type AgentEvent =
  | { type: "meta"; session_id: string; model: string; cwd: string }
  | { type: "token"; content: string }
  /** 思考模式下模型输出的思维链增量 */
  | { type: "reasoning"; content: string }
  | { type: "tool_start"; id: string; name: string; args: Record<string, unknown> }
  | {
      type: "tool_end";
      id: string;
      result: string;
      cancelled?: boolean;
    }
  | { type: "context"; context: Partial<ContextUsage> }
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
  | { type: "approval_request"; id: string; name: string; args: Record<string, unknown> }
  | { type: "stopped"; resumable?: boolean }
  | { type: "error"; content: string }
  | { type: "done" };

/** 流式发送消息,逐行解析 NDJSON 事件 */
async function streamNdjson(
  url: string,
  body: unknown,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!res.ok || !res.body) {
    let message = `HTTP ${res.status}`;
    try {
      const data = (await res.json()) as { error?: string; detail?: string };
      message = data.error || data.detail || message;
    } catch {
      // 忽略非 JSON 错误体
    }
    throw new Error(message);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let newline: number;
    while ((newline = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, newline).trim();
      buffer = buffer.slice(newline + 1);
      if (line) onEvent(JSON.parse(line) as AgentEvent);
    }
  }
}

/** 发送一条用户消息（可带图片） */
export type ChatPayload = {
  message: string;
  sessionId: string;
  /** 随消息一起发的图片（data URL 列表） */
  images: string[];
  approvalRequired: boolean;
  reasoningEffort: ReasoningEffort;
  /** 工作区目录(绝对路径;空串 = 默认工作区) */
  workspace: string;
};

export async function chatStream(
  payload: ChatPayload,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return streamNdjson(
    "/api/chat",
    {
      message: payload.message,
      session_id: payload.sessionId,
      images: payload.images,
      approval_required: payload.approvalRequired,
      reasoning_effort: payload.reasoningEffort,
      workspace: payload.workspace,
    },
    onEvent,
    signal,
  );
}

/** 切换会话的工作区(下一轮生效) */
export async function saveWorkspace(
  sessionId: string,
  workspace: string,
): Promise<{ workspace: string; is_default: boolean }> {
  const res = await fetch("/api/workspace", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, workspace }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = (await res.json()) as {
    ok?: boolean;
    error?: string;
    workspace?: string;
    is_default?: boolean;
  };
  if (data.error) throw new Error(data.error);
  return {
    workspace: data.workspace ?? "",
    is_default: Boolean(data.is_default),
  };
}

/** 目录列表的某一项 */
export type DirEntry = { name: string; path: string };

/** 列出某个目录下的子目录(给工作区选择器用) */
export async function listDirs(
  path: string,
): Promise<{ path: string; parent: string; dirs: DirEntry[] }> {
  const query = path ? `?path=${encodeURIComponent(path)}` : "";
  const res = await fetch(`/api/fs/dirs${query}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = (await res.json()) as {
    ok?: boolean;
    error?: string;
    path?: string;
    parent?: string;
    dirs?: DirEntry[];
  };
  if (data.error) throw new Error(data.error);
  return {
    path: data.path ?? path,
    parent: data.parent ?? "",
    dirs: data.dirs ?? [],
  };
}

/** 切换会话的人工审批开关(立即生效,本轮也生效) */
export async function setApprovalMode(
  sessionId: string,
  enabled: boolean,
): Promise<void> {
  const res = await fetch("/api/approval-mode", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, enabled }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = (await res.json()) as { ok?: boolean; error?: string };
  if (data.error) throw new Error(data.error);
}

/** 切换会话的思考强度(none/low/high/max,next 轮生效) */
export async function setReasoningEffort(
  sessionId: string,
  effort: ReasoningEffort,
): Promise<void> {
  const res = await fetch("/api/reasoning-effort", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, effort }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = (await res.json()) as { ok?: boolean; error?: string };
  if (data.error) throw new Error(data.error);
}

/** 从 checkpoint 恢复被停止的运行 */
export async function resumeStream(
  sessionId: string,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return streamNdjson("/api/resume", { session_id: sessionId }, onEvent, signal);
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
  return streamNdjson(
    "/api/compact",
    { session_id: sessionId, focus },
    onEvent,
    signal,
  );
}

/** 请求后端停止当前运行 */
export async function stopRun(sessionId: string): Promise<void> {
  await fetch("/api/stop", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId }),
  });
}

export async function fetchHealth(): Promise<Health> {
  const res = await fetch("/api/health");
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

/** 读取配置概览(API Key 是否就绪、来源、脱敏提示) */
export async function fetchConfig(): Promise<ConfigView> {
  const res = await fetch("/api/config");
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

/** 保存用户输入的 API Key(后端会先校验,无效则返回 error) */
export async function saveApiKey(
  apiKey: string,
): Promise<{ ok: boolean; config?: ConfigView; error?: string; warning?: string }> {
  const res = await fetch("/api/config/api-key", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ api_key: apiKey }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

/** 清除网页端保存的 API Key(环境变量里的仍然生效) */
export async function clearApiKey(): Promise<{ ok: boolean; config?: ConfigView }> {
  const res = await fetch("/api/config/api-key", { method: "DELETE" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

/** 检测环境变量 DEEPSEEK_API_KEY 是否可用 */
export async function detectEnvKey(): Promise<{
  ok: boolean;
  detected: boolean;
  hint: string;
  env_key_name: string;
  config?: ConfigView;
}> {
  const res = await fetch("/api/config/detect", { method: "POST" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function fetchSessions(): Promise<SessionMeta[]> {
  const res = await fetch("/api/sessions");
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = (await res.json()) as { sessions?: SessionMeta[] };
  return data.sessions ?? [];
}

/** 读取会话元数据 + 由 checkpoint 还原的历史消息 */
export async function fetchSession(sessionId: string): Promise<SessionDetail> {
  const res = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = (await res.json()) as SessionDetail & { error?: string };
  if (data.error) throw new Error(data.error);
  return data;
}

export async function deleteSession(sessionId: string): Promise<void> {
  await fetch(`/api/sessions/${encodeURIComponent(sessionId)}`, {
    method: "DELETE",
  });
}

/** 后台任务(服务)列表:sessionId 为空 = 列全部 */
export async function fetchJobs(sessionId: string): Promise<JobInfo[]> {
  const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : "";
  const res = await fetch(`/api/jobs${query}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = (await res.json()) as { jobs?: JobInfo[] };
  return data.jobs ?? [];
}

/** 启动一个后台任务(命令在会话工作区里跑) */
export async function startJob(
  sessionId: string,
  cmd: string,
  name = "",
): Promise<{ ok: boolean; job?: JobInfo; error?: string }> {
  const res = await fetch("/api/jobs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, cmd, name }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function stopJob(jobId: string): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/stop`, {
    method: "POST",
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function restartJob(
  jobId: string,
): Promise<{ ok: boolean; job?: JobInfo; error?: string }> {
  const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/restart`, {
    method: "POST",
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function removeJob(jobId: string): Promise<void> {
  await fetch(`/api/jobs/${encodeURIComponent(jobId)}`, { method: "DELETE" });
}

/** 读取 job 最近的输出(抽屉里展开日志时轮询) */
export async function fetchJobLogs(
  jobId: string,
  lines = 200,
): Promise<{ logs: string; job?: JobInfo }> {
  const res = await fetch(
    `/api/jobs/${encodeURIComponent(jobId)}/logs?lines=${lines}`,
  );
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = (await res.json()) as { logs?: string; job?: JobInfo };
  return { logs: data.logs ?? "", job: data.job };
}

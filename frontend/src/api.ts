import type { ContextUsage, Health, SessionDetail, SessionMeta } from "./types";

export type AgentEvent =
  | { type: "meta"; session_id: string; model: string; cwd: string }
  | { type: "token"; content: string }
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

export async function chatStream(
  message: string,
  sessionId: string,
  approvalRequired: boolean,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return streamNdjson(
    "/api/chat",
    { message, session_id: sessionId, approval_required: approvalRequired },
    onEvent,
    signal,
  );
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

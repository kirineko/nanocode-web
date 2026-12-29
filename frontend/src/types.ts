export type TextPart = { kind: "text"; text: string };

export type ToolPart = {
  kind: "tool";
  id: string;
  name: string;
  args: Record<string, unknown>;
  result?: string;
  running: boolean;
  paused?: boolean;
  cancelled?: boolean;
  /** 等待人工审批(尚未批准,工具还没执行) */
  awaiting?: boolean;
};

/** 待人工审批的工具调用(bash / write / edit) */
export type ApprovalRequest = {
  /** tool_call_id */
  id: string;
  name: string;
  args: Record<string, unknown>;
};

export type Part = TextPart | ToolPart;

export type Turn = {
  role: "user" | "assistant";
  parts: Part[];
};

export type Health = {
  ok: boolean;
  model: string;
  cwd: string;
  has_api_key: boolean;
};

/** 会话列表项(来自 SQLite sessions 表) */
export type SessionMeta = {
  session_id: string;
  title: string;
  /** Unix 秒 */
  created_at: number;
  /** Unix 秒 */
  updated_at: number;
  /** idle=空闲, running=后台运行中, stopped=有挂起任务可恢复 */
  status: "idle" | "running" | "stopped";
  /** 人工审批开关:true = 执行 bash/write/edit 前需要批准 */
  approval_required: boolean;
};

/** 单个会话详情:元数据 + 由 checkpoint 还原出的对话历史 */
export type SessionDetail = SessionMeta & {
  turns: Turn[];
  can_resume: boolean;
  /** 待人工审批的工具调用(没有则为 null) */
  pending_approval?: ApprovalRequest | null;
  context: ContextUsage;
  /** 压缩后的历史摘要(空串 = 还没压缩过) */
  summary: string;
  compaction: CompactionInfo | null;
};

/** 上下文占用(后端 agent.context_usage) */
export type ContextUsage = {
  tokens: number;
  window: number;
  percent: number;
  auto_compact_percent: number;
  messages: number;
  has_summary: boolean;
  exact: boolean;
  input_tokens: number;
  output_tokens: number;
  cache_read: number;
};

/** 最近一次压缩的记录 */
export type CompactionInfo = {
  manual: boolean;
  skipped: boolean;
  summarized?: number;
  kept?: number;
  tokens_before?: number;
  tokens_after?: number;
  focus?: string;
  at?: number;
};

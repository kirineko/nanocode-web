export type TextPart = { kind: "text"; text: string };

/** 用户消息里的图片(data URL) */
export type ImagePart = { kind: "image"; url: string };

/** 思考模式下模型输出的思维链 */
export type ReasoningPart = { kind: "reasoning"; text: string };

/** 思考强度:与 DeepSeek 的 reasoning_effort 一一对应(none = 关闭思考) */
export type ReasoningEffort = "none" | "low" | "high" | "max";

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

export type Part = TextPart | ImagePart | ReasoningPart | ToolPart;

export type Turn = {
  role: "user" | "assistant";
  parts: Part[];
};

export type Health = {
  ok: boolean;
  model: string;
  cwd: string;
  has_api_key: boolean;
  /** API Key 来自: saved(本地保存) / env(环境变量) / none */
  api_key_source?: "saved" | "env" | "none";
};

/** 配置概览(/api/config):只给脱敏后的提示,不含明文 key */
export type ConfigView = {
  model: string;
  api_base: string;
  api_key_set: boolean;
  api_key_source: "saved" | "env" | "none";
  api_key_hint: string;
  env_key_set: boolean;
  env_key_hint: string;
  saved_key_set: boolean;
  saved_key_hint: string;
  config_path: string;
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
  /** 思考强度(none = 关闭思考) */
  reasoning_effort: ReasoningEffort;
  /** 工作区目录(绝对路径;空串 = 用默认工作区) */
  workspace: string;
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

/** 后台任务(服务):npm run dev / uvicorn 之类由 Agent 或用户在后台启动的进程 */
export type JobInfo = {
  id: string;
  session_id: string;
  name: string;
  cmd: string;
  cwd: string;
  pid: number | null;
  /** running=在跑,exited=自己结束了,stopped=被停掉 */
  status: "running" | "exited" | "stopped";
  exit_code: number | null;
  /** Unix 秒 */
  started_at: number;
  ended_at: number | null;
  /** 已运行(或运行到结束)的秒数 */
  uptime: number;
  /** 从命令里猜出来的监听端口,猜不到为 null */
  port: number | null;
  /** 运行中且有端口时的可点地址 http://127.0.0.1:<port> */
  url: string | null;
  restarts: number;
  log_chars: number;
};

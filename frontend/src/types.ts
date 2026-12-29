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
};

/** 单个会话详情:元数据 + 由 checkpoint 还原出的对话历史 */
export type SessionDetail = SessionMeta & {
  turns: Turn[];
  can_resume: boolean;
};

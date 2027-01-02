export type TextPart = { kind: "text"; text: string };

/** 用户消息里的图片(data URL) */
export type ImagePart = { kind: "image"; url: string };

/** 本轮产生的图片:只存受控引用,字节在服务端会话目录,不进模型上下文 */
export type TranscriptImage = {
  id: string;
  src: string;
  name: string;
  caption: string;
  width: number;
  height: number;
};

/** 一个工具边界收集到的图片;skipped = 超出数量或大小上限而没展示的张数 */
export type ImagesPart = { kind: "images"; images: TranscriptImage[]; skipped: number };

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
  /** code_mode 脚本里实际发生的调用 */
  calls?: ScriptCall[];
};

export type ScriptCall = {
  /** 脚本内第几个调用(从 1 开始),同一个序号后到的覆盖先到的 */
  n: number;
  name: string;
  summary: string;
  status: "running" | "done" | "error" | "rejected";
  ms?: number;
  exit_code?: number;
  error?: string;
};

/** 哪条规则触发了这次审批:"tool" = 会话的人工审批开关;"path" = 路径级守卫(目标在工作区外) */
export type ApprovalRule = "tool" | "path";

/** 阶段预算暂停:待执行工具仍在 checkpoint 里,不是已完成或被跳过。 */
export type BudgetLimit = {
  calls: number;
  budget: number;
};

export type TaskProgress = BudgetLimit & {
  current_segment: number;
  max_segments: number;
  total_calls: number;
  total_tokens: number;
  /** 用户是否一次授权过多段;段号本身会随「继续下一段」递增 */
  long_task: boolean;
};

/** 待人工审批的工具调用(bash / write / edit / delete / job_start) */
export type ApprovalRequest = {
  /** tool_call_id */
  id: string;
  name: string;
  args: Record<string, unknown>;
  /** 后端 approval_payload 给的规则:哪条规则拦下这次调用 */
  rule: ApprovalRule;
  /** rule === "path" 时:解析后的工作区外绝对路径 */
  target?: string;
  /** 脚本里的调用:对话里那张 code_mode 卡片的 tool_call_id */
  parent_id?: string;
};

/** 后台事件等系统事实;独立 part,不能混进助手 Markdown 或用户消息 */
export type NoticePart = {
  kind: "notice";
  id: string;
  text: string;
};

export type Part = TextPart | ImagePart | ImagesPart | ReasoningPart | ToolPart | NoticePart;

/** 会话级轻量任务清单:checkpoint 的当前快照,不是聊天消息 */
export type TaskListItem = {
  id: string;
  content: string;
  status: "pending" | "in_progress" | "done";
  note: string;
};

export type TaskList = {
  items: TaskListItem[];
  done: number;
  total: number;
};

/** 运行中发出的、还在后端队列里等着被消费的消息(界面先画个「排队中」的占位气泡) */
export type QueuedInput = {
  /** 后端生成的队列 id:撤销必须按 id,相同文本可能排多次 */
  id: string;
  text: string;
  /** enqueue = 普通等待 / interrupt = 请求加速整批;两者都保持 FIFO */
  mode: "enqueue" | "interrupt";
  /** waiting = 可撤销 / handoff = 已交给 worker,不能再撤回 */
  status: "waiting" | "handoff";
  /** 在当前批次中的处理顺序(从 1 开始) */
  position: number;
};

export type Turn = {
  /** system 仅用于后台事件等系统事实,不能按用户消息撤销或当作模型指令 */
  role: "user" | "assistant" | "system";
  parts: Part[];
  /** 后端历史流水里的消息序号(前端拿它当稳定 key;流式期间本地拼出来的回合没有) */
  seq?: number;
};

/** 已加载的历史窗口:total 是整个会话的消息数,first_seq/last_seq 是窗口的 seq 范围(0 = 空);
 *  earlier_turns 是窗口前面还剩多少个提问(精简模式的翻页单位,按钮用它显示剩余量) */
export type HistoryWindow = {
  total: number;
  first_seq: number;
  last_seq: number;
  earlier_turns?: number;
};

/** 需要回填到已有工具卡片的工具结果(调用在窗口更早的回合里) */
export type ToolResultUpdate = {
  /** tool_call_id */
  id: string;
  result: string;
  cancelled?: boolean;
  calls?: ScriptCall[];
};

/** 轻量轮询的结果(/api/sessions/{id}/status):状态 + 增量消息,不含整个历史 */
export type SessionStatus = {
  session_id: string;
  status: SessionMeta["status"];
  can_resume: boolean;
  queued_messages: QueuedInput[];
  pending_approval?: ApprovalRequest | null;
  pending_budget_limit?: BudgetLimit | null;
  task_progress?: TaskProgress | null;
  context: ContextUsage;
  summary: string;
  compaction: CompactionInfo | null;
  /** 本会话累计用量(缓存命中率) */
  usage?: SessionUsage;
  task_list: TaskList;
  /** after_seq 之后的新回合(追加到窗口末尾) */
  turns: Turn[];
  /** 回填到已有卡片上的工具结果 */
  tool_results: ToolResultUpdate[];
  /** 增量太多被上限截断(这时 turns/tool_results 不可用,前端改走一次整体对齐) */
  truncated?: boolean;
  history: HistoryWindow;
};

/** 一页历史(/api/sessions/{id}/history) */
export type HistoryPage = {
  turns: Turn[];
  history: HistoryWindow;
};

export type Health = {
  ok: boolean;
  /** 当前生效的模型服务(deepseek / local) */
  provider?: string;
  model: string;
  cwd: string;
  has_api_key: boolean;
  /** API Key 来自: saved(本地保存) / env(环境变量) / none */
  api_key_source?: "saved" | "env" | "none";
};

/** 一个模型服务(provider)的配置概览(都脱敏,不含明文 key) */
export type ProviderView = {
  name: string;
  label: string;
  /** 名字下面那行一句话说明(「DeepSeek 官方 API」之类) */
  hint: string;
  /** 生效中的模型名 / 接口地址(已把「默认值」「环境变量」「本地保存」合成最终结果) */
  model: string;
  base_url: string;
  /** provider 自带的默认值(输入框的占位提示) */
  default_base: string;
  default_model: string;
  /** 生效的上下文窗口(tokens):选模型时从 /v1/models 带回来的值,兜底见 providers.py */
  context_window: number;
  api_key_set: boolean;
  api_key_source: "saved" | "env" | "none";
  api_key_hint: string;
  /** 环境变量名(如 DEEPSEEK_API_KEY)与是否检测到 */
  env_key_name: string;
  env_key_set: boolean;
  env_key_hint: string;
  /** 本地保存的 key 是否在 */
  saved_key_set: boolean;
  saved_key_hint: string;
};

/** /api/config/providers/{name}/models:模型列表里的一项 */
export type ModelOption = {
  id: string;
  /** 上下文窗口(tokens);0 = 这家没报 */
  context_window: number;
  /** 模型类型(omlx 会给 llm / vlm,别的服务可能没有) */
  type: string;
};

/** 一个搜索服务(web_search / web_fetch 的后端)的配置概览(脱敏)。
 *  搜索跟同名模型服务**共用一份凭据**,所以这里的 key 字段就是那家模型服务的。 */
export type SearchProviderView = {
  name: string;
  label: string;
  /** 生效值:有 key 且没被显式关掉 —— 只有 true 才把联网工具绑给模型 */
  enabled: boolean;
  /** 用户显式存过的开关;null = 没动过(界面按「有 key 就开」显示) */
  enabled_saved: boolean | null;
  /** 凭据跟哪家模型服务共用(界面写「与 DeepSeek 共用同一个 Key」用) */
  key_provider: string;
  key_provider_label: string;
  base_url: string;
  api_key_set: boolean;
  api_key_source: "saved" | "env" | "none";
  api_key_hint: string;
  env_key_name: string;
  env_key_set: boolean;
  env_key_hint: string;
  saved_key_set: boolean;
  saved_key_hint: string;
};

/** 代码灰字补全(DeepSeek FIM)的配置概览;Key 就是 DeepSeek 模型服务那份 */
export type CompletionView = {
  /** 生效值:用户已开启且有 key */
  enabled: boolean;
  enabled_saved: boolean | null;
  model: string;
  api_key_set: boolean;
  api_key_source: "saved" | "env" | "none";
  api_key_hint: string;
  env_key_name: string;
  env_key_hint: string;
  saved_key_set: boolean;
  saved_key_hint: string;
};

/** 配置概览(/api/config):模型服务 + 搜索服务(都脱敏) */
export type ConfigView = {
  segment_options: number[];
  calls_per_segment: number;
  /** 全局默认的模型服务名(新会话照它建;每个会话可以单独绑别家) */
  provider: string;
  /** 显式配置的临时故障备用服务;不改写会话永久 provider */
  fallback: { enabled: boolean; provider: string };
  /** 全局自动压缩阈值;所有会话共用,下一次压缩判断即生效 */
  auto_compact_percent: number;
  /** 服务端给出的可选百分比,前端不另维护一套档位范围 */
  auto_compact_percent_options: number[];
  providers: ProviderView[];
  /** 搜索服务(目前只有 DeepSeek 一家) */
  search: { providers: SearchProviderView[] };
  completion: CompletionView;
  config_path: string;
  /** 全局默认那家的 key 是否就绪(界面按当前会话绑定的那家再判断) */
  api_key_set: boolean;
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
  /** 脚本模式:用 code_mode 代替直接的文件与命令工具 */
  code_mode: boolean;
  /** 思考强度(none = 关闭思考) */
  reasoning_effort: ReasoningEffort;
  /** 工作区目录(绝对路径;空串 = 用默认工作区) */
  workspace: string;
  /** 这个会话绑定的模型服务名(deepseek / local / kimi);换它 = 模型与上下文窗口一起换 */
  provider: string;
};

/** 单个会话详情:元数据 + 一页对话历史(默认最新一页,history 说明窗口范围) */
export type SessionDetail = SessionMeta & {
  queued_messages: QueuedInput[];
  turns: Turn[];
  history: HistoryWindow;
  can_resume: boolean;
  /** 待人工审批的工具调用(没有则为 null) */
  pending_approval?: ApprovalRequest | null;
  pending_budget_limit?: BudgetLimit | null;
  task_progress?: TaskProgress | null;
  context: ContextUsage;
  /** 压缩后的历史摘要(空串 = 还没压缩过) */
  summary: string;
  compaction: CompactionInfo | null;
  task_list: TaskList;
  /** 本会话累计用量(缓存命中率) */
  usage?: SessionUsage;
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

/** 本会话累计的模型用量(后端 storage/usage.py):「本会话缓存命中率」用它。
 *  每次模型调用累加一次;上下文压缩删掉旧消息也不影响这份累计。 */
export type SessionUsage = {
  /** 累计模型调用次数(含压缩摘要那次) */
  calls: number;
  /** 累计输入 tokens(未命中 + 命中) */
  input_tokens: number;
  /** 累计命中缓存的输入 tokens(DeepSeek 的 prompt_cache_hit_tokens) */
  cache_hit_tokens: number;
  output_tokens: number;
  /** 整个会话的命中率百分比(0-100),后端算好的:命中 / 输入 */
  hit_rate: number;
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

/** 输入框斜杠命令菜单里的一项(目前只有 skill 一种;见 utils/slashCommands.ts) */
export type SlashCommand = {
  /** 命令名(不带 `/`),同时也是 skill 的 name */
  name: string;
  description: string;
  /** 这个 skill 是从哪个 skills 目录扫到的(同名覆盖时能看出谁赢了) */
  source?: string;
};

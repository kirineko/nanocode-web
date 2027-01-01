import type { ContextUsage, HistoryWindow, ReasoningEffort } from "./types";

/** 后端取消工具调用时写回的固定文案 */
export const CANCELLED_RESULT = "error: cancelled by user";

/** token 事件的合并间隔(毫秒):模型每秒会推几十个 token,逐个 setState 会把渲染打满 */
export const TOKEN_FLUSH_MS = 80;
/** 距底部多少像素以内算"贴底"(超过就不自动跟随滚动) */
export const BOTTOM_THRESHOLD = 60;

/** 历史分页。详细模式按记录条数(与后端 settings.HISTORY_PAGE_MESSAGES 一致);
 *  精简模式按提问数(与 settings.HISTORY_PAGE_TURNS 一致)——精简模式的显示单位是一问一答,
 *  按条数翻页会翻出一页却没多出任何提问(一个提问平均上百条记录)。 */
export const HISTORY_PAGE_MESSAGES = 80;
export const HISTORY_PAGE_TURNS = 3;

/** 还没加载任何历史时的窗口 */
export const EMPTY_HISTORY: HistoryWindow = {
  total: 0,
  first_seq: 0,
  last_seq: 0,
  earlier_turns: 0,
};

/** 窗口前面还有没有更早的消息(seq 从 1 开始连续,首条 > 1 就说明还有) */
export function hasOlderHistory(history: HistoryWindow): boolean {
  return history.first_seq > 1;
}

/** 一条消息最多带几张图 */
export const MAX_ATTACHMENTS = 6;

/** 工具图标:工具卡片、过程预览、审批弹窗共用一张表(按名字查,查不到用 ⚙️) */
export const TOOL_ICONS: Record<string, string> = {
  code_mode: "🐍",
  bash: "$",
  ls: "📁",
  read: "📄",
  write: "✏️",
  edit: "✂️",
  delete: "🗑",
  grep: "🔍",
  glob: "🗂",
  web_search: "🌐",
  web_fetch: "📥",
  job_start: "▶️",
  job_list: "📋",
  job_logs: "📜",
  job_stop: "⏹",
};

/** 工具没登记图标时的兜底 */
export const FALLBACK_TOOL_ICON = "⚙️";

/** 精简模式折叠块的标题:运行中按阶段显示,结束后显示「生成过程」 */
export const PHASE_LABELS = {
  thinking: "思考中",
  tool: "工具调用中",
  replying: "回复中",
} as const;
export const PROCESS_LABEL_DONE = "生成过程";

/** 运行中实时预览:工具列表最多几行 / 文字最多取末尾多少字 */
export const PREVIEW_ROWS = 3;
export const PREVIEW_CHARS = 600;

// 选项文案尽量短:原生 select 的宽度由最长选项决定,写「关闭思考」会把整个胶囊撑宽
export const EFFORT_LABELS: Record<ReasoningEffort, string> = {
  none: "关",
  low: "低",
  high: "高",
  max: "最高",
};

export const EFFORT_HINTS: Record<ReasoningEffort, string> = {
  none: "关闭思考:直接回答,最快",
  low: "低强度思考",
  high: "高强度思考(默认)",
  max: "最高强度思考:最慢也最准",
};

/** 后端尚未返回 context 事件时的占位(字段会被事件里的实际值覆盖) */
export const DEFAULT_CONTEXT: ContextUsage = {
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

/** 新会话的默认值(与后端 storage.DEFAULT_APPROVAL / DEFAULT_REASONING_EFFORT 一致) */
export const NEW_SESSION_APPROVAL = false;
export const NEW_SESSION_CODE_MODE = false;
export const NEW_SESSION_EFFORT: ReasoningEffort = "high";

/** 界面模式(精简 / 详细)在 localStorage 里的键;精简是默认模式 */
export const COMPACT_MODE_KEY = "graphcode.ui.compact";

/** 读界面模式:没有存过(或读不到)时默认精简 */
export function readCompactMode(): boolean {
  try {
    return localStorage.getItem(COMPACT_MODE_KEY) !== "0";
  } catch {
    return true; // 无痕模式等禁用了 localStorage:仍按默认(精简)走
  }
}

/** 存界面模式(localStorage 不可用时静默忽略,不影响本次会话) */
export function saveCompactMode(compact: boolean): void {
  try {
    localStorage.setItem(COMPACT_MODE_KEY, compact ? "1" : "0");
  } catch {
    // 忽略
  }
}

// ---------------------------------------------------------------- 侧栏

/** 宽屏下侧栏是否收起 */
export const SIDEBAR_HIDDEN_KEY = "graphcode.ui.sidebarHidden";
/** 收起的工作区分组({路径: true}):刷新后不用重新收一遍 */
const COLLAPSED_GROUPS_KEY = "graphcode.ui.collapsedGroups";

export function readCollapsedGroups(): Record<string, boolean> {
  try {
    const value = JSON.parse(localStorage.getItem(COLLAPSED_GROUPS_KEY) ?? "{}");
    return value && typeof value === "object" ? value : {};
  } catch {
    return {};
  }
}

export function saveCollapsedGroups(value: Record<string, boolean>): void {
  try {
    localStorage.setItem(COLLAPSED_GROUPS_KEY, JSON.stringify(value));
  } catch {
    // 忽略
  }
}

// ---------------------------------------------------------------- AI 辅助功能的开关

/** 输入框幽灵补全(默认开):关掉后就不再请求 /api/suggest */
export const SUGGEST_KEY = "graphcode.ui.suggest";
/** 自动命名会话标题(默认开):随 /api/chat 一起带给后端 */
export const AUTO_TITLE_KEY = "graphcode.ui.autoTitle";

/** 读一个布尔开关:没存过(或 localStorage 不可用)时用默认值 */
export function readFlag(key: string, fallback = true): boolean {
  try {
    const raw = localStorage.getItem(key);
    return raw === null ? fallback : raw !== "0";
  } catch {
    return fallback;
  }
}

/** 存一个布尔开关(写不了就只对本次页面生效) */
export function saveFlag(key: string, value: boolean): void {
  try {
    localStorage.setItem(key, value ? "1" : "0");
  } catch {
    // 忽略
  }
}

/** 补全请求的防抖:停顿这么久才去问模型(一直打字时一个请求都不发) */
export const SUGGEST_DEBOUNCE_MS = 600;
/** 草稿太短不补(与后端的 SUGGEST_MIN_DRAFT 一致;前端先挡一道省一次请求) */
export const SUGGEST_MIN_DRAFT = 3;

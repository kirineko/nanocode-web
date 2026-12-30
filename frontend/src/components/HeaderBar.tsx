/** 顶栏:品牌、缺 Key 提示、服务抽屉按钮、上下文条、审批开关、思考强度、界面模式。 */

import { ContextBar } from "./ContextBar";
import { EFFORT_HINTS, EFFORT_LABELS, PROCESS_LABEL_DONE } from "../constants";
import type { CompactionInfo, ConfigView, ContextUsage, ReasoningEffort } from "../types";

type Props = {
  config: ConfigView | null;
  onOpenConfig: () => void;
  jobCounts: { total: number; running: number };
  onToggleJobs: () => void;
  sessionId: string;
  context: ContextUsage | null;
  compacting: boolean;
  compaction: CompactionInfo | null;
  summary: string;
  showSummary: boolean;
  onToggleSummary: () => void;
  onCompact: () => void;
  compactDisabled: boolean;
  approvalRequired: boolean;
  onToggleApproval: () => void;
  approvalPending: boolean;
  reasoningEffort: ReasoningEffort;
  onChangeReasoning: (effort: ReasoningEffort) => void;
  remoteRunning: boolean;
  /** 界面模式:true = 精简(默认,只显示问答,中间过程折叠) */
  compactMode: boolean;
  onToggleCompactMode: () => void;
};

export function HeaderBar(props: Props) {
  const { config, jobCounts, approvalPending } = props;
  return (
    <header className="header">
      <div className="header-title">
        <span className="brand">
          <Logo size={22} />
          <span className="brand-name">graphcode</span>
        </span>
        {config && !config.api_key_set && (
          <button
            className="key-missing"
            onClick={props.onOpenConfig}
            title="在左侧「配置」面板填写 DeepSeek API Key,或设置环境变量 DEEPSEEK_API_KEY"
          >
            ⚠ 缺少 API Key
          </button>
        )}
      </div>
      <div className="header-right">
        <button
          className={`jobs-btn ${jobCounts.running > 0 ? "active" : ""}`}
          onClick={props.onToggleJobs}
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
        {props.sessionId && (
          <ContextBar
            context={props.context}
            compacting={props.compacting}
            compaction={props.compaction}
            summary={props.summary}
            showSummary={props.showSummary}
            onToggleSummary={props.onToggleSummary}
            onCompact={props.onCompact}
            disabled={props.compactDisabled}
          />
        )}
        <ApprovalToggle
          enabled={props.approvalRequired}
          onToggle={props.onToggleApproval}
          disabled={approvalPending}
          hint={
            approvalPending
              ? "请先批准或拒绝等待中的工具调用"
              : props.sessionId
                ? undefined
                : "发送第一条消息时会带上当前开关状态"
          }
        />
        <EffortSelect
          value={props.reasoningEffort}
          onChange={props.onChangeReasoning}
          disabled={props.remoteRunning}
        />
        <UiModeToggle compact={props.compactMode} onToggle={props.onToggleCompactMode} />
      </div>
    </header>
  );
}

/** 界面模式:精简(默认,只显示用户提问与最终答案,中间过程折叠)/ 详细(全部展开) */
function UiModeToggle({ compact, onToggle }: { compact: boolean; onToggle: () => void }) {
  return (
    <button
      className={`ui-mode-toggle ${compact ? "on" : ""}`}
      onClick={onToggle}
      aria-pressed={compact}
      title={
        compact
          ? `精简模式:只显示问题与最终答案,其余收进「${PROCESS_LABEL_DONE}」(点击切换到详细模式)`
          : "详细模式:显示全部思考过程与工具调用(点击切换到精简模式)"
      }
    >
      {compact ? "精简" : "详细"}
    </button>
  );
}

/**
 * 品牌标识:一个圆角方块里的三节点循环图(两条实线 + 一条虚线),
 * 对应项目本身的 LangGraph 结构 llm_call ⇄ tool_node。
 * 与 frontend/public/favicon.svg 是同一套图形,只是尺寸可调。
 */
function Logo({ size = 22 }: { size?: number }) {
  return (
    <svg
      className="brand-logo"
      width={size}
      height={size}
      viewBox="0 0 32 32"
      role="img"
      aria-label="graphcode"
    >
      <defs>
        <linearGradient
          id="gc-logo"
          x1="4"
          y1="2"
          x2="28"
          y2="30"
          gradientUnits="userSpaceOnUse"
        >
          <stop stopColor="#5b9bff" />
          <stop offset="0.55" stopColor="#2563eb" />
          <stop offset="1" stopColor="#16297a" />
        </linearGradient>
      </defs>
      <rect width="32" height="32" rx="9" fill="url(#gc-logo)" />
      <g fill="none" stroke="#ffffff" strokeWidth="2" strokeLinecap="round" opacity="0.72">
        <path d="M17.4 10.6 L10.6 20.2" />
        <path d="M11.9 21.4 L21.6 21.1" />
        <path d="M23.2 19.9 L19.4 12.4" strokeDasharray="2.4 2.6" />
      </g>
      <circle cx="17.6" cy="9.2" r="3.4" fill="#ffffff" />
      <circle cx="9.6" cy="22.2" r="2.7" fill="#ffffff" />
      <circle cx="23.6" cy="21.4" r="2.7" fill="#ffffff" />
    </svg>
  );
}

/** 人工审批开关:开启后 bash / write / edit 执行前需弹窗批准 */
function ApprovalToggle({
  enabled,
  onToggle,
  disabled,
  hint,
}: {
  enabled: boolean;
  onToggle: () => void;
  disabled?: boolean;
  hint?: string;
}) {
  const title =
    hint ??
    (enabled
      ? "已开启:执行 bash / write / edit 前需要你批准"
      : "已关闭:bash / write / edit 直接执行,不弹审批");

  return (
    <button
      className={`approval-toggle ${enabled ? "on" : ""}`}
      onClick={onToggle}
      disabled={disabled}
      title={title}
      aria-pressed={enabled}
    >
      <span className="approval-toggle-track">
        <span className="approval-toggle-knob" />
      </span>
      <span className="approval-toggle-label">{`人工审批 ${enabled ? "开" : "关"}`}</span>
    </button>
  );
}

/** 思考强度下拉(顶栏胶囊) */
function EffortSelect(props: {
  value: ReasoningEffort;
  onChange: (effort: ReasoningEffort) => void;
  disabled: boolean;
}) {
  return (
    <label
      className="effort-select"
      title={`思考强度:${EFFORT_HINTS[props.value]}(下一轮生效)`}
    >
      <span>思考</span>
      <select
        value={props.value}
        onChange={(e) => props.onChange(e.target.value as ReasoningEffort)}
        disabled={props.disabled}
        aria-label="思考强度"
      >
        {(Object.keys(EFFORT_LABELS) as ReasoningEffort[]).map((key) => (
          <option key={key} value={key} title={EFFORT_HINTS[key]}>
            {EFFORT_LABELS[key]}
          </option>
        ))}
      </select>
    </label>
  );
}

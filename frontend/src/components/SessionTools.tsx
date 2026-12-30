/** 输入区工具条:会话级设置与操作。
 *
 *  原先这些都挤在顶栏里(顶栏放不下会互相压住):人工审批开关、思考强度、压缩上下文、摘要。
 *  它们都是「下一轮/这一轮对话怎么跑」的设置,跟着输入区更好找,顶栏只留状态显示。
 */

import { useState } from "react";
import { EFFORT_HINTS, EFFORT_LABELS } from "../constants";
import type { CompactionInfo, ReasoningEffort } from "../types";
import { SummaryPanel } from "./SummaryPanel";

type Props = {
  /** 有没有选中的会话(没有会话时压缩/摘要按钮不显示) */
  sessionId: string;
  approvalRequired: boolean;
  onToggleApproval: () => void;
  approvalPending: boolean;
  reasoningEffort: ReasoningEffort;
  onChangeReasoning: (effort: ReasoningEffort) => void;
  remoteRunning: boolean;
  compacting: boolean;
  compaction: CompactionInfo | null;
  summary: string;
  onCompact: () => void;
  compactDisabled: boolean;
};

export function SessionTools(props: Props) {
  const [showSummary, setShowSummary] = useState(false);
  return (
    <div className="session-tools">
      <ApprovalToggle
        enabled={props.approvalRequired}
        onToggle={props.onToggleApproval}
        disabled={props.approvalPending}
        hint={
          props.approvalPending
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

      {props.sessionId && (
        <div className="session-tools-right">
          {props.summary && (
            <button
              className={`context-btn ${showSummary ? "active" : ""}`}
              onClick={() => setShowSummary((v) => !v)}
              title="查看被压缩掉的历史摘要"
            >
              📝 摘要
            </button>
          )}
          <button
            className="context-btn"
            onClick={props.onCompact}
            disabled={props.compactDisabled || props.compacting}
            title={
              props.compaction && !props.compaction.skipped
                ? `上次压缩:${props.compaction.summarized} 条 → 摘要,保留 ${props.compaction.kept} 条`
                : "把较早的历史消息压缩成摘要（可指定重点）"
            }
          >
            {props.compacting ? "压缩中…" : "🗜 压缩上下文"}
          </button>

          {showSummary && props.summary && (
            <SummaryPanel
              summary={props.summary}
              compaction={props.compaction}
              onClose={() => setShowSummary(false)}
            />
          )}
        </div>
      )}
    </div>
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
      ? "已开启:执行 bash / write / edit / delete 前需要你批准"
      : "已关闭:bash / write / edit / delete 直接执行,不弹审批") +
      "\n（写工作区之外的 write / edit / delete 始终要批准,与这个开关无关）";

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

/** 思考强度下拉 */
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

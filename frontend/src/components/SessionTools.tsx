/** 输入区工具条:会话级设置与操作(「长任务」例外,只授权本次发送)。
 *
 *  原先这些都挤在顶栏里(顶栏放不下会互相压住):人工审批开关、思考强度、压缩上下文、摘要。
 *  它们都是「下一轮/这一轮对话怎么跑」的设置,跟着输入区更好找,顶栏只留状态显示。
 */

import { useState } from "react";
import { EFFORT_HINTS, EFFORT_LABELS } from "../constants";
import type { CompactionInfo, ProviderView, ReasoningEffort, TaskList } from "../types";
import { formatTokens } from "./ContextBar";
import { SummaryPanel } from "./SummaryPanel";
import { CompressIcon, FileTextIcon, ListIcon } from "./icons";

type Props = {
  /** 有没有选中的会话(没有会话时压缩/摘要按钮不显示) */
  sessionId: string;
  approvalRequired: boolean;
  onToggleApproval: () => void;
  approvalPending: boolean;
  codeMode: boolean;
  maxSegments: number;
  onSegments: (segments: number) => void;
  segmentOptions: number[];
  callsPerSegment?: number;
  running: boolean;
  onToggleCodeMode: () => void;
  reasoningEffort: ReasoningEffort;
  onChangeReasoning: (effort: ReasoningEffort) => void;
  /** 可选的模型服务(全局配置里的那几家)与这个会话当前绑定的那家 */
  providers: ProviderView[];
  provider: string;
  onChangeProvider: (provider: string) => void;
  remoteRunning: boolean;
  compacting: boolean;
  compaction: CompactionInfo | null;
  taskList: TaskList;
  summary: string;
  onCompact: () => void;
  compactDisabled: boolean;
};

export function SessionTools(props: Props) {
  const [showSummary, setShowSummary] = useState(false);
  const [showTasks, setShowTasks] = useState(false);
  return (
    <div className="session-tools">
      <ApprovalToggle
        enabled={props.approvalRequired}
        onToggle={props.onToggleApproval}
        disabled={props.approvalPending}
        hint={
          props.approvalPending
            ? "请先处理掉正在等待确认的操作"
            : props.sessionId
              ? undefined
              : "发送第一条消息时会带上当前开关状态"
        }
      />
      <CodeModeToggle enabled={props.codeMode} onToggle={props.onToggleCodeMode} />
      {!props.running && props.callsPerSegment && props.segmentOptions.length > 0 && (
        <label
          className={`effort-select segment-choice${props.maxSegments > 1 ? " enabled" : ""}`}
          title={`仅用于下次发送，每段最多 ${props.callsPerSegment} 次主模型调用。关闭页面仍会执行，审批时暂停。`}
        >
          <span>长任务</span>
          <select
            aria-label="长任务总段数"
            value={props.maxSegments}
            onChange={(event) => props.onSegments(Number(event.target.value))}
          >
            <option value={1}>关闭</option>
            {props.segmentOptions.map((n) => (
              <option key={n} value={n}>{n} 段</option>
            ))}
          </select>
        </label>
      )}
      {!props.running && props.maxSegments > 1 && props.callsPerSegment && (
        <span className="segment-note">
          仅本次 · 最多 {props.maxSegments * props.callsPerSegment} 次主模型调用 · 关闭页面仍会继续
        </span>
      )}
      <ProviderSelect
        providers={props.providers}
        value={props.provider}
        onChange={props.onChangeProvider}
        disabled={props.remoteRunning}
      />
      <EffortSelect
        value={props.reasoningEffort}
        onChange={props.onChangeReasoning}
        disabled={props.remoteRunning}
      />

      {props.sessionId && (
        <div className="session-tools-right">
          {props.taskList.total > 0 && (
            <div className="task-list-wrap">
              <button
                className={`context-btn task-list-toggle ${showTasks ? "active" : ""}`}
                onClick={() => setShowTasks((value) => !value)}
                aria-expanded={showTasks}
                title="查看本次任务的轻量清单"
              >
                <ListIcon size={13} /> 清单 <span className="task-list-count">{props.taskList.done}/{props.taskList.total}</span>
              </button>
              {showTasks && <TaskListPanel taskList={props.taskList} onClose={() => setShowTasks(false)} />}
            </div>
          )}
          {props.summary && (
            <button
              className={`context-btn ${showSummary ? "active" : ""}`}
              onClick={() => setShowSummary((v) => !v)}
              title="查看被压缩掉的历史摘要"
            >
              <FileTextIcon size={13} /> 摘要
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
            <CompressIcon size={13} /> {props.compacting ? "压缩中…" : "压缩上下文"}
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

/** 当前任务清单的轻量弹出层:只读展示,模型通过工具更新,不让 UI 伪造完成状态。 */
function TaskListPanel({ taskList, onClose }: { taskList: TaskList; onClose: () => void }) {
  return (
    <div className="task-list-panel" role="dialog" aria-label="任务清单">
      <div className="task-list-head">
        <strong>任务清单</strong>
        <span>{taskList.done}/{taskList.total} 已完成</span>
        <button className="task-list-close" onClick={onClose} aria-label="关闭任务清单">×</button>
      </div>
      <div className="task-list-items">
        {taskList.items.map((task) => (
          <div className={`task-list-item ${task.status}`} key={task.id}>
            <span className="task-list-mark" aria-hidden>
              {task.status === "done" ? "✓" : task.status === "in_progress" ? "→" : "○"}
            </span>
            <div>
              <div className="task-list-content">{task.content}</div>
              {task.note && <div className="task-list-note">{task.note}</div>}
            </div>
          </div>
        ))}
      </div>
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

/** 脚本模式开关:开启后模型通过 Python 脚本读写文件、执行命令 */
function CodeModeToggle({ enabled, onToggle }: { enabled: boolean; onToggle: () => void }) {
  return (
    <button
      className={`approval-toggle code-mode ${enabled ? "on" : ""}`}
      onClick={onToggle}
      title={
        (enabled
          ? "已开启:模型写 Python 脚本调用读写和命令,多步任务通常更省 token"
          : "已关闭:模型逐个调用读写和命令工具") + "\n下一轮生效;审批规则不变"
      }
      aria-pressed={enabled}
    >
      <span className="approval-toggle-track">
        <span className="approval-toggle-knob" />
      </span>
      <span className="approval-toggle-label">{`脚本模式 ${enabled ? "开" : "关"}`}</span>
    </button>
  );
}

/** 模型服务下拉:这个会话用哪家(切换 = 模型与上下文窗口一起换,只影响本会话) */
function ProviderSelect(props: {
  providers: ProviderView[];
  value: string;
  onChange: (provider: string) => void;
  disabled: boolean;
}) {
  if (props.providers.length === 0) return null;
  const current = props.providers.find((item) => item.name === props.value);
  return (
    <label
      className="provider-select"
      title={
        `本会话的模型服务（只影响这条会话，下一轮生效；配置面板里的「设为新会话默认」只管新会话）` +
        (current ? `\n当前:${current.label} / ${current.model} · 窗口 ${formatTokens(current.context_window)}` : "")
      }
    >
      <span>模型</span>
      <select
        value={props.value}
        onChange={(e) => props.onChange(e.target.value)}
        disabled={props.disabled}
        aria-label="模型服务"
      >
        {props.providers.map((item) => (
          <option key={item.name} value={item.name}>
            {item.label}
          </option>
        ))}
      </select>
    </label>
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

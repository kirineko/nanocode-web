/** 人工审批开关:开启后 bash / write / edit 执行前需弹窗批准 */
export function ApprovalToggle({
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
      <span className="approval-toggle-label">
        {`人工审批 ${enabled ? "开" : "关"}`}
      </span>
    </button>
  );
}

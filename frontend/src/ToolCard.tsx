import type { ToolPart } from "./types";

const TOOL_ICONS: Record<string, string> = {
  bash: "$",
  read: "📄",
  write: "✏️",
  edit: "✂️",
  grep: "🔍",
  glob: "🗂",
  web_search: "🌐",
  web_fetch: "📥",
};

export function ToolCard({ part }: { part: ToolPart }) {
  const icon = TOOL_ICONS[part.name] ?? "⚙️";
  const summary = Object.values(part.args)
    .map((v) => String(v))
    .join(" · ");

  return (
    <div
      className={`tool-card ${part.running ? "running" : ""} ${
        part.paused ? "paused" : ""
      } ${part.awaiting ? "awaiting" : ""} ${part.cancelled ? "cancelled" : ""}`}
    >
      <div className="tool-header">
        <span className="tool-icon">{icon}</span>
        <span className="tool-name">{part.name}</span>
        <span className="tool-args" title={summary}>
          {summary}
        </span>
        <span className="tool-status">
          {part.running ? (
            <span className="spinner" />
          ) : part.awaiting ? (
            "待审批"
          ) : part.paused ? (
            "已暂停"
          ) : part.cancelled ? (
            "已取消"
          ) : (
            "✓"
          )}
        </span>
      </div>
      {part.result !== undefined && (
        <details>
          <summary>输出</summary>
          <pre>{part.result}</pre>
        </details>
      )}
    </div>
  );
}

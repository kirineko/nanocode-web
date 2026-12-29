import type { CompactionInfo, ContextUsage } from "../types";

/** 把 token 数缩写成 1.2K / 355K / 1.0M */
export function formatTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(n >= 100_000 ? 0 : 1)}K`;
  return String(n);
}

type Props = {
  context: ContextUsage | null;
  compacting: boolean;
  compaction: CompactionInfo | null;
  summary: string;
  showSummary: boolean;
  onToggleSummary: () => void;
  onCompact: () => void;
  disabled: boolean;
};

/** 顶栏里的上下文占用条:用量百分比 + 压缩按钮 + 摘要查看 */
export function ContextBar({
  context,
  compacting,
  compaction,
  summary,
  showSummary,
  onToggleSummary,
  onCompact,
  disabled,
}: Props) {
  const usage = context ?? null;
  const percent = Math.min(100, usage?.percent ?? 0);
  // 自动压缩阈值线:用量越过它就会在图里触发压缩
  const threshold = usage?.auto_compact_percent ?? 40;
  const near = percent >= threshold * 0.8;
  const over = percent >= threshold;

  return (
    <div className="context-bar">
      <div
        className={`context-meter ${near ? "near" : ""} ${over ? "over" : ""}`}
        title={
          usage
            ? [
                `上下文占用约 ${usage.tokens} / ${usage.window} tokens`,
                usage.exact ? "（基于最近一次模型返回的 usage）" : "（估算值）",
                `消息 ${usage.messages} 条`,
                `达到 ${threshold}% 时自动压缩`,
              ].join("\n")
            : "上下文用量未知"
        }
      >
        <div className="context-track">
          <div
            className="context-fill"
            style={{ width: `${percent}%` }}
          />
          <div
            className="context-threshold"
            style={{ left: `${threshold}%` }}
          />
        </div>
        <span className="context-label">
          {usage ? `${percent.toFixed(1)}%` : "—"}
          {usage && (
            <em>
              {formatTokens(usage.tokens)} / {formatTokens(usage.window)}
            </em>
          )}
        </span>
      </div>

      {summary && (
        <button
          className={`context-btn ${showSummary ? "active" : ""}`}
          onClick={onToggleSummary}
          title="查看被压缩掉的历史摘要"
        >
          📝 摘要
        </button>
      )}
      <button
        className="context-btn"
        onClick={onCompact}
        disabled={disabled || compacting}
        title={
          compaction && !compaction.skipped
            ? `上次压缩:${compaction.summarized} 条 → 摘要,保留 ${compaction.kept} 条`
            : "把较早的历史消息压缩成摘要（可指定重点）"
        }
      >
        {compacting ? "压缩中…" : "🗜 压缩上下文"}
      </button>

      {showSummary && summary && (
        <div className="summary-panel">
          <div className="summary-head">
            <span>历史摘要</span>
            {compaction && (
              <span className="summary-meta">
                {compaction.manual ? "手动压缩" : "自动压缩"}
                {compaction.summarized
                  ? ` · 压缩了 ${compaction.summarized} 条`
                  : ""}
                {compaction.tokens_before && compaction.tokens_after
                  ? ` · ${formatTokens(compaction.tokens_before)} → ${formatTokens(compaction.tokens_after)}`
                  : ""}
              </span>
            )}
            <button className="summary-close" onClick={onToggleSummary}>
              ×
            </button>
          </div>
          <pre className="summary-body">{summary}</pre>
        </div>
      )}
    </div>
  );
}

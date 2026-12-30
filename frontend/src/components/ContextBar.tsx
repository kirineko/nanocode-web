import type { ContextUsage, SessionUsage } from "../types";

/** 把 token 数缩写成 1.2K / 355K / 1.0M */
export function formatTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(n >= 100_000 ? 0 : 1)}K`;
  return String(n);
}

/** 缓存命中率的四档:99%+ / 97%+ / 90%+ / 90% 以下。
 *  命中 0.02 元/M、未命中 1 元/M,差 50 倍,所以 99% 与 90% 的花费差了近 5 倍 —— 值得分档看。 */
export type CacheTier = "t99" | "t97" | "t90" | "low";

export function cacheTier(rate: number): CacheTier {
  if (rate >= 99) return "t99";
  if (rate >= 97) return "t97";
  if (rate >= 90) return "t90";
  return "low";
}

/** 四档的悬停说明(也用在 title 里) */
export const CACHE_TIER_HINTS: Record<CacheTier, string> = {
  t99: "99% 以上:基本全命中(稳态)",
  t97: "97% ~ 99%:良好",
  t90: "90% ~ 97%:一般(压缩 / 换模型之后会掉到这)",
  low: "90% 以下:偏低(注意冷启动与压缩频率)",
};

type Props = {
  context: ContextUsage | null;
  /** 本会话累计用量(缓存命中率):整个会话所有调用的聚合,不是最近一次请求 */
  usage: SessionUsage | null;
};

/** 顶栏里的上下文占用条 + 缓存指示灯(纯状态显示;操作按钮在输入区工具条 SessionTools) */
export function ContextBar({ context, usage: sessionUsage }: Props) {
  const usage = context ?? null;
  const percent = Math.min(100, usage?.percent ?? 0);
  // 自动压缩阈值线:用量越过它就会在图里触发压缩
  const threshold = usage?.auto_compact_percent ?? 40;
  const near = percent >= threshold * 0.8;
  const over = percent >= threshold;
  // DeepSeek 硬盘缓存:本会话累计命中率(命中价 0.02 元/M,未命中价 1 元/M)
  const cached = sessionUsage && sessionUsage.calls > 0 && sessionUsage.input_tokens > 0;
  const sessionRate = cached ? sessionUsage.hit_rate : null;
  const tier: CacheTier = sessionRate === null ? "low" : cacheTier(sessionRate);
  const missedTokens = cached
    ? Math.max(0, sessionUsage.input_tokens - sessionUsage.cache_hit_tokens)
    : 0;

  return (
    <div className="context-bar">
      <div
        className={`context-meter ${near ? "near" : ""} ${over ? "over" : ""}`}
        title={
          usage
            ? `上下文 ${formatTokens(usage.tokens)} / ${formatTokens(usage.window)}（${percent.toFixed(1)}%）\n` +
              `${usage.messages} 条消息 · 到 ${threshold}% 自动压缩` +
              (usage.exact ? "" : "\n（估算值）")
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

      {sessionRate !== null && (
        <span
          className={`context-cache ${tier}`}
          title={
            `缓存命中率 ${sessionRate.toFixed(1)}%（本会话累计，${sessionUsage!.calls} 次调用）\n` +
            `命中 ${formatTokens(sessionUsage!.cache_hit_tokens)} / 输入 ${formatTokens(
              sessionUsage!.input_tokens,
            )}，未命中 ${formatTokens(missedTokens)}\n` +
            CACHE_TIER_HINTS[tier]
          }
        >
          {/* 四档指示灯:颜色 + 圆点 + 百分比,一眼看出在哪一档 */}
          <span className={`cache-led ${tier}`} aria-hidden />
          缓存 {sessionRate >= 99.95 ? "100" : sessionRate.toFixed(1)}%
        </span>
      )}
    </div>
  );
}

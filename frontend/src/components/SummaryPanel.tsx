/** 历史摘要面板(挂在输入区工具条上,向上弹)。
 *
 *  之前是 `<pre>{summary}</pre>` 直接显示原文,模型写的 `## SESSION INTENT`、`**粗体**`、
 *  `` `路径` `` 都原样摊在那儿,读起来很累。现在按 Markdown 子集排版(见 utils/summary.ts),
 *  头部带压缩信息的胶囊 + 复制按钮。 */

import { useEffect, useMemo, useRef, useState } from "react";
import type { CompactionInfo } from "../types";
import { parseSummary, summaryStats } from "../utils/summary";
import type { SummaryInline } from "../utils/summary";
import { formatTokens } from "./ContextBar";

type Props = {
  summary: string;
  /** 最近一次压缩的记录(手动/自动、压了多少条、token 前后) */
  compaction: CompactionInfo | null;
  onClose: () => void;
};

export function SummaryPanel({ summary, compaction, onClose }: Props) {
  const blocks = useMemo(() => parseSummary(summary), [summary]);
  const stats = useMemo(() => summaryStats(summary), [summary]);
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number | null>(null);

  useEffect(
    () => () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    },
    [],
  );

  const copy = async () => {
    const ok = await copyText(summary);
    if (!ok) return;
    setCopied(true);
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => setCopied(false), 1400);
  };

  return (
    <aside className="summary-panel up" aria-label="历史摘要">
      <header className="summary-head">
        <span className="summary-title">历史摘要</span>
        <span className="summary-chips">
          {compaction && (
            <span className="summary-chip">
              {compaction.manual ? "手动压缩" : "自动压缩"}
            </span>
          )}
          {compaction?.summarized ? (
            <span className="summary-chip">{compaction.summarized} 条 → 摘要</span>
          ) : null}
          {compaction?.tokens_before && compaction?.tokens_after ? (
            <span className="summary-chip">
              {formatTokens(compaction.tokens_before)} →{" "}
              {formatTokens(compaction.tokens_after)}
            </span>
          ) : null}
          <span className="summary-chip muted">
            {stats.sections > 0
              ? `${stats.sections} 节 · ${stats.lines} 行`
              : `${stats.lines} 行`}
          </span>
        </span>
        <button
          className="summary-action"
          onClick={() => void copy()}
          title="复制摘要原文(Markdown)"
        >
          {copied ? "已复制" : "复制"}
        </button>
        <button className="summary-close" onClick={onClose} title="关闭">
          ×
        </button>
      </header>

      <div className="summary-body">
        {blocks.length === 0 ? (
          <p className="summary-empty">(摘要为空)</p>
        ) : (
          blocks.map((block, index) => {
            if (block.kind === "heading") {
              const Tag = block.level === 2 ? "h4" : "h5";
              return (
                <Tag className={`summary-heading level${block.level}`} key={index}>
                  <Inlines parts={block.inlines} />
                </Tag>
              );
            }
            if (block.kind === "list") {
              return (
                <ul
                  className={`summary-list ${block.ordered ? "ordered" : ""}`}
                  key={index}
                >
                  {block.items.map((item, i) => (
                    <li key={i}>
                      {block.ordered && (
                        <span className="summary-marker">{item.marker || i + 1}.</span>
                      )}
                      <span>
                        <Inlines parts={item.inlines} />
                      </span>
                    </li>
                  ))}
                </ul>
              );
            }
            return (
              <p className="summary-paragraph" key={index}>
                <Inlines parts={block.inlines} />
              </p>
            );
          })
        )}
      </div>
    </aside>
  );
}

/** 写剪贴板:先用 Clipboard API,失败就退回隐藏 textarea + execCommand。
 *  (非 https、权限被拒、页面没焦点时 writeText 会抛,退回的这条路基本都能成) */
async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-1000px";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch {
      ok = false;
    }
    area.remove();
    return ok;
  }
}

/** 行内片段:`代码` 用等宽小色块,粗体用 <strong>(内部可能还嵌着代码) */
function Inlines({ parts }: { parts: SummaryInline[] }) {
  return (
    <>
      {parts.map((part, i) => {
        if (part.kind === "code") return <code key={i}>{part.text}</code>;
        if (part.kind === "bold") {
          return (
            <strong key={i}>
              <Inlines parts={part.parts} />
            </strong>
          );
        }
        return <span key={i}>{part.text}</span>;
      })}
    </>
  );
}

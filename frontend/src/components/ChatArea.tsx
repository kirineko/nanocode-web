/** 消息区:精简模式(只显示问与答,中间过程折叠)/ 详细模式(全部展开)+ 恢复提示 + 错误横幅。 */

import { memo, useEffect, useMemo, useRef, useState } from "react";
import rehypeHighlight from "rehype-highlight";
import remarkGfm from "remark-gfm";
import ReactMarkdown from "react-markdown";
import "highlight.js/styles/github.css";
import type { ToolPart, Turn } from "../types";
import {
  type Exchange,
  groupExchanges,
  previewRows,
  processStateText,
  processSummary,
  processTitle,
  reuseExchanges,
} from "../utils/exchanges";

type Props = {
  turns: Turn[];
  streaming: boolean;
  canResume: boolean;
  remoteRunning: boolean;
  approvalPending: boolean;
  banner: string | null;
  /** 窗口前面还有更早的消息(点按钮往前翻一页) */
  hasMore: boolean;
  loadingMore: boolean;
  /** 窗口前面还剩多少个提问(精简模式的翻页单位;0 = 未知/没有) */
  earlierTurns: number;
  /** 精简模式:只显示用户提问与最终答案,中间过程折叠 */
  compact: boolean;
  chatRef: { current: HTMLElement | null };
  onScroll: () => void;
  onResume: () => void;
  onLoadMore: () => void;
};

export function ChatArea(props: Props) {
  const { turns, streaming } = props;
  const live = streaming || props.remoteRunning;
  // 精简模式的分组:一次提问 = 用户回合 + 它后面的全部 assistant 回合。
  // reuseExchanges:流式期间没变化的组沿用上次的对象引用,只有正在变的那一组重渲染
  const exchangesRef = useRef<Exchange[]>([]);
  const exchanges = useMemo(() => {
    if (!props.compact) return [];
    const next = reuseExchanges(exchangesRef.current, groupExchanges(turns, live));
    exchangesRef.current = next;
    return next;
  }, [props.compact, turns, live]);
  return (
    <main className="chat" ref={props.chatRef} onScroll={props.onScroll}>
      {props.hasMore && (
        <div className="history-more">
          <button className="history-more-btn" disabled={props.loadingMore} onClick={props.onLoadMore}>
            {props.loadingMore
              ? "加载中…"
              : props.earlierTurns > 0
                ? `↑ 加载更早的消息（还有 ${props.earlierTurns} 个提问）`
                : "↑ 加载更早的消息"}
          </button>
        </div>
      )}
      {turns.length === 0 && (
        <div className="empty">
          向 Agent 提问,它可以读写文件、执行命令来帮你完成编码任务。
        </div>
      )}
      {props.compact
        ? exchanges.map((exchange) => <ExchangeView key={exchange.key} exchange={exchange} />)
        : turns.map((turn, i) => (
            <TurnView key={turn.seq ?? i} turn={turn} liveTurn={streaming && i === turns.length - 1} />
          ))}
      {props.canResume && !streaming && !props.remoteRunning && !props.approvalPending && (
        <div className="resume-hint">
          检测到上次运行有未完成的步骤,可从检查点继续。
          <button className="resume-btn" onClick={props.onResume}>
            ▶ 继续运行
          </button>
        </div>
      )}
      {props.banner && <div className="banner">{props.banner}</div>}
    </main>
  );
}

/** 精简模式的一组:用户提问 → 折叠的中间过程 → 最终答案 */
const ExchangeView = memo(function ExchangeView({ exchange }: { exchange: Exchange }) {
  const { user, process, answer, answerLive, status } = exchange;
  const hasProcess = process.length > 0;
  // 过程里什么都没有但仍在运行(刚发出、模型还没开始输出):也要显示呼吸灯
  const showProcess = hasProcess || status !== "done";
  return (
    <>
      {user && (
        <div className="turn user">
          <UserTurn turn={user} />
        </div>
      )}
      {showProcess && <ProcessFold exchange={exchange} />}
      {answer !== null && (
        <div className="turn assistant">
          <div className="assistant-parts">
            <div className={`assistant-text ${answerLive ? "streaming" : ""}`}>
              <Markdown text={answer} />
            </div>
          </div>
        </div>
      )}
    </>
  );
});

/** 中间过程的折叠块:呼吸灯 + 阶段状态 + 步数指示器;收起时运行中显示实时预览,
 *  结束后显示一行小结;展开后是原有的思考块与工具卡片。 */
const ProcessFold = memo(function ProcessFold({ exchange }: { exchange: Exchange }) {
  const [open, setOpen] = useState(false);
  const { steps, status, phase, process, answer } = exchange;
  const running = status === "running";
  const active = running || status === "awaiting";
  const state = processStateText(exchange);
  const rows = active && !open ? previewRows(process) : [];
  const latestText = [...rows].reverse().find((row) => row.kind !== "tool");
  // 不调工具、直接回复时没有过程可预览,正文本身就是进度
  const showPreview = active && !open && (rows.length > 0 || answer === null);
  return (
    <div className={`process ${status} ${running ? `phase-${phase}` : ""} ${open ? "open" : ""}`}>
      <button
        type="button"
        className="process-head"
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
        title={open ? "收起" : "展开查看思考过程与工具调用"}
      >
        <span className={`process-dot ${active ? "live" : ""}`} aria-hidden />
        <span className="process-title">{processTitle(exchange)}</span>
        {running && <span className="process-ellipsis" aria-hidden />}
        {state && <span className="process-state">{state}</span>}
        {steps > 0 && (
          <span className="process-steps" title={`共 ${steps} 次工具调用`}>
            {steps} 步
          </span>
        )}
        <span className="process-caret">{open ? "▾" : "▸"}</span>
      </button>
      {showPreview && (
        <div className="process-preview" onClick={() => setOpen(true)}>
          {rows.length === 0 && (
            <>
              <div className="preview-row">已发送，等待模型响应…</div>
              <div className="preview-skeleton" />
              <div className="preview-skeleton short" />
            </>
          )}
          {rows.map((row, i) =>
            row.kind === "tool" ? (
              <PreviewTool key={i} part={row.part} />
            ) : (
              <div key={i} className={`preview-row ${row === latestText ? "latest" : ""}`}>
                <span className="preview-label">{row.kind === "reasoning" ? "思考" : "说明"}</span>
                {row.text}
              </div>
            ),
          )}
        </div>
      )}
      {!active && !open && process.length > 0 && (
        <div className="process-summary" onClick={() => setOpen(true)}>
          {processSummary(process)}
        </div>
      )}
      {open && (
        <div className="process-body">
          {process.map((turn, i) => (
            <AssistantTurn
              key={turn.seq ?? i}
              turn={turn}
              liveTurn={running && answer === null && i === process.length - 1}
              showReasoning
            />
          ))}
        </div>
      )}
    </div>
  );
});

/** 实时预览里的一行工具调用:图标 + 名称 + 参数 + 状态 */
function PreviewTool({ part }: { part: ToolPart }) {
  return (
    <div className="preview-row preview-tool">
      <span className="tool-icon">{TOOL_ICONS[part.name] ?? "⚙️"}</span>
      <span className="tool-name">{part.name}</span>
      <span className="preview-args">{toolArgs(part)}</span>
      <span className="tool-status">
        <ToolStatus part={part} />
      </span>
    </div>
  );
}

/** 单个回合。memo 掉:流式期间只有最后一条在变(前面的回合对象引用不变),不必整屏重渲染 */
const TurnView = memo(function TurnView(props: { turn: Turn; liveTurn: boolean }) {
  const { turn, liveTurn } = props;
  return (
    <div className={`turn ${turn.role}`}>
      {turn.role === "user" ? (
        <UserTurn turn={turn} />
      ) : (
        <AssistantTurn turn={turn} liveTurn={liveTurn} />
      )}
    </div>
  );
});

/** 用户回合:文本 + 附图缩略图 */
const UserTurn = memo(function UserTurn({ turn }: { turn: Turn }) {
  return (
    <div className="user-bubble">
      {turn.parts.map((part, j) =>
        part.kind === "image" ? (
          <img key={j} className="user-image" src={part.url} alt="附图" />
        ) : part.kind === "text" && part.text ? (
          <div key={j} className="user-text">
            {part.text}
          </div>
        ) : null,
      )}
    </div>
  );
});

/** 助手回合:思维链折叠块 + Markdown 正文 + 工具卡片 */
const AssistantTurn = memo(function AssistantTurn(props: {
  turn: Turn;
  liveTurn: boolean;
  /** 思考块默认展开(精简模式里用户已经点开过一次了,别再让他点第二次) */
  showReasoning?: boolean;
}) {
  const { turn, liveTurn, showReasoning } = props;
  return (
    <div className="assistant-parts">
      {turn.parts.map((part, j) => {
        const isLast = j === turn.parts.length - 1;
        const live = liveTurn && isLast;
        if (part.kind === "reasoning") {
          return <ReasoningBlock key={j} text={part.text} live={live} defaultOpen={showReasoning} />;
        }
        if (part.kind === "text") {
          return part.text ? (
            <div key={j} className={`assistant-text ${live ? "streaming" : ""}`}>
              <Markdown text={part.text} />
            </div>
          ) : null;
        }
        // 图片只出现在用户回合里
        if (part.kind === "image") return null;
        return <ToolCard key={part.id || j} part={part} />;
      })}
    </div>
  );
});

// 插件数组提到模块级:每次 render 新建数组会让 ReactMarkdown 认为配置变了,
// 等价于每次都为整段文本重新构造解析器
const REMARK_PLUGINS = [remarkGfm];
const REHYPE_PLUGINS = [rehypeHighlight];

/** 助手回复的 Markdown 渲染(GFM + 代码高亮,github.css 主题) */
const Markdown = memo(function Markdown({ text }: { text: string }) {
  return (
    <div className="markdown">
      <ReactMarkdown remarkPlugins={REMARK_PLUGINS} rehypePlugins={REHYPE_PLUGINS}>
        {text}
      </ReactMarkdown>
    </div>
  );
});

/** 思考过程(思考模式下模型输出的思维链),可折叠 */
function ReasoningBlock(props: { text: string; live: boolean; defaultOpen?: boolean }) {
  const { text, live, defaultOpen = false } = props;
  // 点开/收起后以用户的选择为准
  const [open, setOpen] = useState(defaultOpen);
  const bodyRef = useRef<HTMLPreElement>(null);
  // 默认展开的思考块在流式时跟到最新;用户往上翻了就不再拽回去
  const followRef = useRef(true);
  useEffect(() => {
    const body = bodyRef.current;
    if (defaultOpen && live && body && followRef.current) body.scrollTop = body.scrollHeight;
  }, [defaultOpen, live, text]);

  return (
    <details className="reasoning" open={open} onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary>
        思考过程
        {live ? (
          <span className="reasoning-live">思考中…</span>
        ) : (
          <span className="reasoning-size">{text.length} 字</span>
        )}
      </summary>
      <pre
        className="reasoning-body"
        ref={bodyRef}
        onScroll={(e) => {
          const body = e.currentTarget;
          followRef.current = body.scrollHeight - body.scrollTop - body.clientHeight < 24;
        }}
      >
        {text}
      </pre>
    </details>
  );
}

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

function toolArgs(part: ToolPart): string {
  return Object.values(part.args)
    .map((v) => String(v))
    .join(" · ");
}

function ToolStatus({ part }: { part: ToolPart }) {
  if (part.running) return <span className="spinner" />;
  if (part.awaiting) return <>待审批</>;
  if (part.paused) return <>已暂停</>;
  if (part.cancelled) return <>已取消</>;
  return <>✓</>;
}

/** 一次工具调用的卡片:图标 + 名称 + 参数 + 状态 + 可展开的输出 */
function ToolCard({ part }: { part: ToolPart }) {
  const icon = TOOL_ICONS[part.name] ?? "⚙️";
  const summary = toolArgs(part);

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
          <ToolStatus part={part} />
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

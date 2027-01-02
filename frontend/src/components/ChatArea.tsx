/** 消息区:精简模式(只显示问与答,中间过程折叠)/ 详细模式(全部展开)+ 恢复提示 + 错误横幅。 */

import { common } from "lowlight";
import { createContext, memo, useContext, useMemo, useRef, useState } from "react";
import rehypeHighlight from "rehype-highlight";
import remarkGfm from "remark-gfm";
import ReactMarkdown, { type Options } from "react-markdown";
import { FALLBACK_TOOL_ICON, TOOL_ICONS } from "../constants";
import type {
  BudgetLimit,
  QueuedInput,
  ScriptCall,
  Part,
  TaskProgress,
  TextPart,
  ToolPart,
  Turn,
} from "../types";
import { EXTRA_LANGUAGES } from "../utils/highlight";
import { splitMentions } from "../utils/mentions";
import { splitCommand } from "../utils/slashCommands";
import { MarkdownPre, SourceCode } from "./CodeBlock";
import { CopyButton } from "./CopyButton";
import { ImageGallery, LightboxProvider, UserImage } from "./ImageLightbox";
import { ToolDetails } from "./ToolOutput";
import {
  type Exchange,
  groupExchanges,
  livePreview,
  processStateText,
  processSummary,
  processTitle,
  reuseExchanges,
} from "../utils/exchanges";

type Props = {
  turns: Turn[];
  /** 运行中发出、还在后端队列里的消息(占位气泡) */
  queued: QueuedInput[];
  cancellingQueued: Set<string>;
  onCancelQueued: (id: string) => void;
  streaming: boolean;
  canResume: boolean;
  budgetLimit: BudgetLimit | null;
  taskProgress: TaskProgress | null;
  segmentOptions: number[];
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
  /** 当前工作区装了的 skill 名:用户消息开头的 `/name` 是其中之一时就渲染成芯片 */
  skillNames: Set<string>;
  /** 工作区里的文件和目录:用户消息里引用到的 `@路径` 高亮显示 */
  mentionPaths: Set<string>;
  chatRef: { current: HTMLElement | null };
  onScroll: () => void;
  onResume: (action?: "continue" | "stop", segments?: number) => void;
  onLoadMore: () => void;
};

/** 走 context 而不是逐层传参:清单只有渲染用户文字的叶子节点用得到 */
const MentionPaths = createContext<Set<string>>(new Set());

function UserText({ text }: { text: string }) {
  const known = useContext(MentionPaths);
  return splitMentions(text, known).map((part, i) =>
    typeof part === "string" ? (
      part
    ) : (
      <span key={i} className="mention-chip">
        {part.mention}
      </span>
    ),
  );
}

export function ChatArea(props: Props) {
  return (
    <MentionPaths value={props.mentionPaths}>
      <LightboxProvider>
        <Transcript {...props} />
      </LightboxProvider>
    </MentionPaths>
  );
}

function Transcript(props: Props) {
  const { turns, streaming, taskProgress: progress } = props;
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
  // 详细模式和精简模式用同一套判定:只有每次提问的最终回复带复制按钮,
  // 过程中穿插的说明、还没结束的这一轮都不带
  const answers = useMemo(
    () => new Set<Part | null>(props.compact ? [] : groupExchanges(turns, live).map((e) => e.answerPart)),
    [props.compact, turns, live],
  );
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
        ? exchanges.map((exchange) => (
            <ExchangeView
              key={exchange.key}
              exchange={exchange}
              skillNames={props.skillNames}
            />
          ))
        : turns.map((turn, i) => (
            <TurnView
              key={turn.seq ?? i}
              turn={turn}
              liveTurn={streaming && i === turns.length - 1}
              answer={turn.parts.find((part) => answers.has(part))}
              skillNames={props.skillNames}
            />
          ))}
      {/* 状态跟消息放在一起:不用底部红色错误横幅描述正常的排队/插队。
          消费后原位替换成正式消息,避免用户再找一个「已受理」提示。 */}
      {props.queued.map((item) => (
        <div className={`turn user queued ${item.mode}`} key={item.id}>
          <div className="user-bubble">
            <div className="user-text">
              <UserText text={item.text} />
            </div>
          </div>
          <div className="queued-tag" role="status">
            <span className="queued-dot" aria-hidden="true" />
            <span>
              {item.status === "handoff"
                ? `第 ${item.position} 条 · 正在交接，无法撤销`
                : item.mode === "interrupt"
                  ? `第 ${item.position} 条 · 将随整批优先处理`
                  : `第 ${item.position} 条 · 等待当前回复完成`}
            </span>
            {item.status === "waiting" && (
              <button
                className="queued-cancel"
                onClick={() => props.onCancelQueued(item.id)}
                disabled={props.cancellingQueued.has(item.id)}
                aria-label={`撤销第 ${item.position} 条等待消息`}
              >
                {props.cancellingQueued.has(item.id) ? "撤销中…" : "撤销"}
              </button>
            )}
          </div>
        </div>
      ))}
      {progress?.long_task && (
        <div className="segment-progress" role="status">
          <strong>长任务 {progress.current_segment}/{progress.max_segments} 段</strong>
          <span>{progress.calls === 0 && live ? (progress.current_segment === 1 ? "正在启动" : "正在进入下一段") : `本段 ${progress.calls}/${progress.budget} 次`}</span>
          <span>累计 {progress.total_calls} 次主模型调用</span>
          <span title="仅统计主模型返回的用量，不含研究、摘要和重试">
            {progress.total_tokens ? `${progress.total_tokens.toLocaleString()} tokens` : "用量未报告"}
          </span>
        </div>
      )}
      {props.canResume && !streaming && !props.remoteRunning && !props.approvalPending && (
        <div className={`resume-hint${props.budgetLimit ? " budget" : ""}`}>
          <span>
            {props.budgetLimit
              ? (progress?.long_task && progress.current_segment === progress.max_segments
                  ? "已达到授权段数，进度已保存。"
                  : `本段 ${props.budgetLimit.calls} 次模型调用已完成，进度已保存。`)
              : "检测到上次运行有未完成的步骤，可从检查点继续。"}
          </span>
          <div className="resume-actions">
            {props.budgetLimit && (
              <button className="resume-stop" onClick={() => props.onResume("stop")}>
                停止任务
              </button>
            )}
            {props.budgetLimit && props.segmentOptions.length > 0 && (
              <label className="effort-select">
                <select
                  aria-label="追加预算"
                  value=""
                  onChange={(e) => {
                    const n = Number(e.target.value);
                    if (n && window.confirm(`追加 ${n} 段，最多再调用主模型 ${n * props.budgetLimit!.budget} 次。关闭页面仍会继续，确认追加？`)) {
                      props.onResume("continue", n);
                    }
                  }}
                >
                  <option value="" disabled>追加预算</option>
                  {props.segmentOptions.map(n => <option key={n} value={n}>追加 {n} 段</option>)}
                </select>
              </label>
            )}
            <button className="resume-btn" onClick={() => props.onResume("continue")}>
              {props.budgetLimit ? "▶ 继续下一段" : "▶ 继续运行"}
            </button>
          </div>
        </div>
      )}
      {props.banner && <div className="banner">{props.banner}</div>}
    </main>
  );
}

/** 精简模式的一组:用户提问 → 折叠的中间过程 → 最终答案 */
const ExchangeView = memo(function ExchangeView({
  exchange,
  skillNames,
}: {
  exchange: Exchange;
  skillNames: Set<string>;
}) {
  const { user, process, answer, status } = exchange;
  const hasProcess = process.length > 0;
  // 过程里什么都没有但仍在运行(刚发出、模型还没开始输出):也要显示呼吸灯
  const showProcess = hasProcess || status !== "done";
  return (
    <>
      {user && (
        <div className="turn user">
          <UserTurn turn={user} skillNames={skillNames} />
        </div>
      )}
      {showProcess && <ProcessFold exchange={exchange} />}
      {(answer !== null || exchange.images.length > 0 || exchange.skipped > 0) && (
        <div className="turn assistant">
          <div className="assistant-parts">
            {answer !== null && (
              <div className="assistant-text">
                <Markdown text={answer} copyable />
              </div>
            )}
            <ImageGallery images={exchange.images} skipped={exchange.skipped} />
          </div>
        </div>
      )}
    </>
  );
});

/** 中间过程的折叠块:呼吸灯 + 阶段状态 + 步数指示器;收起时运行中显示实时预览,
 *  结束后显示一行小结;展开后是思考块(默认折叠)与工具卡片。
 *  思考内容哪里都不直接显示——预览里只报字数,展开后要点开思考块才看得到。 */
const ProcessFold = memo(function ProcessFold({ exchange }: { exchange: Exchange }) {
  const [open, setOpen] = useState(false);
  const { steps, status, process } = exchange;
  const running = status === "running";
  const active = running || status === "awaiting";
  const state = processStateText(exchange);
  const preview = active && !open ? livePreview(process) : null;
  const summary = !active && !open && process.length > 0 ? processSummary(process) : null;
  const hasSummary =
    summary !== null &&
    (summary.tools.length > 0 || summary.reasoningChars > 0 || summary.narrationChars > 0);
  return (
    <div className={`process ${status} ${open ? "open" : ""}`}>
      <button
        type="button"
        className="process-head"
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
        title={open ? "收起" : "展开查看思考过程与工具调用"}
      >
        <span className={`process-dot ${active ? "live" : ""}`} aria-hidden />
        <span className="process-title">{processTitle(exchange)}</span>
        {state && (
          <span className={`process-state ${running ? "tool" : ""}`}>{state}</span>
        )}
        {steps > 0 && (
          <span className="process-steps" title={`共 ${steps} 次工具调用`}>
            {steps} 步
          </span>
        )}
        <span className="process-caret" aria-hidden>
          {open ? "▾" : "▸"}
        </span>
      </button>

      {active && !open && (
        <div className="process-preview" onClick={() => setOpen(true)}>
          {preview === null ? (
            <div className="preview-waiting">等待模型响应…</div>
          ) : preview.kind === "thinking" ? (
            <div className="preview-thinking">
              <span className="thinking-dots" aria-hidden>
                <i />
                <i />
                <i />
              </span>
              <span>思考 {formatCount(preview.chars)} 字</span>
            </div>
          ) : preview.kind === "text" ? (
            <div className="preview-text">{preview.text}</div>
          ) : (
            <div className="preview-tools">
              {preview.tools.map((part) => (
                <PreviewTool key={part.id} part={part} />
              ))}
            </div>
          )}
        </div>
      )}

      {hasSummary && summary && (
        <div className="process-summary" onClick={() => setOpen(true)}>
          {summary.tools.map((tool) => (
            <span className="summary-chip" key={tool.name}>
              <span className="chip-icon" aria-hidden>
                {TOOL_ICONS[tool.name] ?? FALLBACK_TOOL_ICON}
              </span>
              <span className="chip-name">{tool.name}</span>
              {tool.count > 1 && <span className="chip-count">×{tool.count}</span>}
            </span>
          ))}
          {summary.reasoningChars > 0 && (
            <span className="summary-chip muted" title="思考内容已折叠,展开后可看">
              思考 {formatCount(summary.reasoningChars)} 字
            </span>
          )}
          {summary.narrationChars > 0 && (
            <span className="summary-chip muted">说明 {formatCount(summary.narrationChars)} 字</span>
          )}
        </div>
      )}

      {open && (
        <div className="process-body">
          {process.map((turn, i) => (
            <AssistantTurn
              key={turn.seq ?? i}
              turn={turn}
              liveTurn={running && i === process.length - 1}
              hideImages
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
    <div className="preview-tool" data-state={toolState(part)}>
      <span className="preview-icon" aria-hidden>
        {TOOL_ICONS[part.name] ?? FALLBACK_TOOL_ICON}
      </span>
      <span className="preview-name">{part.name}</span>
      <span className="preview-args">{toolArgs(part)}</span>
      <span className="preview-status">
        <ToolStatus part={part} />
      </span>
    </div>
  );
}

/** 单个回合。memo 掉:流式期间只有最后一条在变(前面的回合对象引用不变),不必整屏重渲染 */
const TurnView = memo(function TurnView(props: {
  turn: Turn;
  liveTurn: boolean;
  answer?: Part;
  skillNames: Set<string>;
}) {
  const { turn, liveTurn } = props;
  return (
    <div className={`turn ${turn.role}`}>
      {turn.role === "user" ? (
        <UserTurn turn={turn} skillNames={props.skillNames} />
      ) : turn.role === "system" ? (
        <div className="system-notice" role="status">
          {turn.parts.filter((part) => part.kind === "notice").map((part, index) => (
            <span key={index}>{part.text}</span>
          ))}
        </div>
      ) : (
        <AssistantTurn turn={turn} liveTurn={liveTurn} answer={props.answer} />
      )}
    </div>
  );
});

/** 用户回合:文本 + 附图缩略图。
 *
 *  消息开头的 `/name` 如果是一个已安装的 skill,就渲染成芯片(`/web-research` 帮我调研…)——
 *  让人一眼看出这条消息激活了哪个技能。只认「当前工作区装了的名字」,`/usr/bin/python`
 *  这类路径按原文显示(后端同样只对得上名字的才当命令,两边规则一致)。 */
const UserTurn = memo(function UserTurn({
  turn,
  skillNames,
}: {
  turn: Turn;
  skillNames: Set<string>;
}) {
  // 复制的原文:各段文本按换行拼起来(图片没有文本可复制),末尾空白不带出去
  const source = turn.parts
    .filter((part): part is TextPart => part.kind === "text")
    .map((part) => part.text)
    .join("\n")
    .trim();
  return (
    <>
      {source !== "" && (
        <CopyButton className="msg-copy" text={source} title="复制这条提问" iconOnly />
      )}
      <div className="user-bubble">
        {turn.parts.map((part, j) => {
          if (part.kind === "image") {
            return <UserImage key={j} url={part.url} />;
          }
          if (part.kind !== "text" || !part.text) return null;
          const command = splitCommand(part.text);
          const known = command !== null && skillNames.has(command.name);
          return (
            <div key={j} className="user-text">
              {known ? (
                <>
                  <span className="skill-chip" title="这条消息按 /命令 展开了该技能的说明">
                    /{command.name}
                  </span>
                  {command.rest && " "}
                  {command.rest && <UserText text={command.rest} />}
                </>
              ) : (
                <UserText text={part.text} />
              )}
            </div>
          );
        })}
      </div>
    </>
  );
});

/** 助手回合:思维链折叠块 + Markdown 正文 + 工具卡片 */
const AssistantTurn = memo(function AssistantTurn(props: {
  turn: Turn;
  liveTurn: boolean;
  /** 这个回合里是最终回复的那段正文(带复制按钮) */
  answer?: Part;
  /** 精简模式的过程块里不重复显示图片,它们在框外 */
  hideImages?: boolean;
}) {
  const { turn, liveTurn } = props;
  return (
    <div className="assistant-parts">
      {turn.parts.map((part, j) => {
        const isLast = j === turn.parts.length - 1;
        const live = liveTurn && isLast;
        if (part.kind === "reasoning") {
          return <ReasoningBlock key={j} text={part.text} live={live} />;
        }
        if (part.kind === "text") {
          return part.text ? (
            <div key={j} className={`assistant-text ${live ? "streaming" : ""}`}>
              <Markdown text={part.text} copyable={part === props.answer} />
            </div>
          ) : null;
        }
        if (part.kind === "images") {
          return props.hideImages ? null : (
            <ImageGallery key={j} images={part.images} skipped={part.skipped} />
          );
        }
        // 用户附图在用户回合、notice 在系统回合
        if (part.kind === "image" || part.kind === "notice") return null;
        return <ToolCard key={part.id || j} part={part} />;
      })}
    </div>
  );
});

// 插件数组与组件映射提到模块级:每次 render 新建对象会让 ReactMarkdown 认为配置变了,
// 等价于每次都为整段文本重新构造解析器
const REMARK_PLUGINS = [remarkGfm];
// 传 languages 会整个替换默认语言表,所以要把 common 一起带上
const REHYPE_PLUGINS: Options["rehypePlugins"] = [
  [rehypeHighlight, { languages: { ...common, ...EXTRA_LANGUAGES } }],
];
// 围栏代码块换成带语言标签与复制按钮的外壳(见 CodeBlock.tsx)
const MD_COMPONENTS = { pre: MarkdownPre };

/** 助手回复的 Markdown 渲染(GFM + 代码高亮,主题是 highlight.js 的 github.css)。
 *  copyable 时底部给「复制这段回复」:复制的是 Markdown 原文(不是渲染后的纯文本),
 *  粘回编辑器还能保住代码块与列表。 */
const Markdown = memo(function Markdown({ text, copyable }: { text: string; copyable?: boolean }) {
  const source = text.trim();
  return (
    <div className="markdown-block">
      <div className="markdown">
        <ReactMarkdown
          remarkPlugins={REMARK_PLUGINS}
          rehypePlugins={REHYPE_PLUGINS}
          components={MD_COMPONENTS}
        >
          {text}
        </ReactMarkdown>
      </div>
      {copyable && source !== "" && (
        <div className="msg-actions">
          <CopyButton className="msg-copy" text={source} title="复制这段回复(Markdown 原文)" />
        </div>
      )}
    </div>
  );
});

/** 思考过程(思考模式下模型输出的思维链),可折叠,默认折叠 */
function ReasoningBlock(props: { text: string; live: boolean }) {
  const { text, live } = props;
  const [open, setOpen] = useState(false);
  return (
    <details className="reasoning" open={open} onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary className="disclosure-summary">
        思考过程
        {live ? (
          <span className="reasoning-live">思考中…</span>
        ) : (
          <span className="reasoning-size">{text.length} 字</span>
        )}
      </summary>
      <pre className="reasoning-body">{text}</pre>
    </details>
  );
}

function toolArgs(part: ToolPart): string {
  if (part.name === "code_mode") {
    const calls = part.calls ?? [];
    const last = calls[calls.length - 1];
    if (last) return `${calls.length} 次调用 · ${last.name} ${last.summary}`;
    return String(part.args.code ?? "").split("\n").find((line) => line.trim()) ?? "";
  }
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

/** 一次工具调用的状态(给预览行挂 data-state,好按状态上色) */
function toolState(part: ToolPart): "running" | "awaiting" | "paused" | "cancelled" | "done" {
  if (part.running) return "running";
  if (part.awaiting) return "awaiting";
  if (part.paused) return "paused";
  if (part.cancelled) return "cancelled";
  return "done";
}

/** 字数带千分位:13631 → "13,631" */
function formatCount(n: number): string {
  return n.toLocaleString("en-US");
}

/** 脚本里实际发生的调用,以及脚本原文 */
function ScriptDetails({ part }: { part: ToolPart }) {
  const calls = part.calls ?? [];
  return (
    <>
      {calls.length > 0 && (
        <ul className="script-calls">
          {calls.map((call) => (
            <li key={call.n} data-status={call.status}>
              <span className="script-call-icon" aria-hidden>
                {TOOL_ICONS[call.name] ?? FALLBACK_TOOL_ICON}
              </span>
              <span className="script-call-name">{call.name}</span>
              <span className="script-call-summary" title={call.error ?? call.summary}>
                {call.summary}
              </span>
              <span className="script-call-meta">
                <CallStatus call={call} live={part.running} />
              </span>
            </li>
          ))}
        </ul>
      )}
      <details>
        <summary className="disclosure-summary">脚本</summary>
        <SourceCode code={String(part.args.code ?? "")} language="python" />
      </details>
    </>
  );
}

function CallStatus({ call, live }: { call: ScriptCall; live: boolean }) {
  if (call.status === "running") return live ? <span className="spinner" /> : <>未完成</>;
  if (call.status === "rejected") return <>已拒绝</>;
  if (call.status === "error") return <>失败</>;
  if (call.exit_code !== undefined && call.exit_code !== 0) return <>退出码 {call.exit_code}</>;
  return <>✓</>;
}

/** 一次工具调用的卡片:图标 + 名称 + 参数 + 状态 + 可展开的输出 */
function ToolCard({ part }: { part: ToolPart }) {
  const icon = TOOL_ICONS[part.name] ?? FALLBACK_TOOL_ICON;
  const summary = toolArgs(part);

  return (
    <div className={`tool-card ${toolState(part)}`}>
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
      {part.name === "code_mode" && <ScriptDetails part={part} />}
      <ToolDetails part={part} />
    </div>
  );
}

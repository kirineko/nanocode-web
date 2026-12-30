/** 精简模式的分组:把扁平的 turns 整理成「用户提问 → 中间过程 → 最终答案」。
 *
 *  真实数据里一次提问的助手回合会有很多条(每次 LLM 调用一条,带 tools / 思考 / 说话)。
 *  最终答案的判定:整个提问里最后一段非空正文,且它必须出现在「最后一次工具调用之后」——
 *  模型边干活边说的「我先看一下」虽然在时间上靠后,但后面还跟着工具调用,所以不算答案,
 *  归到中间过程里。这样运行中不会把过程性的台词当成最终答案显示出来。
 */

import type { Part, TextPart, ToolPart, Turn } from "../types";
import { PHASE_LABELS, PREVIEW_CHARS, PREVIEW_ROWS, PROCESS_LABEL_DONE } from "../constants";

export type ExchangeStatus = "running" | "awaiting" | "paused" | "cancelled" | "done";

/** 运行中处在哪个阶段(决定标题文案与呼吸灯颜色) */
export type ExchangePhase = keyof typeof PHASE_LABELS;

export type Exchange = {
  /** React key:用户回合的 seq,或前导过程(窗口从中间开始)用的前缀 */
  key: string;
  /** 触发这轮过程的用户回合(窗口里前面还有更早的 assistant 回合时为 null) */
  user: Turn | null;
  /** 中间过程:去掉最终答案正文之后的 assistant 回合 */
  process: Turn[];
  /** 最终答案正文;还没产出(或仍在调工具)时为 null */
  answer: string | null;
  /** 最终答案是否还在流式输出(显示光标) */
  answerLive: boolean;
  /** 工具调用次数(步数指示器) */
  steps: number;
  /** 正在执行的工具名;没有在跑的工具时为 null */
  runningTool: string | null;
  status: ExchangeStatus;
  phase: ExchangePhase;
};

/** 把 turns 分组:每个用户回合带着它后面所有 assistant 回合成为一组。
 *  live = 当前这次运行还活着(流式输出中或后台运行中),只有最后一组可能是活的。 */
export function groupExchanges(turns: Turn[], live: boolean): Exchange[] {
  const groups: { user: Turn | null; turns: Turn[] }[] = [];
  let user: Turn | null = null;
  let acc: Turn[] = [];
  for (const turn of turns) {
    if (turn.role === "user") {
      if (user || acc.length) groups.push({ user, turns: acc });
      user = turn;
      acc = [];
    } else {
      acc.push(turn);
    }
  }
  if (user || acc.length) groups.push({ user, turns: acc });
  return groups.map((group, index) =>
    buildExchange(group.user, group.turns, live && index === groups.length - 1, index),
  );
}

/** 展平后的一段 part 以及它在哪条回合里的位置 */
type Slot = { turnIndex: number; partIndex: number; part: Part };

function buildExchange(
  user: Turn | null,
  turns: Turn[],
  isLive: boolean,
  index: number,
): Exchange {
  const slots: Slot[] = [];
  turns.forEach((turn, turnIndex) => {
    turn.parts.forEach((part, partIndex) => slots.push({ turnIndex, partIndex, part }));
  });

  // 最后一次工具调用之后的那段非空正文才是最终答案(没有工具时就是最后一段正文)
  let lastTool = -1;
  let lastText = -1;
  slots.forEach((slot, i) => {
    if (slot.part.kind === "tool") lastTool = i;
    else if (slot.part.kind === "text" && slot.part.text) lastText = i;
  });
  const answerSlot = lastText > lastTool ? slots[lastText] : null;
  const answer = answerSlot ? (answerSlot.part as TextPart).text : null;
  // 光标挂在这段正文上:它得是整组最后一个 part(流式输出到一半时才是这种情况)
  const answerIsTail = Boolean(answerSlot) && slots[slots.length - 1] === answerSlot;

  const tools: ToolPart[] = [];
  const process: Turn[] = [];
  turns.forEach((turn, turnIndex) => {
    const parts = turn.parts.filter((part, partIndex) => {
      if (part.kind === "tool") tools.push(part);
      // 最终答案那段正文不放进过程里
      return !(
        answerSlot &&
        answerSlot.turnIndex === turnIndex &&
        answerSlot.partIndex === partIndex
      );
    });
    // 只有最终答案、没有过程的回合不进过程块
    if (parts.length > 0) {
      // 没裁过 part 就复用原 turn 对象:reuseExchanges 靠引用判断「这组没变」,memo 才生效
      process.push(parts.length === turn.parts.length ? turn : { ...turn, parts });
    }
  });

  const awaiting = tools.some((tool) => tool.awaiting);
  const running = tools.some((tool) => tool.running);
  const paused = tools.some((tool) => tool.paused);
  const cancelled = tools.some((tool) => tool.cancelled);
  let status: ExchangeStatus = "done";
  if (awaiting) status = "awaiting";
  else if (isLive || running) status = "running";
  else if (paused) status = "paused";
  else if (cancelled) status = "cancelled";

  const runningTools = tools.filter((tool) => tool.running);
  const lastKind = slots[slots.length - 1]?.part.kind;
  // 没有输出、或工具刚返回在等模型的下一段,都算「思考中」
  const phase: ExchangePhase = running ? "tool" : lastKind === "text" ? "replying" : "thinking";

  return {
    // 乐观追加的提问还没有 seq,用单独的前缀,结束后同步时由 reuseExchanges 沿用这个 key
    key: user?.seq !== undefined ? `u-${user.seq}` : user ? `new-${index}` : `lead-${index}`,
    user,
    process,
    answer,
    answerLive: isLive && answerIsTail,
    steps: tools.length,
    runningTool:
      runningTools.length > 1
        ? `${runningTools[0].name} 等 ${runningTools.length} 个`
        : (runningTools[0]?.name ?? null),
    status,
    phase,
  };
}

/** 把本次分组里「内容没变」的组复用上一次的对象引用。
 *
 *  流式期间每 80ms 提交一次 tokens,turns 每次都换新数组;如果每次都给所有组新建
 *  Exchange 对象,ExchangeView 的 memo 就永远失效、整屏重渲染。这里按内容比较:
 *  没变的组返回上一次的对象,只有正在变化的那一组会重渲染。 */
export function reuseExchanges(prev: Exchange[], next: Exchange[]): Exchange[] {
  if (prev.length === 0) return next;
  const byKey = new Map(prev.map((exchange) => [exchange.key, exchange]));
  const bySeq = new Map(prev.map((exchange) => [exchange.user?.seq, exchange]));
  const pending = prev[prev.length - 1];
  let reused = true;
  const merged = next.map((exchange, i) => {
    const seq = exchange.user?.seq;
    let old = byKey.get(exchange.key) ?? (seq === undefined ? undefined : bySeq.get(seq));
    // 运行结束同步历史后,刚发的提问才拿到 seq:沿用旧 key,否则组件重挂载、展开状态丢失
    if (
      !old &&
      i === next.length - 1 &&
      seq !== undefined &&
      pending.key.startsWith("new-") &&
      userText(pending.user) === userText(exchange.user)
    ) {
      old = pending;
    }
    if (old && old.key !== exchange.key) exchange = { ...exchange, key: old.key };
    if (old && sameExchange(old, exchange)) return old;
    reused = false;
    return exchange;
  });
  return reused && merged.length === prev.length ? prev : merged;
}

function userText(turn: Turn | null): string {
  return turn?.parts.map((part) => (part.kind === "text" ? part.text : "")).join("") ?? "";
}

function sameExchange(a: Exchange, b: Exchange): boolean {
  if (a === b) return true;
  if (
    a.user !== b.user ||
    a.answer !== b.answer ||
    a.answerLive !== b.answerLive ||
    a.steps !== b.steps ||
    a.status !== b.status ||
    a.runningTool !== b.runningTool ||
    a.phase !== b.phase ||
    a.process.length !== b.process.length
  ) {
    return false;
  }
  // process 里的 turn 没裁 part 时就是 turns 里的原对象,引用相同 = 内容没变
  return a.process.every((turn, i) => turn === b.process[i]);
}

/** 折叠块标题:运行中按阶段「思考中 / 工具调用中 / 回复中」,其余「生成过程」 */
export function processTitle(exchange: Exchange): string {
  return exchange.status === "running" ? PHASE_LABELS[exchange.phase] : PROCESS_LABEL_DONE;
}

/** 折叠块标题旁的补充状态(空串 = 不显示) */
export function processStateText(exchange: Exchange): string {
  switch (exchange.status) {
    case "running":
      return exchange.runningTool ?? "";
    case "awaiting":
      return "等待人工审批";
    case "paused":
      return "已暂停,可继续运行";
    case "cancelled":
      return "已取消";
    default:
      return "";
  }
}

export type PreviewRow =
  | { kind: "reasoning" | "text"; text: string }
  | { kind: "tool"; part: ToolPart };

/** 运行中实时预览的内容:过程里最近的几段,长文本只留末尾 */
export function previewRows(process: Turn[]): PreviewRow[] {
  const parts = process.flatMap((turn) => turn.parts).slice(-PREVIEW_ROWS);
  return parts.flatMap((part): PreviewRow[] => {
    if (part.kind === "tool") return [{ kind: "tool", part }];
    if (part.kind === "image") return [];
    const text = part.text.slice(-PREVIEW_CHARS).replace(/\s+/g, " ").trim();
    return text ? [{ kind: part.kind, text }] : [];
  });
}

/** 结束后的一行小结:各工具调用次数 + 思考字数 */
export function processSummary(process: Turn[]): string {
  const tools = new Map<string, number>();
  let reasoning = 0;
  for (const part of process.flatMap((turn) => turn.parts)) {
    if (part.kind === "tool") tools.set(part.name, (tools.get(part.name) ?? 0) + 1);
    else if (part.kind === "reasoning") reasoning += part.text.length;
  }
  const items = [...tools].map(([name, count]) => (count > 1 ? `${name} ×${count}` : name));
  if (reasoning > 0) items.push(`思考 ${reasoning} 字`);
  return items.join(" · ") || "中间说明";
}

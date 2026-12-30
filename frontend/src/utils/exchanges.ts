/** 精简模式的分组:把扁平的 turns 整理成「用户提问 → 中间过程 → 最终答案」。
 *
 *  真实数据里一次提问的助手回合会有很多条(每次 LLM 调用一条,带 tools / 思考 / 说话)。
 *  最终答案的判定:整个提问里最后一段非空正文,且它必须出现在「最后一次工具调用之后」——
 *  模型边干活边说的「我先看一下」虽然在时间上靠后,但后面还跟着工具调用,所以不算答案,
 *  归到中间过程里。这样运行中不会把过程性的台词当成最终答案显示出来。
 */

import type { Part, TextPart, ToolPart, Turn } from "../types";
import { PROCESS_LABEL_DONE, PROCESS_LABEL_RUNNING } from "../constants";

export type ExchangeStatus = "running" | "awaiting" | "paused" | "cancelled" | "done";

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

  return {
    key: user?.seq !== undefined ? `u-${user.seq}` : `lead-${index}`,
    user,
    process,
    answer,
    answerLive: isLive && answerIsTail,
    steps: tools.length,
    runningTool: tools.find((tool) => tool.running)?.name ?? null,
    status,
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
  let reused = true;
  const merged = next.map((exchange) => {
    const old = byKey.get(exchange.key);
    if (old && sameExchange(old, exchange)) return old;
    reused = false;
    return exchange;
  });
  return reused && merged.length === prev.length ? prev : merged;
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
    a.process.length !== b.process.length
  ) {
    return false;
  }
  // process 里的 turn 没裁 part 时就是 turns 里的原对象,引用相同 = 内容没变
  return a.process.every((turn, i) => turn === b.process[i]);
}

/** 折叠块标题:运行中「生成中…」,其余(完成/暂停/取消)「生成过程」 */
export function processTitle(exchange: Exchange): string {
  return exchange.status === "running" ? PROCESS_LABEL_RUNNING : PROCESS_LABEL_DONE;
}

/** 折叠块右侧的状态文案(空串 = 不显示,例如正常跑完,或刚在等模型输出、标题已经是「生成中…」) */
export function processStateText(exchange: Exchange): string {
  switch (exchange.status) {
    case "running":
      // 标题已经写了「生成中…」,这里只补上具体在跑哪个工具
      return exchange.runningTool ? `正在执行 ${exchange.runningTool}` : "";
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

/** turns/parts 的纯函数改动:取消、暂停、恢复、待审批、查找工具卡片、增量合并。 */

import { CANCELLED_RESULT } from "../constants";
import type { Part, QueuedInput, ToolPart, ToolResultUpdate, Turn } from "../types";

/** 用户回合里的纯文本(排队占位气泡按文本和流水里的用户回合对上号) */
function userTurnText(turn: Turn): string {
  return turn.parts
    .filter((part): part is Extract<Part, { kind: "text" }> => part.kind === "text")
    .map((part) => part.text)
    .join("");
}

/** 排队中的消息落地之后把占位气泡去掉:流水里已经有了这条用户消息。
 *
 *  按顺序逐条匹配(不是简单「有文本就算」):同一个会话里连着排两条一样的消息时,
 *  第一条落地了只该消掉第一个气泡,不然第二个也会被顺手消掉、而它其实还在队列里。
 */
export function dropLandedQueued(queued: QueuedInput[], turns: Turn[]): QueuedInput[] {
  if (queued.length === 0) return queued;
  let cursor = 0;
  const rest: QueuedInput[] = [];
  for (const item of queued) {
    let landed = false;
    for (let i = cursor; i < turns.length; i++) {
      if (turns[i].role !== "user") continue;
      if (userTurnText(turns[i]).trim() !== item.text.trim()) continue;
      cursor = i + 1;
      landed = true;
      break;
    }
    if (!landed) rest.push(item);
  }
  return rest.length === queued.length ? queued : rest;
}

/** 把一轮增量(新回合 + 回填到已有卡片的工具结果)合并进已加载的窗口。
 *  没有任何变化时返回 null,调用方据此跳过 setState(轮询大多是空增量)。 */
export function mergeIncrement(
  turns: Turn[],
  increment: { turns?: Turn[]; tool_results?: ToolResultUpdate[] },
): Turn[] | null {
  const results = increment.tool_results ?? [];
  const patch = new Map(results.map((item) => [item.id, item]));
  let patched = false;
  const merged = patch.size
    ? turns.map((turn) => {
        if (!turn.parts.some((part) => part.kind === "tool" && patch.has(part.id))) return turn;
        patched = true;
        return {
          ...turn,
          parts: turn.parts.map((part) => {
            if (part.kind !== "tool") return part;
            const update = patch.get(part.id);
            if (!update) return part;
            return {
              ...part,
              result: update.result,
              running: false,
              paused: false,
              awaiting: false,
              cancelled: Boolean(update.cancelled),
            };
          }),
        };
      })
    : turns;
  const extra = increment.turns ?? [];
  if (!patched && extra.length === 0) return null;
  return [...merged, ...extra];
}

/** 把仍是 running / paused / 待审批 的工具卡片标记为已取消(放弃任务/发送新消息前清理) */
export function cancelRunningTurns(turns: Turn[]): Turn[] {
  return turns.map((turn) => ({
    ...turn,
    parts: turn.parts.map((part) =>
      part.kind === "tool" && (part.running || part.paused || part.awaiting)
        ? {
            ...part,
            running: false,
            paused: false,
            awaiting: false,
            cancelled: true,
            result: part.result ?? CANCELLED_RESULT,
          }
        : part,
    ),
  }));
}

export function cancelRunningParts(parts: Part[]) {
  for (const part of parts) {
    if (part.kind === "tool" && (part.running || part.paused || part.awaiting)) {
      part.running = false;
      part.paused = false;
      part.awaiting = false;
      part.cancelled = true;
      if (part.result === undefined) part.result = CANCELLED_RESULT;
    }
  }
}

/** 把某个工具卡片标成「待审批」(不再转圈,等待用户在弹窗里决定)。
 *  已经是待审批状态时原样返回同一个数组(调用方据此跳过 setState)。 */
export function markAwaitingTurns(turns: Turn[], id: string): Turn[] {
  let changed = false;
  const next = turns.map((turn) => {
    if (!turn.parts.some((part) => part.kind === "tool" && part.id === id && !part.awaiting)) {
      return turn;
    }
    changed = true;
    return {
      ...turn,
      parts: turn.parts.map((part) =>
        part.kind === "tool" && part.id === id
          ? { ...part, running: false, paused: false, awaiting: true }
          : part,
      ),
    };
  });
  return changed ? next : turns;
}

export function pauseRunningParts(parts: Part[]) {
  for (const part of parts) {
    if (part.kind === "tool" && part.running) {
      part.running = false;
      part.paused = true;
    }
  }
}

export function pauseRunningTurns(turns: Turn[]): Turn[] {
  return turns.map((turn) => ({
    ...turn,
    parts: turn.parts.map((part) =>
      part.kind === "tool" && part.running
        ? { ...part, running: false, paused: true }
        : part,
    ),
  }));
}

/** 恢复运行前把已暂停的卡片切回运行中,等待 tool_end 回填真实结果 */
export function resumePausedTurns(turns: Turn[]): Turn[] {
  return turns.map((turn) => ({
    ...turn,
    parts: turn.parts.map((part) =>
      part.kind === "tool" && part.paused
        ? { ...part, running: true, paused: false }
        : part,
    ),
  }));
}

export function findToolPart(turns: Turn[], id: string): ToolPart | undefined {
  for (const turn of turns) {
    for (const part of turn.parts) {
      if (part.kind === "tool" && part.id === id) return part;
    }
  }
  return undefined;
}

/** turns/parts 的纯函数改动:取消、暂停、恢复、待审批、查找工具卡片、增量合并。 */

import { CANCELLED_RESULT } from "../constants";
import type { Part, ScriptCall, ToolPart, ToolResultUpdate, Turn } from "../types";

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
              ...(update.calls ? { calls: update.calls } : {}),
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

/** 按序号插入或覆盖脚本里的一次调用 */
export function upsertCall(calls: ScriptCall[] | undefined, call: ScriptCall): ScriptCall[] {
  const rest = (calls ?? []).filter((item) => item.n !== call.n);
  return [...rest, call].sort((a, b) => a.n - b.n);
}

/** 不可变地更新某张工具卡片(它可能在更早的回合里) */
export function updateToolTurns(
  turns: Turn[],
  id: string,
  update: (part: ToolPart) => ToolPart,
): Turn[] {
  return turns.map((turn) =>
    turn.parts.some((part) => part.kind === "tool" && part.id === id)
      ? {
          ...turn,
          parts: turn.parts.map((part) =>
            part.kind === "tool" && part.id === id ? update(part) : part,
          ),
        }
      : turn,
  );
}

export function findToolPart(turns: Turn[], id: string): ToolPart | undefined {
  for (const turn of turns) {
    for (const part of turn.parts) {
      if (part.kind === "tool" && part.id === id) return part;
    }
  }
  return undefined;
}

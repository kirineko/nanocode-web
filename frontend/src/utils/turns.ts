/** turns/parts 的纯函数改动:取消、暂停、恢复、待审批、查找工具卡片。 */

import { CANCELLED_RESULT } from "../constants";
import type { Part, ToolPart, Turn } from "../types";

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

/** 把某个工具卡片标成「待审批」(不再转圈,等待用户在弹窗里决定) */
export function markAwaitingTurns(turns: Turn[], id: string): Turn[] {
  return turns.map((turn) => ({
    ...turn,
    parts: turn.parts.map((part) =>
      part.kind === "tool" && part.id === id
        ? { ...part, running: false, paused: false, awaiting: true }
        : part,
    ),
  }));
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

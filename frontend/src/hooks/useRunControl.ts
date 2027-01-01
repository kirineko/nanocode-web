/** 对已经开始的运行做控制:人工审批的批准/拒绝、继续、停止、主动压缩上下文。
 *
 *  每个动作开头就 `store.slice()` 把这一轮绑到当时的会话桶上:用户中途切走,收尾
 *  (streaming=false / 对齐历史)也仍然落在它自己的会话里,不会去动刚切过去的那个。
 */

import { approveStream, compactStream, fetchSession, resumeStream, stopRun } from "../api";
import type { AgentEvent } from "../api";
import { DEFAULT_CONTEXT } from "../constants";
import { createEventHandler } from "./useChatRun";
import type { ChatSlice, ChatStore } from "./useChatStore";
import type { Part } from "../types";
import { resumePausedTurns } from "../utils/turns";

export type RunControl = {
  /** 批准或拒绝待审批的工具调用(bash / write / edit) */
  decide: (approved: boolean) => Promise<void>;
  /** 恢复被停止的运行;预算暂停可 continue 续期或 stop 合法收尾 */
  resume: (action?: "continue" | "stop", segments?: number) => Promise<void>;
  /** 停止当前运行 */
  stop: () => Promise<void>;
  /** 主动压缩上下文(可填压缩重点,留空则整体压缩) */
  compact: () => Promise<void>;
};

export function useRunControl(store: ChatStore, scrollToBottom: () => void): RunControl {
  /** 人工审批:批准或拒绝待审批的工具调用(bash / write / edit) */
  const decide = async (approved: boolean) => {
    const slice = store.slice();
    const id = slice.sessionId;
    const request = slice.approval;
    if (!id || !request || slice.streaming || slice.remoteRunning) return;
    slice.setApproval(null);
    slice.setBanner(null);
    slice.setCanResume(false);
    slice.setStopping(false);
    slice.setStreaming(true);
    scrollToBottom(); // 用户主动操作:重新跟随到底部

    // 审批通过后工具才真正执行,后端会继续这一轮的后续步骤(新的助手回合)。
    // 待审批的卡片不清理:tool_end 会回来更新它的结果
    slice.applyTurns([...slice.turnsRef.current, { role: "assistant", parts: [] }]);

    const parts: Part[] = [];
    const abort = new AbortController();
    slice.abortRef.current = abort;

    try {
      await approveStream(
        id,
        approved ? "approve" : "reject",
        request.id,
        createEventHandler(store, slice, parts),
        abort.signal,
      );
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        slice.setBanner(`审批失败: ${(err as Error).message}`);
      }
    } finally {
      if (slice.abortRef.current === abort) {
        slice.abortRef.current = null;
        slice.setStreaming(false);
        slice.setStopping(false);
        await slice.syncFromServer();
        void store.refreshSessions();
      }
    }
  };

  /** 从 checkpoint 恢复;预算暂停可显式停止,其他挂起只能 continue。 */
  const resume = async (action: "continue" | "stop" = "continue", segments?: number) => {
    const slice = store.slice();
    if (slice.streaming || slice.remoteRunning || !slice.canResume || slice.approval) return;
    const id = slice.sessionId;
    if (!id) return;
    slice.setBanner(null);
    slice.setCanResume(false);
    slice.setStopping(false);
    slice.setStreaming(true);
    scrollToBottom(); // 用户主动操作:重新跟随到底部

    try {
      // 继续前先用 checkpoint 的真实历史对齐(补齐半截回答、避免重复卡片)
      const detail = await fetchSession(id);
      if (slice.id !== id) return;
      if (!detail.can_resume) {
        slice.applyTurns(detail.turns);
        slice.applyDetail(detail);
        slice.setCanResume(false);
        slice.setStreaming(false);
        slice.setBanner("没有可恢复的中断点");
        return;
      }
      if (detail.pending_approval) {
        // 挂起的是人工审批:交给弹窗处理,不要用 input=None 空转
        slice.applyTurns(detail.turns);
        slice.applyDetail(detail);
        slice.setApproval(detail.pending_approval);
        slice.setCanResume(true);
        slice.setStreaming(false);
        return;
      }
      slice.applyTurns([...resumePausedTurns(detail.turns), { role: "assistant", parts: [] }]);
      slice.applyDetail(detail);
    } catch (err) {
      slice.setStreaming(false);
      slice.setBanner(`恢复失败: ${(err as Error).message}`);
      return;
    }

    const parts: Part[] = [];
    const abort = new AbortController();
    slice.abortRef.current = abort;

    try {
      await resumeStream(id, action, createEventHandler(store, slice, parts), abort.signal, segments);
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        slice.setBanner(`恢复失败: ${(err as Error).message}`);
      }
    } finally {
      if (slice.abortRef.current === abort) {
        slice.abortRef.current = null;
        slice.setStreaming(false);
        slice.setStopping(false);
        await slice.syncFromServer();
        void store.refreshSessions();
      }
    }
  };

  const stop = async () => {
    const slice = store.slice();
    if (slice.stopping) return;
    slice.setStopping(true);
    try {
      await stopRun(slice.sessionId);
    } catch (err) {
      slice.setStopping(false);
      slice.setBanner(`停止失败: ${(err as Error).message}`);
    }
  };

  /** 主动压缩上下文:把旧消息换成摘要 */
  const compact = async () => {
    const slice = store.slice();
    const id = slice.sessionId;
    if (!id || slice.streaming || slice.remoteRunning || slice.compacting) return;
    if (slice.canResume) {
      slice.setBanner("该会话有未完成的任务，请先继续运行或停止后再压缩");
      return;
    }
    const focus = window.prompt("压缩重点（可留空）：例如「只保留与登录相关的改动」", "");
    if (focus === null) return; // 用户取消

    slice.setBanner(null);
    slice.setCompacting(true);
    const abort = new AbortController();
    slice.abortRef.current = abort;
    try {
      await compactStream(
        id,
        focus.trim(),
        (event) => applyCompactEvent(slice, event),
        abort.signal,
      );
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        slice.setBanner(`压缩失败: ${(err as Error).message}`);
      }
    } finally {
      if (slice.abortRef.current === abort) {
        slice.abortRef.current = null;
        slice.setCompacting(false);
        // 压缩改写了 checkpoint 里的历史(删除旧消息),刷新界面与上下文条
        await slice.syncFromServer();
        void store.refreshSessions();
      }
    }
  };

  return { decide, resume, stop, compact };
}

/** 压缩流里的事件(只关心上下文占用与压缩结果) */
function applyCompactEvent(slice: ChatSlice, event: AgentEvent) {
  switch (event.type) {
    case "context":
      slice.setContext((prev) => ({ ...(prev ?? DEFAULT_CONTEXT), ...event.context }));
      if (event.usage) slice.setUsage(event.usage);
      break;
    case "compacting":
      slice.setBanner("正在压缩上下文…");
      break;
    case "compaction":
      slice.setCompacting(false);
      if (event.skipped) {
        slice.setBanner("历史太短，没有可压缩的内容");
      } else {
        slice.setBanner(
          `已压缩 ${event.summarized} 条旧消息，保留最近 ${event.kept} 条` +
            `（上下文 ${event.tokens_before} → ${event.tokens_after} tokens）`,
        );
      }
      break;
    case "error":
      slice.setBanner(event.content);
      break;
  }
}

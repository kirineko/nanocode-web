/** 页面级外壳:启动时拉后端信息(健康检查/配置/会话列表)、消息区滚动跟随与轮询。 */

import { useEffect, useRef, useState } from "react";
import { fetchConfig, fetchHealth, fetchSession } from "../api";
import { BOTTOM_THRESHOLD } from "../constants";
import type { ChatStore } from "./useChatStore";
import type { ConfigView, Health } from "../types";

export function useAppShell(store: ChatStore) {
  const [health, setHealth] = useState<Health | null>(null);
  // 运行配置(API Key 是否就绪 / 来源):侧栏「配置」面板维护
  const [config, setConfig] = useState<ConfigView | null>(null);
  const [showConfig, setShowConfig] = useState(false);

  const chatRef = useRef<HTMLElement | null>(null);
  const atBottomRef = useRef(true);

  /** 记录用户是否停在底部:上翻看历史时不要被强行拉回底部 */
  const onChatScroll = () => {
    const el = chatRef.current;
    if (!el) return;
    atBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < BOTTOM_THRESHOLD;
  };

  /** 主动回到最底部(发送消息/审批/恢复等用户操作时调用) */
  const scrollToBottom = () => {
    atBottomRef.current = true;
  };

  useEffect(() => {
    fetchHealth()
      .then((value) => {
        setHealth(value);
        // 还没有会话时,工作区先按后端默认工作区显示
        store.setWorkspacePath((cur) => cur || value.cwd);
      })
      .catch(() => store.setBanner("无法连接后端服务"));
    fetchConfig()
      .then(setConfig)
      .catch(() => {});
    void store.refreshSessions();
    // 只在首次挂载时拉一次
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 内容增长时自动跟随到底部。
  // 这里用瞬时滚动(scrollTop)而不是 scrollIntoView({behavior:"smooth"}):
  // 流式期间内容每几十毫秒就增长一次,平滑滚动动画会被反复打断、重新发起。
  useEffect(() => {
    const el = chatRef.current;
    if (!el || !atBottomRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [store.turns]);

  // 打开的历史会话仍在后台运行时,轮询同步进度,结束后自动对齐完整历史
  useEffect(() => {
    if (!store.remoteRunning || !store.sessionId) return;
    const timer = window.setInterval(() => {
      const id = store.sessionIdRef.current;
      if (!id) return;
      fetchSession(id)
        .then((detail) => {
          if (store.sessionIdRef.current !== id) return;
          store.applyTurns(detail.turns);
          store.applyDetail(detail);
          if (detail.status !== "running") {
            store.setRemoteRunning(false);
            store.setCanResume(detail.can_resume);
            store.setApproval(detail.pending_approval ?? null);
            store.setBanner(null);
            void store.refreshSessions();
          }
        })
        .catch(() => {});
    }, 1500);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [store.remoteRunning, store.sessionId]);

  // 侧栏里有后台运行的会话时,定时刷新列表状态
  useEffect(() => {
    if (store.streaming || !store.sessions.some((s) => s.status === "running")) return;
    const timer = window.setInterval(() => void store.refreshSessions(), 2500);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [store.sessions, store.streaming]);

  /** 默认工作区(后端启动目录):会话没存工作区时用它 */
  const defaultWorkspace = health?.cwd ?? "";
  /** 侧栏显示、新会话使用的当前工作区 */
  const currentWorkspace = store.workspace || defaultWorkspace;

  return {
    health,
    config,
    setConfig,
    showConfig,
    setShowConfig,
    defaultWorkspace,
    currentWorkspace,
    chatRef,
    onChatScroll,
    scrollToBottom,
  };
}

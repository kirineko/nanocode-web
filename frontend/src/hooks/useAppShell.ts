/** 页面级外壳:启动时拉后端信息(健康检查/配置/会话列表)、消息区滚动跟随与轮询。 */

import { useEffect, useRef, useState } from "react";
import { fetchConfig, fetchHealth, fetchSessionStatus } from "../api";
import {
  AUTO_TITLE_KEY,
  BOTTOM_THRESHOLD,
  SUGGEST_KEY,
  readCompactMode,
  readFlag,
  saveCompactMode,
  saveFlag,
} from "../constants";
import type { ChatStore } from "./useChatStore";
import type { ConfigView, Health, Turn } from "../types";

export function useAppShell(store: ChatStore) {
  const [health, setHealth] = useState<Health | null>(null);
  // 运行配置(API Key 是否就绪 / 来源):侧栏「配置」面板维护
  const [config, setConfig] = useState<ConfigView | null>(null);
  const [showConfig, setShowConfig] = useState(false);
  // 界面模式:精简(默认,只显示问答,中间过程折叠)/ 详细(全部展开);
  // 存在 localStorage 里,刷新后保持
  const [compactMode, setCompactMode] = useState<boolean>(readCompactMode);
  // AI 辅助功能开关(配置面板里那两个勾选框):都是全局偏好,默认开
  const [suggestEnabled, setSuggestEnabled] = useState<boolean>(() => readFlag(SUGGEST_KEY));
  const [autoTitleEnabled, setAutoTitleEnabled] = useState<boolean>(() =>
    readFlag(AUTO_TITLE_KEY),
  );

  useEffect(() => {
    saveCompactMode(compactMode);
  }, [compactMode]);
  useEffect(() => {
    saveFlag(SUGGEST_KEY, suggestEnabled);
  }, [suggestEnabled]);
  useEffect(() => {
    saveFlag(AUTO_TITLE_KEY, autoTitleEnabled);
  }, [autoTitleEnabled]);

  const chatRef = useRef<HTMLElement | null>(null);
  const atBottomRef = useRef(true);
  /** 往前插入旧消息前记下「离底部多远」,插入后把视口挪回原来的位置 */
  const keepBottomGapRef = useRef<number | null>(null);

  /** 记录用户是否停在底部:上翻看历史时不要被强行拉回底部 */
  const onChatScroll = () => {
    const el = chatRef.current;
    if (!el) return;
    atBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < BOTTOM_THRESHOLD;
  };

  /** 发消息后跟随到底部:正在阅读历史时不抢滚动条;只平滑一次,流式 token 仍瞬时跟随。 */
  const scrollToBottom = () => {
    const el = chatRef.current;
    if (!el || !atBottomRef.current) return;
    const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    el.scrollTo({ top: el.scrollHeight, behavior: reduceMotion ? "instant" : "smooth" });
    // 动画途中继续流出的 token 也归这次跟随管;下一次真实滚动事件再重新判断是否停跟。
    atBottomRef.current = true;
  };

  /** 在窗口前面插入更早的回合:滚动位置保持在原来的消息上,不跳到顶 */
  const prependTurns = (older: Turn[]) => {
    if (older.length === 0) return; // 空页:不记锚点,免得下一次内容变化被错位滚动
    const el = chatRef.current;
    keepBottomGapRef.current = el ? el.scrollHeight - el.scrollTop : null;
    store.prependTurns(older);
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
    if (!el) return;
    // 刚才在窗口前面插入了旧消息:把视口挪回原来的位置(离底部距离不变)
    const gap = keepBottomGapRef.current;
    if (gap !== null) {
      keepBottomGapRef.current = null;
      el.scrollTop = el.scrollHeight - gap;
      return;
    }
    if (!atBottomRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [store.turns, store.queued]);

  // 当前会话是「后端在跑、本地没有流」时(刚打开一个后台运行的会话 / 刷新过页面),
  // 轮询状态 + 增量消息(不重传整个历史),结束后再用后端流水对齐一次窗口。
  // 本地有流的会话不走这条路:它的 token 是直接流进自己的桶里的。
  useEffect(() => {
    if (!store.remoteRunning || !store.sessionId) return;
    let stopped = false;
    const slice = store.slice(); // 钉住发起轮询那一刻的会话
    const id = slice.sessionId;
    const poll = () => {
      fetchSessionStatus(id, slice.historyRef.current.last_seq)
        .then((status) => {
          if (stopped) return;
          if (status.truncated) {
            // 增量被后台上限截断了(积压太久:比如窗口还是空的就直接点开一个在跑的老会话):
            // 这批增量不完整,丢掉它,改为整体对齐一次已加载的窗口
            void slice.syncFromServer();
          } else {
            slice.applyIncrement({
              turns: status.turns,
              tool_results: status.tool_results,
            });
            slice.setHistory((cur) => ({
              ...cur,
              total: status.history.total,
              first_seq: cur.first_seq || status.history.first_seq,
              last_seq: Math.max(cur.last_seq, status.history.last_seq),
            }));
          }
          slice.applyStatus(status);
          slice.setCanResume(status.can_resume);
          slice.setApproval(status.pending_approval ?? null);
          if (status.pending_approval) {
            slice.markAwaiting(status.pending_approval.parent_id ?? status.pending_approval.id);
          }
          if (status.status !== "running") {
            slice.setRemoteRunning(false);
            slice.setStopping(false);
            slice.setBanner(null);
            void store.refreshSessions();
            void slice.syncFromServer();
          }
        })
        .catch(() => {});
    };
    const timer = window.setInterval(poll, 1500);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [store.remoteRunning, store.sessionId]);

  // 侧栏里有正在运行的会话时,定时刷新列表状态。
  // 不再用 `store.streaming` 挡掉:多会话并行之后,前台正在流式接收的这个会话在跑,
  // 后台另外还有会话也在跑/跑完 —— 侧栏的运行圆点得跟着变。
  useEffect(() => {
    if (!store.sessions.some((s) => s.status === "running")) return;
    const timer = window.setInterval(() => void store.refreshSessions(), 2500);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [store.sessions]);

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
    prependTurns,
    compactMode,
    setCompactMode,
    suggestEnabled,
    setSuggestEnabled,
    autoTitleEnabled,
    setAutoTitleEnabled,
  };
}

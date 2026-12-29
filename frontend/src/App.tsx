import { useEffect, useRef, useState } from "react";
import {
  chatStream,
  deleteSession,
  fetchHealth,
  fetchSession,
  fetchSessions,
  resumeStream,
  stopRun,
} from "./api";
import type { AgentEvent } from "./api";
import { Markdown } from "./Markdown";
import { ToolCard } from "./ToolCard";
import type { Health, Part, SessionMeta, TextPart, ToolPart, Turn } from "./types";

const CANCELLED_RESULT = "error: cancelled by user";

/** 会话列表里的时间显示:今天只显示时分,更早显示月日 */
function formatTime(seconds: number): string {
  const date = new Date(seconds * 1000);
  const sameDay = date.toDateString() === new Date().toDateString();
  return sameDay
    ? date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleDateString("zh-CN", { month: "2-digit", day: "2-digit" });
}

/** 把仍是 running / paused 的工具卡片标记为已取消(用于放弃暂停任务/发送新消息前清理) */
function cancelRunningTurns(turns: Turn[]): Turn[] {
  return turns.map((turn) => ({
    ...turn,
    parts: turn.parts.map((part) =>
      part.kind === "tool" && (part.running || part.paused)
        ? {
            ...part,
            running: false,
            paused: false,
            cancelled: true,
            result: part.result ?? CANCELLED_RESULT,
          }
        : part,
    ),
  }));
}

function cancelRunningParts(parts: Part[]) {
  for (const part of parts) {
    if (part.kind === "tool" && (part.running || part.paused)) {
      part.running = false;
      part.paused = false;
      part.cancelled = true;
      if (part.result === undefined) part.result = CANCELLED_RESULT;
    }
  }
}

function pauseRunningParts(parts: Part[]) {
  for (const part of parts) {
    if (part.kind === "tool" && part.running) {
      part.running = false;
      part.paused = true;
    }
  }
}

function pauseRunningTurns(turns: Turn[]): Turn[] {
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
function resumePausedTurns(turns: Turn[]): Turn[] {
  return turns.map((turn) => ({
    ...turn,
    parts: turn.parts.map((part) =>
      part.kind === "tool" && part.paused
        ? { ...part, running: true, paused: false }
        : part,
    ),
  }));
}

function findToolPart(turns: Turn[], id: string): ToolPart | undefined {
  for (const turn of turns) {
    for (const part of turn.parts) {
      if (part.kind === "tool" && part.id === id) return part;
    }
  }
  return undefined;
}

export default function App() {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [canResume, setCanResume] = useState(false);
  const [remoteRunning, setRemoteRunning] = useState(false);
  const [health, setHealth] = useState<Health | null>(null);
  const [banner, setBanner] = useState<string | null>(null);
  const [sessions, setSessions] = useState<SessionMeta[]>([]);
  const [sessionId, setSessionId] = useState("");

  const sessionIdRef = useRef("");
  const turnsRef = useRef<Turn[]>([]);
  const bottomRef = useRef<HTMLDivElement>(null);
  const abortRef = useRef<AbortController | null>(null);

  turnsRef.current = turns;
  sessionIdRef.current = sessionId;

  const applyTurns = (next: Turn[]) => {
    turnsRef.current = next;
    setTurns(next);
  };

  const refreshSessions = async () => {
    await fetchSessions()
      .then(setSessions)
      .catch(() => {});
  };

  useEffect(() => {
    fetchHealth()
      .then(setHealth)
      .catch(() => setBanner("无法连接后端服务"));
    void refreshSessions();
  }, []);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [turns]);

  // 打开的历史会话仍在后台运行时,轮询同步进度,结束后自动对齐完整历史
  useEffect(() => {
    if (!remoteRunning || !sessionId) return;
    const timer = window.setInterval(() => {
      const id = sessionIdRef.current;
      if (!id) return;
      fetchSession(id)
        .then((detail) => {
          if (sessionIdRef.current !== id) return;
          applyTurns(detail.turns);
          if (detail.status !== "running") {
            setRemoteRunning(false);
            setCanResume(detail.can_resume);
            setBanner(null);
            void refreshSessions();
          }
        })
        .catch(() => {});
    }, 1500);
    return () => window.clearInterval(timer);
  }, [remoteRunning, sessionId]);

  // 侧栏里有后台运行的会话时,定时刷新列表状态
  useEffect(() => {
    if (streaming || !sessions.some((s) => s.status === "running")) return;
    const timer = window.setInterval(() => void refreshSessions(), 2500);
    return () => window.clearInterval(timer);
  }, [sessions, streaming]);

  /** 流结束后从 checkpoint 对齐真实历史与可恢复状态 */
  const syncActiveSession = async (expectedId: string) => {
    if (!expectedId || sessionIdRef.current !== expectedId) return;
    try {
      const detail = await fetchSession(expectedId);
      if (sessionIdRef.current !== expectedId) return;
      applyTurns(detail.turns);
      setCanResume(detail.can_resume);
      setRemoteRunning(detail.status === "running");
    } catch {
      // 会话可能已被删除或网络异常,保留当前界面内容
    }
  };

  /** 事件流 -> 助手回合 parts 的增量应用 */
  const eventHandler = (parts: Part[]) => {
    const commit = () => {
      const prev = turnsRef.current;
      applyTurns([
        ...prev.slice(0, -1),
        { role: "assistant", parts: [...parts] },
      ]);
    };
    return (event: AgentEvent) => {
      switch (event.type) {
        case "meta":
          sessionIdRef.current = event.session_id;
          setSessionId(event.session_id);
          // 后端建库发生在请求开始时,这里刷新一次让新会话立刻出现在侧栏
          void refreshSessions();
          break;
        case "token": {
          const last = parts[parts.length - 1];
          if (last?.kind === "text") last.text += event.content;
          else parts.push({ kind: "text", text: event.content });
          commit();
          break;
        }
        case "tool_start": {
          let tool = parts.find(
            (p): p is ToolPart => p.kind === "tool" && p.id === event.id,
          );
          // resume 可能重放已有工具调用:按 id 去重,更新原卡片而不是新建
          if (!tool) tool = findToolPart(turnsRef.current, event.id);
          if (tool) {
            tool.name = event.name;
            tool.args = event.args;
            tool.running = true;
            tool.paused = false;
            tool.cancelled = false;
            delete tool.result;
          } else {
            tool = {
              kind: "tool",
              id: event.id,
              name: event.name,
              args: event.args,
              running: true,
            };
            parts.push(tool);
          }
          commit();
          break;
        }
        case "tool_end": {
          let tool = parts.find(
            (p): p is ToolPart => p.kind === "tool" && p.id === event.id,
          );
          if (!tool) tool = findToolPart(turnsRef.current, event.id);
          if (tool) {
            tool.result = event.result;
            tool.running = false;
            tool.paused = false;
            tool.cancelled = Boolean(
              event.cancelled || event.result === CANCELLED_RESULT,
            );
            commit();
          }
          break;
        }
        case "stopped": {
          if (event.resumable) {
            pauseRunningParts(parts);
            const prev = pauseRunningTurns(turnsRef.current);
            applyTurns([
              ...prev.slice(0, -1),
              { role: "assistant", parts: [...parts] },
            ]);
          } else {
            cancelRunningParts(parts);
            const prev = cancelRunningTurns(turnsRef.current);
            applyTurns([
              ...prev.slice(0, -1),
              { role: "assistant", parts: [...parts] },
            ]);
          }
          if (event.resumable !== undefined) setCanResume(event.resumable);
          break;
        }
        case "error":
          setBanner(event.content);
          break;
        case "done":
          break;
      }
    };
  };

  const send = async () => {
    const message = input.trim();
    if (!message || streaming || remoteRunning) return;
    if (
      canResume &&
      !window.confirm("仍有未完成的中断点，放弃它并发送新消息？")
    ) {
      return;
    }
    setInput("");
    setBanner(null);
    setCanResume(false);
    setStopping(false);
    setStreaming(true);

    // 清理上一轮可能残留的 running 卡片,追加用户消息 + 空的助手回合
    const before = turnsRef.current;
    const cleaned = cancelRunningTurns(turnsRef.current);
    applyTurns([
      ...cleaned,
      { role: "user", parts: [{ kind: "text", text: message }] },
      { role: "assistant", parts: [] },
    ]);

    const parts: Part[] = [];
    const abort = new AbortController();
    abortRef.current = abort;

    // 一个事件都没收到 = 请求根本没被受理(如 409 该会话正在后台运行)
    let gotEvent = false;
    const handle = eventHandler(parts);
    try {
      await chatStream(
        message,
        sessionIdRef.current,
        (event) => {
          gotEvent = true;
          handle(event);
        },
        abort.signal,
      );
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        setBanner(`请求失败: ${(err as Error).message}`);
        if (!gotEvent) {
          // 回滚乐观追加的回合,并把输入还给用户,避免白打一遍字
          applyTurns(before);
          setInput((cur) => cur || message);
        }
      }
    } finally {
      // 若用户已切到新会话并发了新请求,不要覆盖新请求的状态
      if (abortRef.current === abort) {
        abortRef.current = null;
        setStreaming(false);
        setStopping(false);
        // 新会话落库 / updated_at 变化 / 完整历史与可恢复状态对齐
        await syncActiveSession(sessionIdRef.current);
        void refreshSessions();
      }
    }
  };

  /** 从 checkpoint 恢复被停止的运行 */
  const resume = async () => {
    if (streaming || remoteRunning || !canResume) return;
    const id = sessionIdRef.current;
    if (!id) return;
    setBanner(null);
    setCanResume(false);
    setStopping(false);
    setStreaming(true);

    try {
      // 继续前先用 checkpoint 的真实历史对齐(补齐半截回答、避免重复卡片)
      const detail = await fetchSession(id);
      if (sessionIdRef.current !== id) return;
      if (!detail.can_resume) {
        applyTurns(detail.turns);
        setCanResume(false);
        setStreaming(false);
        setBanner("没有可恢复的中断点");
        return;
      }
      applyTurns([
        ...resumePausedTurns(detail.turns),
        { role: "assistant", parts: [] },
      ]);
    } catch (err) {
      setStreaming(false);
      setBanner(`恢复失败: ${(err as Error).message}`);
      return;
    }

    const parts: Part[] = [];
    const abort = new AbortController();
    abortRef.current = abort;

    try {
      await resumeStream(id, eventHandler(parts), abort.signal);
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        setBanner(`恢复失败: ${(err as Error).message}`);
      }
    } finally {
      if (abortRef.current === abort) {
        abortRef.current = null;
        setStreaming(false);
        setStopping(false);
        await syncActiveSession(id);
        void refreshSessions();
      }
    }
  };

  const stop = async () => {
    if (stopping) return;
    setStopping(true);
    try {
      await stopRun(sessionIdRef.current);
    } catch (err) {
      setStopping(false);
      setBanner(`停止失败: ${(err as Error).message}`);
    }
  };

  /** 开启全新会话:先让后台停止,再断开前端流 */
  const newSession = async () => {
    const id = sessionIdRef.current;
    if (id) {
      await stopRun(id).catch(() => {});
    }
    abortRef.current?.abort();
    setSessionId("");
    sessionIdRef.current = "";
    applyTurns([]);
    setBanner(null);
    setCanResume(false);
    setStopping(false);
    setStreaming(false);
    setRemoteRunning(false);
  };

  /** 从 SQLite 加载历史会话 */
  const openSession = async (id: string) => {
    if (streaming || id === sessionIdRef.current) return;
    setBanner(null);
    try {
      const detail = await fetchSession(id);
      setSessionId(detail.session_id);
      sessionIdRef.current = detail.session_id;
      applyTurns(detail.turns);
      setCanResume(detail.can_resume);
      setStopping(false);
      setRemoteRunning(detail.status === "running");
      if (detail.status === "running") {
        setBanner("该会话正在后台运行，完成后会自动刷新历史。");
      }
    } catch (err) {
      setBanner(`加载会话失败: ${(err as Error).message}`);
      void refreshSessions();
    }
  };

  const removeSession = async (id: string) => {
    if (streaming) return;
    await deleteSession(id).catch(() => {});
    if (id === sessionIdRef.current) void newSession();
    void refreshSessions();
  };

  return (
    <div className="app">
      <aside className="sidebar">
        <button className="new-chat-btn" onClick={() => void newSession()}>
          ＋ 新会话
        </button>
        <div className="session-list">
          {sessions.length === 0 && <div className="session-empty">暂无历史会话</div>}
          {sessions.map((s) => (
            <div
              key={s.session_id}
              className={`session-item ${s.session_id === sessionId ? "active" : ""}`}
              onClick={() => void openSession(s.session_id)}
            >
              <div className="session-title">{s.title || "新会话"}</div>
              <div className="session-meta">
                <span>{formatTime(s.updated_at)}</span>
                {s.status === "running" && (
                  <span className="tag running">运行中</span>
                )}
                {s.status === "stopped" && <span className="tag">待恢复</span>}
                <button
                  className="session-del"
                  title="删除会话"
                  onClick={(e) => {
                    e.stopPropagation();
                    void removeSession(s.session_id);
                  }}
                  disabled={streaming}
                >
                  ×
                </button>
              </div>
            </div>
          ))}
        </div>
      </aside>

      <div className="main">
        <header className="header">
          <div className="header-title">
            <span className="logo">⏺</span> coding-agent
            {health && (
              <span className="badge">
                {health.model} · {health.cwd}
                {!health.has_api_key && <em className="warn"> · 缺少 API Key</em>}
              </span>
            )}
          </div>
        </header>

        <main className="chat">
          {turns.length === 0 && (
            <div className="empty">
              向 Agent 提问,它可以读写文件、执行命令来帮你完成编码任务。
            </div>
          )}
          {turns.map((turn, i) => (
            <div key={i} className={`turn ${turn.role}`}>
              {turn.role === "user" ? (
                <div className="user-bubble">{(turn.parts[0] as TextPart).text}</div>
              ) : (
                <div className="assistant-parts">
                  {turn.parts.map((part, j) =>
                    part.kind === "text" ? (
                      part.text ? (
                        <div key={j} className="assistant-text">
                          <Markdown text={part.text} />
                        </div>
                      ) : null
                    ) : (
                      <ToolCard key={part.id || j} part={part} />
                    ),
                  )}
                  {streaming && i === turns.length - 1 && (
                    <div className="assistant-text cursor">▍</div>
                  )}
                </div>
              )}
            </div>
          ))}
          {canResume && !streaming && !remoteRunning && (
            <div className="resume-hint">
              检测到上次运行有未完成的步骤,可从检查点继续。
              <button className="resume-btn" onClick={() => void resume()}>
                ▶ 继续运行
              </button>
            </div>
          )}
          {banner && <div className="banner">{banner}</div>}
          <div ref={bottomRef} />
        </main>

        <footer className="composer">
          <textarea
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                void send();
              }
            }}
            placeholder={
              remoteRunning
                ? "该会话正在后台运行…"
                : "输入消息,Enter 发送,Shift+Enter 换行"
            }
            rows={2}
            disabled={streaming || remoteRunning}
          />
          {streaming ? (
            <button
              className="stop-btn"
              onClick={() => void stop()}
              disabled={stopping}
            >
              {stopping ? "正在停止…" : "■ 停止"}
            </button>
          ) : (
            <button
              className="send-btn"
              onClick={() => void send()}
              disabled={!input.trim() || remoteRunning}
            >
              发送
            </button>
          )}
        </footer>
      </div>
    </div>
  );
}

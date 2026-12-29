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

/** 会话列表里的时间显示:今天只显示时分,更早显示月日 */
function formatTime(seconds: number): string {
  const date = new Date(seconds * 1000);
  const sameDay = date.toDateString() === new Date().toDateString();
  return sameDay
    ? date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleDateString("zh-CN", { month: "2-digit", day: "2-digit" });
}

export default function App() {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [canResume, setCanResume] = useState(false);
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

  useEffect(() => {
    fetchHealth()
      .then(setHealth)
      .catch(() => setBanner("无法连接后端服务"));
    void refreshSessions();
  }, []);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [turns]);

  const refreshSessions = async () => {
    await fetchSessions()
      .then(setSessions)
      .catch(() => {});
  };

  /** 事件流 -> 助手回合 parts 的增量应用 */
  const eventHandler = (parts: Part[]) => {
    const commit = () => {
      const prev = turnsRef.current;
      setTurns([...prev.slice(0, -1), { role: "assistant", parts: [...parts] }]);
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
        case "tool_start":
          parts.push({
            kind: "tool",
            id: event.id,
            name: event.name,
            args: event.args,
            running: true,
          });
          commit();
          break;
        case "tool_end": {
          const tool = parts.find(
            (p): p is ToolPart => p.kind === "tool" && p.id === event.id,
          );
          if (tool) {
            tool.result = event.result;
            tool.running = false;
            commit();
          }
          break;
        }
        case "stopped":
          setCanResume(true);
          break;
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
    if (!message || streaming) return;
    setInput("");
    setBanner(null);
    setCanResume(false);
    setStreaming(true);

    // 追加用户消息 + 空的助手回合
    setTurns([
      ...turnsRef.current,
      { role: "user", parts: [{ kind: "text", text: message }] },
      { role: "assistant", parts: [] },
    ]);

    const parts: Part[] = [];
    const abort = new AbortController();
    abortRef.current = abort;

    try {
      await chatStream(
        message,
        sessionIdRef.current,
        eventHandler(parts),
        abort.signal,
      );
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        setBanner(`请求失败: ${(err as Error).message}`);
      }
    } finally {
      abortRef.current = null;
      setStreaming(false);
      // 新会话落库 / updated_at 变化 / status 变化,刷新列表
      void refreshSessions();
    }
  };

  /** 从 checkpoint 恢复被停止的运行 */
  const resume = async () => {
    if (streaming || !canResume) return;
    setBanner(null);
    setCanResume(false);
    setStreaming(true);
    setTurns([...turnsRef.current, { role: "assistant", parts: [] }]);

    const parts: Part[] = [];
    const abort = new AbortController();
    abortRef.current = abort;

    try {
      await resumeStream(sessionIdRef.current, eventHandler(parts), abort.signal);
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        setBanner(`恢复失败: ${(err as Error).message}`);
      }
    } finally {
      abortRef.current = null;
      setStreaming(false);
      void refreshSessions();
    }
  };

  const stop = async () => {
    // 不中断前端 fetch:等后端发出 stopped/done 事件自然收尾
    await stopRun(sessionIdRef.current).catch(() => {});
  };

  /** 开启全新会话(首次发消息时才在 SQLite 里建记录) */
  const newSession = () => {
    abortRef.current?.abort();
    setSessionId("");
    sessionIdRef.current = "";
    setTurns([]);
    setBanner(null);
    setCanResume(false);
  };

  /** 从 SQLite 加载历史会话 */
  const openSession = async (id: string) => {
    if (streaming || id === sessionIdRef.current) return;
    setBanner(null);
    try {
      const detail = await fetchSession(id);
      setSessionId(detail.session_id);
      sessionIdRef.current = detail.session_id;
      setTurns(detail.turns);
      setCanResume(detail.status === "stopped");
    } catch (err) {
      setBanner(`加载会话失败: ${(err as Error).message}`);
      void refreshSessions();
    }
  };

  const removeSession = async (id: string) => {
    if (streaming) return;
    await deleteSession(id).catch(() => {});
    if (id === sessionIdRef.current) newSession();
    void refreshSessions();
  };

  return (
    <div className="app">
      <aside className="sidebar">
        <button className="new-chat-btn" onClick={newSession} disabled={streaming}>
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
                {s.status === "stopped" && <span className="tag">已停止</span>}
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
          {canResume && !streaming && (
            <div className="resume-hint">
              运行已停止,状态已保存。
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
            placeholder="输入消息,Enter 发送,Shift+Enter 换行"
            rows={2}
            disabled={streaming}
          />
          {streaming ? (
            <button className="stop-btn" onClick={() => void stop()}>
              ■ 停止
            </button>
          ) : (
            <button
              className="send-btn"
              onClick={() => void send()}
              disabled={!input.trim()}
            >
              发送
            </button>
          )}
        </footer>
      </div>
    </div>
  );
}

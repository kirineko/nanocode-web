import { useEffect, useRef, useState } from "react";
import {
  chatStream,
  fetchHealth,
  resetSession,
  resumeStream,
  stopRun,
} from "./api";
import type { AgentEvent } from "./api";
import { Markdown } from "./Markdown";
import { ToolCard } from "./ToolCard";
import type { Health, Part, TextPart, ToolPart, Turn } from "./types";

export default function App() {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [canResume, setCanResume] = useState(false);
  const [health, setHealth] = useState<Health | null>(null);
  const [banner, setBanner] = useState<string | null>(null);

  const sessionIdRef = useRef("");
  const turnsRef = useRef<Turn[]>([]);
  const bottomRef = useRef<HTMLDivElement>(null);
  const abortRef = useRef<AbortController | null>(null);

  turnsRef.current = turns;

  useEffect(() => {
    fetchHealth()
      .then(setHealth)
      .catch(() => setBanner("无法连接后端服务"));
  }, []);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [turns]);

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
    }
  };

  const stop = async () => {
    // 不中断前端 fetch:等后端发出 stopped/done 事件自然收尾
    await stopRun(sessionIdRef.current).catch(() => {});
  };

  const onReset = async () => {
    abortRef.current?.abort();
    await resetSession(sessionIdRef.current).catch(() => {});
    sessionIdRef.current = "";
    setTurns([]);
    setBanner(null);
    setCanResume(false);
  };

  return (
    <div className="app">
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
        <button className="reset-btn" onClick={onReset} disabled={streaming}>
          清空会话
        </button>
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
  );
}

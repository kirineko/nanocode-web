/** 代码查看器底部的终端面板:标签、新建、拖拽调高度。会话本身在 terminals.ts。 */

import { useEffect, useRef } from "react";
import {
  activeSession,
  attach,
  closeTerminal,
  fitSession,
  hideTerminals,
  newTerminal,
  selectTerminal,
  useTerminals,
} from "./terminals";
import type { Session } from "./terminals";

const HEIGHT_KEY = "graphcode.code.terminalHeight";
const MIN_HEIGHT = 100;
const DEFAULT_HEIGHT = 260;

export function readTerminalHeight(): number {
  const saved = Number(localStorage.getItem(HEIGHT_KEY));
  return saved >= MIN_HEIGHT ? saved : DEFAULT_HEIGHT;
}

type Props = {
  workspace: string;
  height: number;
  onHeight: (height: number) => void;
};

function label(session: Session): string {
  return session.kind === "run" ? "运行" : session.title;
}

export default function TerminalPanel({ workspace, height, onHeight }: Props) {
  const group = useTerminals(workspace);
  const screenRef = useRef<HTMLDivElement>(null);
  const active = activeSession(workspace);

  useEffect(() => {
    const screen = screenRef.current;
    if (!screen || !active) return;
    attach(active, screen);
    if (group.focus) {
      group.focus = false;
      active.term.focus();
    }
  }, [active, group, group.focusTick]);

  useEffect(() => {
    const screen = screenRef.current;
    if (!screen) return;
    const observer = new ResizeObserver(() => {
      const session = activeSession(workspace);
      if (session) fitSession(session);
    });
    observer.observe(screen);
    return () => observer.disconnect();
  }, [workspace]);

  const startResize = (event: React.PointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    const handle = event.currentTarget;
    const startY = event.clientY;
    const startHeight = handle.parentElement?.offsetHeight ?? height;
    const limit = (handle.closest(".code-panel")?.clientHeight ?? window.innerHeight) - 160;
    let next = startHeight;
    handle.setPointerCapture(event.pointerId);
    const move = (moved: PointerEvent) => {
      next = Math.min(Math.max(startHeight + startY - moved.clientY, MIN_HEIGHT), Math.max(limit, MIN_HEIGHT));
      onHeight(next);
    };
    const stop = () => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", stop);
      handle.removeEventListener("pointercancel", stop);
      localStorage.setItem(HEIGHT_KEY, String(next));
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", stop);
    handle.addEventListener("pointercancel", stop);
  };

  return (
    <section className="code-terminal" style={{ height }} aria-label="终端">
      <div className="code-terminal-resize" onPointerDown={startResize} role="separator" aria-orientation="horizontal" />
      <div className="code-terminal-bar">
        <span className="code-terminal-title">终端</span>
        <div className="code-terminal-tabs" role="tablist" aria-label="终端">
          {group.sessions.map((session) => (
            <div key={session.id} className={`code-terminal-tab ${session === active ? "active" : ""}`}>
              <button
                type="button"
                role="tab"
                aria-selected={session === active}
                title={session.env ? `${label(session)} · ${session.env}` : label(session)}
                onClick={() => selectTerminal(session)}
                onAuxClick={(e) => e.button === 1 && closeTerminal(session)}
              >
                {label(session)}
              </button>
              <button type="button" aria-label={`结束${label(session)}`} title="结束终端" onClick={() => closeTerminal(session)}>
                ×
              </button>
            </div>
          ))}
        </div>
        <button type="button" className="code-icon-btn" onClick={() => newTerminal(workspace)} aria-label="新建终端" title="新建终端 (⌃⇧`)">
          ＋
        </button>
        <span className="code-status-space" />
        {active?.env && (
          <span className="code-terminal-env" title="打开终端时激活的 Python 环境">
            {active.env}
          </span>
        )}
        <button type="button" className="code-icon-btn" onClick={() => hideTerminals(workspace)} aria-label="收起终端" title="收起终端 (⌃`),程序继续运行">
          ⌄
        </button>
      </div>
      <div className="code-terminal-screen" ref={screenRef} />
    </section>
  );
}

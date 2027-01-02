/** 右侧停靠区:拖动改宽度,懒加载代码查看器(Monaco 体积大,打开时才下载)。 */

import { Component, lazy, Suspense, useState } from "react";
import type { CSSProperties, ReactNode } from "react";

import type { CompletionView, ConfigView } from "../types";

const CodePanel = lazy(() => import("./code/CodePanel"));

const WIDTH_KEY = "graphcode.code.width";
const MIN_FRACTION = 0.25;
const MAX_FRACTION = 0.75;

const clamp = (value: number) => Math.min(MAX_FRACTION, Math.max(MIN_FRACTION, value));

function readWidth(): number {
  try {
    return clamp(Number(localStorage.getItem(WIDTH_KEY)) || 0.5);
  } catch {
    return 0.5;
  }
}

function saveWidth(value: number): void {
  try {
    localStorage.setItem(WIDTH_KEY, String(value));
  } catch {
    // 无痕模式:只是记不住宽度
  }
}

/** 分包下载失败(比如服务重新构建过)时只坏这一栏,不能让整个页面白屏 */
class Boundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? (
      <div className="code-loading">代码查看器载入失败,请刷新页面重试</div>
    ) : (
      this.props.children
    );
  }
}

export function CodeDock(props: {
  workspace: string;
  running: boolean;
  maximized: boolean;
  onToggleMaximize: () => void;
  onClose: () => void;
  completion: CompletionView | null;
  onConfig: (config: ConfigView) => void;
  onOpenConfig: () => void;
}) {
  const [width, setWidth] = useState(readWidth);

  const resize = (next: number) => {
    const value = clamp(next);
    setWidth(value);
    saveWidth(value);
  };

  return (
    <aside
      className="code-dock"
      aria-label="代码查看器"
      style={{ "--code-width": `${width * 100}vw` } as CSSProperties}
    >
      <div
        className="code-resizer"
        role="separator"
        aria-orientation="vertical"
        aria-label="调整代码查看器宽度"
        aria-valuenow={Math.round(width * 100)}
        tabIndex={0}
        title="拖动调整宽度,双击恢复一半"
        onPointerDown={(e) => {
          e.preventDefault();
          e.currentTarget.setPointerCapture(e.pointerId);
        }}
        onPointerMove={(e) => {
          if (e.currentTarget.hasPointerCapture(e.pointerId)) {
            resize((window.innerWidth - e.clientX) / window.innerWidth);
          }
        }}
        onDoubleClick={() => resize(0.5)}
        onKeyDown={(e) => {
          if (e.key === "ArrowLeft") resize(width + 0.02);
          if (e.key === "ArrowRight") resize(width - 0.02);
        }}
      />
      <Boundary>
        <Suspense fallback={<div className="code-loading">载入代码查看器…</div>}>
          {props.workspace && <CodePanel key={props.workspace} {...props} />}
        </Suspense>
      </Boundary>
    </aside>
  );
}

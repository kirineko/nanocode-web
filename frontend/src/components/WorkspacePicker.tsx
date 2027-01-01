import { useCallback, useEffect, useState } from "react";
import { listDirs } from "../api";
import type { DirEntry } from "../api";

/** 选择工作区:从最近用过的里挑,或逐级浏览目录。打开着某个会话时,
 *  可以在所选目录新建会话,也可以把当前会话切过去。 */
export function WorkspacePicker({
  /** 当前工作区(绝对路径),作为选择器的起始目录 */
  current,
  /** 默认工作区(进程启动目录),用于「用默认」 */
  defaultPath,
  /** 选定后应用到哪里(用于提示文案) */
  target,
  busy,
  recent,
  onPick,
  onNewHere,
  onClose,
}: {
  current: string;
  defaultPath: string;
  target: "session" | "new";
  busy: boolean;
  /** 最近用过的工作区 */
  recent: string[];
  /** 应用到当前会话 / 草稿 */
  onPick: (path: string) => void;
  /** 保留当前会话,在这个目录另开一个 */
  onNewHere: (path: string) => void;
  onClose: () => void;
}) {
  const [path, setPath] = useState(current || defaultPath);
  const [parent, setParent] = useState("");
  const [dirs, setDirs] = useState<DirEntry[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  // 手动输入路径:回车才跳转
  const [typed, setTyped] = useState(current || defaultPath);

  const load = useCallback(async (target: string) => {
    setLoading(true);
    setError(null);
    try {
      const result = await listDirs(target);
      setPath(result.path);
      setTyped(result.path);
      setParent(result.parent);
      setDirs(result.dirs);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load(current || defaultPath);
    // 只在弹窗打开时加载一次起始目录
  }, [load, current, defaultPath]);

  // 正在运行的会话不能换目录(本轮的读写还按旧目录走);另开会话不受影响
  const locked = target === "session" && busy;

  const submitTyped = () => {
    const target = typed.trim();
    if (target) void load(target);
  };

  return (
    <div className="workspace-mask" onClick={onClose}>
      <div
        className="workspace-modal"
        role="dialog"
        aria-modal="true"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="workspace-header">
          <span className="workspace-title">选择工作区</span>
          <span className="workspace-hint">
            {locked
              ? "当前会话运行中，暂时不能切换它的目录"
              : target === "session"
                ? "切换当前会话从下一轮生效"
                : "新会话将在这个目录里工作"}
          </span>
        </div>

        <div className="workspace-pathbar">
          <button
            className="workspace-nav"
            onClick={() => parent && void load(parent)}
            disabled={!parent || loading}
            title="上级目录"
          >
            ↑
          </button>
          <input
            className="workspace-input"
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                submitTyped();
              }
            }}
            spellCheck={false}
            placeholder="输入绝对路径,回车跳转"
          />
          <button
            className="workspace-nav"
            onClick={submitTyped}
            disabled={loading}
            title="跳转到该路径"
          >
            跳转
          </button>
        </div>

        {recent.length > 0 && (
          <div className="workspace-recent" aria-label="最近使用">
            <span className="workspace-recent-label">最近使用</span>
            {recent.map((item) => (
              <button
                key={item}
                className={`workspace-chip ${item === path ? "active" : ""}`}
                onClick={() => void load(item)}
                title={item}
              >
                {item.split("/").filter(Boolean).slice(-2).join("/")}
              </button>
            ))}
          </div>
        )}

        <div className="workspace-list">
          {error && <div className="workspace-error">{error}</div>}
          {loading && <div className="workspace-empty">读取中…</div>}
          {!loading && !error && dirs.length === 0 && (
            <div className="workspace-empty">这个目录下没有子目录</div>
          )}
          {!loading &&
            dirs.map((dir) => (
              <button
                key={dir.path}
                className="workspace-item"
                onClick={() => void load(dir.path)}
                title={dir.path}
              >
                📁 {dir.name}
              </button>
            ))}
        </div>

        <div className="workspace-footer">
          <span className="workspace-current" title={path}>
            {path}
          </span>
          <button
            className="workspace-btn"
            onClick={() => onPick(defaultPath)}
            disabled={loading || locked}
            title={`用默认工作区: ${defaultPath}`}
          >
            用默认
          </button>
          <button className="workspace-btn" onClick={onClose}>
            取消
          </button>
          {target === "session" ? (
            <>
              <button
                className="workspace-btn"
                onClick={() => onPick(path)}
                disabled={loading || locked || !path}
              >
                切换当前会话
              </button>
              <button
                className="workspace-btn primary"
                onClick={() => onNewHere(path)}
                disabled={loading || !path}
              >
                在此新建会话
              </button>
            </>
          ) : (
            <button
              className="workspace-btn primary"
              onClick={() => onPick(path)}
              disabled={loading || !path}
            >
              选这个目录
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

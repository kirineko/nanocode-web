/** 资源管理器:按需展开的目录树。 */

import { useEffect, useRef, useState } from "react";
import { fetchCodeTree } from "../../api";
import type { CodeEntry } from "../../api";
import { FileIcon } from "./FileIcon";

export function FileTree({
  workspace,
  activePath,
  expanded,
  onToggle,
  onOpen,
  refreshKey,
}: {
  workspace: string;
  activePath: string;
  expanded: Set<string>;
  onToggle: (path: string) => void;
  onOpen: (path: string) => void;
  /** 变了就重新读已展开的目录(Agent 可能新建/删除了文件) */
  refreshKey: number;
}) {
  const [entries, setEntries] = useState<Record<string, CodeEntry[]>>({});
  const [error, setError] = useState("");
  const listRef = useRef<HTMLDivElement>(null);
  const wanted = ["", ...expanded].join("\n");

  useEffect(() => {
    let alive = true;
    for (const path of wanted.split("\n")) {
      void fetchCodeTree(workspace, path)
        .then((data) => {
          if (!alive) return;
          if (path === "") setError(data.ok ? "" : (data.error ?? "读取失败"));
          setEntries((cur) => ({ ...cur, [path]: data.entries ?? [] }));
        })
        .catch((err: Error) => alive && setError(err.message));
    }
    return () => {
      alive = false;
    };
  }, [workspace, wanted, refreshKey]);

  // 跳转打开的文件要在树里看得见
  useEffect(() => {
    listRef.current?.querySelector(".active")?.scrollIntoView({ block: "nearest" });
  }, [activePath, entries]);

  const render = (parent: string, depth: number) =>
    (entries[parent] ?? []).map((entry) => {
      const open = entry.dir && expanded.has(entry.path);
      return (
        <div key={entry.path} role="none">
          <button
            type="button"
            role="treeitem"
            aria-expanded={entry.dir ? open : undefined}
            aria-selected={entry.path === activePath}
            className={`code-tree-row ${entry.path === activePath ? "active" : ""}`}
            style={{ paddingLeft: 8 + depth * 12 }}
            onClick={() => (entry.dir ? onToggle(entry.path) : onOpen(entry.path))}
            title={entry.path}
          >
            {entry.dir ? (
              <span className={`code-tree-arrow ${open ? "open" : ""}`} aria-hidden="true" />
            ) : (
              <FileIcon name={entry.name} />
            )}
            <span className="code-tree-name">{entry.name}</span>
          </button>
          {open && render(entry.path, depth + 1)}
        </div>
      );
    });

  return (
    <div className="code-tree" role="tree" aria-label="工作区文件" ref={listRef}>
      {error ? <div className="code-tree-error">{error}</div> : render("", 0)}
    </div>
  );
}

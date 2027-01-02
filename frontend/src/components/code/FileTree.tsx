/** 资源管理器:按需展开的目录树,可以在选中的位置新建文件和目录。 */

import { useEffect, useRef, useState } from "react";
import type { MouseEvent } from "react";
import { createCodeEntry, fetchCodeTree } from "../../api";
import type { CodeEntry } from "../../api";
import { baseName, FileIcon } from "./FileIcon";
import { useDismiss } from "./useDismiss";

const MENU_WIDTH = 132;
const MENU_HEIGHT = 66;

type Selection = { path: string; dir: boolean };
type Draft = { parent: string; dir: boolean };

const parentOf = (path: string) => path.slice(0, Math.max(0, path.lastIndexOf("/")));
/** 依赖库和工作区外的文件用绝对路径表示 */
const isAbsolute = (path: string) => /^([A-Za-z]:|[\\/])/.test(path);
const indent = (depth: number) => 8 + depth * 12;

/** 树里的行内命名框:回车创建,Esc 或点到别处取消 */
function DraftRow({
  depth,
  dir,
  onSubmit,
  onCancel,
}: {
  depth: number;
  dir: boolean;
  /** 返回错误信息;成功返回空串 */
  onSubmit: (name: string) => Promise<string>;
  onCancel: () => void;
}) {
  const [name, setName] = useState("");
  const [error, setError] = useState("");
  const busy = useRef(false);

  const submit = async () => {
    if (!name.trim()) return onCancel();
    if (busy.current) return;
    busy.current = true;
    setError(await onSubmit(name));
    busy.current = false;
  };

  return (
    <div className="code-tree-draft">
      <div className="code-tree-row" style={{ paddingLeft: indent(depth) }}>
        {dir ? <span className="code-tree-arrow" aria-hidden="true" /> : <FileIcon name={name} />}
        <input
          autoFocus
          spellCheck={false}
          aria-label={dir ? "新文件夹名称" : "新文件名称"}
          value={name}
          onChange={(event) => {
            setName(event.target.value);
            setError("");
          }}
          onKeyDown={(event) => {
            // 输入法选词时的回车和 Esc 是给输入法的
            if (event.nativeEvent.isComposing) return;
            if (event.key === "Enter") void submit();
            else if (event.key === "Escape") onCancel();
          }}
          // 切到别的窗口也会触发 blur,这时焦点还在框里,回来可以接着输
          onBlur={(event) => {
            if (document.activeElement !== event.target && !busy.current) onCancel();
          }}
        />
      </div>
      {error && (
        <div className="code-tree-draft-error" role="alert">
          {error}
        </div>
      )}
    </div>
  );
}

export function FileTree({
  workspace,
  activePath,
  expanded,
  onToggle,
  onOpen,
  onCreated,
  refreshKey,
}: {
  workspace: string;
  activePath: string;
  expanded: Set<string>;
  onToggle: (path: string) => void;
  onOpen: (path: string) => void;
  onCreated: (path: string, directory: boolean) => void;
  /** 变了就重新读已展开的目录(Agent 可能新建/删除了文件) */
  refreshKey: number;
}) {
  const [entries, setEntries] = useState<Record<string, CodeEntry[]>>({});
  const [error, setError] = useState("");
  const [picked, setPicked] = useState<Selection | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [menu, setMenu] = useState<{ x: number; y: number } | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const wanted = ["", ...expanded].join("\n");
  const selected = picked ?? { path: activePath, dir: false };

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

  useEffect(() => setPicked(null), [activePath]);

  // 跳转打开的文件要在树里看得见
  useEffect(() => {
    listRef.current?.querySelector(".active")?.scrollIntoView({ block: "nearest" });
  }, [activePath, entries]);

  useDismiss(menu !== null, () => setMenu(null), menuRef);

  /** 新东西建在选中的目录里;选中的是文件就建在它旁边 */
  const startCreate = (dir: boolean) => {
    let parent = selected.dir ? selected.path : parentOf(selected.path);
    if (isAbsolute(parent || selected.path)) parent = "";
    const parts = parent ? parent.split("/") : [];
    for (let i = 1; i <= parts.length; i++) {
      const path = parts.slice(0, i).join("/");
      if (!expanded.has(path)) onToggle(path);
    }
    setMenu(null);
    setDraft({ parent, dir });
  };

  const create = async (name: string): Promise<string> => {
    if (!draft) return "";
    try {
      const result = await createCodeEntry(workspace, draft.parent, name, draft.dir);
      if (!result.ok || !result.path) return result.error ?? "新建失败";
      setDraft(null);
      if (draft.dir) setPicked({ path: result.path, dir: true });
      onCreated(result.path, draft.dir);
      return "";
    } catch (err) {
      return err instanceof Error ? err.message : String(err);
    }
  };

  const openMenu = (event: MouseEvent) => {
    const box = rootRef.current?.getBoundingClientRect();
    // 命名框里要留着系统菜单(粘贴)
    if (!box || event.target instanceof HTMLInputElement) return;
    event.preventDefault();
    const row = (event.target as Element).closest<HTMLElement>("[data-path]");
    setPicked(row ? { path: row.dataset.path ?? "", dir: "dir" in row.dataset } : { path: "", dir: true });
    setMenu({
      x: Math.max(0, Math.min(event.clientX - box.left, box.width - MENU_WIDTH - 4)),
      y: Math.max(0, Math.min(event.clientY - box.top, box.height - MENU_HEIGHT - 4)),
    });
  };

  const render = (parent: string, depth: number) => (
    <>
      {draft?.parent === parent && (
        <DraftRow
          // 换一种类型新建时不能沿用上一个框里的名字和错误
          key={draft.dir ? "dir" : "file"}
          depth={depth}
          dir={draft.dir}
          onSubmit={create}
          onCancel={() => setDraft(null)}
        />
      )}
      {(entries[parent] ?? []).map((entry) => {
        const open = entry.dir && expanded.has(entry.path);
        const active = entry.path === selected.path;
        return (
          <div key={entry.path} role="none">
            <button
              type="button"
              role="treeitem"
              aria-expanded={entry.dir ? open : undefined}
              aria-selected={active}
              className={`code-tree-row ${active ? "active" : ""}`}
              style={{ paddingLeft: indent(depth) }}
              data-path={entry.path}
              data-dir={entry.dir ? "" : undefined}
              onClick={() => {
                setPicked(entry.dir ? { path: entry.path, dir: true } : null);
                if (entry.dir) onToggle(entry.path);
                else onOpen(entry.path);
              }}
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
      })}
    </>
  );

  return (
    <div className="code-explorer" ref={rootRef}>
      <div className="code-explorer-head">
        <span className="code-explorer-title" title={workspace}>
          {baseName(workspace)}
        </span>
        <button type="button" className="code-icon-btn" onClick={() => startCreate(false)} aria-label="新建文件" title="新建文件">
          <svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.3" aria-hidden="true">
            <path d="M9 14H3.5V2h6l3 3v3M9.5 2v3h3M12 10v5M9.5 12.5h5" />
          </svg>
        </button>
        <button type="button" className="code-icon-btn" onClick={() => startCreate(true)} aria-label="新建文件夹" title="新建文件夹">
          <svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.3" aria-hidden="true">
            <path d="M8 13H1.5V3h4.5l1.5 2h7v3M12 10v5M9.5 12.5h5" />
          </svg>
        </button>
      </div>
      <div
        className="code-tree"
        role="tree"
        aria-label="工作区文件"
        ref={listRef}
        onContextMenu={openMenu}
        onClick={(event) => {
          if (event.target === event.currentTarget) setPicked({ path: "", dir: true });
        }}
      >
        {error ? <div className="code-tree-error">{error}</div> : render("", 0)}
      </div>
      {menu && (
        <div className="code-tree-menu" role="menu" style={{ left: menu.x, top: menu.y }} ref={menuRef}>
          <button type="button" role="menuitem" autoFocus onClick={() => startCreate(false)}>
            新建文件
          </button>
          <button type="button" role="menuitem" onClick={() => startCreate(true)}>
            新建文件夹
          </button>
        </div>
      )}
    </div>
  );
}

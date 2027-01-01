/** ⌘P 快速打开:按文件名/路径的子序列匹配。 */

import { useEffect, useMemo, useRef, useState } from "react";
import { fetchCodeFiles } from "../../api";
import { baseName, FileIcon } from "./FileIcon";

const MAX_RESULTS = 60;

/** 分数越小越靠前;不匹配返回 -1。文件名命中优先于只有目录命中 */
function score(path: string, query: string): number {
  if (!query) return path.length;
  const name = baseName(path).toLowerCase();
  const full = path.toLowerCase();
  if (name.startsWith(query)) return name.length - query.length;
  const inName = name.indexOf(query);
  if (inName >= 0) return 1000 + inName + name.length;
  if (full.includes(query)) return 2000 + full.length;
  let from = 0;
  for (const char of query) {
    from = full.indexOf(char, from) + 1;
    if (from === 0) return -1;
  }
  return 3000 + full.length;
}

export function QuickOpen({
  workspace,
  recent,
  onPick,
  onClose,
}: {
  workspace: string;
  recent: string[];
  onPick: (path: string) => void;
  onClose: () => void;
}) {
  const [files, setFiles] = useState<string[] | null>(null);
  const [note, setNote] = useState("");
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    void fetchCodeFiles(workspace)
      .then((data) => {
        setFiles(data.files ?? []);
        setNote(data.ok ? (data.truncated ? "文件太多,只列出了一部分" : "") : (data.error ?? ""));
      })
      .catch((error: Error) => setNote(error.message));
  }, [workspace]);

  const results = useMemo(() => {
    const needle = query.trim().toLowerCase();
    // 没输入时先列最近打开的
    const opened = new Set(recent);
    return (files ?? [])
      .map((path) => [path, score(path, needle)] as const)
      .filter(([, value]) => value >= 0)
      .sort(
        (a, b) =>
          (needle ? 0 : Number(opened.has(b[0])) - Number(opened.has(a[0]))) || a[1] - b[1],
      )
      .slice(0, MAX_RESULTS)
      .map(([path]) => path);
  }, [files, query, recent]);

  useEffect(() => {
    listRef.current?.children[index]?.scrollIntoView({ block: "nearest" });
  }, [index]);

  return (
    <>
      <div className="code-quick-backdrop" onMouseDown={onClose} />
      <div className="code-quick" role="dialog" aria-label="快速打开文件">
        <input
          autoFocus
          value={query}
          placeholder="输入文件名快速打开"
          aria-label="文件名"
          spellCheck={false}
          onChange={(e) => {
            setQuery(e.target.value);
            setIndex(0);
          }}
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing) return;
            if (e.key === "Escape") onClose();
            else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
              e.preventDefault();
              const step = e.key === "ArrowDown" ? 1 : -1;
              setIndex((cur) => (cur + step + results.length) % Math.max(1, results.length));
            } else if (e.key === "Enter" && results[index]) onPick(results[index]);
          }}
        />
        <div className="code-quick-list" role="listbox" ref={listRef}>
          {results.map((path, i) => (
            <button
              type="button"
              role="option"
              aria-selected={i === index}
              key={path}
              className={`code-quick-row ${i === index ? "active" : ""}`}
              onMouseMove={() => setIndex(i)}
              onClick={() => onPick(path)}
            >
              <FileIcon name={path} />
              <span className="code-quick-name">{baseName(path)}</span>
              <span className="code-quick-dir">{path.slice(0, -baseName(path).length - 1)}</span>
            </button>
          ))}
        </div>
        {(note || !files || results.length === 0) && (
          <div className="code-quick-note">{note || (files ? "没有匹配的文件" : "读取中…")}</div>
        )}
      </div>
    </>
  );
}

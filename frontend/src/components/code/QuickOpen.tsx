/** ⌘P 快速打开:按文件名/路径的子序列匹配;`#` 开头时搜全项目的类、函数和变量。 */

import { useEffect, useMemo, useRef, useState } from "react";
import { fetchCodeFiles, fetchCodeSymbols } from "../../api";
import type { CodeSymbol } from "../../api";
import { scorePath } from "../../utils/fileMatch";
import { baseName, FileIcon } from "./FileIcon";
import type { monaco } from "./monaco";

const MAX_RESULTS = 60;
const SYMBOL_DELAY_MS = 150;
/** LSP 的 SymbolKind → 列表里的短标签 */
const SYMBOL_KINDS: Record<number, string> = { 5: "类", 6: "方法", 9: "构造", 10: "枚举", 12: "函数", 13: "变量", 14: "常量" };

export function QuickOpen({
  workspace,
  recent,
  onPick,
  onClose,
}: {
  workspace: string;
  recent: string[];
  onPick: (path: string, target?: monaco.IRange) => void;
  onClose: () => void;
}) {
  const [files, setFiles] = useState<string[] | null>(null);
  const [note, setNote] = useState("");
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const listRef = useRef<HTMLDivElement>(null);
  const symbolMode = query.startsWith("#");
  // 查询词变化的那次渲染就要让旧结果失效,否则防抖期间按回车会跳到旧符号。
  const [response, setResponse] = useState<{
    workspace: string;
    query: string;
    symbols: CodeSymbol[];
    note: string;
  } | null>(null);
  const current = response?.workspace === workspace && response.query === query ? response : null;
  const symbols = current?.symbols;
  const symbolNote = current?.note;

  useEffect(() => {
    if (!symbolMode) return;
    let stale = false;
    const timer = window.setTimeout(() => {
      fetchCodeSymbols(workspace, query.slice(1).trim())
        .then((data) => {
          if (stale) return;
          setResponse({ workspace, query, symbols: data.symbols ?? [], note: data.ok ? "" : (data.error ?? "") });
        })
        .catch((error: Error) => {
          if (!stale) setResponse({ workspace, query, symbols: [], note: error.message });
        });
    }, SYMBOL_DELAY_MS);
    return () => {
      stale = true;
      window.clearTimeout(timer);
    };
  }, [workspace, query, symbolMode]);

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
      .map((path) => [path, scorePath(path, needle)] as const)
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

  const count = symbolMode ? (symbols?.length ?? 0) : results.length;
  const pick = (i: number) => {
    if (!symbolMode) {
      if (results[i]) onPick(results[i]);
      return;
    }
    const symbol = symbols?.[i];
    if (!symbol) return;
    const { start } = symbol.range;
    // 停在定义行,不选中整个函数体
    const line = start.line + 1;
    const column = start.character + 1;
    onPick(symbol.path, { startLineNumber: line, startColumn: column, endLineNumber: line, endColumn: column });
  };
  const emptyNote = symbolMode
    ? symbolNote || (symbols ? (symbols.length ? "" : "没有匹配的符号") : "搜索中…")
    : note || (files ? (results.length ? "" : "没有匹配的文件") : "读取中…");

  return (
    <>
      <div className="code-quick-backdrop" onMouseDown={onClose} />
      <div className="code-quick" role="dialog" aria-label="快速打开文件">
        <input
          autoFocus
          value={query}
          placeholder="输入文件名快速打开;# 开头搜索类和函数"
          aria-label="文件名或 # 符号"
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
              setIndex((cur) => (cur + step + count) % Math.max(1, count));
            } else if (e.key === "Enter") pick(index);
          }}
        />
        <div className="code-quick-list" role="listbox" ref={listRef}>
          {symbolMode
            ? (symbols ?? []).map((symbol, i) => (
                <button
                  type="button"
                  role="option"
                  aria-selected={i === index}
                  key={`${symbol.path}:${symbol.range.start.line}:${symbol.name}`}
                  className={`code-quick-row ${i === index ? "active" : ""}`}
                  onMouseMove={() => setIndex(i)}
                  onClick={() => pick(i)}
                >
                  <span className="code-quick-kind">{SYMBOL_KINDS[symbol.kind] ?? "符号"}</span>
                  <span className="code-quick-name">{symbol.name}</span>
                  <span className="code-quick-dir">
                    {symbol.container && `${symbol.container} · `}
                    {symbol.path}:{symbol.range.start.line + 1}
                  </span>
                </button>
              ))
            : results.map((path, i) => (
                <button
                  type="button"
                  role="option"
                  aria-selected={i === index}
                  key={path}
                  className={`code-quick-row ${i === index ? "active" : ""}`}
                  onMouseMove={() => setIndex(i)}
                  onClick={() => pick(i)}
                >
                  <FileIcon name={path} />
                  <span className="code-quick-name">{baseName(path)}</span>
                  <span className="code-quick-dir">{path.slice(0, -baseName(path).length - 1)}</span>
                </button>
              ))}
        </div>
        {emptyNote && <div className="code-quick-note">{emptyNote}</div>}
      </div>
    </>
  );
}

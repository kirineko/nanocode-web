/** 工具卡里的折叠内容:read / grep 的结果按语言上色,write / edit 显示写入内容与改动。
 *  其余工具的输出原样显示。 */

import { type CSSProperties, type ReactNode, useMemo, useState } from "react";
import type { ToolPart } from "../types";
import { highlightLines, languageForPath } from "../utils/highlight";
import { type GrepResult, parseGrep, parseRead, type ReadResult } from "../utils/toolOutput";
import { CopyButton } from "./CopyButton";

type Line = {
  /** 行号栏里的内容(行号,或 diff 的 + / -) */
  gutter: string;
  html: string;
  mark?: "add" | "del";
};

export function ToolDetails({ part }: { part: ToolPart }) {
  const path = typeof part.args.path === "string" ? part.args.path : "";
  const { content, old_text: oldText, new_text: newText } = part.args;
  return (
    <>
      {part.name === "write" && typeof content === "string" && content !== "" && (
        <Disclosure label="写入内容">
          <WriteView path={path} content={content} />
        </Disclosure>
      )}
      {part.name === "edit" && typeof oldText === "string" && typeof newText === "string" && (
        <Disclosure label="改动">
          <EditView path={path} oldText={oldText} newText={newText} />
        </Disclosure>
      )}
      {part.result !== undefined && (
        <Disclosure label="输出">
          <ResultView name={part.name} path={path} result={part.result} />
        </Disclosure>
      )}
    </>
  );
}

/** 展开时才渲染内容:历史里几十张卡片如果一挂载就全部高亮,打开会话会明显变慢 */
function Disclosure({ label, children }: { label: string; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <details open={open} onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary className="disclosure-summary">{label}</summary>
      {open && children}
    </details>
  );
}

function ResultView({ name, path, result }: { name: string; path: string; result: string }) {
  const read = useMemo(() => (name === "read" ? parseRead(result) : null), [name, result]);
  const grep = useMemo(() => (name === "grep" ? parseGrep(result) : null), [name, result]);
  if (read) return <ReadView path={path} read={read} />;
  if (grep) return <GrepView grep={grep} />;
  return <pre>{result}</pre>;
}

function ReadView({ path, read }: { path: string; read: ReadResult }) {
  const language = languageForPath(path);
  const source = read.lines.join("\n");
  const lines = useMemo(
    () => highlightLines(source, language).map((html, i) => ({ gutter: String(read.start + i), html })),
    [source, language, read.start],
  );
  const end = read.start + read.lines.length - 1;
  const range = read.clipped
    ? `第 ${read.start} 行(过长,只显示开头)/ 共 ${read.total} 行`
    : `第 ${read.start}–${end} 行 / 共 ${read.total} 行`;
  return (
    <CodePanel path={path} meta={range} copyText={source}>
      <CodeLines lines={lines} />
      {read.note && <div className="code-note">{read.note}</div>}
    </CodePanel>
  );
}

function GrepView({ grep }: { grep: GrepResult }) {
  const groups = useMemo(
    () =>
      grep.groups.map((group) => {
        const language = languageForPath(group.path);
        return {
          path: group.path,
          // 命中行彼此不连续,只能逐行高亮
          lines: group.hits.map((hit) => ({
            gutter: String(hit.line),
            html: highlightLines(hit.text, language).join(""),
          })),
        };
      }),
    [grep],
  );
  const width = gutterWidth(groups.flatMap((group) => group.lines));
  return (
    <div className="code-panel">
      {groups.map((group, i) => (
        <div className="code-group" key={i}>
          <div className="code-file" title={group.path}>
            {group.path}
          </div>
          <CodeLines lines={group.lines} width={width} />
        </div>
      ))}
      {grep.note && <div className="code-note">{grep.note}</div>}
    </div>
  );
}

function WriteView({ path, content }: { path: string; content: string }) {
  const lines = useMemo(
    () =>
      highlightLines(content.replace(/\n$/, ""), languageForPath(path)).map((html, i) => ({
        gutter: String(i + 1),
        html,
      })),
    [path, content],
  );
  return (
    <CodePanel path={path} meta={`${lines.length} 行`} copyText={content}>
      <CodeLines lines={lines} />
    </CodePanel>
  );
}

function EditView({ path, oldText, newText }: { path: string; oldText: string; newText: string }) {
  const lines = useMemo(() => diffLines(oldText, newText, languageForPath(path)), [path, oldText, newText]);
  const added = lines.filter((line) => line.mark === "add").length;
  const removed = lines.filter((line) => line.mark === "del").length;
  return (
    <CodePanel path={path} meta={`+${added} −${removed}`} copyText={newText} copyTitle="复制改动后的内容">
      <CodeLines lines={lines} />
    </CodePanel>
  );
}

/** old_text / new_text 通常带着几行没变的上下文:掐掉相同的头尾,只把中间标成删/增 */
function diffLines(oldText: string, newText: string, language: string): Line[] {
  const split = (text: string) => (text === "" ? [] : text.replace(/\n$/, "").split("\n"));
  const before = split(oldText);
  const after = split(newText);
  const shortest = Math.min(before.length, after.length);
  let head = 0;
  while (head < shortest && before[head] === after[head]) head++;
  let tail = 0;
  while (tail < shortest - head && before[before.length - 1 - tail] === after[after.length - 1 - tail]) tail++;

  const beforeHtml = highlightLines(before.join("\n"), language);
  const afterHtml = highlightLines(after.join("\n"), language);
  const context = (html: string): Line => ({ gutter: " ", html });
  return [
    ...afterHtml.slice(0, head).map(context),
    ...beforeHtml.slice(head, before.length - tail).map((html): Line => ({ gutter: "−", html, mark: "del" })),
    ...afterHtml.slice(head, after.length - tail).map((html): Line => ({ gutter: "+", html, mark: "add" })),
    ...afterHtml.slice(after.length - tail, after.length).map(context),
  ];
}

function CodePanel(props: {
  path: string;
  meta: string;
  copyText: string;
  copyTitle?: string;
  children: ReactNode;
}) {
  return (
    <div className="code-panel">
      <div className="code-panel-head">
        <span className="code-panel-path" title={props.path}>
          {props.path}
        </span>
        <span className="code-panel-meta">{props.meta}</span>
        <CopyButton text={props.copyText} title={props.copyTitle ?? "复制代码(不含行号)"} />
      </div>
      {props.children}
    </div>
  );
}

function gutterWidth(lines: Line[]): number {
  return Math.max(1, ...lines.map((line) => line.gutter.length));
}

/** 行号走 CSS 的 ::before,选中复制时不会带上 */
function CodeLines({ lines, width }: { lines: Line[]; width?: number }) {
  return (
    <pre className="code-view" style={{ "--gutter": `${width ?? gutterWidth(lines)}ch` } as CSSProperties}>
      <code className="hljs">
        {lines.map((line, i) => (
          <span
            key={i}
            className={`code-line ${line.mark ?? ""}`}
            data-gutter={line.gutter}
            // highlight() 的输出已经转义过源码里的 HTML
            dangerouslySetInnerHTML={{ __html: `${line.html}\n` }}
          />
        ))}
      </code>
    </pre>
  );
}

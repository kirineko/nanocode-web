/** 代码块:给 Markdown 围栏代码块套一层外壳(语言标签 + 复制按钮),
 *  以及把工具卡里的脚本源码交给 highlight.js 上色。
 *
 *  高亮用的是 highlight.js(成熟库,主题 github.css)。Markdown 里的代码块由
 *  rehype-highlight 在生成 hast 时切好 span,这里只负责外壳与复制;
 *  工具卡里的脚本源码是纯文本,直接调 highlight.js 的 common 包(体积比全量语言包小一半以上)。
 */

import { Children, isValidElement, type ReactElement, type ReactNode, useMemo } from "react";
import hljs from "highlight.js/lib/common";
import { CopyButton } from "./CopyButton";

/** 从 React 子树里把文本拼回来:高亮只是把源码切成 span,拼回来就是原始代码(用来复制) */
function textOf(node: ReactNode): string {
  if (node === null || node === undefined || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(textOf).join("");
  if (isValidElement<{ children?: ReactNode }>(node)) return textOf(node.props.children);
  return "";
}

/** react-markdown 的 `pre` 覆盖:children 永远是那一个 <code>(也可能是 rehype-highlight
 *  切好的 span 树)。不是元素(理论上不会)就原样渲染,不让排版炸掉。 */
export function MarkdownPre({ children }: { children?: ReactNode }) {
  const code = Children.toArray(children).find((child): child is ReactElement<{ className?: string; children?: ReactNode }> =>
    isValidElement(child),
  );
  if (!code) return <pre>{children}</pre>;
  const className = typeof code.props.className === "string" ? code.props.className : "";
  // rehype-highlight 会留下 language-xxx;没有语言标记的块就是纯文本,不猜语言(见 DESIGN.md)
  const language = /language-([^\s]+)/.exec(className)?.[1] ?? "";
  // 围栏内容自带结尾换行,复制出去不该多一行
  const text = textOf(code.props.children).replace(/\n$/, "");
  return (
    <div className="code-block">
      <div className="code-block-head">
        <span className="code-block-lang">{language}</span>
        <CopyButton className="code-block-copy" text={text} title="复制代码" />
      </div>
      <pre>{code}</pre>
    </div>
  );
}

/** 工具卡里的脚本源码(code_mode 的脚本是 Python):用 highlight.js 上色,
 *  没装的语言或 highlight 自己出错时退回原文,不让它把整张卡片搞崩。 */
export function SourceCode({ code, language }: { code: string; language: string }) {
  const html = useMemo(() => highlight(code, language), [code, language]);
  return (
    <pre className="source-code">
      <code
        className={`hljs language-${language}`}
        // highlight.js 的 highlight() 输出已经把源码里的 HTML 转义过了,可以直接当 innerHTML
        dangerouslySetInnerHTML={{ __html: html }}
      />
    </pre>
  );
}

function highlight(code: string, language: string): string {
  try {
    return hljs.highlight(code, { language, ignoreIllegals: true }).value;
  } catch {
    return escapeHtml(code);
  }
}

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

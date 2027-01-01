/** highlight.js 的公共入口:语言注册、按文件名选语言、按行切分高亮结果。
 *
 *  用 common 子包再补几种本项目场景里常见的语言,不引全量包(上百个语言打进来用不上)。 */

import hljs from "highlight.js/lib/common";
import dockerfile from "highlight.js/lib/languages/dockerfile";
import dos from "highlight.js/lib/languages/dos";
import powershell from "highlight.js/lib/languages/powershell";

/** common 之外补的语言。Markdown 的 rehype-highlight 也要注册同一份,两边认的语言才一致 */
export const EXTRA_LANGUAGES = { dockerfile, dos, powershell };

for (const [name, grammar] of Object.entries(EXTRA_LANGUAGES)) {
  hljs.registerLanguage(name, grammar);
}

/** highlight.js 别名表里没有的扩展名 */
const EXTENSION_LANGUAGES: Record<string, string> = {
  cfg: "ini",
  env: "ini",
  jsonl: "json",
  pyi: "python",
  svelte: "xml",
  vue: "xml",
};

/** 超过这个长度不上色:highlight.js 同步执行,超大文件会让展开卡片时卡顿 */
const HIGHLIGHT_MAX_CHARS = 100_000;

/** 按文件名推断语言;认不出返回空串(不做自动猜测,见 DESIGN.md) */
export function languageForPath(path: string): string {
  const name = path.split(/[\\/]/).pop()?.toLowerCase() ?? "";
  if (name === "dockerfile" || name.startsWith("dockerfile.")) return "dockerfile";
  if (!name.includes(".")) return name === "makefile" ? "makefile" : "";
  const extension = name.slice(name.lastIndexOf(".") + 1);
  const language = EXTENSION_LANGUAGES[extension] ?? extension;
  return hljs.getLanguage(language) ? language : "";
}

/** 返回转义过的 HTML,可以直接当 innerHTML。没有语言或高亮出错时只做转义 */
export function highlight(code: string, language: string): string {
  if (!language || code.length > HIGHLIGHT_MAX_CHARS) return escapeHtml(code);
  try {
    return hljs.highlight(code, { language, ignoreIllegals: true }).value;
  } catch {
    return escapeHtml(code);
  }
}

/** 整段高亮后再按行切开:逐行单独高亮的话,多行字符串和块注释会丢颜色 */
export function highlightLines(code: string, language: string): string[] {
  const lines: string[] = [];
  const open: string[] = [];
  let current = "";
  for (const token of highlight(code, language).split(/(<span[^>]*>|<\/span>|\n)/)) {
    if (token === "\n") {
      // 跨行的 span 在行尾闭合、下一行开头重开
      lines.push(current + "</span>".repeat(open.length));
      current = open.join("");
      continue;
    }
    if (token.startsWith("<span")) open.push(token);
    else if (token === "</span>") open.pop();
    current += token;
  }
  lines.push(current + "</span>".repeat(open.length));
  return lines;
}

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

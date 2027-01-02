/** 输入框的 `@路径`:识别光标处正在打的引用、排候选、写回输入框、给历史消息标出引用。
 *
 *  字符集和边界规则要和后端一致(见 graphcode/common/mentions.py),否则界面认为引用了、
 *  模型却没拿到内容。
 */

import { scorePath } from "./fileMatch";

export const MENTION_MENU_LIMIT = 50;

const PATH_CHARS = String.raw`[^\s@"，。；：！？、（）【】「」『』《》]`;
const BOUNDARY = String.raw`(?<![A-Za-z0-9_.@-])`;

export type MentionToken = { start: number; query: string };

/** 光标停在一个 `@xxx` 末尾时返回它;否则 null */
export function mentionAt(input: string, caret: number): MentionToken | null {
  // 光标在路径中间时不弹;后面紧跟中文是常事(中文习惯不打空格),照弹
  if (caret < input.length && /[A-Za-z0-9_./-]/.test(input[caret])) return null;
  const match = new RegExp(`${BOUNDARY}@(${PATH_CHARS}*)$`).exec(input.slice(0, caret));
  return match ? { start: match.index, query: match[1] } : null;
}

/** 把光标处的 `@xxx` 换成选中的路径,返回新文本和光标位置 */
export function applyMention(
  input: string,
  token: MentionToken,
  caret: number,
  path: string,
): { value: string; caret: number } {
  // 菜单来自工作区。显式加 ./,避免名为 ~ 的目录被后端展开成主目录。
  if (path.startsWith("~")) path = "./" + path;
  const needsQuote = !new RegExp(`^${PATH_CHARS}+$`).test(path);
  const mention = needsQuote ? `@"${path}"` : `@${path}`;
  const rest = input.slice(caret);
  const value = input.slice(0, token.start) + mention + (/^\s/.test(rest) ? "" : " ") + rest;
  return { value, caret: token.start + mention.length + 1 };
}

/** 文件清单补上各级目录(以 `/` 结尾),目录也能引用 */
export function withDirectories(files: string[]): string[] {
  const dirs = new Set<string>();
  for (const path of files) {
    for (let i = path.indexOf("/"); i >= 0; i = path.indexOf("/", i + 1)) {
      dirs.add(path.slice(0, i + 1));
    }
  }
  return [...dirs, ...files];
}

const depth = (path: string) => path.replace(/\/$/, "").split("/").length;

export function rankPaths(paths: string[], query: string): string[] {
  const needle = query.toLowerCase();
  if (!needle) {
    // 刚敲下 `@`:先列顶层,目录在前
    const key = (path: string) => `${depth(path)}${path.endsWith("/") ? 0 : 1}`;
    return [...paths]
      .sort((a, b) => key(a).localeCompare(key(b)) || a.localeCompare(b))
      .slice(0, MENTION_MENU_LIMIT);
  }
  return paths
    .map((path) => [path, scorePath(path, needle)] as const)
    .filter(([, score]) => score >= 0)
    .sort((a, b) => a[1] - b[1] || a[0].localeCompare(b[0]))
    .slice(0, MENTION_MENU_LIMIT)
    .map(([path]) => path);
}

export type MentionPart = string | { mention: string };

/** 工作区里确有的引用切出来单独渲染;中文紧跟在路径后面时只切路径那段 */
export function splitMentions(text: string, known: Set<string>): MentionPart[] {
  const parts: MentionPart[] = [];
  const exists = (path: string) => {
    if (path.startsWith("~")) return false;
    const local = path.replace(/^\.\//, "");
    return known.has(local) || known.has(`${local}/`);
  };
  let last = 0;
  for (const match of text.matchAll(new RegExp(`${BOUNDARY}@(?:"([^"\\n]+)"|(${PATH_CHARS}+))`, "g"))) {
    const [whole, quoted, bare] = match;
    let length = 0;
    if (quoted) {
      if (exists(quoted)) length = whole.length;
    } else {
      const start = Math.max(bare.lastIndexOf("/"), bare.lastIndexOf("\\")) + 1;
      for (let end = bare.length; end > 0 && !length; end -= 1) {
        if (end < bare.length && end <= start) break;
        if (end < bare.length && bare.charCodeAt(end) < 128) continue;
        const head = bare.slice(0, end);
        const stripped = head.replace(/[.,;:!?)\]}>'`]+$/, "");
        const found = exists(head) ? head : exists(stripped) ? stripped : "";
        if (found) length = found.length + 1;
      }
    }
    if (!length) continue;
    if (match.index > last) parts.push(text.slice(last, match.index));
    parts.push({ mention: text.slice(match.index, match.index + length) });
    last = match.index + length;
  }
  if (last < text.length) parts.push(text.slice(last));
  return parts;
}

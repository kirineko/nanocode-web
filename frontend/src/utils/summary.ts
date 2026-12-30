/** 把摘要文本(模型写的 Markdown 子集)解析成块,给 SummaryPanel 排版用。
 *
 *  摘要里真正会出现的写法只有这几种(`agent/compact.py` 的 SUMMARY_PROMPT 要求的分节):
 *    - `## SESSION INTENT` / `### ...` 标题
 *    - `- ` / `* ` / `+ ` 无序列表
 *    - `1. ` / `1) ` 有序列表
 *    - 普通段落
 *    - 行内的 `代码` 与 **粗体**
 *  不引第三方 markdown 库:整个前端只为了一个面板加个解析器不划算,而且这里要的是
 *  「能读」而不是「完整支持 Markdown」—— 解析不出来的一律当普通文字显示(绝不丢内容)。
 */

export type SummaryInline =
  | { kind: "text"; text: string }
  | { kind: "code"; text: string }
  /** 粗体里还能再套一层(模型会写 **`cmd`**、**…`DEEPSEEK_API_KEY`**),所以是递归的 */
  | { kind: "bold"; parts: SummaryInline[] };

export type SummaryItem = {
  /** 有序列表的序号原文(如 "1");无序列表为空串 */
  marker: string;
  inlines: SummaryInline[];
};

export type SummaryBlock =
  | { kind: "heading"; level: 2 | 3; inlines: SummaryInline[] }
  | { kind: "list"; ordered: boolean; items: SummaryItem[] }
  | { kind: "paragraph"; inlines: SummaryInline[] };

/** 行内语法:反引号代码、双星号粗体(两者都不跨行) */
const INLINE_RE = /(`[^`\n]+`|\*\*[^*\n]+\*\*)/g;
/** 标题:`#` 到 `####`,多于 4 个 `#` 就不算标题了(当普通文字,免得把井号吃掉) */
const HEADING_RE = /^(#{1,4})\s+(.+)$/;
const BULLET_RE = /^[-*+]\s+(.+)$/;
const ORDERED_RE = /^(\d{1,3})[.)]\s+(.+)$/;

/** 解析一行里的行内标记(粗体内部递归再解析一次,这样 **`code`** 里的代码也能认出来) */
export function parseInline(text: string): SummaryInline[] {
  const out: SummaryInline[] = [];
  let last = 0;
  for (const match of text.matchAll(INLINE_RE)) {
    const at = match.index ?? 0;
    if (at > last) out.push({ kind: "text", text: text.slice(last, at) });
    const token = match[0];
    if (token.startsWith("`")) {
      out.push({ kind: "code", text: token.slice(1, -1) });
    } else {
      // 粗体内部不含 `**`(正则里排除了 `*`),所以最多再套一层,不会无限递归
      out.push({ kind: "bold", parts: parseInline(token.slice(2, -2)) });
    }
    last = at + token.length;
  }
  if (last < text.length) out.push({ kind: "text", text: text.slice(last) });
  return out.length > 0 ? out : [{ kind: "text", text }];
}

/** 解析整段摘要文本 */
export function parseSummary(source: string): SummaryBlock[] {
  const blocks: SummaryBlock[] = [];
  let list: { ordered: boolean; raw: { marker: string; text: string }[] } | null = null;
  let para: string[] = [];

  const flushList = () => {
    if (!list) return;
    blocks.push({
      kind: "list",
      ordered: list.ordered,
      items: list.raw.map((item) => ({
        marker: item.marker,
        inlines: parseInline(item.text),
      })),
    });
    list = null;
  };
  const flushPara = () => {
    if (para.length === 0) return;
    blocks.push({ kind: "paragraph", inlines: parseInline(para.join(" ")) });
    para = [];
  };
  const flushAll = () => {
    flushList();
    flushPara();
  };

  for (const raw of source.replace(/\r\n?/g, "\n").split("\n")) {
    const line = raw.trimEnd();
    const trimmed = line.trim();

    // 空行:分隔块
    if (!trimmed) {
      flushAll();
      continue;
    }

    const heading = HEADING_RE.exec(trimmed);
    if (heading) {
      flushAll();
      blocks.push({
        kind: "heading",
        // 摘要的分节是 `##`,再深层级(`###`)统一当小标题
        level: heading[1].length <= 2 ? 2 : 3,
        inlines: parseInline(heading[2]),
      });
      continue;
    }

    const bullet = BULLET_RE.exec(trimmed);
    const ordered = bullet ? null : ORDERED_RE.exec(trimmed);
    if (bullet || ordered) {
      flushPara();
      const isOrdered = Boolean(ordered);
      if (!list || list.ordered !== isOrdered) {
        flushList();
        list = { ordered: isOrdered, raw: [] };
      }
      list.raw.push({
        marker: ordered ? ordered[1] : "",
        text: ordered ? ordered[2] : bullet![1],
      });
      continue;
    }

    // 缩进续行:接在列表项后面(模型换行写长句时会这样)
    if (list && /^\s{2,}/.test(raw)) {
      list.raw[list.raw.length - 1].text += ` ${trimmed}`;
      continue;
    }

    flushList();
    para.push(trimmed);
  }
  flushAll();
  return blocks;
}

/** 摘要的规模:`字符数 / 行数 / 小节数`(面板头部显示,方便判断摘要有多长) */
export function summaryStats(source: string): {
  chars: number;
  lines: number;
  sections: number;
} {
  const lines = source.split("\n").filter((line) => line.trim().length > 0);
  return {
    chars: source.length,
    lines: lines.length,
    sections: lines.filter((line) => /^#{1,6}\s+/.test(line.trim())).length,
  };
}

/** 把 read / grep 的文本结果拆回结构化数据,好按语言上色。
 *
 *  格式由 graphcode/agent/tools/files.py 决定。任何一处对不上(报错信息、中段截断等)
 *  都返回 null,界面退回显示原文,不能为了好看丢内容。 */

export type ReadResult = {
  start: number;
  total: number;
  /** 去掉 `N: ` 前缀后的文件内容 */
  lines: string[];
  /** 单行太长,只给了开头一段 */
  clipped: boolean;
  /** 尾部提示(按输出上限提前收尾等) */
  note: string;
};

export type GrepGroup = {
  path: string;
  hits: { line: number; text: string }[];
};

export type GrepResult = { groups: GrepGroup[]; note: string };

const RANGE_HEADER = /^@@ lines (\d+)-(\d+) of (\d+)(?: \| next offset \d+)? @@$/;
const CLIPPED_HEADER = /^@@ line (\d+) of (\d+) \| truncated mid-line \| \d+ of \d+ chars @@$/;
const NOTE_PREFIX = "... [";

export function parseRead(result: string): ReadResult | null {
  const rows = result.split("\n");
  const range = RANGE_HEADER.exec(rows[0]);
  const clipped = range ? null : CLIPPED_HEADER.exec(rows[0]);
  if (!range && !clipped) return null;
  const start = Number((range ?? clipped!)[1]);
  const count = range ? Number(range[2]) - start + 1 : 1;
  const total = Number(range ? range[3] : clipped![2]);

  const lines: string[] = [];
  for (let i = 0; i < count; i++) {
    const prefix = `${start + i}: `;
    const row = rows[i + 1];
    if (row === undefined || !row.startsWith(prefix)) return null;
    lines.push(row.slice(prefix.length));
  }
  const rest = rows.slice(count + 1).join("\n");
  if (rest !== "" && !rest.startsWith(NOTE_PREFIX)) return null;
  return { start, total, lines, clipped: clipped !== null, note: rest };
}

/** 只认 content 模式的 `path:line: text`;其余模式和报错信息原样显示 */
export function parseGrep(result: string): GrepResult | null {
  const groups: GrepGroup[] = [];
  let note = "";
  for (const row of result.split("\n")) {
    const match = /^(.+?):(\d+): (.*)$/.exec(row);
    if (!match) {
      if (!row.startsWith(NOTE_PREFIX) || groups.length === 0) return null;
      note = row;
      continue;
    }
    const [, path, line, text] = match;
    let group = groups[groups.length - 1];
    if (group?.path !== path) {
      group = { path, hits: [] };
      groups.push(group);
    }
    group.hits.push({ line: Number(line), text });
  }
  return groups.length > 0 ? { groups, note } : null;
}

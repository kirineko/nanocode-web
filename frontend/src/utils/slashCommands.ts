/** 输入框斜杠命令的「识别 + 匹配 + 排序」(纯函数,不碰 React)。
 *
 *  为什么匹配放前端:菜单必须**每敲一个字就变**,一次 `/api/skills` 往返(本机也要几毫秒
 *  到几十毫秒)会让候选先错一下再跳;skill 列表很小(名字 + 描述,十几条几 KB),一次拉
 *  回来在本地筛就行。后端只负责「这个工作区装了什么」(GET /api/skills)和**执行**命令
 *  (把 SKILL.md 正文展开进消息,见 common/skills.py: expand_command)。
 *
 *  匹配规则(为什么这么排):
 *    0 名字完全相同      —— `/pdf` 要能直接回车
 *    1 名字前缀          —— 敲 `/web` 时 `web-research` 排第一
 *    2 连字符分段的前缀  —— `/research` 也能直接命中 `web-research`(分段名才是人记的词)
 *    3 名字里包含
 *    4 名字里按顺序出现  —— `wrs` → `web-research`(记不清全名的兜底)
 *    5 描述里包含        —— 按「它是干嘛的」找:`/翻译` 翻出描述里写了翻译的 skill
 *  同分按名字排(稳定:候选顺序不跳,回车选到的永远是同一个)。
 */

import type { SlashCommand } from "../types";

/** 候选最多给多少条。

 *  原先设成 8「免得列表太长」,但菜单现在自己在滚动区里翻(见 SlashMenu 的 .slash-list),
 *  截断反而变成**偷偷藏掉技能**:本机 14 个 skill 时后 6 个不敲字就永远选不到。所以放宽
 *  到 50 只当兜底(装到 50 个还没有谁需要按名字筛,那才叫意外)。 */
export const SLASH_MENU_LIMIT = 50;

/** 输入框文本 → 正在输入的命令查询串;不是斜杠命令返回 null。
 *
 *  两条硬规则:
 *    - `/` 必须在**消息开头**(`看下 /usr/bin` 不是命令,只是路径);
 *    - 整段里**不能有空白**(`/web-research 帮我…` 已经选完命令在写正文了,别再弹菜单)。
 */
export function commandQuery(input: string): string | null {
  const match = /^\/(\S*)$/.exec(input);
  return match ? match[1] : null;
}

/** 把消息开头的 `/name rest` 拆开(给历史消息渲染 skill 芯片用);不是命令返回 null。 */
export function splitCommand(text: string): { name: string; rest: string } | null {
  const match = /^\s*\/(\S+)(?:\s+([\s\S]*))?$/.exec(text);
  if (!match) return null;
  return { name: match[1], rest: (match[2] ?? "").trim() };
}

/** 查询串归一:不分大小写,`_` 当 `-`(敲 `/web_research` 也该命中 `web-research`) */
function normalize(text: string): string {
  return text.trim().toLowerCase().replace(/_/g, "-");
}

/** `q` 的字符是否在 `text` 里按顺序出现(中间可以隔着别的字符) */
function isSubsequence(q: string, text: string): boolean {
  let i = 0;
  for (const ch of text) {
    if (ch === q[i]) i += 1;
    if (i === q.length) return true;
  }
  return q.length === 0;
}

/** 一条命令对一个查询串的匹配分(越小越靠前);不匹配返回 null */
export function matchScore(command: SlashCommand, rawQuery: string): number | null {
  const query = normalize(rawQuery);
  const name = normalize(command.name);
  if (!query) return 6; // 空查询(刚敲下 `/`):全都列出来,按名字排
  if (name === query) return 0;
  if (name.startsWith(query)) return 1;
  if (name.split("-").some((word) => word.startsWith(query))) return 2;
  if (name.includes(query)) return 3;
  if (isSubsequence(query, name)) return 4;
  // 描述里找:中文没分词,整串子串匹配就够(「翻译」「PDF」这类关键词命中率高)
  if (normalize(command.description).includes(query)) return 5;
  return null;
}

/** 过滤 + 排序 + 截断。返回按下标可直接用的候选列表。 */
export function rankCommands(commands: SlashCommand[], query: string): SlashCommand[] {
  const scored: { command: SlashCommand; score: number }[] = [];
  for (const command of commands) {
    const score = matchScore(command, query);
    if (score !== null) scored.push({ command, score });
  }
  scored.sort((a, b) => a.score - b.score || a.command.name.localeCompare(b.command.name));
  return scored.slice(0, SLASH_MENU_LIMIT).map((item) => item.command);
}

/** 选中某条命令后写回输入框的文本:`/name `(后面留个空格,直接接着写要问的话) */
export function applyCommand(name: string): string {
  return `/${name} `;
}

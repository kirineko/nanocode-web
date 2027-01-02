/** 文件名模糊匹配:⌘P 快速打开和输入框的 `@` 菜单共用。 */

/** 分数越小越靠前;不匹配返回 -1。文件名命中优先于只有目录命中。query 要先转小写 */
export function scorePath(path: string, query: string): number {
  if (!query) return path.length;
  const full = path.toLowerCase();
  const trimmed = full.endsWith("/") ? full.slice(0, -1) : full;
  const name = trimmed.slice(trimmed.lastIndexOf("/") + 1);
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

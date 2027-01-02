/** 输入框的 `@` 文件菜单:拉工作区文件清单、匹配、键盘选、写回输入框。
 *
 *  清单按工作区缓存,切工作区时拉一次(历史消息给 `@路径` 上样式要用),菜单每次弹出时
 *  再刷新一次,刚新建的文件不用刷新页面。匹配在前端,和斜杠菜单同一个取舍。
 */

import { useEffect, useMemo, useState } from "react";
import { fetchCodeFiles } from "../api";
import {
  applyMention,
  type MentionToken,
  mentionAt,
  rankPaths,
  withDirectories,
} from "../utils/mentions";

export type FileMentions = {
  /** 菜单要不要显示 */
  open: boolean;
  query: string;
  items: string[];
  /** 清单还没拉回来 */
  loading: boolean;
  index: number;
  /** 工作区里的文件和目录(目录以 `/` 结尾) */
  known: Set<string>;
  /** 输入框光标变了(引用可以写在消息中间) */
  setCaret: (caret: number) => void;
  move: (delta: number) => void;
  hover: (index: number) => void;
  /** 选中第 i 条,返回写回后光标应该在的位置 */
  choose: (index: number) => number | null;
  /** Esc:这个 `@` 不再弹 */
  dismiss: () => void;
};

const CACHE = new Map<string, string[]>();

export function useFileMentions(
  input: string,
  setInput: (value: string) => void,
  workspace: string,
): FileMentions {
  const [loaded, setLoaded] = useState<{ workspace: string; paths: string[] } | null>(null);
  const [caret, setCaret] = useState(input.length);
  const [index, setIndex] = useState(0);
  const [dismissed, setDismissed] = useState<MentionToken | null>(null);

  const position = Math.min(caret, input.length);
  const token = mentionAt(input, position);
  // 接着往下打仍保持关闭;删短或整段改写算一个新的引用
  const open =
    token !== null &&
    !(dismissed?.start === token.start && token.query.startsWith(dismissed.query));

  const cached = loaded?.workspace === workspace ? loaded.paths : CACHE.get(workspace);

  useEffect(() => {
    let alive = true;
    fetchCodeFiles(workspace, true)
      .then((data) => {
        if (!alive || !data.ok) return;
        let paths = withDirectories(data.files ?? []);
        // 清单没变就沿用旧数组:历史气泡按它上样式,别每次弹菜单都重渲染一遍
        const previous = CACHE.get(workspace);
        if (previous?.length === paths.length && previous.every((p, i) => p === paths[i])) {
          paths = previous;
        }
        CACHE.set(workspace, paths);
        setLoaded((current) => (current?.paths === paths ? current : { workspace, paths }));
      })
      .catch(() => {}); // 拿不到清单就手打路径,后端照样认
    return () => {
      alive = false;
    };
  }, [workspace, open]);

  const query = token?.query ?? "";
  const items = useMemo(() => rankPaths(cached ?? [], query), [cached, query]);
  const known = useMemo(() => new Set(cached ?? []), [cached]);

  useEffect(() => setIndex(0), [query]);
  useEffect(() => {
    if (token === null) setDismissed(null);
  }, [token === null]);

  const active = items.length ? Math.min(index, items.length - 1) : 0;

  return {
    open,
    query,
    items,
    loading: !cached,
    index: active,
    known,
    setCaret,
    move: (delta) => {
      if (items.length) setIndex((active + delta + items.length) % items.length);
    },
    hover: setIndex,
    choose: (i) => {
      const path = items[i];
      if (!path || !token) return null;
      const next = applyMention(input, token, position, path);
      setInput(next.value);
      setCaret(next.caret);
      return next.caret;
    },
    dismiss: () => setDismissed(token),
  };
}

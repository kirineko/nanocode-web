import type { SessionMeta } from "../types";

/** 一个工作区分组(侧栏按工作区归拢会话) */
export type WorkspaceGroup = {
  /** 绝对路径(空串代表默认工作区) */
  path: string;
  /** 短名字(路径最后一段;重名时往前多带几段) */
  label: string;
  sessions: SessionMeta[];
};

/** 工作区的短名字:取路径最后一段(完整路径放在 title 里) */
export function workspaceLabel(path: string): string {
  const parts = path.split("/").filter(Boolean);
  return parts.length ? parts[parts.length - 1] : path || "默认工作区";
}

/** 重名目录往前多带几级,直到分得开(两个项目都叫 frontend 很常见) */
function uniqueLabels(paths: string[]): Map<string, string> {
  const split = paths.map((path) => path.split("/").filter(Boolean));
  return new Map(
    paths.map((path, i) => {
      const parts = split[i];
      const tail = (list: string[], depth: number) => list.slice(-depth).join("/");
      let depth = 1;
      while (
        depth < parts.length &&
        split.some((other, j) => j !== i && tail(other, depth) === tail(parts, depth))
      ) {
        depth += 1;
      }
      return [path, parts.length ? tail(parts, depth) : workspaceLabel(path)];
    }),
  );
}

/** 最近用过的工作区,按最近活动排(给工作区选择器一键直达) */
export function recentWorkspaces(sessions: SessionMeta[], limit = 5): string[] {
  const paths = sessions.map((s) => s.workspace).filter(Boolean);
  return [...new Set(paths)].slice(0, limit);
}

/** 把会话按工作区归拢,组间按最近活动时间排。
 *
 *  当前工作区不置顶:置顶的话点开别组的会话,整组跳到列表顶上而滚动位置不动,
 *  刚点的那一项就滚出视野了。只有还没有会话的空组排在最前(刚选的新工作区要看得见)。
 */
export function groupByWorkspace(
  sessions: SessionMeta[],
  current: string,
  defaultPath: string,
): WorkspaceGroup[] {
  const groups = new Map<string, SessionMeta[]>();
  for (const session of sessions) {
    const key = session.workspace || defaultPath || "";
    const list = groups.get(key);
    if (list) list.push(session);
    else groups.set(key, [session]);
  }
  // 当前工作区即使还没有会话也列出来,方便在这里开第一个会话
  if (current && !groups.has(current)) groups.set(current, []);
  // 后端已按 updated_at 倒序,组内第一条就是该组最新的会话
  const latest = (group: WorkspaceGroup) => group.sessions[0]?.updated_at ?? Number.MAX_SAFE_INTEGER;
  const labels = uniqueLabels([...groups.keys()]);
  return [...groups.entries()]
    .map(([path, items]) => ({
      path,
      label: labels.get(path) ?? workspaceLabel(path),
      sessions: items,
    }))
    .sort((a, b) => latest(b) - latest(a));
}

/** 会话列表里的时间显示:越近越精确,越远越模糊。
 *
 *  刚刚 → N 分钟前 → 今天 HH:mm → 昨天 → MM-DD。
 *  为什么不用「统一显示时刻」:列表里绝大多数会话都是「很久以前」,都显示 HH:mm 反而看不出
 *  哪个是刚聊过的;而今天之内的会话显示「3 分钟前」也比「12:47」更好判断。
 */
export function formatTime(seconds: number): string {
  const date = new Date(seconds * 1000);
  const now = new Date();
  const diffMs = now.getTime() - date.getTime();
  if (diffMs < 60_000) return "刚刚";
  if (diffMs < 3_600_000) return `${Math.floor(diffMs / 60_000)} 分钟前`;
  if (date.toDateString() === now.toDateString()) {
    return date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  }
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  if (date.toDateString() === yesterday.toDateString()) return "昨天";
  return date.toLocaleDateString("zh-CN", { month: "2-digit", day: "2-digit" });
}

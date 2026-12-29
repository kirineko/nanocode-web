import type { SessionMeta } from "../types";

/** 一个工作区分组(侧栏按工作区归拢会话) */
export type WorkspaceGroup = {
  /** 绝对路径(空串代表默认工作区) */
  path: string;
  /** 短名字(路径最后一段) */
  label: string;
  sessions: SessionMeta[];
};

/** 工作区的短名字:取路径最后一段(完整路径放在 title 里) */
export function workspaceLabel(path: string): string {
  const parts = path.split("/").filter(Boolean);
  return parts.length ? parts[parts.length - 1] : path || "默认工作区";
}

/** 把会话按工作区归拢:当前工作区排最前,其余按最近活动时间排 */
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
  return [...groups.entries()]
    .map(([path, items]) => ({
      path,
      label: workspaceLabel(path),
      sessions: items,
    }))
    .sort((a, b) => {
      if (a.path === current) return -1;
      if (b.path === current) return 1;
      // 后端已按 updated_at 倒序,组内第一条就是该组最新的会话
      return (b.sessions[0]?.updated_at ?? 0) - (a.sessions[0]?.updated_at ?? 0);
    });
}

/** 会话列表里的时间显示:今天只显示时分,更早显示月日 */
export function formatTime(seconds: number): string {
  const date = new Date(seconds * 1000);
  const sameDay = date.toDateString() === new Date().toDateString();
  return sameDay
    ? date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleDateString("zh-CN", { month: "2-digit", day: "2-digit" });
}

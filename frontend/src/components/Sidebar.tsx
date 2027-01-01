/** 左侧边栏:工作区入口 + 新会话 + 搜索 + 按工作区归拢的会话列表 + 配置入口。
 *
 *  视觉与交互上的取舍:
 *    - 会话一行一条(状态点 + 标题 + 时间):两行卡片 900px 高的窗口只放得下 13 条;
 *    - 当前会话左侧加一条 2px 竖线(比整块描边更轻,也能在长列表里一眼扫到);
 *    - 「运行中 / 待恢复」用小圆点而不是文字标签:列表要扫得快,文字标签会把行撑乱;
 *    - 打开与删除是两个并排的按钮:整行做成 div 的话键盘到不了;
 *    - 删除按钮只在悬停/键盘聚焦时盖住时间露出来,平时不占宽度。
 */

import { useEffect, useRef, useState } from "react";
import { ConfigToggle } from "./ConfigToggle";
import type { ConfigView, ProviderView, SessionMeta } from "../types";
import type { WorkspaceGroup } from "../utils/workspace";
import { formatTime, workspaceLabel } from "../utils/workspace";
import { ChatIcon, FolderIcon } from "./icons";

type Props = {
  groups: WorkspaceGroup[];
  sessionsCount: number;
  currentWorkspace: string;
  sessionId: string;
  /** 有工具调用在等人工审批的会话 id(后台会话卡住时得看得见,不然就一直等下去) */
  pendingApprovals: string[];
  /** 本地有流在跑的桶 key:删除按钮按会话判断,不能拿当前会话的 streaming 一刀切 */
  streamingIds: string[];
  collapsedGroups: Record<string, boolean>;
  onToggleGroup: (path: string) => void;
  onOpenWorkspace: () => void;
  /** 不传工作区 = 沿用当前的 */
  onNewSession: (workspace?: string) => void;
  /** 有一条打了一半还没发出去的新会话草稿 */
  hasDraft: boolean;
  onOpenSession: (id: string) => void;
  onRemoveSession: (id: string) => void;
  config: ConfigView | null;
  /** 当前会话绑定的模型服务(底部「配置」入口的圆点看它,不是全局默认那家) */
  provider: ProviderView | null;
  /** 打开配置弹窗(配置本体在 components/ConfigModal.tsx) */
  onOpenConfig: () => void;
  /** 窄屏抽屉刚打开:把焦点移进来,键盘才能接着往下走 */
  autoFocus: boolean;
};

export function Sidebar(props: Props) {
  const {
    groups, sessionsCount, currentWorkspace, sessionId, pendingApprovals, streamingIds,
    collapsedGroups, onToggleGroup, onOpenWorkspace, onNewSession, onOpenSession,
    onRemoveSession, config, provider, onOpenConfig, hasDraft, autoFocus,
  } = props;
  const [query, setQuery] = useState("");
  const asideRef = useRef<HTMLElement>(null);

  useEffect(() => {
    if (autoFocus) asideRef.current?.focus();
  }, [autoFocus]);

  const needle = query.trim().toLowerCase();
  const shown = needle
    ? groups
        .map((group) => ({
          ...group,
          sessions: group.sessions.filter((s) =>
            (s.title || "新会话").toLowerCase().includes(needle),
          ),
        }))
        .filter((group) => group.sessions.length > 0)
    : groups;
  const currentLabel =
    groups.find((group) => group.path === currentWorkspace)?.label ??
    workspaceLabel(currentWorkspace);

  return (
    <aside className="sidebar" id="sidebar" ref={asideRef} tabIndex={-1} aria-label="会话列表">
      {/* 工作区 + 新会话:当前工作区常驻,完整路径只在悬停时提示 */}
      <div className="sidebar-head">
        <button
          className="workspace-pick"
          onClick={onOpenWorkspace}
          title={`工作区: ${currentWorkspace}\n点击切换工作区`}
        >
          <span className="workspace-pick-icon"><FolderIcon size={15} /></span>
          <span className="workspace-pick-text">
            <span className="workspace-pick-caption">工作区</span>
            <span className="workspace-pick-name">
              {currentWorkspace ? currentLabel : "默认工作区"}
            </span>
          </span>
          <span className="workspace-pick-arrow">▾</span>
        </button>
        <button
          className="new-chat-btn"
          onClick={() => onNewSession()}
          title="在当前工作区里新建会话"
        >
          <span className="new-chat-plus">＋</span>
          <span>新会话</span>
          {hasDraft && <span className="draft-badge">草稿</span>}
        </button>
        {sessionsCount > 0 && (
          <input
            className="session-search"
            type="search"
            placeholder="搜索会话标题"
            aria-label="搜索会话标题"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape" && query) {
                // 这一下只清搜索词,别顺手把窄屏抽屉也关了
                e.stopPropagation();
                setQuery("");
              }
            }}
          />
        )}
      </div>

      <div className="session-list">
        {sessionsCount === 0 && (
          <div className="session-empty">
            <span className="session-empty-mark"><ChatIcon size={20} /></span>
            <span>还没有会话</span>
            <span className="session-empty-hint">在上面点「新会话」开始</span>
          </div>
        )}
        {needle && shown.length === 0 && (
          <div className="session-empty">
            <span>没有匹配的会话</span>
          </div>
        )}
        {shown.map((group) => (
          <SessionGroup
            key={group.path}
            group={group}
            isCurrent={group.path === currentWorkspace}
            // 搜索时一律展开,否则命中的会话藏在收起的分组里
            collapsed={!needle && Boolean(collapsedGroups[group.path])}
            sessionId={sessionId}
            streamingIds={streamingIds}
            pendingApprovals={pendingApprovals}
            onToggle={() => {
              if (!needle) onToggleGroup(group.path);
            }}
            onNew={() => onNewSession(group.path)}
            onOpen={onOpenSession}
            onRemove={onRemoveSession}
          />
        ))}
      </div>

      <ConfigToggle config={config} provider={provider} onOpen={onOpenConfig} />
    </aside>
  );
}

type GroupProps = {
  group: WorkspaceGroup;
  isCurrent: boolean;
  collapsed: boolean;
  sessionId: string;
  streamingIds: string[];
  pendingApprovals: string[];
  onToggle: () => void;
  onNew: () => void;
  onOpen: (id: string) => void;
  onRemove: (id: string) => void;
};

/** 一个工作区分组:标题行(收起 / 在此新建) + 组内的会话列表 */
function SessionGroup(props: GroupProps) {
  const { group, isCurrent, collapsed, sessionId, streamingIds, pendingApprovals } = props;
  return (
    <section className={`workspace-group ${isCurrent ? "current" : ""}`}>
      <div className="workspace-group-bar">
        <button
          className="workspace-group-head"
          onClick={props.onToggle}
          aria-expanded={!collapsed}
          title={`${group.path}\n点击${collapsed ? "展开" : "收起"}`}
        >
          <span className="group-chevron" aria-hidden="true">{collapsed ? "▸" : "▾"}</span>
          <span className="group-name">{group.label}</span>
          <span className="group-count">{group.sessions.length}</span>
        </button>
        <button
          className="group-new"
          onClick={props.onNew}
          title={`在这个工作区新建会话\n${group.path}`}
          aria-label={`在 ${group.label} 新建会话`}
        >
          ＋
        </button>
      </div>
      {!collapsed && group.sessions.length === 0 && (
        <div className="group-empty">这个工作区还没有会话</div>
      )}
      {!collapsed &&
        group.sessions.map((s) => (
          <SessionItem
            key={s.session_id}
            session={s}
            active={s.session_id === sessionId}
            streaming={streamingIds.includes(s.session_id)}
            awaiting={pendingApprovals.includes(s.session_id)}
            onOpen={props.onOpen}
            onRemove={props.onRemove}
          />
        ))}
    </section>
  );
}

/** 会话列表里的一项:状态点 + 标题 + 时间,以及删除按钮 */
function SessionItem(props: {
  session: SessionMeta;
  active: boolean;
  streaming: boolean;
  /** 这个会话有工具调用在等人工审批(它可能不是当前会话) */
  awaiting: boolean;
  onOpen: (id: string) => void;
  onRemove: (id: string) => void;
}) {
  const { session, active, streaming, awaiting } = props;
  const title = session.title || "新会话";
  const running = session.status === "running";
  const stopped = session.status === "stopped";
  const hint = awaiting
    ? `${title}\n等待人工审批，点开处理`
    : running
      ? `${title}\n正在运行，点开看实时进度（多个会话可以同时跑）`
      : title;
  return (
    <div className={`session-item ${active ? "active" : ""} ${running ? "running" : ""}`}>
      <button
        className="session-main"
        onClick={() => props.onOpen(session.session_id)}
        title={hint}
        aria-current={active ? "true" : undefined}
      >
        {awaiting ? (
          <span className="session-awaiting">待审批</span>
        ) : running ? (
          <span className="session-dot running" role="img" aria-label="正在运行" />
        ) : stopped ? (
          <span className="session-dot stopped" role="img" aria-label="有挂起任务，可继续运行" />
        ) : null}
        <span className="session-title">{title}</span>
        <span className="session-time">{formatTime(session.updated_at)}</span>
      </button>
      <button
        className="session-del"
        title="删除会话"
        aria-label={`删除会话:${title}`}
        onClick={() => props.onRemove(session.session_id)}
        disabled={streaming}
      >
        ×
      </button>
    </div>
  );
}

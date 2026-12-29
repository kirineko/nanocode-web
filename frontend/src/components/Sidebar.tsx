/** 左侧边栏:工作区入口 + 新会话 + 按工作区归拢的会话列表 + 配置面板。 */

import { ConfigPanel } from "./ConfigPanel";
import type { ConfigView, SessionMeta } from "../types";
import type { WorkspaceGroup } from "../utils/workspace";
import { formatTime, workspaceLabel } from "../utils/workspace";

type Props = {
  groups: WorkspaceGroup[];
  sessionsCount: number;
  currentWorkspace: string;
  sessionId: string;
  streaming: boolean;
  remoteRunning: boolean;
  collapsedGroups: Record<string, boolean>;
  onToggleGroup: (path: string) => void;
  onOpenWorkspace: () => void;
  onNewSession: () => void;
  onOpenSession: (id: string) => void;
  onRemoveSession: (id: string) => void;
  config: ConfigView | null;
  showConfig: boolean;
  onToggleConfig: () => void;
  onConfigChange: (config: ConfigView) => void;
};

export function Sidebar(props: Props) {
  const {
    groups, sessionsCount, currentWorkspace, sessionId, streaming, remoteRunning,
    collapsedGroups, onToggleGroup, onOpenWorkspace, onNewSession,
    onOpenSession, onRemoveSession, config, showConfig, onToggleConfig, onConfigChange,
  } = props;
  const busy = streaming || remoteRunning;

  return (
    <aside className="sidebar">
      {/* 工作区 + 新会话:当前工作区常驻,完整路径只在悬停时提示 */}
      <div className="workspace-block">
        <button
          className="workspace-pick"
          onClick={onOpenWorkspace}
          disabled={busy}
          title={`工作区: ${currentWorkspace}\n点击切换工作区`}
        >
          <span className="workspace-pick-icon">📁</span>
          <span className="workspace-pick-name">
            {currentWorkspace ? workspaceLabel(currentWorkspace) : "默认工作区"}
          </span>
          <span className="workspace-pick-arrow">▾</span>
        </button>
        <button
          className="new-chat-btn"
          onClick={onNewSession}
          title="在当前工作区里新建会话"
        >
          <span className="new-chat-plus">＋</span> 新会话
        </button>
      </div>

      <div className="session-list">
        {sessionsCount === 0 && <div className="session-empty">暂无历史会话</div>}
        {groups.map((group) => (
          <SessionGroup
            key={group.path}
            group={group}
            isCurrent={group.path === currentWorkspace}
            collapsed={Boolean(collapsedGroups[group.path])}
            sessionId={sessionId}
            streaming={streaming}
            onToggle={() => onToggleGroup(group.path)}
            onOpen={onOpenSession}
            onRemove={onRemoveSession}
          />
        ))}
      </div>

      <ConfigPanel
        config={config}
        open={showConfig}
        onToggle={onToggleConfig}
        onChange={onConfigChange}
      />
    </aside>
  );
}

type GroupProps = {
  group: WorkspaceGroup;
  isCurrent: boolean;
  collapsed: boolean;
  sessionId: string;
  streaming: boolean;
  onToggle: () => void;
  onOpen: (id: string) => void;
  onRemove: (id: string) => void;
};

/** 一个工作区分组:标题行 + 组内的会话列表 */
function SessionGroup(props: GroupProps) {
  const { group, isCurrent, collapsed, sessionId, streaming } = props;
  return (
    <div className={`workspace-group ${isCurrent ? "current" : ""}`}>
      <button
        className="workspace-group-head"
        onClick={props.onToggle}
        title={`${group.path}\n点击${collapsed ? "展开" : "收起"}`}
      >
        <span className="group-chevron">{collapsed ? "▸" : "▾"}</span>
        <span className="group-name">{group.label}</span>
        <span className="group-count">{group.sessions.length}</span>
      </button>
      {!collapsed && group.sessions.length === 0 && (
        <div className="group-empty">这个工作区还没有会话</div>
      )}
      {!collapsed &&
        group.sessions.map((s) => (
          <SessionItem
            key={s.session_id}
            session={s}
            active={s.session_id === sessionId}
            streaming={streaming}
            onOpen={props.onOpen}
            onRemove={props.onRemove}
          />
        ))}
    </div>
  );
}

/** 会话列表里的一项:标题 + 时间/状态标签 + 删除按钮 */
function SessionItem(props: {
  session: SessionMeta;
  active: boolean;
  streaming: boolean;
  onOpen: (id: string) => void;
  onRemove: (id: string) => void;
}) {
  const { session, active, streaming } = props;
  return (
    <div
      className={`session-item ${active ? "active" : ""}`}
      onClick={() => props.onOpen(session.session_id)}
    >
      <div className="session-title">{session.title || "新会话"}</div>
      <div className="session-meta">
        <span>{formatTime(session.updated_at)}</span>
        {session.status === "running" && <span className="tag running">运行中</span>}
        {session.status === "stopped" && <span className="tag">待恢复</span>}
        <button
          className="session-del"
          title="删除会话"
          onClick={(e) => {
            e.stopPropagation();
            props.onRemove(session.session_id);
          }}
          disabled={streaming}
        >
          ×
        </button>
      </div>
    </div>
  );
}

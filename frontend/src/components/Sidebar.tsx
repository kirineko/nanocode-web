/** 左侧边栏:工作区入口 + 新会话 + 按工作区归拢的会话列表 + 配置面板。
 *
 *  三层结构(从上到下):顶栏操作区(工作区 + 新会话)、可滚动的会话列表、底部配置。
 *  视觉上的取舍:
 *    - 会话卡片只有两行:标题 + (时间 · 状态点);点/时间都是 11px 灰字,不抢标题;
 *    - 当前会话左侧加一条 2px 竖线(比整块描边更轻,也能在长列表里一眼扫到);
 *    - 「运行中 / 待恢复」用小圆点而不是文字标签:列表要扫得快,文字标签会把行撑乱;
 *    - 长标题在悬停时有 title 提示(列表宽度只有 260px,截断是必然的);
 *    - 删除按钮只在悬停/选中/键盘聚焦时出现,平时不占视觉。
 */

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
  /** 有工具调用在等人工审批的会话 id(后台会话卡住时得看得见,不然就一直等下去) */
  pendingApprovals: string[];
  /** 本地有流在跑的桶 key:删除按钮按会话判断,不能拿当前会话的 streaming 一刀切 */
  streamingIds: string[];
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
  /** AI 辅助功能开关(配置面板里的两个勾选框) */
  suggestEnabled: boolean;
  onToggleSuggest: (value: boolean) => void;
  autoTitleEnabled: boolean;
  onToggleAutoTitle: (value: boolean) => void;
};

export function Sidebar(props: Props) {
  const {
    groups, sessionsCount, currentWorkspace, sessionId, streaming, remoteRunning,
    pendingApprovals, streamingIds, collapsedGroups, onToggleGroup, onOpenWorkspace,
    onNewSession, onOpenSession, onRemoveSession, config, showConfig, onToggleConfig,
    onConfigChange, suggestEnabled, onToggleSuggest, autoTitleEnabled, onToggleAutoTitle,
  } = props;
  const busy = streaming || remoteRunning;

  return (
    <aside className="sidebar">
      {/* 工作区 + 新会话:当前工作区常驻,完整路径只在悬停时提示 */}
      <div className="sidebar-head">
        <button
          className="workspace-pick"
          onClick={onOpenWorkspace}
          disabled={busy}
          title={`工作区: ${currentWorkspace}\n点击切换工作区`}
        >
          <span className="workspace-pick-icon">📁</span>
          <span className="workspace-pick-text">
            <span className="workspace-pick-caption">工作区</span>
            <span className="workspace-pick-name">
              {currentWorkspace ? workspaceLabel(currentWorkspace) : "默认工作区"}
            </span>
          </span>
          <span className="workspace-pick-arrow">▾</span>
        </button>
        <button
          className="new-chat-btn"
          onClick={onNewSession}
          title="在当前工作区里新建会话"
        >
          <span className="new-chat-plus">＋</span>
          <span>新会话</span>
        </button>
      </div>

      <div className="session-list">
        {sessionsCount === 0 && (
          <div className="session-empty">
            <span className="session-empty-mark">🗒</span>
            <span>还没有会话</span>
            <span className="session-empty-hint">在上面点「新会话」开始</span>
          </div>
        )}
        {groups.map((group) => (
          <SessionGroup
            key={group.path}
            group={group}
            isCurrent={group.path === currentWorkspace}
            collapsed={Boolean(collapsedGroups[group.path])}
            sessionId={sessionId}
            streamingIds={streamingIds}
            pendingApprovals={pendingApprovals}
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
        suggestEnabled={suggestEnabled}
        onToggleSuggest={onToggleSuggest}
        autoTitleEnabled={autoTitleEnabled}
        onToggleAutoTitle={onToggleAutoTitle}
      />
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
  onOpen: (id: string) => void;
  onRemove: (id: string) => void;
};

/** 一个工作区分组:标题行 + 组内的会话列表 */
function SessionGroup(props: GroupProps) {
  const { group, isCurrent, collapsed, sessionId, streamingIds, pendingApprovals } = props;
  return (
    <section className={`workspace-group ${isCurrent ? "current" : ""}`}>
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
            streaming={streamingIds.includes(s.session_id)}
            awaiting={pendingApprovals.includes(s.session_id)}
            onOpen={props.onOpen}
            onRemove={props.onRemove}
          />
        ))}
    </section>
  );
}

/** 会话列表里的一项:标题 + 时间/状态点 + 删除按钮 */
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
    <div
      className={`session-item ${active ? "active" : ""} ${running ? "running" : ""}`}
      onClick={() => props.onOpen(session.session_id)}
      title={hint}
      aria-current={active ? "true" : undefined}
    >
      <div className="session-row">
        <span className="session-title">{title}</span>
        <button
          className="session-del"
          title="删除会话"
          aria-label={`删除会话:${title}`}
          onClick={(e) => {
            e.stopPropagation();
            props.onRemove(session.session_id);
          }}
          disabled={streaming}
        >
          ×
        </button>
      </div>
      <div className="session-meta">
        {awaiting ? (
          <span className="session-awaiting">待审批</span>
        ) : (
          <>
            {running && <span className="session-dot running" title="正在运行" />}
            {stopped && (
              <span className="session-dot stopped" title="有挂起任务，可继续运行" />
            )}
          </>
        )}
        <span className="session-time">{formatTime(session.updated_at)}</span>
      </div>
    </div>
  );
}

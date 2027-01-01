/** 顶栏:只放「看一眼就知道状态」的东西 ——
 *  品牌、缺 Key 提示、上下文占用条(含缓存灯)、服务抽屉、界面模式。
 *  会话级设置(人工审批 / 思考强度 / 压缩 / 摘要)在输入区工具条 SessionTools 里。 */

import { ContextBar } from "./ContextBar";
import { PROCESS_LABEL_DONE } from "../constants";
import type { ContextUsage, SessionUsage } from "../types";
import { CodeIcon, ServerIcon } from "./icons";

type Props = {
  sidebarOpen: boolean;
  onToggleSidebar: () => void;
  /** 侧栏里有要处理的事(别的会话在等审批):收起时在开关上点一个圆点 */
  sidebarAlert: boolean;
  /** 这个会话要用的那家模型服务的 key 是否缺:缺就弹红色提示(点它开配置弹窗) */
  missingKey: boolean;
  /** 这个会话用的那家名字(提示里写清是哪家) */
  providerLabel: string;
  onOpenConfig: () => void;
  jobCounts: { total: number; running: number };
  onToggleJobs: () => void;
  codeOpen: boolean;
  onToggleCode: () => void;
  sessionId: string;
  context: ContextUsage | null;
  /** 本会话累计用量(缓存命中率):整个会话的聚合,不是最近一次请求 */
  usage: SessionUsage | null;
  /** 界面模式:true = 精简(默认,只显示问答,中间过程折叠) */
  compactMode: boolean;
  onToggleCompactMode: () => void;
};

export function HeaderBar(props: Props) {
  const { jobCounts } = props;
  return (
    <header className="header">
      <div className="header-title">
        <button
          className="sidebar-toggle"
          onClick={props.onToggleSidebar}
          aria-expanded={props.sidebarOpen}
          aria-controls="sidebar"
          aria-label={props.sidebarOpen ? "收起侧栏" : "展开侧栏"}
          title={props.sidebarOpen ? "收起侧栏" : "展开侧栏"}
        >
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" aria-hidden="true">
            <rect x="2" y="2.5" width="12" height="11" rx="2" />
            <path d="M6.5 2.5v11" />
          </svg>
          {!props.sidebarOpen && props.sidebarAlert && (
            <span className="sidebar-toggle-dot" role="img" aria-label="有会话等待审批" />
          )}
        </button>
        <span className="brand">
          <Logo size={22} />
          <span className="brand-name">graphcode</span>
        </span>
        {props.missingKey && (
          <button
            className="key-missing"
            onClick={props.onOpenConfig}
            title={`这个会话用的是「${props.providerLabel}」,还没配 API Key —— 点这里去填,或设置对应环境变量`}
          >
            ⚠ 缺少 API Key
          </button>
        )}
      </div>
      <div className="header-right">
        {props.sessionId && <ContextBar context={props.context} usage={props.usage} />}
        <button
          className={`jobs-btn ${jobCounts.running > 0 ? "active" : ""}`}
          onClick={props.onToggleJobs}
          title="后台服务:查看/停止/重启 Agent 启动的常驻进程"
        >
          <ServerIcon size={13} />
          服务
          {jobCounts.total > 0 && (
            <span className="jobs-badge">
              {jobCounts.running > 0
                ? `${jobCounts.running}/${jobCounts.total}`
                : jobCounts.total}
            </span>
          )}
        </button>
        <button
          className={`code-btn ${props.codeOpen ? "on" : ""}`}
          onClick={props.onToggleCode}
          aria-pressed={props.codeOpen}
          title="代码查看器:浏览工作区文件,Python 支持跳转与引用"
        >
          <CodeIcon size={13} />
          代码
        </button>
        <UiModeToggle compact={props.compactMode} onToggle={props.onToggleCompactMode} />
      </div>
    </header>
  );
}

/** 界面模式:精简(默认,只显示用户提问与最终答案,中间过程折叠)/ 详细(全部展开) */
function UiModeToggle({ compact, onToggle }: { compact: boolean; onToggle: () => void }) {
  return (
    <button
      className={`ui-mode-toggle ${compact ? "on" : ""}`}
      onClick={onToggle}
      aria-pressed={compact}
      title={
        compact
          ? `精简模式:只显示问题与最终答案,其余收进「${PROCESS_LABEL_DONE}」(点击切换到详细模式)`
          : "详细模式:显示全部思考过程与工具调用(点击切换到精简模式)"
      }
    >
      {compact ? "精简" : "详细"}
    </button>
  );
}

/**
 * 品牌标识:一个圆角方块里的三节点循环图(两条实线 + 一条虚线),
 * 对应项目本身的 LangGraph 结构 llm_call ⇄ tool_node。
 * 与 frontend/public/favicon.svg 是同一套图形,只是尺寸可调。
 */
function Logo({ size = 22 }: { size?: number }) {
  return (
    <svg
      className="brand-logo"
      width={size}
      height={size}
      viewBox="0 0 32 32"
      role="img"
      aria-label="graphcode"
    >
      <defs>
        <linearGradient
          id="gc-logo"
          x1="4"
          y1="2"
          x2="28"
          y2="30"
          gradientUnits="userSpaceOnUse"
        >
          <stop stopColor="#5b9bff" />
          <stop offset="0.55" stopColor="#2563eb" />
          <stop offset="1" stopColor="#16297a" />
        </linearGradient>
      </defs>
      <rect width="32" height="32" rx="9" fill="url(#gc-logo)" />
      <g fill="none" stroke="#ffffff" strokeWidth="2" strokeLinecap="round" opacity="0.72">
        <path d="M17.4 10.6 L10.6 20.2" />
        <path d="M11.9 21.4 L21.6 21.1" />
        <path d="M23.2 19.9 L19.4 12.4" strokeDasharray="2.4 2.6" />
      </g>
      <circle cx="17.6" cy="9.2" r="3.4" fill="#ffffff" />
      <circle cx="9.6" cy="22.2" r="2.7" fill="#ffffff" />
      <circle cx="23.6" cy="21.4" r="2.7" fill="#ffffff" />
    </svg>
  );
}

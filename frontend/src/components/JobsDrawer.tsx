/** 右侧抽屉:管理后台任务(服务) —— 列表轮询、日志轮询、停止/重启/移除。 */

import { useCallback, useEffect, useRef, useState } from "react";
import { fetchJobLogs, fetchJobs, removeJob, restartJob, startJob, stopJob } from "../api";
import type { JobInfo } from "../types";
import { ServerIcon } from "./icons";

const STATUS_LABEL: Record<JobInfo["status"], string> = {
  running: "运行中",
  exited: "已退出",
  stopped: "已停止",
};

type Props = {
  open: boolean;
  sessionId: string;
  /** 抽屉开关变化时通知外层(用于角标计数) */
  onCounts: (counts: { total: number; running: number }) => void;
  onClose: () => void;
};

/** 右侧抽屉:管理后台任务(服务) —— 列表 / 日志 / 停止 / 重启 / 移除 */
export function JobsDrawer({ open, sessionId, onCounts, onClose }: Props) {
  const jobs = useJobs(open, sessionId, onCounts);
  const [cmd, setCmd] = useState("");
  const logRef = useRef<HTMLPreElement>(null);
  const drawerRef = useRef<HTMLElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  // 打开时焦点移进抽屉,Esc 关闭,关掉后还给顶栏的「服务」按钮
  useEffect(() => {
    if (!open) return;
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      // 上面盖着弹窗时 Esc 归弹窗
      if (e.key === "Escape" && !e.isComposing && !e.defaultPrevented) onCloseRef.current();
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      const active = document.activeElement;
      if (!active || active === document.body || drawerRef.current?.contains(active)) {
        document.querySelector<HTMLButtonElement>(".jobs-btn")?.focus();
      }
    };
  }, [open]);

  // 新日志到来时滚动到底部(用户翻上去看旧日志时不强拉)
  useEffect(() => {
    const el = logRef.current;
    if (!el) return;
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
    if (nearBottom) el.scrollTop = el.scrollHeight;
  }, [jobs.logs, jobs.expanded]);

  const submit = async () => {
    const text = cmd.trim();
    if (!text || jobs.busy) return;
    setCmd("");
    const ok = await jobs.start(text);
    if (!ok) setCmd(text); // 启动失败:把命令还给用户改
  };

  return (
    <>
      <div
        className={`drawer-backdrop ${open ? "open" : ""}`}
        onClick={onClose}
        aria-hidden={!open}
      />
      <aside
        ref={drawerRef}
        className={`drawer ${open ? "open" : ""}`}
        aria-label="后台服务"
        inert={!open}
      >
        <div className="drawer-head">
          <span className="drawer-title"><ServerIcon /> 后台服务</span>
          <button ref={closeRef} className="drawer-close" onClick={onClose} title="关闭 (Esc)" aria-label="关闭后台服务">
            ×
          </button>
        </div>

        <div className="drawer-body">
          <div className="job-new">
            <input
              className="job-input"
              value={cmd}
              placeholder="启动命令,例如 npm run dev"
              onChange={(e) => setCmd(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  void submit();
                }
              }}
              disabled={jobs.busy}
            />
            <button
              className="job-btn primary"
              onClick={() => void submit()}
              disabled={jobs.busy || !cmd.trim()}
            >
              启动
            </button>
          </div>
          {jobs.error && <div className="job-error">{jobs.error}</div>}

          {jobs.jobs.length === 0 && (
            <div className="job-empty">
              还没有后台任务。Agent 用 <code>job_start</code> 启动的服务(如 npm run
              dev、uvicorn)会出现在这里,也可以在上面手动启动。
            </div>
          )}

          {jobs.jobs.map((job) => (
            <JobRow
              key={job.id}
              job={job}
              busy={jobs.busy}
              isOpen={jobs.expanded === job.id}
              logs={jobs.logs[job.id]}
              logRef={logRef}
              onToggle={() => jobs.setExpanded(jobs.expanded === job.id ? null : job.id)}
              onStop={() => void jobs.stop(job.id)}
              onRestart={() => void jobs.restart(job.id)}
              onRemove={() => void jobs.remove(job.id)}
            />
          ))}
        </div>
      </aside>
    </>
  );
}

/** 抽屉的数据:列表轮询、展开日志轮询、各类操作 */
function useJobs(
  open: boolean,
  sessionId: string,
  onCounts: (counts: { total: number; running: number }) => void,
) {
  const [jobs, setJobs] = useState<JobInfo[]>([]);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [logs, setLogs] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const onCountsRef = useRef(onCounts);
  onCountsRef.current = onCounts;

  const refresh = useCallback(async () => {
    try {
      const list = await fetchJobs(sessionId);
      setJobs(list);
      onCountsRef.current({
        total: list.length,
        running: list.filter((job) => job.status === "running").length,
      });
    } catch {
      // 网络抖动就下次轮询再说
    }
  }, [sessionId]);

  // 列表轮询:抽屉打开时更勤快(1s),关着时只用来更新角标(4s)
  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), open ? 1000 : 4000);
    return () => window.clearInterval(timer);
  }, [refresh, open]);

  // 展开的 job 的日志:跟着列表轮询一起拉(没有新日志时内容不变,不闪)
  useEffect(() => {
    if (!expanded) return;
    let alive = true;
    const pull = () => {
      fetchJobLogs(expanded, 200)
        .then(({ logs: text }) => {
          if (alive) setLogs((prev) => ({ ...prev, [expanded]: text }));
        })
        .catch(() => {});
    };
    pull();
    const timer = window.setInterval(pull, 1000);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [expanded]);

  /** 执行一个操作(停止/重启/移除)并刷新列表 */
  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
      await refresh();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  /** 手动启动一条命令 */
  const start = async (cmd: string): Promise<boolean> => {
    setBusy(true);
    setError(null);
    try {
      const res = await startJob(sessionId, cmd);
      if (!res.ok) {
        setError(res.error || "启动失败");
        return false;
      }
      await refresh();
      return true;
    } catch (err) {
      setError((err as Error).message);
      return false;
    } finally {
      setBusy(false);
    }
  };

  return {
    jobs,
    expanded,
    setExpanded,
    logs,
    error,
    busy,
    start,
    stop: (id: string) => act(() => stopJob(id)),
    restart: (id: string) => act(() => restartJob(id)),
    remove: (id: string) => act(() => removeJob(id)),
  };
}

/** 运行时长: 42s / 3m20s / 1h05m */
function formatUptime(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m${String(s % 60).padStart(2, "0")}s`;
  return `${Math.floor(s / 3600)}h${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}m`;
}

/** 后台任务卡片:名称/状态/命令/元信息 + 操作按钮 + 展开的日志 */
function JobRow(props: {
  job: JobInfo;
  busy: boolean;
  isOpen: boolean;
  logs?: string;
  logRef: { current: HTMLPreElement | null };
  onToggle: () => void;
  onStop: () => void;
  onRestart: () => void;
  onRemove: () => void;
}) {
  const { job, busy, isOpen } = props;
  return (
    <div className={`job-card ${job.status}`}>
      <div className="job-main">
        <div className="job-line">
          <span className={`job-dot ${job.status}`} />
          <span className="job-name" title={job.name}>
            {job.name}
          </span>
          <span className={`job-status ${job.status}`}>
            {busy ? "…" : STATUS_LABEL[job.status]}
            {job.status !== "running" && job.exit_code !== null ? ` (${job.exit_code})` : ""}
          </span>
        </div>
        <div className="job-cmd" title={`${job.cwd}\n$ ${job.cmd}`}>
          $ {job.cmd}
        </div>
        <JobMeta job={job} />
      </div>
      <div className="job-actions">
        <button className="job-btn" onClick={props.onToggle}>
          {isOpen ? "收起日志" : "日志"}
        </button>
        {job.status === "running" ? (
          <button className="job-btn danger" onClick={props.onStop} disabled={busy}>
            停止
          </button>
        ) : (
          <button className="job-btn" onClick={props.onRestart} disabled={busy}>
            重启
          </button>
        )}
        <button
          className="job-btn"
          onClick={props.onRemove}
          disabled={busy}
          title="停止并从列表中移除"
        >
          移除
        </button>
      </div>
      {isOpen && (
        <pre className="job-logs" ref={props.logRef}>
          {props.logs?.trim() || "(暂无输出)"}
        </pre>
      )}
    </div>
  );
}

/** 任务元信息一行:pid / 运行时长 / 端口 / 重启次数 / 可点链接 */
function JobMeta({ job }: { job: JobInfo }) {
  return (
    <div className="job-meta">
      {job.pid !== null && <span>pid {job.pid}</span>}
      <span>{formatUptime(job.uptime)}</span>
      {job.port !== null && <span>:{job.port}</span>}
      {job.restarts > 0 && <span>已重启 {job.restarts} 次</span>}
      {job.url && (
        <a className="job-link" href={job.url} target="_blank" rel="noreferrer">
          {job.url} ↗
        </a>
      )}
    </div>
  );
}

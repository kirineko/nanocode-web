import { useCallback, useEffect, useRef, useState } from "react";
import {
  fetchJobLogs,
  fetchJobs,
  removeJob,
  restartJob,
  startJob,
  stopJob,
} from "./api";
import type { JobInfo } from "./types";

/** 运行时长: 42s / 3m20s / 1h05m */
function formatUptime(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m${String(s % 60).padStart(2, "0")}s`;
  return `${Math.floor(s / 3600)}h${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}m`;
}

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
  const [jobs, setJobs] = useState<JobInfo[]>([]);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [logs, setLogs] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [cmd, setCmd] = useState("");
  const [busy, setBusy] = useState(false);
  const logRef = useRef<HTMLPreElement>(null);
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

  // 新日志到来时滚动到底部(用户翻上去看旧日志时不强拉)
  useEffect(() => {
    const el = logRef.current;
    if (!el) return;
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
    if (nearBottom) el.scrollTop = el.scrollHeight;
  }, [logs, expanded]);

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

  const submit = async () => {
    const text = cmd.trim();
    if (!text || busy) return;
    setCmd("");
    await act(async () => {
      const res = await startJob(sessionId, text);
      if (!res.ok) {
        setError(res.error || "启动失败");
        setCmd(text);
      }
    });
  };

  return (
    <>
      <div
        className={`drawer-backdrop ${open ? "open" : ""}`}
        onClick={onClose}
        aria-hidden={!open}
      />
      <aside
        className={`drawer ${open ? "open" : ""}`}
        aria-label="后台服务"
        aria-hidden={!open}
      >
        <div className="drawer-head">
          <span className="drawer-title">▶ 后台服务</span>
          <button className="drawer-close" onClick={onClose} title="关闭">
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
              disabled={busy}
            />
            <button
              className="job-btn primary"
              onClick={() => void submit()}
              disabled={busy || !cmd.trim()}
            >
              启动
            </button>
          </div>
          {error && <div className="job-error">{error}</div>}

          {jobs.length === 0 && (
            <div className="job-empty">
              还没有后台任务。Agent 用 <code>job_start</code> 启动的服务(如 npm run
              dev、uvicorn)会出现在这里,也可以在上面手动启动。
            </div>
          )}

          {jobs.map((job) => {
            const isOpen = expanded === job.id;
            return (
              <div key={job.id} className={`job-card ${job.status}`}>
                <div className="job-main">
                  <div className="job-line">
                    <span className={`job-dot ${job.status}`} />
                    <span className="job-name" title={job.name}>
                      {job.name}
                    </span>
                    <span className={`job-status ${job.status}`}>
                      {busy ? "…" : STATUS_LABEL[job.status]}
                      {job.status !== "running" && job.exit_code !== null
                        ? ` (${job.exit_code})`
                        : ""}
                    </span>
                  </div>
                  <div className="job-cmd" title={`${job.cwd}\n$ ${job.cmd}`}>
                    $ {job.cmd}
                  </div>
                  <div className="job-meta">
                    {job.pid !== null && <span>pid {job.pid}</span>}
                    <span>{formatUptime(job.uptime)}</span>
                    {job.port !== null && <span>:{job.port}</span>}
                    {job.restarts > 0 && <span>已重启 {job.restarts} 次</span>}
                    {job.url && (
                      <a
                        className="job-link"
                        href={job.url}
                        target="_blank"
                        rel="noreferrer"
                      >
                        {job.url} ↗
                      </a>
                    )}
                  </div>
                </div>
                <div className="job-actions">
                  <button
                    className="job-btn"
                    onClick={() => setExpanded(isOpen ? null : job.id)}
                  >
                    {isOpen ? "收起日志" : "日志"}
                  </button>
                  {job.status === "running" ? (
                    <button
                      className="job-btn danger"
                      onClick={() => void act(() => stopJob(job.id))}
                      disabled={busy}
                    >
                      停止
                    </button>
                  ) : (
                    <button
                      className="job-btn"
                      onClick={() => void act(() => restartJob(job.id))}
                      disabled={busy}
                    >
                      重启
                    </button>
                  )}
                  <button
                    className="job-btn"
                    onClick={() => void act(() => removeJob(job.id))}
                    disabled={busy}
                    title="停止并从列表中移除"
                  >
                    移除
                  </button>
                </div>
                {isOpen && (
                  <pre className="job-logs" ref={logRef}>
                    {logs[job.id]?.trim() || "(暂无输出)"}
                  </pre>
                )}
              </div>
            );
          })}
        </div>
      </aside>
    </>
  );
}

/** 状态栏里的 Python 环境:显示当前用哪个、为什么,点开可改。
 *  同一个选择用于查看器、lsp_check 和 Agent 的命令。 */

import { useEffect, useRef, useState } from "react";
import { fetchEnvironments, selectEnvironment } from "../../api";
import type { EnvResponse, EnvSource, PyEnvInfo } from "../../api";
import { useDismiss } from "./useDismiss";

const SOURCES: Record<EnvSource, string> = {
  manual: "手动选择",
  config: "项目的 ty 配置指定",
  project: "项目自带的环境",
  "environment.yml": "environment.yml 指定",
  activated: "启动 graphcode 的终端里已激活",
  system: "没找到项目环境,用命令里的默认 Python",
  none: "没找到任何 Python",
};

const GROUPS: [string, (env: PyEnvInfo) => boolean][] = [
  ["工作区内", (env) => env.local],
  ["Conda", (env) => !env.local && env.kind === "conda"],
  ["虚拟环境", (env) => !env.local && env.kind === "venv"],
  ["全局解释器", (env) => !env.local && env.kind === "python"],
];

function shortVersion(version: string): string {
  return version.split(".").slice(0, 2).join(".");
}

type Props = {
  workspace: string;
  /** Agent 正在跑:它可能刚建了环境,结束后重新查 */
  running: boolean;
  /** 生效的环境变了,语义结果要重新取 */
  onChange: () => void;
};

export function EnvPicker({ workspace, running, onChange }: Props) {
  const [data, setData] = useState<EnvResponse | null>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const rootRef = useRef<HTMLSpanElement>(null);
  const activeRef = useRef<string | null>(null);
  const requestRef = useRef(0);
  const changeRef = useRef(onChange);
  changeRef.current = onChange;

  const run = async (request: () => Promise<EnvResponse>) => {
    const ticket = ++requestRef.current;
    setBusy(true);
    try {
      const next = await request();
      // 慢的旧请求不能盖掉后点的选择
      if (ticket !== requestRef.current) return;
      if (!next.ok) {
        setError(next.error ?? "读取环境失败");
        return;
      }
      setError("");
      setData(next);
      const key = next.active ? `${next.active.source}:${next.active.id}` : "";
      if (activeRef.current !== null && activeRef.current !== key) changeRef.current();
      activeRef.current = key;
    } catch (failure) {
      if (ticket === requestRef.current) setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      if (ticket === requestRef.current) setBusy(false);
    }
  };
  const load = (refresh: boolean) => void run(() => fetchEnvironments(workspace, refresh));

  useEffect(() => {
    if (!running) load(false);
  }, [workspace, running]);

  useDismiss(open, () => setOpen(false), rootRef);

  const choose = (id: string) => {
    setOpen(false);
    void run(() => selectEnvironment(workspace, id));
  };
  const toggle = () => {
    if (!open) load(true);
    setOpen(!open);
  };

  const active = data?.active;
  const notice = error || data?.note || data?.warning || "";
  const label = active
    ? `${active.label}${active.version && active.kind !== "python" ? ` (${shortVersion(active.version)})` : ""}`
    : data
      ? "未找到 Python"
      : "查找环境…";

  const row = (key: string, selected: boolean, id: string, env: PyEnvInfo | null, title: string, sub: string) => (
    <button
      type="button"
      key={key}
      role="menuitemradio"
      aria-checked={selected}
      className={`code-env-row ${selected ? "selected" : ""}`}
      onClick={() => choose(id)}
    >
      <span className="code-env-check">{selected ? "✓" : ""}</span>
      <span className="code-env-main">
        <span className="code-env-title">
          <span className="code-env-name">{title}</span>
          {env?.version && <span className="code-env-version">{env.version}</span>}
          {env?.manager && <span className="code-env-tag">{env.manager}</span>}
        </span>
        {sub && <span className="code-env-path" title={env?.path}>{sub}</span>}
      </span>
    </button>
  );

  return (
    <span className="code-env" ref={rootRef}>
      <button
        type="button"
        className={`code-env-button ${notice ? "warn" : ""}`}
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={toggle}
        title={active ? `Python 环境:${SOURCES[active.source]}\n${active.path}${notice ? `\n${notice}` : ""}` : notice || "Python 环境"}
      >
        {notice && "⚠ "}
        {label}
      </button>
      {open && (
        <div className="code-env-menu" role="menu" aria-label="Python 环境">
          <div className="code-env-head">
            <span className="code-env-heading">
              <strong>Python 环境</strong>
              <small>代码诊断和 Agent 命令共用</small>
            </span>
            <button type="button" className="code-env-refresh" disabled={busy} onClick={() => load(true)}>
              {busy ? "查找中…" : "刷新"}
            </button>
          </div>
          {notice && <div className="code-env-notice">{notice}</div>}
          {data && (
            <div className="code-env-list">
              {row(
                "auto",
                !data.manual,
                "",
                data.auto,
                "自动选择",
                data.auto ? `${data.auto.label} · ${SOURCES[data.auto.source]}` : "",
              )}
              {GROUPS.map(([title, match]) => {
                const items = data.envs.filter(match);
                if (items.length === 0) return null;
                return (
                  <div key={title} role="group" aria-label={title}>
                    <div className="code-env-group">{title}</div>
                    {items.map((env) => row(env.id, data.manual && active?.id === env.id, env.id, env, env.label, env.path))}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}
    </span>
  );
}

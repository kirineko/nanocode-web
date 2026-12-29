import { useEffect, useRef, useState } from "react";
import { clearApiKey, detectEnvKey, saveApiKey } from "./api";
import type { ConfigView } from "./types";

type Props = {
  config: ConfigView | null;
  /** 面板展开状态(由外层控制:顶栏的「缺少 API Key」按钮也能把它打开) */
  open: boolean;
  onToggle: () => void;
  /** 配置变化后通知外层(顶栏的「缺少 API Key」提示据此更新) */
  onChange: (config: ConfigView) => void;
};

type Notice = { kind: "ok" | "warn" | "err"; text: string };

/** 左侧边栏底部的「配置」面板:填 DeepSeek API Key(或检测环境变量) */
export function ConfigPanel({ config, open, onToggle, onChange }: Props) {
  const [keyInput, setKeyInput] = useState("");
  const [showKey, setShowKey] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (open) inputRef.current?.focus();
    else setNotice(null); // 收起时清掉上一次的提示,下次展开是干净的
  }, [open]);

  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    setNotice(null);
    try {
      await fn();
    } catch (err) {
      setNotice({ kind: "err", text: (err as Error).message });
    } finally {
      setBusy(false);
    }
  };

  const save = () =>
    run(async () => {
      const text = keyInput.trim();
      if (!text) return;
      const res = await saveApiKey(text);
      if (!res.ok) {
        setNotice({ kind: "err", text: res.error || "保存失败" });
        return;
      }
      if (res.config) onChange(res.config);
      setKeyInput("");
      setNotice(
        res.warning ? { kind: "warn", text: res.warning } : { kind: "ok", text: "已保存" },
      );
    });

  const detect = () =>
    run(async () => {
      const res = await detectEnvKey();
      if (res.config) onChange(res.config);
      setNotice(
        res.detected
          ? { kind: "ok", text: `环境变量 ${res.env_key_name} 可用（${res.hint}）` }
          : { kind: "warn", text: `未检测到环境变量 ${res.env_key_name}` },
      );
    });

  const clear = () =>
    run(async () => {
      const res = await clearApiKey();
      if (res.config) onChange(res.config);
      setNotice({ kind: "ok", text: "已清除" });
    });

  const source = config?.api_key_source ?? "none";
  const set = Boolean(config?.api_key_set);
  const stateText = !set ? "未配置" : source === "env" ? "环境变量" : "已配置";

  return (
    <div className="config-block">
      <button
        className={`config-toggle ${open ? "open" : ""} ${set ? "" : "missing"}`}
        onClick={onToggle}
        title={
          config?.config_path
            ? `DeepSeek API Key · 保存在 ${config.config_path}`
            : "DeepSeek API Key"
        }
      >
        <span className="config-toggle-icon">⚙</span>
        <span className="config-toggle-label">配置</span>
        <span className={`config-dot ${source}`} />
        <span className={`config-state ${source}`}>{stateText}</span>
        <span className="config-toggle-arrow">{open ? "▾" : "▸"}</span>
      </button>

      {open && (
        <div className="config-panel">
          <div className="config-key-input">
            <input
              ref={inputRef}
              type={showKey ? "text" : "password"}
              value={keyInput}
              placeholder="粘贴 DeepSeek API Key"
              onChange={(e) => setKeyInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  void save();
                }
              }}
              disabled={busy}
              spellCheck={false}
              autoComplete="off"
            />
            <button
              className="config-eye"
              onClick={() => setShowKey((v) => !v)}
              title={showKey ? "隐藏" : "显示"}
              tabIndex={-1}
            >
              {showKey ? "🙈" : "👁"}
            </button>
          </div>

          <div className="config-actions">
            <button
              className="config-btn primary"
              onClick={() => void save()}
              disabled={busy || !keyInput.trim()}
            >
              {busy ? "…" : "保存"}
            </button>
            <button
              className="config-link"
              onClick={() => void detect()}
              disabled={busy}
              title="检测环境变量 DEEPSEEK_API_KEY"
            >
              检测环境变量
            </button>
            {config?.saved_key_set && (
              <button
                className="config-link danger"
                onClick={() => void clear()}
                disabled={busy}
                title="清除本地保存的 Key（环境变量里的不受影响）"
              >
                清除
              </button>
            )}
          </div>

          {notice && <div className={`config-message ${notice.kind}`}>{notice.text}</div>}
        </div>
      )}
    </div>
  );
}

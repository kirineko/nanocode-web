/** 左侧边栏底部的「配置」面板:填 DeepSeek API Key(或检测环境变量)
 *  + AI 辅助功能的开关(输入框补全 / 自动命名会话标题)。 */

import { useEffect, useRef, useState } from "react";
import { clearApiKey, detectEnvKey, saveApiKey } from "../api";
import type { ConfigView } from "../types";

type Props = {
  config: ConfigView | null;
  /** 面板展开状态(由外层控制:顶栏的「缺少 API Key」按钮也能把它打开) */
  open: boolean;
  onToggle: () => void;
  /** 配置变化后通知外层(顶栏的「缺少 API Key」提示据此更新) */
  onChange: (config: ConfigView) => void;
  /** 输入框幽灵补全的开关(默认开) */
  suggestEnabled: boolean;
  onToggleSuggest: (value: boolean) => void;
  /** 自动命名会话标题的开关(默认开) */
  autoTitleEnabled: boolean;
  onToggleAutoTitle: (value: boolean) => void;
};

/** 左侧边栏底部的「配置」面板:一行状态 + 一个输入框 */
export function ConfigPanel({
  config,
  open,
  onToggle,
  onChange,
  suggestEnabled,
  onToggleSuggest,
  autoTitleEnabled,
  onToggleAutoTitle,
}: Props) {
  const actions = useConfigActions(onChange);
  const [showKey, setShowKey] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (open) inputRef.current?.focus();
    else actions.setNotice(null); // 收起时清掉上一次的提示,下次展开是干净的
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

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
              value={actions.keyInput}
              placeholder="粘贴 DeepSeek API Key"
              onChange={(e) => actions.setKeyInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  void actions.save();
                }
              }}
              disabled={actions.busy}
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
              onClick={() => void actions.save()}
              disabled={actions.busy || !actions.keyInput.trim()}
            >
              {actions.busy ? "…" : "保存"}
            </button>
            <button
              className="config-link"
              onClick={() => void actions.detect()}
              disabled={actions.busy}
              title="检测环境变量 DEEPSEEK_API_KEY"
            >
              检测环境变量
            </button>
            {config?.saved_key_set && (
              <button
                className="config-link danger"
                onClick={() => void actions.clear()}
                disabled={actions.busy}
                title="清除本地保存的 Key（环境变量里的不受影响）"
              >
                清除
              </button>
            )}
          </div>

          {actions.notice && (
            <div className={`config-message ${actions.notice.kind}`}>{actions.notice.text}</div>
          )}

          <div className="config-assist">
            <span className="config-assist-head">AI 辅助（非思考的小模型调用）</span>
            <label
              className="config-check"
              title="打字停顿后，用模型续写你接下来的话（灰字）。Tab / → 接受，Esc 忽略。关掉后不再请求模型。"
            >
              <input
                type="checkbox"
                checked={suggestEnabled}
                onChange={(e) => onToggleSuggest(e.target.checked)}
              />
              <span>输入框补全</span>
            </label>
            <label
              className="config-check"
              title="第一轮对话开始时让模型给会话起个短标题（覆盖按首条消息截断的那个）。"
            >
              <input
                type="checkbox"
                checked={autoTitleEnabled}
                onChange={(e) => onToggleAutoTitle(e.target.checked)}
              />
              <span>自动命名会话标题</span>
            </label>
          </div>
        </div>
      )}
    </div>
  );
}

type Notice = { kind: "ok" | "warn" | "err"; text: string };

/** 配置面板的动作:保存 / 清除 / 检测环境变量里的 DeepSeek API Key */
function useConfigActions(onChange: (config: ConfigView) => void) {
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [keyInput, setKeyInput] = useState("");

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

  /** 保存输入的 key(后端先校验,无效会被拒绝) */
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

  /** 检测环境变量 DEEPSEEK_API_KEY 是否已设置 */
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

  /** 清除本地保存的 key(环境变量里的仍然生效) */
  const clear = () =>
    run(async () => {
      const res = await clearApiKey();
      if (res.config) onChange(res.config);
      setNotice({ kind: "ok", text: "已清除" });
    });

  return { busy, notice, setNotice, keyInput, setKeyInput, save, detect, clear };
}

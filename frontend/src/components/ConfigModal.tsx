/** 配置弹窗:模型服务(provider)的选择与各自的 key / 地址 / 模型名 + 界面辅助开关。
 *
 *  为什么从侧栏内联面板改成弹窗(踩过的坑):配置项从「一个 DeepSeek key」长成了
 *  「多家 provider 各一份设置」,边栏只有 260px,三个输入框 + 服务商切换塞不下;
 *  后面还要放 search provider 的设置。
 *
 *  布局:左边一列服务商(DeepSeek / 本地模型),右边是选中那家的表单。
 *  表单按 provider 分块(key 用 React key 强制换家时重置输入框)。
 *
 *  保存语义(与后端 routes_config 对应):
 *    - API Key:留空 = 不改(只改地址/模型不会把 key 弄丢);填了就先校验再存;
 *    - 接口地址 / 模型名:总是随表单一起提交(空串 = 清掉,回落到默认值);
 *    - 「清除」只清本地保存的 key,环境变量里的仍然生效。
 */

import { useEffect, useRef, useState } from "react";
import {
  clearProviderKey,
  detectProviderEnv,
  saveProvider,
  setActiveProvider,
} from "../api";
import type { ConfigView, ProviderView } from "../types";

type Props = {
  config: ConfigView | null;
  onClose: () => void;
  /** 配置变化后通知外层(顶栏的「缺少 API Key」、弹窗自身都据此更新) */
  onChange: (config: ConfigView) => void;
  /** 输入框幽灵补全的开关(默认开) */
  suggestEnabled: boolean;
  onToggleSuggest: (value: boolean) => void;
  /** 自动命名会话标题的开关(默认开) */
  autoTitleEnabled: boolean;
  onToggleAutoTitle: (value: boolean) => void;
};

type Notice = { kind: "ok" | "warn" | "err"; text: string };

export function ConfigModal({
  config,
  onClose,
  onChange,
  suggestEnabled,
  onToggleSuggest,
  autoTitleEnabled,
  onToggleAutoTitle,
}: Props) {
  // 当前在编辑哪一家:默认是生效中的那家
  const [selected, setSelected] = useState(() => config?.provider ?? "");
  const providers = config?.providers ?? [];
  const provider =
    providers.find((item) => item.name === selected) ?? providers[0] ?? null;

  // Esc 关闭(跟审批弹窗一致);输入法组合中用 isComposing 判
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !e.isComposing) onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className="config-mask" onMouseDown={onClose}>
      <div
        className="config-modal"
        role="dialog"
        aria-modal="true"
        aria-label="配置"
        onMouseDown={(e) => e.stopPropagation()}
      >
        <div className="config-modal-header">
          <span className="config-modal-title">⚙ 配置</span>
          <button className="config-modal-close" onClick={onClose} title="关闭 (Esc)">
            ✕
          </button>
        </div>

        <div className="config-modal-body">
          <section className="config-section">
            <div className="config-section-title">模型服务</div>
            <div className="config-tabs" role="tablist">
              {providers.map((item) => (
                <button
                  key={item.name}
                  role="tab"
                  aria-selected={item.name === provider?.name}
                  className={`config-tab ${item.name === provider?.name ? "active" : ""}`}
                  onClick={() => setSelected(item.name)}
                >
                  <span className={`config-dot ${item.api_key_source}`} />
                  {item.label}
                  {item.name === config?.provider && (
                    <span className="config-tab-badge">使用中</span>
                  )}
                </button>
              ))}
            </div>

            {provider && (
              // key:换一家就重置输入框(不然上一家的草稿会留在框里)
              <ProviderForm
                key={provider.name}
                provider={provider}
                active={provider.name === config?.provider}
                onChange={onChange}
              />
            )}
          </section>

          <section className="config-section">
            <div className="config-section-title">界面辅助</div>
            <div className="config-assist">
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
          </section>

          {config?.config_path && (
            <div className="config-path">配置文件:{config.config_path}</div>
          )}
        </div>
      </div>
    </div>
  );
}

/** 一家 provider 的表单:API Key / 接口地址 / 模型名 + 保存/检测/清除 + 切换使用 */
function ProviderForm({
  provider,
  active,
  onChange,
}: {
  provider: ProviderView;
  active: boolean;
  onChange: (config: ConfigView) => void;
}) {
  const [keyInput, setKeyInput] = useState("");
  const [baseInput, setBaseInput] = useState(provider.base_url);
  const [modelInput, setModelInput] = useState(provider.model);
  const [showKey, setShowKey] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const keyRef = useRef<HTMLInputElement>(null);
  const [switching, setSwitching] = useState(false);

  useEffect(() => {
    keyRef.current?.focus();
  }, []);

  /** 跑一个动作:统一管 busy / 报错提示 */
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
      const patch: { api_key?: string; base_url?: string; model?: string } = {
        base_url: baseInput.trim(),
        model: modelInput.trim(),
      };
      const text = keyInput.trim();
      if (text) patch.api_key = text;
      const res = await saveProvider(provider.name, patch);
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
      const res = await detectProviderEnv(provider.name);
      if (res.config) onChange(res.config);
      setNotice(
        res.detected
          ? { kind: "ok", text: `环境变量 ${res.env_key_name} 可用（${res.hint}）` }
          : { kind: "warn", text: `未检测到环境变量 ${res.env_key_name}` },
      );
    });

  const clear = () =>
    run(async () => {
      const res = await clearProviderKey(provider.name);
      if (res.config) onChange(res.config);
      setNotice({ kind: "ok", text: "已清除本地保存的 Key" });
    });

  const activate = () =>
    run(async () => {
      setSwitching(true);
      try {
        const res = await setActiveProvider(provider.name);
        if (!res.ok) {
          setNotice({ kind: "err", text: res.error || "切换失败" });
          return;
        }
        if (res.config) onChange(res.config);
        setNotice({ kind: "ok", text: `已切换到 ${provider.label}，下一轮对话生效` });
      } finally {
        setSwitching(false);
      }
    });

  // API Key 当前状态(输入框下面那行提示)
  const keyState =
    provider.api_key_source === "saved"
      ? `已保存 ${provider.saved_key_hint}`
      : provider.api_key_source === "env"
        ? `来自环境变量 ${provider.env_key_name}（${provider.env_key_hint}）`
        : "未配置";

  return (
    <div className="provider-form">
      <div className="provider-desc">{provider.description}</div>

      <label className="config-field">
        <span>API Key</span>
        <div className="config-key-input">
          <input
            ref={keyRef}
            type={showKey ? "text" : "password"}
            value={keyInput}
            placeholder={provider.api_key_set ? "留空不修改" : "粘贴 API Key"}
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
            type="button"
          >
            {showKey ? "🙈" : "👁"}
          </button>
        </div>
        <span className={`config-hint ${provider.api_key_source}`}>{keyState}</span>
      </label>

      <label className="config-field">
        <span>接口地址</span>
        <input
          type="text"
          value={baseInput}
          placeholder={provider.default_base}
          onChange={(e) => setBaseInput(e.target.value)}
          disabled={busy}
          spellCheck={false}
          autoComplete="off"
        />
        <span className="config-hint">默认 {provider.default_base}（不带 /v1 也行）</span>
      </label>

      <label className="config-field">
        <span>模型名</span>
        <input
          type="text"
          value={modelInput}
          placeholder={provider.default_model}
          onChange={(e) => setModelInput(e.target.value)}
          disabled={busy}
          spellCheck={false}
          autoComplete="off"
        />
        <span className="config-hint">默认 {provider.default_model}</span>
      </label>

      <div className="config-actions">
        <button
          className="config-btn primary"
          onClick={() => void save()}
          disabled={busy}
        >
          {busy ? "…" : "保存"}
        </button>
        <button
          className="config-link"
          onClick={() => void detect()}
          disabled={busy}
          title={`检测环境变量 ${provider.env_key_name}`}
        >
          检测环境变量
        </button>
        {provider.saved_key_set && (
          <button
            className="config-link danger"
            onClick={() => void clear()}
            disabled={busy}
            title="清除本地保存的 Key（环境变量里的不受影响）"
          >
            清除 Key
          </button>
        )}
        {!active && (
          <button
            className="config-btn"
            onClick={() => void activate()}
            disabled={busy || switching}
            title="把这一家设为当前使用的模型服务"
          >
            切换使用
          </button>
        )}
      </div>

      {active && (
        <div className="config-hint active-hint">
          当前使用中 · {provider.model}
          {provider.web_tools ? "" : " · 这一家没有联网工具接口(web_search / web_fetch 仍走 DeepSeek)"}
        </div>
      )}

      {notice && <div className={`config-message ${notice.kind}`}>{notice.text}</div>}
    </div>
  );
}

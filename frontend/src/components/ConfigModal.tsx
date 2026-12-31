/** 配置弹窗:模型服务(provider)的选择与各自的 key / 地址 / 模型 + 界面辅助开关。
 *
 *  为什么是弹窗:配置项从「一个 DeepSeek key」长成了「多家 provider 各一份设置」,
 *  边栏只有 260px 放不下;后面还要放 search provider 的设置。
 *
 *  为什么这么素:上一版把每家的一句话说明、默认值提示、配置文件路径都铺在面板上,
 *  一屏全是灰字说明 —— 默认值已经在输入框的 placeholder 里了,配置路径属于排错信息,
 *  都去掉;只留「改哪儿、现在是什么状态」。
 *
 *  模型:点「获取列表」→ GET /api/config/providers/{name}/models(就是各家的
 *  /v1/models)→ 下拉选一个。选项后面带它报的上下文窗口(本机 omlx 的 Qwen4-35B 只有
 *  128K,按 1M 算用量/自动压缩会一路超窗),选中时把那个窗口值一起存进 config。
 *  拉不到(服务没起/没 key)就退回手打模型名。
 *
 *  保存语义(与后端 routes_config 对应):
 *    - API Key:留空 = 不改(只改地址/模型不会把 key 弄丢);填了就先校验再存;
 *    - 接口地址 / 模型:总是随表单一起提交(空串 = 清掉,回落到默认值);
 *    - 「清除 Key」只清本地保存的,环境变量里的仍然生效。
 */

import { useEffect, useRef, useState } from "react";
import {
  clearProviderKey,
  fetchProviderModels,
  saveProvider,
  setActiveProvider,
} from "../api";
import type { ConfigView, ModelOption, ProviderView } from "../types";
import { formatTokens } from "./ContextBar";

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

export function ConfigModal(props: Props) {
  const {
    config,
    onClose,
    onChange,
    suggestEnabled,
    onToggleSuggest,
    autoTitleEnabled,
    onToggleAutoTitle,
  } = props;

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

          <div className="config-assist">
            <label
              className="config-check"
              title="打字停顿后，用模型续写你接下来的话（灰字）。Tab / → 接受，Esc 忽略。"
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
              title="第一轮对话开始时让模型给会话起个短标题。"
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
      </div>
    </div>
  );
}

/** 一家 provider 的表单:API Key / 接口地址 / 模型(下拉)+ 保存 / 切换使用 / 清除 Key */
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
  // 模型列表:/v1/models 拉回来的,以及从下拉里选中的那个模型报的上下文窗口
  // (null = 这次没选过,保存时让后端清掉旧窗口值回落到默认)
  const [models, setModels] = useState<ModelOption[]>([]);
  const [pickedWindow, setPickedWindow] = useState<number | null>(null);
  const [loadingModels, setLoadingModels] = useState(false);
  const [modelsError, setModelsError] = useState("");

  useEffect(() => {
    keyRef.current?.focus();
  }, []);

  // 打开时就自动拉一次模型列表(这家的 key 已就绪的话):主要给本地模型用 ——
  // 一次 GET /v1/models 就能把下拉填满,不用多按一下;拉不到就退回手打模型名。
  useEffect(() => {
    if (provider.api_key_set) void loadModels();
    // eslint-disable-next-line react-hooks/exhaustive-deps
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

  /** 拉模型列表(地址用输入框里的,还没保存也能按新地址拉)
   *  不走 run():拉列表不该让「保存」按钮变成「…」 */
  const loadModels = async () => {
    setLoadingModels(true);
    setModelsError("");
    setNotice(null);
    try {
      const res = await fetchProviderModels(provider.name, baseInput.trim());
      if (!res.ok || !res.models?.length) {
        setModels([]);
        setModelsError(res.error || "这一家没有返回模型");
        return;
      }
      setModels(res.models);
      // 当前用的模型如果不在列表里(手打的),下面下拉里也会把它作为一项列出来
    } catch (err) {
      setModels([]);
      setModelsError((err as Error).message);
    } finally {
      setLoadingModels(false);
    }
  };

  const save = () =>
    run(async () => {
      const patch: {
        api_key?: string;
        base_url?: string;
        model?: string;
        context_window?: number;
      } = { base_url: baseInput.trim(), model: modelInput.trim() };
      if (pickedWindow !== null) patch.context_window = pickedWindow;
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

  // API Key 状态(输入框下面那行):短,不写环境变量名(放 title 里)
  const keyHint =
    provider.api_key_source === "saved"
      ? { className: "saved", text: `已保存 ${provider.saved_key_hint}` }
      : provider.api_key_source === "env"
        ? {
            className: "env",
            text: `环境变量 ${provider.env_key_hint}`,
            title: `来自环境变量 ${provider.env_key_name}`,
          }
        : { className: "none", text: "未配置" };

  // 下拉里没有当前模型时(手打的 / 列表变过)也留一项,不然一打开就变成别的模型
  const options = models.some((item) => item.id === modelInput)
    ? models
    : [{ id: modelInput, context_window: 0, type: "" }, ...models];
  const usingSelect = models.length > 0;

  return (
    <div className="provider-form">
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
        <span className={`config-hint ${keyHint.className}`} title={keyHint.title}>
          {keyHint.text}
        </span>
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
      </label>

      <div className="config-field">
        <span>模型</span>
        {/* 下拉和「获取列表」并排:上一版把按钮塞进上面那行标题里,右边被边框挤掉了 */}
        <div className="config-model-row">
          {usingSelect ? (
            <select
              value={modelInput}
              disabled={busy}
              title="从这一家的 /v1/models 拉来的模型;括号里是它报的上下文窗口"
              onChange={(e) => {
                const id = e.target.value;
                setModelInput(id);
                // 选中列表里的模型:把它报的上下文窗口一起记下(保存时落盘)
                const found = models.find((item) => item.id === id);
                setPickedWindow(found?.context_window ?? null);
              }}
            >
              {options.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.id}
                  {item.context_window ? ` · ${formatTokens(item.context_window)}` : ""}
                </option>
              ))}
            </select>
          ) : (
            <input
              type="text"
              value={modelInput}
              placeholder={provider.default_model}
              onChange={(e) => setModelInput(e.target.value)}
              disabled={busy}
              spellCheck={false}
              autoComplete="off"
            />
          )}
          <button
            className="config-btn config-model-refresh"
            onClick={() => void loadModels()}
            disabled={busy || loadingModels}
            title="从这一家的 /v1/models 拉模型列表"
            type="button"
          >
            {loadingModels ? "…" : usingSelect ? "↻" : "获取列表"}
          </button>
        </div>
        {modelsError && <span className="config-hint none">{modelsError}</span>}
      </div>

      <div className="config-actions">
        <button
          className="config-btn primary"
          onClick={() => void save()}
          disabled={busy}
        >
          {busy ? "…" : "保存"}
        </button>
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
      </div>

      {notice && <div className={`config-message ${notice.kind}`}>{notice.text}</div>}
    </div>
  );
}

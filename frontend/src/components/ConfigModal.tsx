/** 配置弹窗:左边一列导航(模型服务 / 搜索服务 + 两个 AI 辅助开关),右边是选中那项的表单。
 *
 *  **这里是「全局」设置**:每家服务一份(Key / 地址 / 模型 / 窗口),外加一个「新会话默认用
 *  哪家」。某个会话实际用哪家是**会话级**的(输入区工具条的「模型」,见
 *  components/SessionTools.tsx 与 sessions 表的 provider 列);会话换家以后它的模型与上下文
 *  窗口(用量条 / 自动压缩阈值)都跟着那家走。
 *
 *  为什么分「模型」和「搜索」两块:聊天模型用哪家,跟 web_search / web_fetch 用不用、
 *  打哪儿,是两件事 —— 模型切到本机 omlx,照样能用 DeepSeek 的搜索。**但凭据是一套**:
 *  搜索用的就是 DeepSeek 那份 API Key(两边哪个面板填都行、清也一起清),搜索这里只多
 *  一个「开不开」——开了才把联网工具绑给模型(见 agent/tools/__init__.py 的 active_tools)。
 *
 *  为什么从横排 tab 改成左栏导航:配置项从「一个 DeepSeek key」长成了两类服务好几家,
 *  横排 tab 塞不下「模型 / 搜索」两级分组;左栏还能一眼看到每家配没配(圆点)。
 *
 *  为什么这么素:说明、默认值提示、配置文件路径都去掉(默认值在 placeholder 里,
 *  路径属于排错信息),只留「改哪儿、现在是什么状态」;每家的身份说明放右栏抬头那行。
 *
 *  模型:打开时若这家有 key 就自动拉一次 /v1/models,拉到了变下拉(选项后面带它报的
 *  上下文窗口 —— 本机 Qwen4-35B 只有 128K,按 1M 算用量/自动压缩会一路超窗),选中时
 *  把窗口值一起存进 config;拉不到(服务没起)就退回手打模型名。
 *
 *  保存语义(与后端 routes_config 对应):
 *    - API Key:留空 = 不改(只改地址/模型不会把 key 弄丢);填了就先校验再存;
 *    - 接口地址 / 模型:总是随表单一起提交(空串 = 清掉,回落到默认值);
 *    - 「清除 Key」只清本地保存的,环境变量里的都还在;
 *    - 开关与下拉(备用服务、联网、辅助功能)立即生效;手打的内容要点保存或回车,
 *      没保存就切走/关窗会先问一句。
 */

import { useCallback, useEffect, useRef, useState } from "react";
import type { RefObject } from "react";
import {
  clearProviderKey,
  clearSearchProviderKey,
  fetchProviderModels,
  saveAutoCompactPercent,
  saveFallback,
  saveProvider,
  saveCompletion,
  saveSearchProvider,
  setActiveProvider,
} from "../api";
import type {
  ConfigView,
  ModelOption,
  ProviderView,
  SearchProviderView,
} from "../types";
import { formatTokens } from "./ContextBar";
import { Modal } from "./Modal";
import { EyeIcon, EyeOffIcon } from "./icons";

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
type KeyHint = { className: string; text: string; title?: string };

/** 左栏选中的是哪一项(模型服务 / 搜索服务,按名字) */
type Section = { kind: "model" | "search" | "completion" | "fallback" | "general"; name: string };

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

  // 默认落在正在用的那家模型服务上(配置还没取到时名字是空串,下面按列表兜底)
  const [section, setSection] = useState<Section>(() => ({
    kind: "model",
    name: config?.provider ?? "",
  }));
  const modelProviders = config?.providers ?? [];
  const searchProviders = config?.search.providers ?? [];
  // 打开了开关但还没选服务:后端要两样齐了才肯启用,这个中间态只留在界面上
  const [pendingEnable, setPendingEnable] = useState(false);
  const fallbackEnabled = pendingEnable || (config?.fallback.enabled ?? false);
  const fallbackProvider = config?.fallback.provider ?? "";
  const [fallbackBusy, setFallbackBusy] = useState(false);
  const [fallbackNotice, setFallbackNotice] = useState<Notice | null>(null);
  const [autoCompactBusy, setAutoCompactBusy] = useState(false);
  const [autoCompactNotice, setAutoCompactNotice] = useState<Notice | null>(null);

  /** 比例与辅助开关一样立即保存;失败时保留服务端旧值,避免界面假装已生效 */
  const applyAutoCompact = async (percent: number) => {
    setAutoCompactNotice(null);
    setAutoCompactBusy(true);
    try {
      const result = await saveAutoCompactPercent(percent);
      if (!result.ok) {
        setAutoCompactNotice({ kind: "err", text: result.error || "保存失败" });
        return;
      }
      if (result.config) onChange(result.config);
      setAutoCompactNotice({ kind: "ok", text: `自动压缩比例已设为 ${percent}%` });
    } catch (err) {
      setAutoCompactNotice({ kind: "err", text: (err as Error).message });
    } finally {
      setAutoCompactBusy(false);
    }
  };

  /** 备用服务的开关与下拉都是改了就存 */
  const applyFallback = async (provider: string, enabled: boolean) => {
    setFallbackNotice(null);
    setPendingEnable(enabled && !provider);
    if (enabled && !provider) return;
    setFallbackBusy(true);
    try {
      const result = await saveFallback(provider, enabled);
      if (!result.ok) {
        setFallbackNotice({ kind: "err", text: result.error || "保存失败" });
        return;
      }
      if (result.config) onChange(result.config);
      setFallbackNotice({
        kind: "ok",
        text: enabled ? "备用服务已启用" : config?.fallback.enabled ? "备用服务已关闭" : "已保存",
      });
    } catch (err) {
      setFallbackNotice({ kind: "err", text: (err as Error).message });
    } finally {
      setFallbackBusy(false);
    }
  };
  const selectedModel =
    section.kind === "model"
      ? (modelProviders.find((item) => item.name === section.name) ??
        modelProviders[0] ??
        null)
      : null;
  const selectedSearch =
    section.kind === "search"
      ? (searchProviders.find((item) => item.name === section.name) ??
        searchProviders[0] ??
        null)
      : null;

  // 表单里有没有改了没存的内容(切换分类会重建表单,改动随之丢掉)
  const dirtyRef = useRef(false);
  const discard = () => !dirtyRef.current || window.confirm("有未保存的修改，确定放弃吗？");
  const select = (next: Section) => {
    if (next.kind === section.kind && next.name === section.name) return;
    if (discard()) setSection(next);
  };
  const close = () => {
    if (discard()) onClose();
  };
  const setDirty = useCallback((dirty: boolean) => {
    dirtyRef.current = dirty;
  }, []);

  // Key 只对「用得上」的服务标红:新会话默认那家和启用中的备用;别家没配只是灰点
  const needed = (name: string) =>
    name === config?.provider || (config?.fallback.enabled && name === config.fallback.provider);

  return (
    <Modal className="config-mask" label="设置" onClose={close}>
      <div className="config-modal">
        <div className="config-modal-header">
          <div className="config-modal-heading">
            <span className="config-modal-title">设置</span>
            <span className="config-modal-subtitle">模型、联网与工作方式</span>
          </div>
          <button className="config-modal-close" onClick={close} title="关闭 (Esc)" aria-label="关闭设置">
            ✕
          </button>
        </div>

        <div className="config-modal-body">
          <nav className="config-nav" aria-label="设置分类">
            <div className="config-nav-title">模型服务</div>
            {modelProviders.map((item) => (
              <button
                key={item.name}
                aria-current={section.kind === "model" && selectedModel?.name === item.name}
                title={item.hint}
                className={`config-nav-item ${
                  section.kind === "model" && selectedModel?.name === item.name ? "active" : ""
                }`}
                onClick={() => select({ kind: "model", name: item.name })}
              >
                <span
                  className={`config-nav-dot ${
                    !item.api_key_set && needed(item.name) ? "missing" : item.api_key_source
                  }`}
                  title={item.api_key_set ? "API Key 已就绪" : "未配置 API Key"}
                />
                <span className="config-nav-name">{item.label}</span>
                {item.name === config?.provider && <span className="config-tab-badge">默认</span>}
              </button>
            ))}

            <div className="config-nav-title">工作方式</div>
            <button
              aria-current={section.kind === "fallback"}
              className={`config-nav-item ${section.kind === "fallback" ? "active" : ""}`}
              onClick={() => select({ kind: "fallback", name: "fallback" })}
            >
              <span className={`config-nav-dot ${config?.fallback.enabled ? "saved" : "none"}`} />
              <span className="config-nav-name">备用服务</span>
            </button>
            {searchProviders.map((item) => (
              <button
                key={item.name}
                aria-current={section.kind === "search" && selectedSearch?.name === item.name}
                className={`config-nav-item ${
                  section.kind === "search" && selectedSearch?.name === item.name ? "active" : ""
                }`}
                onClick={() => select({ kind: "search", name: item.name })}
              >
                <span className={`config-nav-dot ${dotOf(item)}`} />
                <span className="config-nav-name">联网搜索</span>
              </button>
            ))}
            {config && (
              <button
                aria-current={section.kind === "completion"}
                className={`config-nav-item ${section.kind === "completion" ? "active" : ""}`}
                onClick={() => select({ kind: "completion", name: "completion" })}
              >
                <span className={`config-nav-dot ${dotOf(config.completion)}`} />
                <span className="config-nav-name">代码补全</span>
              </button>
            )}
            <button
              aria-current={section.kind === "general"}
              className={`config-nav-item ${section.kind === "general" ? "active" : ""}`}
              onClick={() => select({ kind: "general", name: "general" })}
            >
              {/* 没有「配没配」可言,占位只为对齐 */}
              <span className="config-nav-dot blank" />
              <span className="config-nav-name">辅助功能</span>
            </button>

            <div className="config-nav-note">
              <span>开关即时生效，文字项需保存</span>
              <span>会话模型在输入区切换</span>
            </div>
          </nav>

          <div className="config-pane">
            {section.kind === "model" && selectedModel && (
              <>
                <div className="config-pane-head">
                  <div className="config-pane-title-row">
                    <span className="config-pane-title">{selectedModel.label}</span>
                    {selectedModel.name === config?.provider && (
                      <span className="config-pane-badge">新会话默认</span>
                    )}
                  </div>
                  <div className="config-pane-hint">{selectedModel.hint}</div>
                </div>
                <ProviderForm
                  key={`model:${selectedModel.name}`}
                  provider={selectedModel}
                  active={selectedModel.name === config?.provider}
                  isFallback={selectedModel.name === fallbackProvider && fallbackEnabled}
                  onChange={onChange}
                  onDirtyChange={setDirty}
                />
              </>
            )}
            {section.kind === "fallback" && (
              <>
                <div className="config-pane-head">
                  <div className="config-pane-title-row">
                    <span className="config-pane-title">备用服务</span>
                    {config?.fallback.enabled && <span className="config-pane-badge">已启用</span>}
                  </div>
                  <div className="config-pane-hint">主服务临时不可用时，明确切换并保留提示</div>
                </div>
                <div className="provider-form fallback-form">
                  <section className="settings-card" aria-label="备用模型服务">
                    <div className="settings-card-row">
                      <div className="settings-card-copy">
                        <strong>启用备用服务</strong>
                        <p>主服务重试失败且尚未输出时切换。</p>
                      </div>
                      <label className="settings-switch">
                        <input
                          type="checkbox"
                          aria-label="临时故障时切换到备用服务"
                          checked={fallbackEnabled}
                          disabled={fallbackBusy}
                          onChange={(e) =>
                            void applyFallback(fallbackProvider, e.target.checked)
                          }
                        />
                        <span>{pendingEnable ? "待选择" : fallbackEnabled ? "已启用" : "未启用"}</span>
                      </label>
                    </div>
                    <div className="settings-card-divider" />
                    <label className="config-field">
                      <span>备用模型服务</span>
                      <select
                        aria-label="备用模型服务"
                        value={fallbackProvider}
                        disabled={fallbackBusy}
                        onChange={(e) =>
                          void applyFallback(e.target.value, fallbackEnabled)
                        }
                      >
                        <option value="">请选择备用服务</option>
                        {modelProviders
                          .filter((item) => item.name !== config?.provider)
                          .map((item) => (
                            <option key={item.name} value={item.name}>
                              {item.label} · {item.model}
                            </option>
                          ))}
                      </select>
                      <span className="config-hint">
                        {pendingEnable
                          ? "选一家服务后生效。"
                          : fallbackEnabled
                            ? "切换会在对话中明确提示。"
                            : "启用后，主服务临时故障时切到这家。"}
                      </span>
                    </label>
                  </section>
                  <div className="config-actions">
                    <div className="config-action-secondary">
                      <span className="field-note">即时生效，不修改会话默认模型</span>
                    </div>
                    <div className="config-action-primary">
                      {fallbackNotice && <ConfigNotice notice={fallbackNotice} />}
                    </div>
                  </div>
                </div>
              </>
            )}
            {section.kind === "search" && selectedSearch && (
              <>
                <div className="config-pane-head">
                  <div className="config-pane-title-row">
                    <span className="config-pane-title">联网搜索</span>
                  </div>
                  <div className="config-pane-hint">网页搜索与读取，使用 DeepSeek API</div>
                </div>
                <KeyFeatureForm
                  key={`search:${selectedSearch.name}`}
                  view={selectedSearch}
                  title="联网搜索"
                  description="允许模型搜索网页与读取网页正文。"
                  notes={{ on: "已开启联网", off: "已关闭联网（web_search / web_fetch 不再暴露给模型）" }}
                  save={(patch) => saveSearchProvider(selectedSearch.name, patch)}
                  onChange={onChange}
                  onDirtyChange={setDirty}
                />
              </>
            )}
            {section.kind === "completion" && config && (
              <>
                <div className="config-pane-head">
                  <div className="config-pane-title-row">
                    <span className="config-pane-title">代码补全</span>
                  </div>
                  <div className="config-pane-hint">
                    代码查看器里的 AI 灰字补全,使用 DeepSeek FIM（{config.completion.model}）
                  </div>
                </div>
                <KeyFeatureForm
                  key="completion"
                  view={config.completion}
                  title="AI 代码补全"
                  description="停顿时把光标前后的代码和相关模块签名发给 DeepSeek,Tab 接受灰字。按量计费。"
                  notes={{ on: "已开启代码补全", off: "已关闭代码补全" }}
                  save={saveCompletion}
                  onChange={onChange}
                  onDirtyChange={setDirty}
                />
              </>
            )}
            {section.kind === "general" && (
              <>
                <div className="config-pane-head">
                  <div className="config-pane-title-row">
                    <span className="config-pane-title">辅助功能</span>
                  </div>
                  <div className="config-pane-hint">管理会话体验与全局上下文策略</div>
                </div>
                <div className="general-settings settings-card">
                  <div className="general-setting">
                    <span className="settings-card-copy">
                      <strong>自动压缩上下文</strong>
                      <small>上下文窗口用量达到该比例时压缩；对所有会话即时生效</small>
                    </span>
                    <label className="config-field auto-compact-field">
                      <select
                        aria-label="自动压缩比例"
                        value={config?.auto_compact_percent ?? 40}
                        disabled={!config || autoCompactBusy}
                        onChange={(e) => void applyAutoCompact(Number(e.target.value))}
                      >
                        {(config?.auto_compact_percent_options ?? [40, 50, 60, 70, 80, 90]).map(
                          (percent) => (
                            <option key={percent} value={percent}>
                              {percent}%
                            </option>
                          ),
                        )}
                      </select>
                    </label>
                  </div>
                  {autoCompactNotice && (
                    <ConfigNotice notice={autoCompactNotice} />
                  )}
                  <div className="settings-card-divider" />
                  <label className="general-setting">
                    <span className="settings-card-copy">
                      <strong>输入框补全</strong>
                      <small>根据上下文显示续写建议</small>
                    </span>
                    <span className="settings-switch">
                      <input
                        type="checkbox"
                        checked={suggestEnabled}
                        onChange={(e) => onToggleSuggest(e.target.checked)}
                      />
                      <span>{suggestEnabled ? "已启用" : "未启用"}</span>
                    </span>
                  </label>
                  <div className="settings-card-divider" />
                  <label className="general-setting">
                    <span className="settings-card-copy">
                      <strong>自动命名会话标题</strong>
                      <small>首轮对话后生成简短标题</small>
                    </span>
                    <span className="settings-switch">
                      <input
                        type="checkbox"
                        checked={autoTitleEnabled}
                        onChange={(e) => onToggleAutoTitle(e.target.checked)}
                      />
                      <span>{autoTitleEnabled ? "已启用" : "未启用"}</span>
                    </span>
                  </label>
                </div>
              </>
            )}
          </div>
        </div>
      </div>
    </Modal>
  );
}

/** 把表单「有没有未保存内容」报给弹窗;卸载时清掉 */
function useReportDirty(dirty: boolean, onDirtyChange: (dirty: boolean) => void) {
  useEffect(() => {
    onDirtyChange(dirty);
    return () => onDirtyChange(false);
  }, [dirty, onDirtyChange]);
}

/** 操作栏里的状态:有未保存内容时先说这个,出错/警告则让位给提示本身 */
function FormStatus({ dirty, notice }: { dirty: boolean; notice: Notice | null }) {
  if (dirty && (!notice || notice.kind === "ok")) {
    return <span className="config-dirty">有未保存的修改</span>;
  }
  return notice ? <ConfigNotice notice={notice} /> : null;
}

/** 搜索那一项的圆点:看联网是不是真的生效(有 Key 且没被关掉) */
function dotOf(item: { enabled: boolean }): string {
  return item.enabled ? "saved" : "none";
}

/** 保存结果轻量显示在操作栏里:成功不是错误,不再铺一条抢眼的整行文字。 */
function ConfigNotice({ notice }: { notice: Notice }) {
  return (
    <div className={`config-message ${notice.kind}`} role="status">
      <span className="config-message-icon" aria-hidden="true">
        {notice.kind === "ok" ? "✓" : notice.kind === "warn" ? "!" : "×"}
      </span>
      <span>{notice.text}</span>
    </div>
  );
}

/** API Key 那一格:密码框 + 眼睛 + 下面一行状态提示(模型/搜索两个表单共用) */
function KeyField({
  inputRef,
  value,
  onChange,
  placeholder,
  hint,
  disabled,
  onSubmit,
  label = "API Key",
}: {
  inputRef?: RefObject<HTMLInputElement | null>;
  value: string;
  onChange: (value: string) => void;
  placeholder: string;
  hint: KeyHint;
  disabled: boolean;
  onSubmit: () => void;
  label?: string;
}) {
  const [show, setShow] = useState(false);
  return (
    <label className="config-field">
      <span>{label}</span>
      <div className="config-key-input">
        <input
          ref={inputRef}
          type={show ? "text" : "password"}
          value={value}
          placeholder={placeholder}
          onChange={(e) => onChange(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.nativeEvent.isComposing) {
              e.preventDefault();
              onSubmit();
            }
          }}
          disabled={disabled}
          spellCheck={false}
          autoComplete="off"
        />
        <button
          className="config-eye"
          onClick={() => setShow((v) => !v)}
          title={show ? "隐藏" : "显示"}
          aria-label={show ? "隐藏 API Key" : "显示 API Key"}
          type="button"
        >
          {show ? <EyeOffIcon size={16} /> : <EyeIcon size={16} />}
        </button>
      </div>
      <span className={`config-hint ${hint.className}`} title={hint.title}>
        {hint.text}
      </span>
    </label>
  );
}

/** 一家模型服务的表单:API Key / 接口地址 / 模型(下拉)+ 保存 / 切换使用 / 清除 Key */
function ProviderForm({
  provider,
  active,
  isFallback,
  onChange,
  onDirtyChange,
}: {
  provider: ProviderView;
  active: boolean;
  /** 这家正是启用中的备用服务:设成默认会让备用自动关掉,要告诉用户 */
  isFallback: boolean;
  onChange: (config: ConfigView) => void;
  onDirtyChange: (dirty: boolean) => void;
}) {
  const [keyInput, setKeyInput] = useState("");
  const [baseInput, setBaseInput] = useState(provider.base_url);
  const [modelInput, setModelInput] = useState(provider.model);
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

  const dirty =
    keyInput.trim() !== "" ||
    baseInput.trim() !== provider.base_url ||
    modelInput.trim() !== provider.model ||
    // 模型名没变、只改了窗口值也要算改动,否则保存按钮一直灰着
    (modelInput.trim() === provider.model &&
      pickedWindow !== null &&
      pickedWindow !== provider.context_window);
  useReportDirty(dirty, onDirtyChange);

  const submitOnEnter = (e: React.KeyboardEvent) => {
    if (e.key === "Enter" && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void save();
    }
  };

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
      } = {};
      // 输入框预填的是生效值(可能来自环境变量或默认值):只提交改过的,
      // 否则一保存就把它们固化进 config.json,之后改环境变量不再起作用
      const base = baseInput.trim();
      if (base !== provider.base_url) patch.base_url = base;
      const model = modelInput.trim();
      if (model !== provider.model) {
        patch.model = model;
        if (pickedWindow !== null) patch.context_window = pickedWindow;
      } else if (pickedWindow !== null && pickedWindow !== provider.context_window) {
        // 后端对「没传 model 只传 context_window」也是认的,会落盘
        patch.context_window = pickedWindow;
      }
      const text = keyInput.trim();
      if (text) patch.api_key = text;
      if (Object.keys(patch).length === 0) {
        setNotice({ kind: "warn", text: "没有改动" });
        return;
      }
      const res = await saveProvider(provider.name, patch);
      if (!res.ok) {
        setNotice({ kind: "err", text: res.error || "保存失败" });
        return;
      }
      if (res.config) onChange(res.config);
      // 清空的字段会回落到环境变量/默认值,输入框跟着显示回落后的结果
      const saved = res.config?.providers.find((item) => item.name === provider.name);
      if (saved) {
        setBaseInput(saved.base_url);
        setModelInput(saved.model);
        setPickedWindow(null);
      }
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
        setNotice({
          kind: "ok",
          text: isFallback
            ? `「${provider.label}」已成为新会话默认；它原是备用服务，备用服务已关闭`
            : `「${provider.label}」已成为新会话的默认；这个会话用哪家在输入区的「模型」里切`,
        });
      } finally {
        setSwitching(false);
      }
    });

  // API Key 状态(输入框下面那行):短,不写环境变量名(放 title 里)
  const keyHint: KeyHint =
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
      <section className="settings-card provider-connection" aria-label="连接设置">
      <div className="settings-section-title">连接</div>
    <KeyField
      inputRef={keyRef}
      value={keyInput}
      onChange={setKeyInput}
      placeholder={provider.api_key_set ? "留空不修改" : "粘贴 API Key"}
      hint={keyHint}
      disabled={busy}
      onSubmit={() => void save()}
    />

    <label className="config-field">
      <span>接口地址</span>
      <input
        type="text"
        value={baseInput}
        placeholder={provider.default_base}
        onChange={(e) => setBaseInput(e.target.value)}
        onKeyDown={submitOnEnter}
        disabled={busy}
        spellCheck={false}
        autoComplete="off"
      />
    </label>
    </section>

    <section className="settings-card provider-model" aria-label="模型设置">
      <div className="settings-section-title">模型</div>
    <div className="config-field">
      <span>模型</span>
      {/* 下拉和「获取列表」并排:按钮塞在标题行里会顶到右边框 */}
      <div className="config-model-row">
        {usingSelect ? (
          <select
            value={modelInput}
            disabled={busy}
            title="从这一家的 /v1/models 拉来的模型;后面是它报的上下文窗口"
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
            onKeyDown={submitOnEnter}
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
      {modelsError && (
        <span className="config-hint none" title={modelsError}>
          {modelsError.startsWith("无法连接")
            ? "连不上这个接口地址，确认服务已启动；也可以直接手填模型名"
            : modelsError}
        </span>
      )}
    </div>

    {/* 汇总一行:已保存生效的模型与窗口(窗口是按它算用量条与自动压缩阈值的) */}
    <div className="config-meta" title="按已保存的值算;改完点「保存」才会变">
      <span>
        生效模型 <b>{provider.model}</b>
      </span>
      <span>
        上下文窗口 <b>{formatTokens(provider.context_window)}</b>
      </span>
    </div>
    </section>
      <div className="config-actions">
        <div className="config-action-secondary">
          {!active && (
            <button
              className="config-btn"
              onClick={() => void activate()}
              disabled={busy || switching}
              title="已有会话仍用各自绑定的服务；这里只设置新会话默认"
            >
              设为新会话默认
            </button>
          )}
          {provider.saved_key_set && (
            <button
              className="config-link danger"
              onClick={() => void clear()}
              disabled={busy}
              title="只清除本地保存的 Key，环境变量不受影响"
            >
              清除已保存 Key
            </button>
          )}
        </div>
        <div className="config-action-primary">
          <FormStatus dirty={dirty} notice={notice} />
          <button
            className="config-btn primary config-save"
            onClick={() => void save()}
            disabled={busy || !dirty}
          >
            {busy ? "保存中…" : "保存更改"}
          </button>
        </div>
      </div>
    </div>
  );
}

type KeyFeatureView = Pick<
  SearchProviderView,
  | "enabled" | "enabled_saved" | "api_key_set" | "api_key_source" | "env_key_name" | "env_key_hint"
  | "saved_key_set" | "saved_key_hint"
>;

/** 靠 DeepSeek Key 工作的功能(联网搜索、代码补全):开关 + 共用的 API Key。
 *
 *  两者都跟 DeepSeek 模型服务**共用一份凭据**(`providers.deepseek.api_key`),在哪边填、清都一样。
 *  未手动设置时跟随后端默认值,联网搜索与代码补全的默认策略不同。
 */
function KeyFeatureForm({
  view: provider,
  title,
  description,
  notes,
  save: submit,
  onChange,
  onDirtyChange,
}: {
  view: KeyFeatureView;
  title: string;
  description: string;
  /** 开关打开、关闭后的提示语 */
  notes: { on: string; off: string };
  save: (patch: { api_key?: string; enabled?: boolean }) => ReturnType<typeof saveCompletion>;
  onChange: (config: ConfigView) => void;
  onDirtyChange: (dirty: boolean) => void;
}) {
  const [keyInput, setKeyInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const keyRef = useRef<HTMLInputElement>(null);

  const dirty = keyInput.trim() !== "";
  useReportDirty(dirty, onDirtyChange);

  useEffect(() => {
    keyRef.current?.focus();
  }, []);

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

  const enabled = provider.enabled_saved ?? provider.enabled;

  /** 勾选框立即生效(跟「界面辅助」那两个一样,不用再点保存) */
  const toggle = (next: boolean) =>
    run(async () => {
      const res = await submit({ enabled: next });
      if (!res.ok) {
        setNotice({ kind: "err", text: res.error || "保存失败" });
        return;
      }
      if (res.config) onChange(res.config);
      setNotice({ kind: "ok", text: next ? notes.on : notes.off });
    });

  const save = () =>
    run(async () => {
      const text = keyInput.trim();
      if (!text) {
        setNotice({ kind: "warn", text: "先填一个 DeepSeek API Key" });
        return;
      }
      const res = await submit({ api_key: text });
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
      const res = await clearSearchProviderKey("deepseek");
      if (res.config) onChange(res.config);
      setNotice({ kind: "ok", text: "已清除 Key（与 DeepSeek 模型服务共用，那边也一起清了）" });
    });

  const keyHint: KeyHint =
    provider.api_key_source === "saved"
      ? { className: "saved", text: `已保存 ${provider.saved_key_hint}` }
      : provider.api_key_source === "env"
        ? {
            className: "env",
            text: `环境变量 ${provider.env_key_hint}`,
            title: `来自环境变量 ${provider.env_key_name}`,
          }
        : { className: "none", text: "未配置" };

  return (
    <div className="provider-form">
      <section className="settings-card" aria-label={`${title}设置`}>
        <div className="settings-card-row">
          <div className="settings-card-copy">
            {/* 中英文之间留空格:「启用 AI 代码补全」/「启用联网搜索」 */}
            <strong>启用{/^[A-Za-z]/.test(title) ? ` ${title}` : title}</strong>
            <p>{description}</p>
          </div>
          <label className="settings-switch">
            <input
              type="checkbox"
              aria-label={`启用${title}`}
              checked={enabled}
              onChange={(e) => void toggle(e.target.checked)}
              disabled={busy}
            />
            <span>{enabled ? "已启用" : "未启用"}</span>
          </label>
        </div>
      </section>

      <KeyField
        label="DeepSeek API Key"
        inputRef={keyRef}
        value={keyInput}
        onChange={setKeyInput}
        placeholder={provider.api_key_set ? "留空不修改" : "粘贴 DeepSeek API Key"}
        hint={keyHint}
        disabled={busy}
        onSubmit={() => void save()}
      />
      <div className="config-hint search-key-note">与 DeepSeek 模型服务共用同一个 Key。</div>

      <div className="config-actions">
        <div className="config-action-secondary">
          {provider.saved_key_set && (
            <button
              className="config-link danger"
              onClick={() => void clear()}
              disabled={busy}
              title="清除保存的 Key（跟 DeepSeek 模型服务共用那一份；环境变量里的不受影响）"
            >
              清除 Key
            </button>
          )}
        </div>
        <div className="config-action-primary">
          <FormStatus dirty={dirty} notice={notice} />
          <button
            className="config-btn primary config-save"
            onClick={() => void save()}
            disabled={busy || !dirty}
          >
            {busy ? "保存中…" : "保存更改"}
          </button>
        </div>
      </div>
    </div>
  );
}

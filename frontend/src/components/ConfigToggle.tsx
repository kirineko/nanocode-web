/** 左侧边栏底部的「配置」入口:一行状态(⚙ 配置 · 圆点 · 就绪/缺少 Key)。
 *
 *  点它打开配置弹窗(components/ConfigModal.tsx)。以前这里展开的是一个内联小面板,
 *  现在改成弹窗:配置项要从「一个 key」长成「多模型服务 + 以后的 search provider」,
 *  边栏只有 260px,塞不下。
 */

import type { ConfigView, ProviderView } from "../types";
import { SettingsIcon } from "./icons";

type Props = {
  config: ConfigView | null;
  /** 当前会话绑定的那家(圆点看它的 key 就绪状况);不给就看全局默认那家 */
  provider: ProviderView | null;
  onOpen: () => void;
};

export function ConfigToggle({ config, provider, onOpen }: Props) {
  // 状态看「这个会话要用的那家 provider」:它的 key 就绪就算已配置
  const active = provider ?? config?.providers.find((p) => p.name === config.provider);
  const source = active?.api_key_source ?? "none";
  const ready = Boolean(active?.api_key_set);
  // Key 从哪来只是排错信息,放悬停里;行内只说能不能用
  const detail = !active
    ? ""
    : !ready
      ? `「${active.label}」还没有 API Key`
      : source === "env"
        ? `「${active.label}」的 API Key 来自环境变量 ${active.env_key_name}`
        : `「${active.label}」的 API Key 已保存`;
  const stateText = ready ? "就绪" : "缺少 Key";

  return (
    <div className="config-block">
      <button
        className={`config-toggle ${ready ? "" : "missing"}`}
        onClick={onOpen}
        title={[detail, config?.config_path && `配置保存在 ${config.config_path}`]
          .filter(Boolean)
          .join("\n")}
      >
        <span className="config-toggle-icon"><SettingsIcon /></span>
        <span className="config-toggle-label">配置</span>
        <span className={`config-dot ${source}`} />
        <span className={`config-state ${source}`}>{stateText}</span>
        <span className="config-toggle-arrow">▸</span>
      </button>
    </div>
  );
}

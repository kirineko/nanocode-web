/** 复制按钮:点一下把 text 写进剪贴板,图标换成对勾、文字短暂变成「已复制」。
 *  消息、代码块、摘要面板共用,样式在各处的 CSS 里(基础样式 .copy-btn)。 */

import { useCopy } from "../hooks/useCopy";
import { CheckIcon, CopyIcon } from "./icons";

type Props = {
  /** 要复制的原文 */
  text: string;
  /** 悬停提示 / 无障碍标签(说明复制的是什么) */
  title: string;
  /** 额外的样式类,用来调大小与显隐(如 .msg-copy、.summary-action) */
  className?: string;
  /** 只放图标(用户气泡旁边地方窄) */
  iconOnly?: boolean;
};

export function CopyButton({ text, title, className = "", iconOnly = false }: Props) {
  const { copied, copy } = useCopy();
  return (
    <button
      type="button"
      className={`copy-btn ${iconOnly ? "icon-only" : ""} ${copied ? "copied" : ""} ${className}`.trim()}
      title={copied ? "已复制" : title}
      aria-label={copied ? "已复制" : title}
      aria-live="polite"
      onClick={() => void copy(text)}
    >
      {copied ? <CheckIcon /> : <CopyIcon />}
      {!iconOnly && <span>{copied ? "已复制" : "复制"}</span>}
    </button>
  );
}

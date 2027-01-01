/** 复制按钮的通用状态:copy() 写剪贴板,成功后 copied 亮一小会儿再复位。
 *
 *  定时器挂在 ref 上并在卸载时清掉:消息区会随流式渲染反复挂载/卸载,
 *  不清定时器就会对已卸载的组件 setState。 */
import { useCallback, useEffect, useRef, useState } from "react";
import { copyText } from "../utils/clipboard";

/** 成功提示停留多久(ms):太短看不清,太长按钮一直显示「已复制」像卡住了 */
const COPIED_MS = 1400;

export function useCopy(): { copied: boolean; copy: (text: string) => Promise<void> } {
  const [copied, setCopied] = useState(false);
  const timer = useRef<number | null>(null);

  useEffect(
    () => () => {
      if (timer.current !== null) window.clearTimeout(timer.current);
    },
    [],
  );

  const copy = useCallback(async (text: string) => {
    const ok = await copyText(text);
    if (!ok) return;
    setCopied(true);
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setCopied(false), COPIED_MS);
  }, []);

  return { copied, copy };
}

/** 模态弹窗外壳:原生 <dialog> 的 showModal 自带焦点圈定(Tab 跑不到背后的页面)和
 *  关闭后焦点归位,不用手写焦点陷阱。遮罩样式由调用方的 className 提供。 */

import { useLayoutEffect, useRef } from "react";
import type { ReactNode } from "react";

export function Modal({
  className,
  label,
  onClose,
  children,
}: {
  className: string;
  label: string;
  /** Esc / 点遮罩时调用;是否真的关掉由调用方决定(比如先问一句未保存的修改) */
  onClose: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);

  // 必须是 layout effect:清理时节点还在文档里,close() 才能把焦点还给打开它的按钮
  useLayoutEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    dialog.showModal();
    return () => dialog.close();
  }, []);

  return (
    <dialog
      ref={ref}
      className={`modal ${className}`}
      aria-label={label}
      onKeyDown={(e) => {
        if (e.key !== "Escape") return;
        // 拦掉浏览器自己的关闭:否则 React 以为弹窗还开着;拼音组合中的 Esc 只取消候选
        e.preventDefault();
        if (!e.nativeEvent.isComposing) onClose();
      }}
      // 焦点不在弹窗里时的 Esc 走的是 cancel 事件
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
      // 浏览器有时无视 preventDefault 强行关掉(连按 Esc),这里把状态对齐
      onClose={() => {
        if (ref.current && !ref.current.open) onClose();
      }}
      // 弹窗铺满视口,事件直接落在 dialog 自己身上就是点了遮罩
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      {children}
    </dialog>
  );
}

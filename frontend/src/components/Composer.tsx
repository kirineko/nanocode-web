/** 输入区:附件预览 + 输入卡片(文本框 + 添加图片 + 发送/停止)+ 会话级工具条。
 *
 *  输入卡片是一个整体:文本框无边框,聚焦时整张卡片描边发亮(`:focus-within`),
 *  按钮排在卡片底部一行(左📎、右发送),文本框随内容自动增高(最高 MAX_TEXTAREA_HEIGHT)。
 *
 *  焦点:一轮回答结束时(`busy` 由 true 变 false)自动把焦点还给文本框,好接着打下一句;
 *  但如果用户此刻正在别的地方打字(比如侧栏配置输入框),就不抢他的焦点。
 *
 *  `remoteRunning`(这个会话在后台跑、界面靠轮询看结果)时按钮也显示「停止」:
 *  多会话并行之后,用户随时可能切到一个后台运行的会话上,不给停止就只能干等。 */

import { useEffect, useRef } from "react";
import type { ClipboardEvent, DragEvent, ReactNode } from "react";
import { MAX_ATTACHMENTS } from "../constants";
import type { PendingImage } from "../hooks/useAttachments";

/** 文本框自动增高的上限(超过就内部滚动) */
const MAX_TEXTAREA_HEIGHT = 220;

type Props = {
  input: string;
  setInput: (value: string) => void;
  images: PendingImage[];
  streaming: boolean;
  stopping: boolean;
  remoteRunning: boolean;
  fileInputRef: { current: HTMLInputElement | null };
  onPaste: (e: ClipboardEvent<HTMLTextAreaElement>) => void;
  onDrop: (e: DragEvent<HTMLElement>) => void;
  onPickFiles: (files: FileList | null) => void;
  onRemoveImage: (id: string) => void;
  onSend: () => void;
  onStop: () => void;
  /** 输入卡片下方的会话级工具条(人工审批 / 思考强度 / 压缩 / 摘要) */
  tools?: ReactNode;
};

export function Composer(props: Props) {
  const busy = props.streaming || props.remoteRunning;
  const canSend = (Boolean(props.input.trim()) || props.images.length > 0) && !props.remoteRunning;
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);

  // 内容变化时把高度调到刚好装下(先归零再量 scrollHeight,才能跟着缩小回去)
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, MAX_TEXTAREA_HEIGHT)}px`;
  }, [props.input]);

  // 一轮回答结束(busy: true → false)后把焦点还给输入框,方便直接打下一句。
  // 只在「没人拿着焦点」或「焦点就在输入框上」时才抢;用户正在别处打字就别打断他。
  useEffect(() => {
    if (busy) return;
    const el = textareaRef.current;
    if (!el) return;
    const active = document.activeElement;
    const idle = !active || active === document.body;
    if (idle || active === el) el.focus();
  }, [busy]);

  // 首次打开页面就聚焦输入框,不用先点一下
  useEffect(() => {
    textareaRef.current?.focus();
  }, []);

  return (
    <footer
      className="composer"
      onDrop={props.onDrop}
      onDragOver={(e) => e.preventDefault()}
    >
      {props.images.length > 0 && (
        <div className="attachments">
          {props.images.map((image) => (
            <div className="attachment" key={image.id}>
              <img src={image.url} alt={image.name} title={image.name} />
              <button
                className="attachment-remove"
                onClick={() => props.onRemoveImage(image.id)}
                title="移除这张图片"
                disabled={props.streaming}
              >
                ×
              </button>
            </div>
          ))}
        </div>
      )}

      <div className={`composer-box ${busy ? "busy" : ""}`}>
        <textarea
          ref={textareaRef}
          value={props.input}
          onChange={(e) => props.setInput(e.target.value)}
          onPaste={props.onPaste}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              props.onSend();
            }
          }}
          placeholder={
            props.remoteRunning
              ? "该会话正在后台运行…"
              : props.images.length > 0
                ? "给图片补充说明(可留空),Enter 发送"
                : "输入消息,Enter 发送,Shift+Enter 换行;可粘贴/拖拽图片"
          }
          rows={1}
          disabled={busy}
        />

        <div className="composer-bar">
          <button
            className="composer-icon-btn"
            onClick={() => props.fileInputRef.current?.click()}
            disabled={busy || props.images.length >= MAX_ATTACHMENTS}
            title={`添加图片(JPEG/PNG/GIF/WebP,最多 ${MAX_ATTACHMENTS} 张)`}
          >
            📎
          </button>
          <input
            ref={props.fileInputRef}
            type="file"
            accept="image/jpeg,image/png,image/gif,image/webp"
            multiple
            hidden
            onChange={(e) => {
              const files = e.target.files;
              e.target.value = ""; // 允许再次选同一个文件
              props.onPickFiles(files);
            }}
          />
          <span className="composer-hint">
            {busy ? "生成中…" : "Enter 发送 · Shift+Enter 换行"}
          </span>
          {props.streaming || props.remoteRunning ? (
            <button className="stop-btn" onClick={props.onStop} disabled={props.stopping}>
              {props.stopping ? "正在停止…" : "■ 停止"}
            </button>
          ) : (
            <button className="send-btn" onClick={props.onSend} disabled={!canSend}>
              发送
            </button>
          )}
        </div>
      </div>

      {props.tools}
    </footer>
  );
}

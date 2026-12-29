/** 输入区:附件预览 + 文本框 + 添加图片 + 发送/停止按钮。 */

import type { ClipboardEvent, DragEvent } from "react";
import { MAX_ATTACHMENTS } from "../constants";
import type { PendingImage } from "../hooks/useAttachments";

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
};

export function Composer(props: Props) {
  const busy = props.streaming || props.remoteRunning;
  const canSend = (Boolean(props.input.trim()) || props.images.length > 0) && !props.remoteRunning;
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
      <div className="composer-main">
        <textarea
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
          rows={2}
          disabled={busy}
        />
        <button
          className="attach-btn"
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
        {props.streaming ? (
          <button className="stop-btn" onClick={props.onStop} disabled={props.stopping}>
            {props.stopping ? "正在停止…" : "■ 停止"}
          </button>
        ) : (
          <button className="send-btn" onClick={props.onSend} disabled={!canSend}>
            发送
          </button>
        )}
      </div>
    </footer>
  );
}

/** 输入区:附件预览 + 输入卡片(文本框 + 添加图片 + 发送/停止)+ 会话级工具条。
 *
 *  输入卡片是一个整体:文本框无边框,聚焦时整张卡片描边发亮(`:focus-within`),
 *  按钮排在卡片底部一行(左📎、右发送),文本框随内容自动增高(最高 MAX_TEXTAREA_HEIGHT)。
 *
 *  焦点:一轮回答结束时(`busy` 由 true 变 false)自动把焦点还给文本框,好接着打下一句;
 *  但如果用户此刻正在别的地方打字(比如侧栏配置输入框),就不抢他的焦点。
 *
 *  `remoteRunning`(这个会话在后台跑、界面靠轮询看结果)时按钮也显示「停止」:
 *  多会话并行之后,用户随时可能切到一个后台运行的会话上,不给停止就只能干等。
 *
 *  **运行中也能发消息**(`busy`):文本框不再禁用 —— 用户打的字可以发出去,后端把
 *  它当成「排队」(等这一轮跑完)或「插队」(尽快停下当前执行,新消息接着跑)。
 *  Enter = 排队,⌘/Ctrl+Enter 或「插队」按钮 = 插队(见 hooks/useChatRun)。
 *
 *  **幽灵补全**(`suggestion`):文本框下面叠一层「镜像层」(`.composer-ghost`)——
 *  已输入的文本透明、补全的那段是灰字,看起来就像字已经在那儿了。为什么用镜像层而不是
 *  直接改 textarea 的值:textarea 没法只给后半截上灰色,Tab 接受时要真的写进输入框。
 *  键盘:Tab / →(光标在末尾)接受,Esc 忽略。
 *
 *  两个菜单:开头打 `/` 选技能,任意位置打 `@` 引用文件,键盘操作相同。
 */

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { ClipboardEvent, DragEvent, MutableRefObject, ReactNode } from "react";
import { MAX_ATTACHMENTS } from "../constants";
import type { PendingImage } from "../hooks/useAttachments";
import type { FileMentions } from "../hooks/useFileMentions";
import type { SlashCommands } from "../hooks/useSlashCommands";
import { MentionMenu } from "./MentionMenu";
import { SlashMenu } from "./SlashMenu";
import { PaperclipIcon } from "./icons";

/** 文本框自动增高的上限(超过就内部滚动) */
const MAX_TEXTAREA_HEIGHT = 220;

type Props = {
  input: string;
  setInput: (value: string) => void;
  /** 幽灵补全:紧接在草稿后面显示的灰字(空串 = 没有) */
  suggestion: string;
  onAcceptSuggestion: () => void;
  onDismissSuggestion: () => void;
  /** 输入法正在组合(拼音)时的标志:组合中不显示补全、也不拿它去问模型 */
  composingRef: MutableRefObject<boolean>;
  images: PendingImage[];
  streaming: boolean;
  stopping: boolean;
  remoteRunning: boolean;
  fileInputRef: { current: HTMLInputElement | null };
  onPaste: (e: ClipboardEvent<HTMLTextAreaElement>) => void;
  onDrop: (e: DragEvent<HTMLElement>) => void;
  onPickFiles: (files: FileList | null) => void;
  onRemoveImage: (id: string) => void;
  /** 发送:mode 只在会话正在运行时有用(queue = 排队 / interrupt = 插队) */
  onSend: (mode?: "enqueue" | "interrupt") => void;
  onStop: () => void;
  /** 输入框的斜杠命令(技能)菜单状态与动作(见 hooks/useSlashCommands) */
  slash: SlashCommands;
  /** `@` 文件菜单(见 hooks/useFileMentions) */
  mention: FileMentions;
  /** 输入卡片下方的会话级工具条(人工审批 / 思考强度 / 压缩 / 摘要) */
  tools?: ReactNode;
};

export function Composer(props: Props) {
  const busy = props.streaming || props.remoteRunning;
  // 运行中也能发(后端会把消息排队 / 插队),所以不再要求 !remoteRunning
  const hasContent = Boolean(props.input.trim()) || props.images.length > 0;
  const canSend = hasContent;
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const ghostRef = useRef<HTMLDivElement | null>(null);
  // 输入法组合中(打拼音还没选字):这时候的草稿是拼音,不该拿去补全
  const [composing, setComposing] = useState(false);
  // 斜杠命令菜单:输入法组合中不弹(那会儿的字母是拼音);运行中发的消息不展开技能,也不弹
  const showSlash = props.slash.open && !busy && !composing;
  // 排队和插队的消息同样附带文件,所以运行中也弹
  const showMention = props.mention.open && !showSlash && !composing;
  const showGhost = Boolean(props.suggestion) && !busy && !composing && !showMention;
  // 选中引用后光标要落在插入内容后面,得等受控的 value 写进 DOM 再设
  const pendingCaretRef = useRef<number | null>(null);

  useLayoutEffect(() => {
    const caret = pendingCaretRef.current;
    if (caret === null) return;
    pendingCaretRef.current = null;
    textareaRef.current?.setSelectionRange(caret, caret);
  }, [props.input]);

  const chooseMention = (index: number) => {
    pendingCaretRef.current = props.mention.choose(index);
  };
  const menu = showSlash ? props.slash : showMention ? props.mention : null;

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
      {showMention && (
        <MentionMenu
          items={props.mention.items}
          index={props.mention.index}
          loading={props.mention.loading}
          onHover={props.mention.hover}
          onChoose={chooseMention}
        />
      )}

      {showSlash && (
        <SlashMenu
          items={props.slash.items}
          index={props.slash.index}
          query={props.slash.query ?? ""}
          onHover={props.slash.hover}
          onChoose={props.slash.choose}
        />
      )}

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
        <div className="composer-input">
          {/* 幽灵补全的镜像层:已输入的文本透明(由下面的 textarea 显示),补全那段是灰字。
              字体/行高/内边距必须和 textarea 完全一致,否则灰字会错位。 */}
          {showGhost && (
            <div className="composer-ghost" aria-hidden="true" ref={ghostRef}>
              <span>{props.input}</span>
              <span className="composer-ghost-rest">{props.suggestion}</span>
            </div>
          )}
          <textarea
            ref={textareaRef}
            value={props.input}
            onChange={(e) => {
              props.setInput(e.target.value);
              props.mention.setCaret(e.target.selectionStart);
            }}
            onSelect={(e) => props.mention.setCaret(e.currentTarget.selectionStart)}
            onPaste={props.onPaste}
            onScroll={(e) => {
              // 文本超过 MAX_TEXTAREA_HEIGHT 后 textarea 会内部滚动:镜像层得跟着滚
              const ghost = ghostRef.current;
              if (ghost) ghost.scrollTop = e.currentTarget.scrollTop;
            }}
            onCompositionStart={() => {
              props.composingRef.current = true;
              setComposing(true);
            }}
            onCompositionEnd={() => {
              props.composingRef.current = false;
              setComposing(false);
            }}
            onKeyDown={(e) => {
              const el = e.currentTarget;
              const atEnd = el.selectionStart === el.value.length && el.selectionEnd === el.value.length;
              // 菜单开着时,方向键/回车/Tab/Esc 归菜单(输入法组合中不拦)
              if (menu && !e.nativeEvent.isComposing) {
                const hasItems = menu.items.length > 0;
                if (hasItems && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
                  e.preventDefault();
                  menu.move(e.key === "ArrowDown" ? 1 : -1);
                  return;
                }
                // Shift+Enter 留给换行,运行中的 Ctrl/⌘+Enter 仍然插队。
                const plain = !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey;
                if (hasItems && plain && (e.key === "Enter" || e.key === "Tab")) {
                  e.preventDefault();
                  if (showSlash) props.slash.choose(menu.index);
                  else chooseMention(menu.index);
                  return;
                }
                if (e.key === "Escape") {
                  e.preventDefault();
                  menu.dismiss();
                  return;
                }
                // 没有候选时回车照常发送(「/usr/bin/python 报错」这种普通消息不该被挡住)
              }
              // 有补全时:Tab / 光标在末尾按 → 接受,Esc 忽略(输入法组合中不拦)
              if (showGhost && !e.nativeEvent.isComposing) {
                if ((e.key === "Tab" && !e.shiftKey) || (e.key === "ArrowRight" && atEnd)) {
                  e.preventDefault();
                  props.onAcceptSuggestion();
                  return;
                }
                if (e.key === "Escape") {
                  e.preventDefault();
                  props.onDismissSuggestion();
                  return;
                }
              }
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                // 运行中:Enter = 排队(等这一轮跑完),⌘/Ctrl+Enter = 插队(尽快停下当前执行)
                props.onSend(busy && (e.metaKey || e.ctrlKey) ? "interrupt" : "enqueue");
              }
            }}
            placeholder={
              busy
                ? "补充消息…"
                : props.images.length > 0
                  ? "给图片补充说明（可留空）"
                  : "输入消息，@ 引用文件，/ 选技能，可粘贴图片"
            }
            rows={1}
          />
        </div>

        <div className="composer-bar">
          <button
            className="composer-icon-btn"
            onClick={() => props.fileInputRef.current?.click()}
            disabled={busy || props.images.length >= MAX_ATTACHMENTS}
            title={`添加图片(JPEG/PNG/GIF/WebP,最多 ${MAX_ATTACHMENTS} 张)`}
            aria-label="添加图片"
          >
            <PaperclipIcon size={16} />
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
            {busy
              ? "Enter 等当前回复完成 · ⌘/Ctrl+Enter 优先处理"
              : showGhost
                ? "Tab / → 接受补全 · Esc 忽略"
                : "Enter 发送 · Shift+Enter 换行"}
          </span>
          {props.streaming || props.remoteRunning ? (
            <>
              <button
                className="send-btn queue-btn"
                onClick={() => props.onSend("enqueue")}
                disabled={!canSend}
                title="等当前回复完成后再处理"
              >
                稍后处理
              </button>
              <button
                className="send-btn"
                onClick={() => props.onSend("interrupt")}
                disabled={!canSend}
                title="当前步骤收尾后优先处理这条消息"
              >
                优先处理
              </button>
              <button className="stop-btn" onClick={props.onStop} disabled={props.stopping}>
                {props.stopping ? "正在停止…" : "■ 停止"}
              </button>
            </>
          ) : (
            <button className="send-btn" onClick={() => props.onSend("enqueue")} disabled={!canSend}>
              发送
            </button>
          )}
        </div>
      </div>

      {props.tools}
    </footer>
  );
}

/** 输入框上方的 `@` 文件菜单,外观沿用斜杠命令菜单(见 SlashMenu),每条一行。 */

import { useEffect, useRef } from "react";
import { baseName, FileIcon } from "./code/FileIcon";

type Props = {
  items: string[];
  index: number;
  loading: boolean;
  onHover: (index: number) => void;
  onChoose: (index: number) => void;
};

export function MentionMenu({ items, index, loading, onHover, onChoose }: Props) {
  const listRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const active = listRef.current?.children[index] as HTMLElement | undefined;
    active?.scrollIntoView({ block: "nearest" });
  }, [index, items.length]);

  if (items.length === 0) {
    return (
      <div className="slash-menu" role="listbox" aria-label="引用文件">
        <div className="slash-empty">
          {loading ? "读取文件列表…" : "没有匹配的文件(回车照常发送这条消息)"}
        </div>
      </div>
    );
  }
  return (
    <div className="slash-menu mention-menu">
      <div className="slash-list" role="listbox" aria-label="引用文件" ref={listRef}>
        {items.map((path, i) => {
          const isDir = path.endsWith("/");
          const bare = isDir ? path.slice(0, -1) : path;
          const name = baseName(bare);
          return (
            <button
              key={path}
              type="button"
              role="option"
              aria-selected={i === index}
              className={`slash-item ${i === index ? "active" : ""}`}
              title={path}
              onMouseEnter={() => onHover(i)}
              onMouseDown={(e) => {
                e.preventDefault(); // 别让 textarea 失焦
                onChoose(i);
              }}
            >
              {isDir ? (
                <span className="code-file-icon" aria-hidden="true">
                  ▸
                </span>
              ) : (
                <FileIcon name={name} />
              )}
              <span className="slash-name">{isDir ? `${name}/` : name}</span>
              <span className="slash-desc">{bare.slice(0, -name.length - 1)}</span>
            </button>
          );
        })}
      </div>
      <div className="slash-foot">↑↓ 选择 · Enter / Tab 引用 · Esc 关闭</div>
    </div>
  );
}

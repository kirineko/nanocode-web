/** 输入框上方的斜杠命令(技能)菜单。
 *
 *  只在「输入框里正在打 `/xxx`」时出现(见 utils/slashCommands.ts: commandQuery);选中哪条
 *  就把输入框换成 `/name `,真正的展开在后端(把 SKILL.md 正文塞进这一条消息)。
 *
 *  结构分两块:**滚动区**(`.slash-list`,只放候选)+ **固定的底部提示**(`.slash-foot`)。
 *  提示不能放在滚动区里 —— 候选超过一屏时它就滚到看不见的地方了(实测 14 个 skill、
 *  300px 高的菜单里只露出 6 条,提示永远看不到)。
 *
 *  候选高度固定(见 styles/composer.css 的 --slash-item-h),所以滚动区的 max-height 可以按整条数
 *  算 —— 否则最后一条会被切掉半截,看着像坏了。
 *
 *  鼠标用 `onMouseDown` 而不是 `onClick` + `preventDefault`:点菜单时 textarea 不能失焦,
 *  否则选完还得再点回输入框才能接着打字。
 */

import { useEffect, useRef } from "react";
import type { ReactNode } from "react";
import type { SlashCommand } from "../types";

type Props = {
  items: SlashCommand[];
  /** 当前高亮的下标(键盘/鼠标共用) */
  index: number;
  /** 正在输入的命令前缀(空串 = 刚敲下 `/`,列出全部) */
  query: string;
  onHover: (index: number) => void;
  onChoose: (index: number) => void;
};

/** 把名字里命中的那一段加粗(匹配的是子串,所以直接找位置;找不到就原样) */
function highlight(name: string, query: string): ReactNode {
  const q = query.trim().toLowerCase();
  if (!q) return name;
  const at = name.toLowerCase().indexOf(q);
  if (at < 0) return name;
  return (
    <>
      {name.slice(0, at)}
      <mark>{name.slice(at, at + q.length)}</mark>
      {name.slice(at + q.length)}
    </>
  );
}

export function SlashMenu({ items, index, query, onHover, onChoose }: Props) {
  const listRef = useRef<HTMLDivElement | null>(null);

  // 键盘把高亮移到可见区外时滚过去(菜单超过一屏时,不滚就看不见选了哪条)
  useEffect(() => {
    const list = listRef.current;
    if (!list) return;
    const active = list.children[index] as HTMLElement | undefined;
    active?.scrollIntoView({ block: "nearest" });
  }, [index, items.length]);

  if (items.length === 0) {
    return (
      <div className="slash-menu" role="listbox" aria-label="技能">
        <div className="slash-empty">没有匹配的技能(回车照常发送这条消息)</div>
      </div>
    );
  }
  return (
    <div className="slash-menu">
      <div className="slash-list" role="listbox" aria-label="技能" ref={listRef}>
        {items.map((item, i) => (
          <button
            key={item.name}
            type="button"
            role="option"
            aria-selected={i === index}
            className={`slash-item ${i === index ? "active" : ""}`}
            onMouseEnter={() => onHover(i)}
            onMouseDown={(e) => {
              e.preventDefault(); // 别让 textarea 失焦
              onChoose(i);
            }}
          >
            <span className="slash-name">/{highlight(item.name, query)}</span>
            <span className="slash-desc" title={item.description}>
              {item.description}
            </span>
          </button>
        ))}
      </div>
      <div className="slash-foot">↑↓ 选择 · Enter / Tab 确认 · Esc 关闭</div>
    </div>
  );
}

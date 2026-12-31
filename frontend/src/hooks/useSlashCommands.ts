/** 输入框的斜杠命令(技能)菜单:拉列表、匹配、键盘选、写回输入框。
 *
 *  三个刻意的取舍:
 *    - **列表按工作区缓存**(模块级 Map):切来切去不用每次等一次网络往返,菜单立刻能弹;
 *      菜单**每次弹出来时后台刷新一次**(刚装好的 skill 不用刷新页面);
 *    - **Esc 关掉的这次输入不再自动弹**(记下那个输入串):`/usr/bin/python` 这种不是命令的
 *      东西,关一次就别再烦人;
 *    - **匹配/排序在前端**(见 utils/slashCommands.ts):每敲一个字都要立刻出结果。
 */

import { useEffect, useMemo, useState } from "react";
import { fetchSkills } from "../api";
import type { SlashCommand } from "../types";
import { applyCommand, commandQuery, rankCommands } from "../utils/slashCommands";

export type SlashCommands = {
  /** 输入框里正在打的命令前缀(空串 = 刚敲下 `/`);null = 不是斜杠命令 */
  query: string | null;
  /** 按匹配分排好的候选(空查询 = 全部,按名字) */
  items: SlashCommand[];
  /** 当前高亮下标 */
  index: number;
  /** 菜单要不要显示(Esc 关掉的那次输入除外) */
  open: boolean;
  /** 这个工作区装的所有 skill 名(历史消息给 `/name` 上芯片时用) */
  names: Set<string>;
  /** 上下移动高亮(循环) */
  move: (delta: number) => void;
  /** 鼠标移到第 i 条(只改高亮) */
  hover: (index: number) => void;
  /** 选中第 i 条:输入框换成 `/name ` */
  choose: (index: number) => void;
  /** Esc:这次输入不再自动弹 */
  dismiss: () => void;
};

/** workspace → skill 列表。切来切去不重复等网络(切走再回来立刻有菜单) */
const CACHE = new Map<string, SlashCommand[]>();
const EMPTY: SlashCommand[] = [];

function sameCommands(a: SlashCommand[], b: SlashCommand[]): boolean {
  return (
    a.length === b.length &&
    a.every((item, i) => item.name === b[i].name && item.description === b[i].description)
  );
}

export function useSlashCommands(
  input: string,
  setInput: (value: string) => void,
  /** 当前工作区(绝对路径;空串 = 默认工作区,技能列表按它取) */
  workspace: string,
): SlashCommands {
  const [skills, setSkills] = useState<SlashCommand[]>(() => CACHE.get(workspace) ?? EMPTY);
  const [index, setIndex] = useState(0);
  // 被 Esc 关掉的那个输入串:同一个串不再自动弹菜单
  const [dismissed, setDismissed] = useState<string | null>(null);

  // 换工作区:先用缓存(立刻有),下面那个 effect 负责拉最新
  useEffect(() => {
    setSkills(CACHE.get(workspace) ?? EMPTY);
  }, [workspace]);

  const query = commandQuery(input);
  const open = query !== null && dismissed !== input;

  /** 拉到的最新列表 → 缓存 + state(一模一样就不要 setState,免得白重渲染) */
  const apply = (list: SlashCommand[]) => {
    CACHE.set(workspace, list);
    setSkills((current) => (sameCommands(current, list) ? current : list));
  };

  // 进页面 / 换工作区就拉一次:历史消息里的 `/name` 芯片也要认得出技能名,不能等用户
  // 先敲一次 `/` 才有数据
  useEffect(() => {
    let alive = true;
    fetchSkills(workspace)
      .then((list) => {
        if (alive) apply(list);
      })
      .catch(() => {}); // 拿不到就当没有技能:菜单不弹,不弹错
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workspace]);

  // 菜单每次弹出来再刷新一次:刚装进 skills 目录的 skill 不用刷新页面就能看见
  useEffect(() => {
    if (!open) return;
    let alive = true;
    fetchSkills(workspace)
      .then((list) => {
        if (alive) apply(list);
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, workspace]);

  const items = useMemo(() => rankCommands(skills, query ?? ""), [skills, query]);
  const names = useMemo(() => new Set(skills.map((skill) => skill.name)), [skills]);

  // 查询串变了就回到第一条:不然打完 `/w` 高亮还停在上一次的第 5 条
  useEffect(() => setIndex(0), [query]);

  // 不是命令了(敲了空格 / 删掉了 `/`):把「Esc 关过」的记录也清掉
  useEffect(() => {
    if (query === null) setDismissed(null);
  }, [query]);

  const active = items.length ? Math.min(index, items.length - 1) : 0;

  const move = (delta: number) => {
    if (!items.length) return;
    setIndex((active + delta + items.length) % items.length);
  };

  const choose = (i: number) => {
    const command = items[i];
    if (!command) return;
    setInput(applyCommand(command.name));
    setIndex(0);
  };

  return {
    query,
    items,
    index: active,
    open,
    names,
    move,
    hover: setIndex,
    choose,
    dismiss: () => setDismissed(input),
  };
}

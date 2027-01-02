/** 终端会话。放在组件外:关掉代码面板、切换工作区时 shell 继续跑,再打开原样接上。
 *  连接和页面同生命周期,刷新页面会结束所有终端。 */

import { FitAddon } from "@xterm/addon-fit";
import { WebLinksAddon } from "@xterm/addon-web-links";
import { Terminal } from "@xterm/xterm";
import type { FontWeight, ITheme } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";
import { useSyncExternalStore } from "react";
import { openSocket } from "../../api";
import { fontFace, readCodeFont } from "./theme";
import type { CodeFont } from "./theme";

const IS_MAC = /Mac|iPhone|iPad/.test(navigator.platform);
// 内置的编程字体没有提示符主题用的图标,本机装了 Nerd Font 时用它补上
const ICON_FONTS =
  '"0xProto Nerd Font Mono", "Symbols Nerd Font Mono", "GeistMono Nerd Font Mono", "MesloLGS NF", "JetBrainsMono Nerd Font Mono"';

/** 与界面一致的 GitHub 浅色终端配色 */
const THEME: ITheme = {
  background: "#ffffff",
  foreground: "#1f2328",
  cursor: "#0969da",
  selectionBackground: "#b6d6fd",
  black: "#24292f",
  red: "#cf222e",
  green: "#116329",
  yellow: "#7d4e00",
  blue: "#0969da",
  magenta: "#8250df",
  cyan: "#1b7c83",
  white: "#6e7781",
  brightBlack: "#57606a",
  brightRed: "#a40e26",
  brightGreen: "#1a7f37",
  brightYellow: "#633c01",
  brightBlue: "#218bff",
  brightMagenta: "#a475f9",
  brightCyan: "#3192aa",
  brightWhite: "#8c959f",
};

export type Session = {
  id: number;
  workspace: string;
  kind: "shell" | "run";
  title: string;
  /** 打开时激活的 Python 环境名,没激活为空 */
  env: string;
  ended: boolean;
  term: Terminal;
  fit: FitAddon;
  host: HTMLDivElement;
  socket: WebSocket | null;
  pending: string[];
};

export type Group = {
  sessions: Session[];
  active: number;
  open: boolean;
  /** 面板下次挂上终端时要不要拿走焦点 */
  focus: boolean;
  focusTick: number;
};

const groups = new Map<string, Group>();
const listeners = new Set<() => void>();
let version = 0;
let nextId = 0;

function notify() {
  version++;
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function groupOf(workspace: string): Group {
  let group = groups.get(workspace);
  if (!group) {
    group = { sessions: [], active: 0, open: false, focus: false, focusTick: 0 };
    groups.set(workspace, group);
  }
  return group;
}

export function useTerminals(workspace: string): Group {
  useSyncExternalStore(subscribe, () => version);
  return groupOf(workspace);
}

export function activeSession(workspace: string): Session | undefined {
  const group = groupOf(workspace);
  return group.sessions.find((session) => session.id === group.active);
}

function fontSettings(font: CodeFont) {
  return {
    fontFamily: `${fontFace(font)}, ${ICON_FONTS}, Menlo, Consolas, monospace`,
    // 终端里一行的信息比代码长,比编辑器小两号
    fontSize: Math.max(11, font.size - 2),
    fontWeight: font.weight as FontWeight,
  };
}

export function setTerminalFont(font: CodeFont): void {
  for (const group of groups.values()) {
    for (const session of group.sessions) {
      Object.assign(session.term.options, fontSettings(font));
      fitSession(session);
    }
  }
}

function send(session: Session, message: object) {
  const text = JSON.stringify(message);
  if (session.socket?.readyState === WebSocket.OPEN) session.socket.send(text);
  else if (!session.ended) session.pending.push(text);
}

function finish(session: Session, notice: string) {
  session.ended = true;
  session.pending = [];
  session.term.write(`\r\n\x1b[90m[${notice}]\x1b[0m\r\n`);
  notify();
}

type Control =
  | { type: "ready"; shell: string; env: string; windows: boolean }
  | { type: "exit"; code: number | null }
  | { type: "busy"; path: string }
  | { type: "error"; message: string; recoverable?: boolean };

function receive(session: Session, control: Control) {
  if (control.type === "ready") {
    session.title = control.shell;
    session.env = control.env;
    // ConPTY 自己处理换行重排,告诉 xterm 别再重排一遍
    if (control.windows) session.term.options.windowsPty = { backend: "conpty" };
    notify();
  } else if (control.type === "exit") {
    if (control.code === 0) closeTerminal(session);
    else finish(session, `进程已退出,退出码 ${control.code ?? "未知"}`);
  } else if (control.type === "busy") {
    // 运行终端里还有程序在跑:不往它的输入里打字,另开一个
    const next = create(session.workspace, "run");
    send(next, { type: "run", path: control.path });
  } else if (control.recoverable) {
    session.term.writeln("\r\n[" + control.message + "]");
  } else {
    finish(session, control.message);
  }
}

function connect(session: Session) {
  const query = new URLSearchParams({
    workspace: session.workspace,
    cols: String(session.term.cols),
    rows: String(session.term.rows),
  });
  const socket = openSocket(`/api/terminal/ws?${query}`);
  session.socket = socket;
  socket.binaryType = "arraybuffer";
  socket.onopen = () => {
    for (const text of session.pending) socket.send(text);
    session.pending = [];
  };
  socket.onmessage = (event: MessageEvent<string | ArrayBuffer>) => {
    if (typeof event.data === "string") {
      receive(session, JSON.parse(event.data) as Control);
      return;
    }
    const bytes = new Uint8Array(event.data);
    // 渲染完再确认,服务端按未确认的量控制读取速度
    session.term.write(bytes, () => send(session, { type: "ack", bytes: bytes.length }));
  };
  socket.onclose = () => {
    if (!session.ended) finish(session, "连接已断开");
  };
}

function handleKey(term: Terminal, event: KeyboardEvent): boolean {
  if (event.type !== "keydown") return true;
  if (IS_MAC) {
    if (event.metaKey && event.code === "KeyK") {
      event.preventDefault();
      term.clear();
      return false;
    }
    return true;
  }
  // Windows / Linux:有选区时 Ctrl+C 复制(否则中断),Ctrl+V 走浏览器粘贴
  if (event.ctrlKey && !event.altKey && event.code === "KeyC" && term.hasSelection()) {
    event.preventDefault();
    void navigator.clipboard?.writeText(term.getSelection());
    term.clearSelection();
    return false;
  }
  return !(event.ctrlKey && !event.altKey && event.code === "KeyV");
}

function create(workspace: string, kind: Session["kind"]): Session {
  const term = new Terminal({
    ...fontSettings(readCodeFont()),
    theme: THEME,
    cursorBlink: true,
    scrollback: 5000,
    // 浅色背景上提示符主题常用的淡色看不清,和 VSCode 默认一样拉开对比
    minimumContrastRatio: 4.5,
  });
  const fit = new FitAddon();
  term.loadAddon(fit);
  term.loadAddon(new WebLinksAddon());
  const host = document.createElement("div");
  host.className = "code-terminal-host";
  const session: Session = {
    id: ++nextId,
    workspace,
    kind,
    title: "终端",
    env: "",
    ended: false,
    term,
    fit,
    host,
    socket: null,
    pending: [],
  };
  term.onData((data) => send(session, { type: "input", data }));
  term.onResize(({ cols, rows }) => {
    if (session.socket) send(session, { type: "resize", cols, rows });
  });
  term.attachCustomKeyEventHandler((event) => handleKey(term, event));
  const group = groupOf(workspace);
  group.sessions.push(session);
  group.active = session.id;
  notify();
  return session;
}

export function fitSession(session: Session): void {
  if (session.host.clientWidth > 0 && session.host.clientHeight > 0) session.fit.fit();
}

/** 把会话挂到面板里;第一次挂上、量出行列数之后才连接服务端。 */
export function attach(session: Session, container: HTMLElement): void {
  if (container.firstChild !== session.host) container.replaceChildren(session.host);
  if (!session.term.element) session.term.open(session.host);
  fitSession(session);
  if (!session.socket && !session.ended) connect(session);
}

function requestFocus(group: Group) {
  group.focus = true;
  group.focusTick++;
}

export function newTerminal(workspace: string): void {
  const group = groupOf(workspace);
  group.open = true;
  requestFocus(group);
  create(workspace, "shell");
}

export function selectTerminal(session: Session): void {
  const group = groupOf(session.workspace);
  group.active = session.id;
  requestFocus(group);
  notify();
}

export function showTerminals(workspace: string): void {
  const group = groupOf(workspace);
  if (!group.sessions.length) {
    newTerminal(workspace);
    return;
  }
  group.open = true;
  requestFocus(group);
  notify();
}

export function hideTerminals(workspace: string): void {
  groupOf(workspace).open = false;
  notify();
}

export function closeTerminal(session: Session): void {
  const group = groupOf(session.workspace);
  const index = group.sessions.indexOf(session);
  if (index < 0) return;
  session.ended = true;
  session.socket?.close();
  session.term.dispose();
  session.host.remove();
  group.sessions.splice(index, 1);
  if (group.active === session.id) {
    group.active = group.sessions[Math.min(index, group.sessions.length - 1)]?.id ?? 0;
    requestFocus(group);
  }
  if (!group.sessions.length) group.open = false;
  notify();
}

/** 在「运行」终端里执行文件,没有就开一个。焦点留在编辑器里。 */
export function runInTerminal(workspace: string, path: string): void {
  const group = groupOf(workspace);
  const session =
    [...group.sessions].reverse().find((s) => s.kind === "run" && !s.ended) ?? create(workspace, "run");
  group.active = session.id;
  group.open = true;
  send(session, { type: "run", path });
  notify();
}

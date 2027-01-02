/** AI 灰字补全(DeepSeek FIM):停顿后请求后端,Tab 接受,Esc 忽略,⌘→ 接受一个词。 */

import * as monaco from "monaco-editor/editor/editor.api";

import { completeCode } from "../../api";
import type { Doc } from "./monaco";

// 打字停顿超过它才请求:首字约 0.3s,停顿太短会为马上作废的请求付费
const DEBOUNCE_MS = 200;
// 出错(余额不足、限流、网络)后的静默时间,免得每个停顿都打一次必然失败的请求
const COOLDOWN_MS = 30_000;
const CACHE_SIZE = 32;

export type GhostStatus = { busy: boolean; error: string };

let enabled = false;
let status: GhostStatus = { busy: false, error: "" };
let pausedUntil = 0;
const pending = new Set<AbortController>();
const listeners = new Set<(status: GhostStatus) => void>();

function publish(error = status.error): void {
  const next = { busy: pending.size > 0, error };
  if (next.busy === status.busy && next.error === status.error) return;
  status = next;
  for (const listener of listeners) listener(status);
}

export function onGhostStatus(listener: (status: GhostStatus) => void): () => void {
  listeners.add(listener);
  listener(status);
  return () => listeners.delete(listener);
}

export function setGhostEnabled(next: boolean): void {
  if (next === enabled) return;
  enabled = next;
  pausedUntil = 0;
  publish("");
  if (next) return;
  for (const abort of pending) abort.abort();
  cache = [];
  for (const editor of monaco.editor.getEditors()) editor.trigger("ghost", "editor.action.inlineSuggest.hide", {});
}

type Entry = { uri: string; prefix: string; suffix: string; text: string };
// 新结果在前
let cache: Entry[] = [];

/** 照着灰字往下打、只接受一个词、撤销回原处:结果已经有了,不再请求 */
function recall(uri: string, prefix: string, suffix: string): string | null {
  for (const entry of cache) {
    if (entry.uri !== uri || entry.suffix !== suffix || !prefix.startsWith(entry.prefix)) continue;
    if (prefix === entry.prefix) return entry.text;
    const full = entry.prefix + entry.text;
    if (full.length > prefix.length && full.startsWith(prefix)) return full.slice(prefix.length);
  }
  return null;
}

async function request(
  doc: Doc, uri: string, prefix: string, suffix: string, explicit: boolean, token: monaco.CancellationToken,
) {
  const abort = new AbortController();
  const cancel = token.onCancellationRequested(() => abort.abort());
  pending.add(abort);
  publish();
  try {
    const result = await completeCode({ workspace: doc.workspace, path: doc.path, prefix, suffix, explicit }, abort.signal);
    if (abort.signal.aborted) return "";
    if (!result.ok) throw new Error(result.error || "补全失败");
    const text = result.text ?? "";
    cache = [{ uri, prefix, suffix, text }, ...cache].slice(0, CACHE_SIZE);
    publish("");
    return text;
  } catch (error) {
    if (abort.signal.aborted) return "";
    pausedUntil = Date.now() + COOLDOWN_MS;
    publish(error instanceof Error ? error.message : String(error));
    return "";
  } finally {
    pending.delete(abort);
    publish();
    cancel.dispose();
  }
}

// ty 冷启动可能很慢。只让自动灰字多等一个防抖周期,手动触发不等。
const lookups = new WeakMap<monaco.editor.ITextModel, Promise<unknown>>();

export function trackSuggestions<T>(model: monaco.editor.ITextModel, lookup: Promise<T>): Promise<T> {
  lookups.set(model, lookup);
  return lookup.finally(() => {
    if (lookups.get(model) === lookup) lookups.delete(model);
  });
}

async function waitForSuggestions(lookup: Promise<unknown>): Promise<void> {
  // 等到下一轮事件循环,让 Monaco 先按当前输入过滤候选。确有选中项时它会取消旧的灰字请求。
  await new Promise<void>((resolve) => {
    const timeout = window.setTimeout(resolve, DEBOUNCE_MS);
    const settled = () => {
      window.clearTimeout(timeout);
      window.setTimeout(resolve, 0);
    };
    void lookup.then(settled, settled);
  });
}

export function registerGhostText(docOf: (uri: monaco.Uri) => Doc | undefined): void {
  const empty = { items: [] as monaco.languages.InlineCompletion[] };
  monaco.languages.registerInlineCompletionsProvider("*", {
    debounceDelayMs: DEBOUNCE_MS,
    async provideInlineCompletions(model, position, context, token) {
      const doc = docOf(model.uri);
      if (!enabled || !doc?.editable || doc.missing || token.isCancellationRequested) return empty;
      // 列表预览归 Monaco。选中项还没写入,可能带自动导入、占位符或额外编辑,
      // 此时按假想的前缀续写既浪费请求,也无法保证 Tab 后的光标位置正确。
      if (context.selectedSuggestionInfo) return empty;
      const explicit = context.triggerKind === monaco.languages.InlineCompletionTriggerKind.Explicit;
      const lookup = lookups.get(model);
      if (!explicit && lookup) {
        await waitForSuggestions(lookup);
        if (!enabled || token.isCancellationRequested || model.isDisposed()) return empty;
      }
      // 光标夹在一个词中间时补什么都会和后半个词打架
      const { lineNumber, column } = position;
      if (!explicit && /^[\p{L}\p{N}_]/u.test(model.getLineContent(lineNumber).slice(column - 1))) return empty;
      const LF = monaco.editor.EndOfLinePreference.LF;
      const prefix = model.getValueInRange(new monaco.Range(1, 1, lineNumber, column), LF);
      const last = model.getLineCount();
      const suffix = model.getValueInRange(new monaco.Range(lineNumber, column, last, model.getLineMaxColumn(last)), LF);
      if (!prefix.trim() && !suffix.trim()) return empty;

      const uri = model.uri.toString();
      let text = explicit ? null : recall(uri, prefix, suffix);
      if (text === null) {
        if (!explicit && Date.now() < pausedUntil) return empty;
        text = await request(doc, uri, prefix, suffix, explicit, token);
      }
      if (!text || token.isCancellationRequested) return empty;
      return { items: [{ insertText: text, range: monaco.Range.fromPositions(position) }] };
    },
    disposeInlineCompletions: () => undefined,
  });
}

export function addGhostActions(editor: monaco.editor.IStandaloneCodeEditor): void {
  const suggest = editor.getContribution("editor.contrib.suggestController") as unknown as {
    cancelSuggestWidget?(): void;
    onWillInsertSuggestItem?: monaco.IEvent<unknown>;
  } | null;

  // 直接触发内联模型。重复执行手动补全命令还会重复播报无障碍提示,打断上一次播报。
  const inline = editor.getContribution("editor.contrib.inlineCompletionsController") as unknown as {
    model?: { get(): { stop(): void; trigger(tx: undefined, options: { explicit: boolean }): Promise<void> } | undefined };
  } | null;
  const trigger = (explicit: boolean) => {
    const model = inline?.model?.get();
    if (model?.trigger) void model.trigger(undefined, { explicit });
    else editor.trigger("ghost", "editor.action.inlineSuggest.trigger", { explicit });
  };

  // Monaco 只为 acceptSelectedSuggestion 命令续写,鼠标点选不经过该命令。
  // 等同步的自动导入和片段插入结束后再触发。相同版本和位置的自动请求由 Monaco 合并。
  const insertion = suggest?.onWillInsertSuggestItem?.(() => {
    const model = editor.getModel();
    queueMicrotask(() => {
      if (enabled && model && !model.isDisposed() && editor.getModel() === model && editor.hasTextFocus()) {
        trigger(false);
      }
    });
  });

  // 只关列表会重新触发原位置的自动灰字。先停掉本轮续写,避免用户按两次 Esc。
  const dismiss = editor.addAction({
    id: "graphcode.dismissSuggestions",
    label: "收起候选和灰字",
    keybindings: [monaco.KeyCode.Escape],
    precondition: "editorTextFocus && suggestWidgetVisible",
    run: () => {
      inline?.model?.get()?.stop?.();
      editor.trigger("ghost", "hideSuggestWidget", {});
    },
  });

  // 逐行接受后光标停在下一行行首。Monaco 默认把此时的 Tab 当缩进,
  // 只在这次部分接受后让 Tab 接受剩余灰字,正常编辑时保留原有的缩进和片段跳转。
  const afterLine = editor.createContextKey<boolean>("graphcodeAfterGhostLine", false);
  const moved = editor.onDidChangeCursorPosition(() => afterLine.reset());
  const visible = "editorTextFocus && !editorReadonly && inlineSuggestionVisible && !suggestWidgetVisible";
  const acceptRest = editor.addAction({
    id: "graphcode.acceptGhostRest",
    label: "接受剩余 AI 灰字",
    keybindings: [monaco.KeyCode.Tab],
    precondition: visible + " && graphcodeAfterGhostLine && !editorTabMovesFocus && !inSnippetMode",
    run: () => editor.trigger("ghost", "editor.action.inlineSuggest.commit", {}),
  });

  // 让 Monaco 保留未接受的灰字和撤销边界,逐行确认无需再次调用模型。
  const acceptLine = editor.addAction({
    id: "graphcode.acceptGhostLine",
    label: "接受一行 AI 灰字",
    keybindings: [monaco.KeyMod.Alt | monaco.KeyCode.Enter],
    precondition: visible,
    run: () => {
      editor.trigger("ghost", "editor.action.inlineSuggest.acceptNextLine", {});
      afterLine.set(editor.getPosition()?.column === 1);
    },
  });

  const manual = editor.addAction({
    id: "graphcode.triggerGhost",
    label: "AI 补全",
    keybindings: [monaco.KeyMod.Alt | monaco.KeyCode.Backslash],
    precondition: "!editorReadonly",
    run: () => {
      if (!enabled) return;
      // hideSuggestWidget 命令只在列表已显示时生效,还在等 ty 时也要取消,否则迟到的列表会盖住灰字。
      suggest?.cancelSuggestWidget?.();
      trigger(true);
    },
  });
  editor.onDidDispose(() => {
    insertion?.dispose();
    dismiss.dispose();
    moved.dispose();
    acceptRest.dispose();
    acceptLine.dispose();
    manual.dispose();
  });
}

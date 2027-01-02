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
let pending = 0;
const listeners = new Set<(status: GhostStatus) => void>();

function publish(error = status.error): void {
  const next = { busy: pending > 0, error };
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

async function request(doc: Doc, uri: string, prefix: string, suffix: string, token: monaco.CancellationToken) {
  const abort = new AbortController();
  const cancel = token.onCancellationRequested(() => abort.abort());
  pending++;
  publish();
  try {
    const result = await completeCode({ workspace: doc.workspace, path: doc.path, prefix, suffix }, abort.signal);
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
    pending--;
    publish();
    cancel.dispose();
  }
}

export function registerGhostText(docOf: (uri: monaco.Uri) => Doc | undefined): void {
  const empty = { items: [] as monaco.languages.InlineCompletion[] };
  monaco.languages.registerInlineCompletionsProvider("*", {
    debounceDelayMs: DEBOUNCE_MS,
    async provideInlineCompletions(model, position, context, token) {
      const doc = docOf(model.uri);
      if (!enabled || !doc?.editable || doc.missing || token.isCancellationRequested) return empty;
      const explicit = context.triggerKind === monaco.languages.InlineCompletionTriggerKind.Explicit;
      // 光标夹在一个词中间时补什么都会和后半个词打架
      if (!explicit && /^[\p{L}\p{N}_]/u.test(model.getLineContent(position.lineNumber).slice(position.column - 1))) {
        return empty;
      }
      // 补全列表开着时,只有「选中项再往后续写」的灰字才会显示。片段(函数带括号)续在括号外面没有意义
      const picked = context.selectedSuggestionInfo;
      if (picked?.isSnippetText) return empty;
      const start = picked ? picked.range : monaco.Range.fromPositions(position);
      const end = picked ? monaco.Range.lift(picked.range).getEndPosition() : position;
      const LF = monaco.editor.EndOfLinePreference.LF;
      const head = picked?.text ?? "";
      const prefix = model.getValueInRange(new monaco.Range(1, 1, start.startLineNumber, start.startColumn), LF) + head;
      const last = model.getLineCount();
      const suffix = model.getValueInRange(
        new monaco.Range(end.lineNumber, end.column, last, model.getLineMaxColumn(last)),
        LF,
      );
      if (!prefix.trim() && !suffix.trim()) return empty;

      const uri = model.uri.toString();
      let text = explicit ? null : recall(uri, prefix, suffix);
      if (text === null) {
        if (!explicit && Date.now() < pausedUntil) return empty;
        text = await request(doc, uri, prefix, suffix, token);
      }
      if (!text || token.isCancellationRequested) return empty;
      return { items: [{ insertText: head + text, range: start }] };
    },
    disposeInlineCompletions: () => undefined,
  });
}

export function addGhostActions(editor: monaco.editor.IStandaloneCodeEditor): void {
  editor.addAction({
    id: "graphcode.triggerGhost",
    label: "AI 补全",
    keybindings: [monaco.KeyMod.Alt | monaco.KeyCode.Backslash],
    precondition: "!editorReadonly",
    run: () => editor.trigger("ghost", "editor.action.inlineSuggest.trigger", {}),
  });
}

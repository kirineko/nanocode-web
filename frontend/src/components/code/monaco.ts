/** Monaco(VSCode 的编辑器内核)的一次性初始化、文件模型与保存、Python 语义和补全。
 *  整个目录由 App 懒加载,打开查看器之前不下载。 */

// 语言包必须排在所有 Monaco 模块之前,否则菜单和提示还是英文
import "monaco-editor/nls/lang/zh-cn";
import "monaco-editor/features/register.all";
// register.all 只带按视口请求的语义着色;整篇版本的 provider 要靠它才会被调用
import "monaco-editor/editor/contrib/semanticTokens/browser/documentSemanticTokens";
import * as monaco from "monaco-editor/editor/editor.api";
import { StandaloneServices } from "monaco-editor/editor/standalone/browser/standaloneServices";
import { IStorageService } from "monaco-editor/platform/storage/common/storage";
import { IEditorWorkerService } from "monaco-editor/editor/common/services/editorWorker";
import { FormattingEdit } from "monaco-editor/editor/contrib/format/browser/formattingEdit";
import { conf as pythonConf } from "monaco-editor/languages/definitions/python/python";
import EditorWorker from "monaco-editor/editor/editor.worker?worker";
import { shikiToMonaco, textmateThemeToMonacoTheme } from "@shikijs/monaco";
import { createHighlighterCore } from "shiki/core";
import { createJavaScriptRegexEngine } from "shiki/engine/javascript";
import "@fontsource-variable/jetbrains-mono/wght.css";
import "@fontsource-variable/jetbrains-mono/wght-italic.css";
import "@fontsource/0xproto/400.css";
import "@fontsource/0xproto/400-italic.css";
import "@fontsource/0xproto/700.css";

import { fetchCodeFile, fetchPython, formatCode, lintCode, releaseCodeFile, saveCodeFile } from "../../api";
import type { LintDiagnostic, LspCompletion, LspRange, PythonFeature, PythonQuery, PythonResponse } from "../../api";
import { registerGhostText, trackSuggestions } from "./ghost";
import { classSignature, cleanDoc, formatSignature, shortDetail, sourceFile } from "./pytext";
import { fontFace, readCodeFont, SEMANTIC_MODIFIERS, SEMANTIC_RULES, SEMANTIC_TYPES, THEME } from "./theme";

export { monaco };

// ------------------------------------------------------------------ 语言

const LANGUAGES: { id: string; extensions?: string[]; filenames?: string[] }[] = [
  { id: "python", extensions: [".py", ".pyi", ".pyw"] },
  { id: "typescript", extensions: [".ts", ".mts", ".cts"] },
  { id: "tsx", extensions: [".tsx"] },
  { id: "javascript", extensions: [".js", ".mjs", ".cjs"] },
  { id: "jsx", extensions: [".jsx"] },
  { id: "json", extensions: [".json", ".jsonl"] },
  { id: "jsonc", filenames: ["tsconfig.json"], extensions: [".jsonc"] },
  { id: "toml", extensions: [".toml"], filenames: ["uv.lock"] },
  { id: "yaml", extensions: [".yml", ".yaml"] },
  { id: "markdown", extensions: [".md", ".markdown"] },
  { id: "css", extensions: [".css"] },
  { id: "html", extensions: [".html", ".htm", ".svg"] },
  { id: "shellscript", extensions: [".sh", ".bash", ".zsh"] },
  { id: "ini", extensions: [".ini", ".cfg", ".env"], filenames: [".env", ".gitignore"] },
  { id: "sql", extensions: [".sql"] },
  { id: "dockerfile", filenames: ["Dockerfile"] },
  { id: "diff", extensions: [".diff", ".patch"] },
];

// return/pass/break/continue/raise 之后回车退一级缩进。行里括号没配对(还在多行表达式里)时不退;
// 只认两层嵌套,更深的不匹配,退回默认的保持缩进
const PAIR = String.raw`\((?:[^()]|\([^()]*\))*\)|\[(?:[^\[\]]|\[[^\[\]]*\])*\]|\{(?:[^{}]|\{[^{}]*\})*\}`;
const BLOCK_EXIT = new RegExp(
  String.raw`^\s+(?:(?:return|raise)\b(?:[^()\[\]{}#\\]|${PAIR})*|pass|break|continue)\s*(?:#.*)?$`,
);

async function init(): Promise<void> {
  self.MonacoEnvironment = { getWorker: () => new EditorWorker() };
  for (const language of LANGUAGES) monaco.languages.register(language);
  // 自带括号配对、冒号后回车缩进、按缩进折叠;另外补上「跳出当前块的语句之后回退一级」
  monaco.languages.setLanguageConfiguration("python", {
    ...pythonConf,
    onEnterRules: [
      { beforeText: BLOCK_EXIT, action: { indentAction: monaco.languages.IndentAction.Outdent } },
      ...(pythonConf.onEnterRules ?? []),
    ],
  });

  const highlighter = await createHighlighterCore({
    themes: [import("@shikijs/themes/github-light-default")],
    langs: [
      import("@shikijs/langs/python"),
      import("@shikijs/langs/typescript"),
      import("@shikijs/langs/tsx"),
      import("@shikijs/langs/javascript"),
      import("@shikijs/langs/jsx"),
      import("@shikijs/langs/json"),
      import("@shikijs/langs/jsonc"),
      import("@shikijs/langs/toml"),
      import("@shikijs/langs/yaml"),
      import("@shikijs/langs/markdown"),
      import("@shikijs/langs/css"),
      import("@shikijs/langs/html"),
      import("@shikijs/langs/shellscript"),
      import("@shikijs/langs/ini"),
      import("@shikijs/langs/sql"),
      import("@shikijs/langs/dockerfile"),
      import("@shikijs/langs/diff"),
    ],
    // 不用 oniguruma:省掉一个 600KB 的 wasm
    engine: createJavaScriptRegexEngine({ forgiving: true }),
  });
  shikiToMonaco(highlighter, monaco);

  // @shikijs/monaco 的返回类型指向没安装的 monaco-editor-core,这里换成本地的同名类型
  const theme = textmateThemeToMonacoTheme(
    highlighter.getTheme(THEME),
  ) as unknown as monaco.editor.IStandaloneThemeData;
  monaco.editor.defineTheme(THEME, {
    ...theme,
    // 没匹配到任何规则的字符也要用主题的前景色,而不是 Monaco 默认的纯黑
    rules: [{ token: "", foreground: "1f2328" }, ...theme.rules, ...SEMANTIC_RULES],
    colors: {
      ...theme.colors,
      "editor.lineHighlightBackground": "#f6f8fa",
      "editor.lineHighlightBorder": "#00000000",
      "editorStickyScroll.background": "#ffffff",
      "editorStickyScroll.shadow": "#d1d9e0",
      "editorStickyScrollHover.background": "#f6f8fa",
    },
  });
  monaco.editor.setTheme(THEME);
  registerPythonProviders();
  registerFormatProviders();
  registerGhostText(docOf);
  // 补全旁的说明面板默认收起,只能看到名字;独立版没有对应的编辑器选项,只能写它读的那个存储键(0, 0 = 用户级)
  StandaloneServices.get(IStorageService).store("expandSuggestionDocs", true, 0, 0);
  monaco.editor.registerEditorOpener({
    openCodeEditor(_source, resource, selectionOrPosition) {
      const doc = docOf(resource);
      if (!doc || !opener) return false;
      opener(doc.path, selectionOrPosition);
      return true;
    },
  });

  await loadFont(fontFace(readCodeFont()));
}

// Monaco 默认列表 430、说明面板 330:签名在面板里频繁折行,文档的示例代码被截断
const SUGGEST_LIST_WIDTH = 370;
const SUGGEST_DOCS_WIDTH = 600;

type Size = { width: number; height: number };
type Dimension = Size & { with(width: number): Dimension };
type SuggestWidget = {
  getLayoutInfo(): { defaultSize: Dimension };
  _details: {
    _userSize?: Size;
    _placeAtAnchor(anchor: DOMRect, size: Size, preferAlignAtTop: boolean): void;
    widget: { layout(width: number, height: number): void; _type: HTMLElement; _docs: HTMLElement };
  };
};

/** Monaco 没有开放这两个宽度,只能包装补全部件的内部方法。升级后结构变了就保持默认宽度 */
export function sizeSuggestWidget(editor: monaco.editor.ICodeEditor): void {
  const controller = editor.getContribution("editor.contrib.suggestController") as unknown as {
    widget?: { value?: SuggestWidget };
  } | null;
  const widget = controller?.widget?.value;
  const overlay = widget?._details;
  if (!widget?.getLayoutInfo || !overlay?._placeAtAnchor) return;

  const layoutInfo = widget.getLayoutInfo.bind(widget);
  widget.getLayoutInfo = () => {
    const info = layoutInfo();
    return { ...info, defaultSize: info.defaultSize.with(SUGGEST_LIST_WIDTH) };
  };

  const place = overlay._placeAtAnchor.bind(overlay);
  overlay._placeAtAnchor = (anchor, size, preferAlignAtTop) => {
    // 用户拖过面板就按拖出来的尺寸
    if (!overlay._userSize) {
      const right = document.body.clientWidth - anchor.right - 16;
      // 右边放得下列表那么宽就留在右边,否则交给 Monaco 换到左侧或上下
      const room = right >= anchor.width ? right : anchor.left - 16;
      const width = Math.max(anchor.width, Math.min(SUGGEST_DOCS_WIDTH, room));
      // 面板高度按内容量,要先按新宽度排版再量,否则底部留白
      overlay.widget.layout(width, size.height);
      size = { width, height: overlay.widget._type.clientHeight + overlay.widget._docs.clientHeight };
    }
    place(anchor, size, preferAlignAtTop);
  };
}

/** Monaco 按字体实测字符宽度,字体晚到会让光标和选区错位,换字体后要等它到了再量一次 */
export async function loadFont(face: string): Promise<void> {
  await Promise.all(
    ["400", "700", "italic 400"].map((style) => document.fonts.load(`${style} 16px ${face}`)),
  ).catch(() => undefined);
  monaco.editor.remeasureFonts();
}

let ready: Promise<void> | null = null;
export function setupMonaco(): Promise<void> {
  ready ??= init().catch((error: unknown) => {
    ready = null;
    throw error;
  });
  return ready;
}

type Opener = (path: string, target?: monaco.IRange | monaco.IPosition) => void;
let opener: Opener | null = null;
/** 「跳到定义」「在引用列表里双击」要切标签,由面板接手 */
export function setOpener(next: Opener | null): void {
  opener = next;
}

// ------------------------------------------------------------------ 文件模型

export type Doc = {
  workspace: string;
  path: string;
  version: string;
  external: boolean;
  editable: boolean;
  /** ruff 会采用的项目配置,空串表示没有 */
  ruffConfig: string;
  /** 磁盘上已经删掉了,显示的是旧内容 */
  missing: boolean;
  readError: string;
  generation: number;
  busy: boolean;
  tab: boolean;
  /** 模型停在这个 alternativeVersionId 时与磁盘一致(撤销回来也算没改) */
  savedId: number;
  /** 有未保存的修改时磁盘又变了:磁盘现在的版本号,空串表示文件已删除 */
  conflict: string | null;
  model: monaco.editor.ITextModel;
};

const docs = new Map<string, Doc>();
const loading = new Map<string, Promise<Doc>>();
const workspaceIds = new Map<string, number>();

function docKey(workspace: string, path: string): monaco.Uri {
  let id = workspaceIds.get(workspace);
  if (id === undefined) {
    id = workspaceIds.size;
    workspaceIds.set(workspace, id);
  }
  // 带 authority:外部文件是绝对路径,没有它 "//..." 开头的 URI 不合法
  return monaco.Uri.from({ scheme: "gc", authority: `ws${id}`, path: `/${path}` });
}

export function docOf(uri: monaco.Uri): Doc | undefined {
  return docs.get(uri.toString());
}

export function findDoc(workspace: string, path: string): Doc | undefined {
  return docs.get(docKey(workspace, path).toString());
}

export function loadDoc(workspace: string, path: string): Promise<Doc> {
  const uri = docKey(workspace, path);
  const key = uri.toString();
  const existing = docs.get(key);
  if (existing) return Promise.resolve(existing);
  let pending = loading.get(key);
  if (!pending) {
    pending = fetchCodeFile(workspace, path)
      .then((file) => {
        if (!file.ok) throw new Error(file.error || "读取失败");
        // 服务端会把路径归一化(绝对路径 → 相对路径),以它为准,免得同一个文件开两个标签
        const canonical = docKey(workspace, file.path);
        const known = docs.get(canonical.toString());
        if (known) return known;
        const model = monaco.editor.createModel(file.content ?? "", undefined, canonical);
        model.onDidChangeAttached(() => {
          if (!model.isAttachedToEditor()) scheduleCleanup();
        });
        const doc: Doc = {
          workspace,
          path: file.path,
          version: file.version,
          external: file.external,
          editable: Boolean(file.editable),
          ruffConfig: file.ruff_config ?? "",
          missing: false,
          readError: "",
          generation: 0,
          busy: false,
          tab: false,
          savedId: model.getAlternativeVersionId(),
          conflict: null,
          model,
        };
        docs.set(canonical.toString(), doc);
        return doc;
      })
      .finally(() => loading.delete(key));
    loading.set(key, pending);
  }
  return pending;
}

export function isDirty(doc: Doc): boolean {
  return doc.editable && doc.model.getAlternativeVersionId() !== doc.savedId;
}

/** 剪去相同的首尾,按模型当前的换行符计算位置,避免从 CRLF 中间切开。 */
function changedSpan(model: monaco.editor.ITextModel, text: string) {
  const old = model.getValue();
  const next = text.replace(/\r\n|\r|\n/g, model.getEOL());
  if (old === next) return null;
  const limit = Math.min(old.length, next.length);
  let start = 0;
  while (start < limit && old[start] === next[start]) start++;
  let end = 0;
  while (end < limit - start && old[old.length - 1 - end] === next[next.length - 1 - end]) end++;
  // 不能从 \r\n 中间切开
  while (start > 0 && old[start - 1] === "\r") start--;
  while (end > 0 && old[old.length - end] === "\n" && old[old.length - end - 1] === "\r") end--;
  const range = monaco.Range.fromPositions(
    model.getPositionAt(start),
    model.getPositionAt(old.length - end),
  );
  return { range, text: next.slice(start, next.length - end) };
}

/** 只改有差异的那一段:光标、滚动和折叠留在原处,撤销栈也还在 */
function replaceText(model: monaco.editor.ITextModel, text: string): void {
  const { CRLF, LF } = monaco.editor.EndOfLineSequence;
  model.pushStackElement();
  model.pushEOL(text.includes("\r\n") ? CRLF : LF);
  const edit = changedSpan(model, text);
  if (edit) model.pushEditOperations([], [edit], () => null);
  model.pushStackElement();
}

function markSaved(doc: Doc, version: string, at = doc.model.getAlternativeVersionId()): void {
  doc.readError = "";
  doc.version = version;
  doc.savedId = at;
  doc.conflict = null;
  doc.missing = false;
}

// 语义查询也能触发刷新,必须通知面板同步只读选项和状态栏。
let onChange: ((doc: Doc) => void) | null = null;
export function setDocListener(listener: typeof onChange): void {
  onChange = listener;
}

function applyDisk(doc: Doc, file: { content?: string; editable?: boolean; version: string }): void {
  if (file.content === undefined) return;
  replaceText(doc.model, file.content);
  doc.editable = Boolean(file.editable);
  markSaved(doc, file.version);
}

/** 版本号可能相同(包括删掉又恢复),用请求序号区分乱序响应。 */
export async function refreshDoc(doc: Doc): Promise<void> {
  if (doc.busy || doc.model.isDisposed()) return;
  const generation = ++doc.generation;
  const file = await fetchCodeFile(doc.workspace, doc.path, doc.version).catch((error: unknown) => ({
    ok: false as const, missing: false, error: String(error),
  }));
  if (generation !== doc.generation || doc.model.isDisposed()) return;
  doc.missing = !file.ok && Boolean(file.missing);
  doc.readError = !file.ok && !doc.missing ? file.error || "读取失败" : "";
  doc.conflict = null;
  if (file.ok) doc.ruffConfig = file.ruff_config ?? "";
  if (!file.ok) {
    if (doc.missing && isDirty(doc)) doc.conflict = "";
  } else if (!file.unchanged) {
    if (!isDirty(doc)) applyDisk(doc, file);
    else if (file.editable && file.content === doc.model.getValue()) markSaved(doc, file.version);
    else if (file.version !== doc.version) doc.conflict = file.version;
  }
  onChange?.(doc);
}

/** 保存。error 是保存失败的原因;note 是保存成功但没能格式化的原因。
 *  tidy 时先整理 import 并格式化,失败就按原样保存。磁盘版本对不上时记到 doc.conflict,force 才覆盖 */
export async function saveDoc(doc: Doc, force = false, tidy = false): Promise<{ error: string; note: string }> {
  const done = { error: "", note: "" };
  if (doc.busy || !doc.editable || (!isDirty(doc) && !doc.missing) || (doc.conflict !== null && !force)) return done;
  doc.busy = true;
  doc.generation++;
  const base = doc.conflict ?? (doc.missing ? "" : doc.version);
  try {
    const failed = tidy && canTidy(doc) ? await tidyDoc(doc, { imports: true, layout: true }) : "";
    // 格式化期间标签可能已经被关掉并丢弃了修改
    if (doc.model.isDisposed()) return done;
    const at = doc.model.getAlternativeVersionId();
    const result = await saveCodeFile(doc.workspace, doc.path, doc.model.getValue(), base);
    if (doc.model.isDisposed()) return done;
    if (result.ok) {
      markSaved(doc, result.version ?? "", at);
      return { error: "", note: failed && `已保存,但没有格式化:${failed}` };
    }
    if (result.conflict) {
      doc.readError = "";
      doc.conflict = result.version ?? "";
      doc.missing = doc.conflict === "";
    } else return { error: result.error || "保存失败", note: "" };
  } catch (error) {
    return { error: error instanceof Error ? error.message : String(error), note: "" };
  } finally {
    doc.busy = false;
    scheduleCleanup();
  }
  return done;
}

/** 丢掉编辑内容,换成磁盘上的版本 */
export async function revertDoc(doc: Doc): Promise<void> {
  if (doc.busy) return;
  doc.busy = true;
  doc.generation++;
  const at = doc.model.getVersionId();
  try {
    const file = await fetchCodeFile(doc.workspace, doc.path);
    if (doc.model.isDisposed() || doc.model.getVersionId() !== at) return;
    if (!file.ok || file.content === undefined) throw new Error(file.error || "读取失败");
    applyDisk(doc, file);
    onChange?.(doc);
    await releaseCodeFile(doc.workspace, doc.path);
  } finally {
    doc.busy = false;
    scheduleCleanup();
  }
}

// 引用窗口按 URI 找模型,只保留最近一次查询的目标。等打开标签的微任务完成再回收。
const previews = { definition: new Set<Doc>(), references: new Set<Doc>(), typedef: new Set<Doc>() };
let cleanupPending = false;
export function scheduleCleanup(): void {
  if (cleanupPending) return;
  cleanupPending = true;
  window.setTimeout(() => {
    cleanupPending = false;
    for (const doc of docs.values()) {
      if (doc.tab || doc.busy || doc.model.isAttachedToEditor() || isDirty(doc)) continue;
      if (!Object.values(previews).some((batch) => batch.has(doc))) discardDoc(doc);
    }
  });
}

export function releasePanel(workspace: string): void {
  previews.definition = new Set();
  previews.references = new Set();
  previews.typedef = new Set();
  for (const doc of docs.values()) {
    if (doc.workspace === workspace) doc.tab = false;
  }
  scheduleCleanup();
}

/** 连模型一起丢掉,下次打开重新读盘 */
export function discardDoc(doc: Doc): void {
  const isDirtyBuffer = isDirty(doc);
  for (const batch of Object.values(previews)) batch.delete(doc);
  docs.delete(doc.model.uri.toString());
  doc.model.dispose();
  if (isDirtyBuffer) void releaseCodeFile(doc.workspace, doc.path).catch(() => undefined);
}

// 关面板不丢修改(模型还在内存里),刷新和关标签页会丢,要拦一下
window.addEventListener("beforeunload", (event) => {
  if ([...docs.values()].some(isDirty)) event.preventDefault();
});
window.addEventListener("pagehide", () => {
  // 语言服务器是常驻进程,不撤掉的话它会一直按这份没保存的内容回答
  for (const doc of docs.values()) {
    if (isDirty(doc)) void releaseCodeFile(doc.workspace, doc.path);
  }
});

// ------------------------------------------------------------------ ruff 格式化

export function canTidy(doc: Doc): boolean {
  return doc.editable && /\.pyi?$/i.test(doc.path);
}

type Tidy = { imports?: boolean; layout?: boolean; lines?: [number, number] };

/** 整理后的全文,带上换行符(项目配置可能要求和现在不一样的换行符) */
async function requestTidy(doc: Doc, options: Tidy): Promise<monaco.languages.TextEdit> {
  const request = { workspace: doc.workspace, path: doc.path, content: doc.model.getValue(), ...options };
  const range = doc.model.getFullModelRange();
  const result = await formatCode(request);
  if (!result.ok || result.content === undefined) throw new Error(result.error || "格式化失败");
  const { CRLF, LF } = monaco.editor.EndOfLineSequence;
  return { range, text: result.content, eol: result.content.includes("\r\n") ? CRLF : LF };
}

/** 把整理结果写进编辑器,⌘Z 能撤销。返回没做成的原因(空串 = 做成了) */
async function tidyDoc(doc: Doc, options: Tidy): Promise<string> {
  const version = doc.model.getVersionId();
  // 结果作废时的说法:标签关掉了不用提示,内容改过要告诉用户;null 表示结果还能用
  const stale = () => {
    if (doc.model.isDisposed()) return "";
    return doc.model.getVersionId() === version ? null : "期间内容又改了";
  };
  try {
    const full = await requestTidy(doc, options);
    const early = stale();
    if (early !== null) return early;
    // 整篇替换会把光标甩到文末,交给编辑器的 worker 拆成最小改动
    const worker = StandaloneServices.get(IEditorWorkerService);
    const edits = await worker.computeMoreMinimalEdits(doc.model.uri, [full]);
    const late = stale();
    if (late !== null) return late;
    const editor = monaco.editor.getEditors().find((item) => item.getModel() === doc.model);
    if (editor && edits?.length) FormattingEdit.execute(editor, edits, true);
    else if (!editor) replaceText(doc.model, full.text);
    return "";
  } catch (error) {
    return error instanceof Error ? error.message : String(error);
  }
}

const formatListeners = new Set<(error: string) => void>();
/** 手动格式化、整理 import 的结果(空串 = 成功),提示条用 */
export function onFormatResult(listener: (error: string) => void): () => void {
  formatListeners.add(listener);
  return () => formatListeners.delete(listener);
}

function report(error: string): void {
  for (const listener of formatListeners) listener(error);
}

/** 「格式化文档」「格式化选定内容」走 Monaco 自带的命令,它负责光标、撤销和期间改动的取消 */
function registerFormatProviders(): void {
  const format = async (model: monaco.editor.ITextModel, lines?: [number, number]) => {
    const doc = docOf(model.uri);
    if (!doc || !canTidy(doc)) return [];
    const version = model.getVersionId();
    try {
      const full = await requestTidy(doc, { layout: true, lines });
      if (model.isDisposed() || version !== model.getVersionId()) return [];
      // Monaco 会合并相交的编辑并重算选区。不能给每个选区都返回全文范围,
      // 也不能把局部结果里的换行符应用到整个模型。
      const edit = lines ? changedSpan(model, full.text) : full;
      report("");
      return edit ? [edit] : [];
    } catch (error) {
      report(error instanceof Error ? error.message : String(error));
      return [];
    }
  };
  monaco.languages.registerDocumentFormattingEditProvider("python", {
    displayName: "ruff",
    provideDocumentFormattingEdits: (model) => format(model),
  });
  monaco.languages.registerDocumentRangeFormattingEditProvider("python", {
    displayName: "ruff",
    provideDocumentRangeFormattingEdits(model, range) {
      // 选区停在下一行行首时,那一行不算
      const partial = range.endColumn === 1 && range.endLineNumber > range.startLineNumber;
      return format(model, [range.startLineNumber, range.endLineNumber - (partial ? 1 : 0)]);
    },
  });
}

export function addOrganizeImports(editor: monaco.editor.IStandaloneCodeEditor): void {
  editor.addAction({
    id: "graphcode.organizeImports",
    label: "整理 import",
    keybindings: [monaco.KeyMod.Shift | monaco.KeyMod.Alt | monaco.KeyCode.KeyO],
    contextMenuGroupId: "1_modification",
    contextMenuOrder: 1.4,
    precondition: "editorLangId == python && !editorReadonly",
    async run() {
      const model = editor.getModel();
      const doc = model && docOf(model.uri);
      if (doc && canTidy(doc)) report(await tidyDoc(doc, { imports: true }));
    },
  });
}

// ------------------------------------------------------------------ Python 语义

const statusListeners = new Set<(error: string) => void>();
/** 语义查询失败的原因(空串 = 正常),状态栏用 */
export function onSemanticStatus(listener: (error: string) => void): () => void {
  statusListeners.add(listener);
  return () => statusListeners.delete(listener);
}

async function query(
  model: monaco.editor.ITextModel,
  feature: PythonFeature,
  position?: monaco.Position,
  extra?: Pick<PythonQuery, "trigger" | "retrigger" | "end_line" | "end_character">,
): Promise<{ doc: Doc; data: PythonResponse } | null> {
  const doc = docOf(model.uri);
  if (!doc || doc.missing) return null;
  let data: PythonResponse;
  try {
    data = await fetchPython(feature, {
      workspace: doc.workspace,
      path: doc.path,
      version: doc.version,
      content: isDirty(doc) ? model.getValue() : undefined,
      line: position && position.lineNumber - 1,
      character: position && position.column - 1,
      ...extra,
    });
  } catch (error) {
    data = { ok: false, error: error instanceof Error ? error.message : String(error) };
  }
  if (model.isDisposed()) return null;
  for (const listener of statusListeners) listener(data.ok ? "" : (data.error ?? ""));
  if (data.stale) {
    await refreshDoc(doc);
    return null;
  }
  return data.ok ? { doc, data } : null;
}

function toRange(range: LspRange): monaco.IRange {
  return {
    startLineNumber: range.start.line + 1,
    startColumn: range.start.character + 1,
    endLineNumber: range.end.line + 1,
    endColumn: range.end.character + 1,
  };
}

/** 跳转和引用的目标要先建好模型,Monaco 的预览窗口才读得到内容 */
async function locations(
  model: monaco.editor.ITextModel,
  position: monaco.Position,
  feature: "definition" | "references" | "typedef",
): Promise<monaco.languages.Location[]> {
  const batch = new Set<Doc>();
  previews[feature] = batch;
  scheduleCleanup();
  const found = await query(model, feature, position);
  if (!found || previews[feature] !== batch) return [];
  const results = await Promise.all(
    (found.data.locations ?? []).slice(0, 200).map(async (location) => {
      try {
        const doc = await loadDoc(found.doc.workspace, location.path);
        scheduleCleanup();
        if (model.isDisposed() || previews[feature] !== batch) return null;
        batch.add(doc);
        return { uri: doc.model.uri, range: toRange(location.range) };
      } catch {
        return null;
      }
    }),
  );
  if (previews[feature] !== batch) return [];
  return results.filter((item) => item !== null);
}

type LspSymbol = {
  name: string;
  kind: number;
  range: LspRange;
  selectionRange: LspRange;
  children?: LspSymbol[];
};

function toSymbol(symbol: LspSymbol): monaco.languages.DocumentSymbol {
  return {
    name: symbol.name,
    detail: "",
    // LSP 的 SymbolKind 从 1 起,Monaco 从 0 起
    kind: symbol.kind - 1,
    tags: [],
    range: toRange(symbol.range),
    selectionRange: toRange(symbol.selectionRange),
    children: symbol.children?.map(toSymbol),
  };
}

const symbolCache = new WeakMap<
  monaco.editor.ITextModel,
  { version: number; symbols: Promise<monaco.languages.DocumentSymbol[]> }
>();

const semanticsChanged = new monaco.Emitter<void>();

/** 换了 Python 环境:内容版本没变,但着色和大纲要重新问语言服务器 */
export function refreshSemantics(): void {
  for (const doc of docs.values()) symbolCache.delete(doc.model);
  semanticsChanged.fire();
  inlayChanged.fire();
}

/** 大纲、吸顶标题、面包屑共用一份,按内容版本缓存 */
export function documentSymbols(
  model: monaco.editor.ITextModel,
): Promise<monaco.languages.DocumentSymbol[]> {
  const version = model.getVersionId();
  const cached = symbolCache.get(model);
  if (cached?.version === version) return cached.symbols;
  const symbols = query(model, "symbols").then((found) => {
    if (!found) symbolCache.delete(model);
    return ((found?.data.result ?? []) as LspSymbol[]).map(toSymbol);
  });
  symbolCache.set(model, { version, symbols });
  return symbols;
}

/** ty 的 token 编号换成本地图例的编号,跳过交给语法高亮的类型。LSP 用相对位置编码,要重新累加 */
function remapTokens(data: number[], legend: NonNullable<PythonResponse["legend"]>): Uint32Array {
  const types = legend.tokenTypes.map((name) => SEMANTIC_TYPES.indexOf(name));
  const modifiers = legend.tokenModifiers.map((name) => SEMANTIC_MODIFIERS.indexOf(name));
  const out: number[] = [];
  let line = 0;
  let column = 0;
  let lastLine = 0;
  let lastColumn = 0;
  for (let i = 0; i + 4 < data.length; i += 5) {
    column = data[i] ? data[i + 1] : column + data[i + 1];
    line += data[i];
    const type = types[data[i + 3]] ?? -1;
    if (type < 0) continue;
    let bits = 0;
    modifiers.forEach((target, source) => {
      if (target >= 0 && data[i + 4] & (1 << source)) bits |= 1 << target;
    });
    out.push(line - lastLine, line === lastLine ? column - lastColumn : column, data[i + 2], type, bits);
    lastLine = line;
    lastColumn = column;
  }
  return new Uint32Array(out);
}

// LSP 的 CompletionItemKind 从 1 起按这个顺序编号,Monaco 的编号完全不同
const COMPLETION_KINDS = [
  "Text", "Method", "Function", "Constructor", "Field", "Variable", "Class", "Interface", "Module",
  "Property", "Unit", "Value", "Enum", "Keyword", "Snippet", "Color", "File", "Reference", "Folder",
  "EnumMember", "Constant", "Struct", "Event", "Operator", "TypeParameter",
] as const;

/** ty 给类和模块的类型是 `<class 'X'>` 这种写法 */
function fullDetail(detail: string, name: string): string {
  return formatSignature(detail.replace(/^<(class|module) '(.+)'>$/, "$1 $2"), name);
}

const toEdit = (edit: { range: LspRange; newText: string }) => ({ range: toRange(edit.range), text: edit.newText });

function toCompletion(
  item: LspCompletion,
  range: monaco.IRange,
): monaco.languages.CompletionItem {
  const doc = typeof item.documentation === "object" ? item.documentation.value : item.documentation;
  const kind = COMPLETION_KINDS[(item.kind ?? 1) - 1] ?? "Text";
  return {
    label: {
      label: item.label,
      detail: item.labelDetails?.detail,
      // 自动导入项的模块名已经占了一行的大半,图标又能看出类别
      description: item.labelDetails?.detail ? "" : shortDetail(item.detail ?? "", kind),
    },
    kind: monaco.languages.CompletionItemKind[kind],
    detail: item.detail && fullDetail(item.detail, item.label),
    documentation: doc ? { value: cleanDoc(doc) } : undefined,
    sortText: item.sortText,
    filterText: item.filterText,
    insertText: item.insertText ?? item.label,
    // 函数补全带括号:光标停在括号里,顺手弹出参数提示
    ...(item.insertTextFormat === 2
      ? {
          insertTextRules: monaco.languages.CompletionItemInsertTextRule.InsertAsSnippet,
          command: { id: "editor.action.triggerParameterHints", title: "参数提示" },
        }
      : {}),
    tags: item.tags,
    range,
    additionalTextEdits: item.additionalTextEdits?.map(toEdit),
  };
}

type Origin = { model: monaco.editor.ITextModel; start: monaco.Position };
const origins = new WeakMap<monaco.languages.CompletionItem, Origin>();

/** ty 的类候选只有类名。假装已经写下 `名字(`,问出构造参数和定义在哪个文件 */
async function describeCompletion(
  item: monaco.languages.CompletionItem,
  token: monaco.CancellationToken,
): Promise<monaco.languages.CompletionItem> {
  const origin = origins.get(item);
  const doc = origin && docOf(origin.model.uri);
  if (!origin || !doc || origin.model.isDisposed()) return item;
  const { model, start } = origin;
  const { Class, Function: Func } = monaco.languages.CompletionItemKind;
  if (item.kind !== Class && item.kind !== Func) return item;
  const name = typeof item.label === "string" ? item.label : item.label.label;

  const mark = "\u0000";
  const replaced = model.getWordAtPosition(start)?.endColumn ?? start.column;
  const edits = [
    {
      range: new monaco.Range(start.lineNumber, start.column, start.lineNumber, replaced),
      text: `${name}(${mark})`,
    },
    // 还没 import 的名字要连 import 一起补上,否则解析不到
    ...(item.additionalTextEdits ?? []),
  ]
    .map(({ range, text }) => ({
      from: model.getOffsetAt({ lineNumber: range.startLineNumber, column: range.startColumn }),
      to: model.getOffsetAt({ lineNumber: range.endLineNumber, column: range.endColumn }),
      text: text ?? "",
    }))
    .sort((a, b) => b.from - a.from);
  let content = model.getValue();
  for (const edit of edits) content = content.slice(0, edit.from) + edit.text + content.slice(edit.to);
  const before = content.slice(0, content.indexOf(mark)).split("\n");
  const line = before.length - 1;
  const character = before[line].length;
  const probe = { workspace: doc.workspace, path: doc.path, version: doc.version, content: content.replace(mark, "") };

  try {
    // 停在名字的最后一个字符上
    const onName = { ...probe, line, character: character - 2 };
    const [help, found, hover] = await Promise.all([
      item.kind === Class ? fetchPython("signature", { ...probe, line, character }) : null,
      fetchPython("definition", onName),
      // 自动导入的候选不带文档
      item.documentation ? null : fetchPython("hover", onName),
    ]);
    if (token.isCancellationRequested) return item;
    const signatures = (help?.result as LspSignatureHelp | null | undefined)?.signatures ?? [];
    const location = found.locations?.[0];
    // 悬停内容是「类型代码块 --- 文档」,类型上面已经有了
    const hovered = (hover?.result as { contents: { value: string } } | null | undefined)?.contents.value;
    const text =
      typeof item.documentation === "object"
        ? item.documentation.value
        : (item.documentation ?? cleanDoc(hovered?.split("\n---\n").slice(1).join("\n---\n") ?? ""));
    const where = location ? `\`${sourceFile(location.path)}\`` : "";
    return {
      ...item,
      detail: item.kind === Class ? classSignature(name, signatures.map((s) => s.label)) : item.detail,
      documentation: { value: [where, text].filter(Boolean).join("\n\n") },
    };
  } catch {
    return item;
  } finally {
    // 让服务器丢掉这份假想的内容,下一次查询会带上真实内容
    void releaseCodeFile(doc.workspace, doc.path).catch(() => undefined);
  }
}

type LspDoc = string | { value: string } | undefined;
type LspSignatureHelp = {
  signatures: {
    label: string;
    documentation?: LspDoc;
    parameters?: { label: string | [number, number]; documentation?: LspDoc }[];
    activeParameter?: number;
  }[];
  activeSignature?: number;
  activeParameter?: number;
};

const markdown = (doc: LspDoc) =>
  doc ? { value: cleanDoc(typeof doc === "object" ? doc.value : doc) } : undefined;

type LspDiagnostic = {
  range: LspRange;
  severity?: number;
  code?: string | number;
  message: string;
  tags?: number[];
};

/** 最近一次 ruff 检查的结果,快速修复从这里取;内容版本对不上就作废 */
const lintResults = new WeakMap<monaco.editor.ITextModel, { version: number; items: LintDiagnostic[] }>();

// 没用到的东西画成淡色,和 VSCode 一样
const UNUSED_CODES = new Set(["F401", "F841"]);

/** 把 ty 的诊断和 ruff 的告警画成波浪线。只查能改的 Python 文件:依赖库里的告警看了也没法处理 */
export async function diagnose(model: monaco.editor.ITextModel): Promise<void> {
  const doc = docOf(model.uri);
  if (model.getLanguageId() !== "python" || !doc?.editable) return;
  const version = model.getVersionId();
  // 请求期间又改过了,行列号已经对不上,等下一次
  const stale = () => model.isDisposed() || model.getVersionId() !== version;
  const { Error, Warning, Info, Hint } = monaco.MarkerSeverity;
  // 两边独立显示,只有 ty 确实报了同一位置的同类错误才去重。
  let style: LintDiagnostic[] | undefined;
  const covered = new Set<string>();
  const location = (code: string, range: LspRange) => `${code}:${range.start.line}:${range.start.character}`;
  const checkTypes = async () => {
    const found = await query(model, "diagnostics");
    if (stale()) return;
    const diagnostics = (found?.data.result ?? []) as LspDiagnostic[];
    for (const item of diagnostics) {
      if (item.code === "unresolved-reference") covered.add(location("F821", item.range));
      if (item.code === "invalid-syntax") covered.add(location("invalid-syntax", item.range));
    }
    const severities = [Error, Warning, Info, Hint];
    monaco.editor.setModelMarkers(
      model,
      "ty",
      diagnostics.map((item) => ({
        ...toRange(item.range),
        severity: severities[(item.severity ?? 1) - 1],
        message: item.message,
        code: item.code === undefined ? undefined : String(item.code),
        source: "ty",
        tags: item.tags,
      })),
    );
    if (style && covered.size) showStyle(style);
  };
  const checkStyle = async () => {
    const found = await lintCode({ workspace: doc.workspace, path: doc.path, content: model.getValue() }).catch(
      () => null,
    );
    if (stale()) return;
    style = found?.result ?? [];
    showStyle(style);
  };
  const showStyle = (all: LintDiagnostic[]) => {
    const items = all.filter((item) => !covered.has(location(item.code === "E999" ? "invalid-syntax" : item.code, item.range)));
    lintResults.set(model, { version, items });
    monaco.editor.setModelMarkers(
      model,
      "ruff",
      items.map((item) => ({
        ...toRange(item.range),
        severity: Warning,
        message: item.message,
        code: item.url ? { value: item.code, target: monaco.Uri.parse(item.url) } : item.code,
        source: "ruff",
        tags: UNUSED_CODES.has(item.code) ? [monaco.MarkerTag.Unnecessary] : undefined,
      })),
    );
  };
  await Promise.all([checkTypes(), checkStyle()]);
}

type LspAction = { title: string; edits: { range: LspRange; newText: string }[] };

function quickFix(
  model: monaco.editor.ITextModel,
  title: string,
  edits: { range: monaco.IRange; text: string }[],
  markers: monaco.editor.IMarkerData[],
): monaco.languages.CodeAction {
  const versionId = model.getVersionId();
  return {
    title,
    kind: "quickfix",
    diagnostics: markers,
    edit: { edits: edits.map((textEdit) => ({ resource: model.uri, textEdit, versionId })) },
  };
}

async function codeActions(
  model: monaco.editor.ITextModel,
  markers: monaco.editor.IMarkerData[],
): Promise<monaco.languages.CodeAction[]> {
  if (!docOf(model.uri)?.editable) return [];
  const actions: monaco.languages.CodeAction[] = [];
  const lint = lintResults.get(model);
  const version = model.getVersionId();
  const ruff = lint && lint.version === version ? lint.items : [];
  const ignores: monaco.languages.CodeAction[] = [];
  for (const marker of markers) {
    if (marker.source !== "ruff") continue;
    const code = typeof marker.code === "object" ? marker.code.value : marker.code;
    const item = ruff.find((entry) => {
      const range = toRange(entry.range);
      return entry.code === code && monaco.Range.equalsRange(range, marker);
    });
    if (!item) continue;
    if (item.fix) {
      const title = item.fix.safe ? `ruff: ${item.fix.title}` : `ruff: ${item.fix.title}(可能改变行为)`;
      actions.push(quickFix(model, title, item.fix.edits.map(toEdit), [marker]));
    }
    if (item.ignore) {
      ignores.push(quickFix(model, `ruff: 忽略本行 ${item.code}`, [toEdit(item.ignore)], [marker]));
    }
  }
  const typed = markers.filter((marker) => marker.source === "ty");
  if (typed.length) {
    const span = typed.reduce((all, marker) => monaco.Range.plusRange(all, marker), monaco.Range.lift(typed[0]));
    const found = await query(model, "actions", span.getStartPosition(), {
      end_line: span.endLineNumber - 1,
      end_character: span.endColumn - 1,
    });
    if (found && model.getVersionId() === version) {
      for (const action of (found.data.result ?? []) as LspAction[]) {
        const edits = action.edits.map(toEdit);
        const title = action.title
          .replace(/^import /, "导入 ")
          .replace(/^Ignore '(.+)' for this line$/, "ty: 忽略本行 $1");
        const fix = quickFix(model, title, edits, typed);
        (action.title.startsWith("Ignore ") ? ignores : actions).push(fix);
      }
    }
  }
  // 「忽略」类放最后,别让回车默认选中它
  return [...actions, ...ignores];
}

const inlayChanged = new monaco.Emitter<void>();
type LspHint = {
  position: { line: number; character: number };
  label: string;
  kind?: number;
  paddingLeft: boolean;
  paddingRight: boolean;
};

function registerPythonProviders(): void {
  const languages = monaco.languages;
  languages.registerDocumentSemanticTokensProvider("python", {
    onDidChange: semanticsChanged.event,
    getLegend: () => ({
      tokenTypes: SEMANTIC_TYPES.map((name) => `py_${name}`),
      tokenModifiers: SEMANTIC_MODIFIERS,
    }),
    async provideDocumentSemanticTokens(model) {
      const found = await query(model, "tokens");
      if (!found?.data.legend) return null;
      return { data: remapTokens(found.data.data ?? [], found.data.legend) };
    },
    releaseDocumentSemanticTokens: () => undefined,
  });
  languages.registerCompletionItemProvider("python", {
    triggerCharacters: [".", '"', "'"],
    async provideCompletionItems(model, position, context, token) {
      const found = await trackSuggestions(
        model,
        query(model, "completion", position, { trigger: context.triggerCharacter }),
      );
      if (!found || token.isCancellationRequested) return { suggestions: [] };
      const word = model.getWordUntilPosition(position);
      const range = new monaco.Range(position.lineNumber, word.startColumn, position.lineNumber, position.column);
      const start = new monaco.Position(position.lineNumber, word.startColumn);
      const suggestions = (found.data.items ?? []).map((item) => toCompletion(item, range));
      for (const suggestion of suggestions) origins.set(suggestion, { model, start });
      return { suggestions, incomplete: found.data.incomplete };
    },
    resolveCompletionItem: describeCompletion,
  });
  languages.registerSignatureHelpProvider("python", {
    signatureHelpTriggerCharacters: ["(", ","],
    signatureHelpRetriggerCharacters: [")"],
    async provideSignatureHelp(model, position, _token, context) {
      const found = await query(model, "signature", position, {
        trigger: context.triggerCharacter,
        retrigger: context.isRetrigger,
      });
      const help = found?.data.result as LspSignatureHelp | null | undefined;
      if (!help?.signatures.length) return null;
      return {
        value: {
          signatures: help.signatures.map((signature) => ({
            label: signature.label,
            documentation: markdown(signature.documentation),
            parameters: (signature.parameters ?? []).map((parameter) => ({
              label: parameter.label,
              documentation: markdown(parameter.documentation),
            })),
            activeParameter: signature.activeParameter,
          })),
          activeSignature: help.activeSignature ?? 0,
          activeParameter: help.activeParameter ?? 0,
        },
        dispose: () => undefined,
      };
    },
  });
  languages.registerDefinitionProvider("python", {
    provideDefinition: (model, position) => locations(model, position, "definition"),
  });
  languages.registerReferenceProvider("python", {
    provideReferences: (model, position) => locations(model, position, "references"),
  });
  languages.registerHoverProvider("python", {
    async provideHover(model, position) {
      const found = await query(model, "hover", position);
      const hover = found?.data.result as
        | { contents: { value: string }; range?: LspRange }
        | null
        | undefined;
      if (!hover) return null;
      return {
        contents: [{ value: cleanDoc(hover.contents.value) }],
        range: hover.range && toRange(hover.range),
      };
    },
  });
  languages.registerDocumentHighlightProvider("python", {
    async provideDocumentHighlights(model, position) {
      const found = await query(model, "highlights", position);
      const items = (found?.data.result ?? []) as { range: LspRange; kind?: number }[];
      return items.map((item) => ({ range: toRange(item.range), kind: (item.kind ?? 1) - 1 }));
    },
  });
  languages.registerDocumentSymbolProvider("python", {
    provideDocumentSymbols: documentSymbols,
  });
  languages.registerTypeDefinitionProvider("python", {
    provideTypeDefinition: (model, position) => locations(model, position, "typedef"),
  });
  languages.registerCodeActionProvider(
    "python",
    {
      async provideCodeActions(model, _range, context) {
        return { actions: await codeActions(model, context.markers), dispose: () => undefined };
      },
    },
    { providedCodeActionKinds: ["quickfix"] },
  );
  languages.registerInlayHintsProvider("python", {
    onDidChangeInlayHints: inlayChanged.event,
    async provideInlayHints(model, range) {
      const found = await query(model, "inlay", new monaco.Position(range.startLineNumber, range.startColumn), {
        end_line: range.endLineNumber - 1,
        end_character: range.endColumn - 1,
      });
      return {
        hints: ((found?.data.result ?? []) as LspHint[]).map((hint) => ({
          position: { lineNumber: hint.position.line + 1, column: hint.position.character + 1 },
          label: hint.label,
          kind: hint.kind,
          paddingLeft: hint.paddingLeft,
          paddingRight: hint.paddingRight,
        })),
        dispose: () => undefined,
      };
    },
  });
}

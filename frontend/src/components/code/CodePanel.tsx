/** 代码查看器:标签页 + 导航/面包屑 + 文件树 + Monaco(工作区文件可改) + 状态栏。
 *  组件按工作区重建(CodeDock 给了 key),打开过的标签存在模块级的 memories 里,关掉面板再开还在;
 *  没保存的内容留在 monaco.ts 的文件模型里。 */

import { useEffect, useReducer, useRef, useState } from "react";
import { resolveCodePath, saveCompletion } from "../../api";
import { readFlag, saveFlag } from "../../constants";
import type { CompletionView, ConfigView } from "../../types";
import { EnvPicker } from "./EnvPicker";
import { baseName, FileIcon } from "./FileIcon";
import { FileTree } from "./FileTree";
import { FontPicker } from "./FontPicker";
import { addGhostActions, onGhostStatus, setGhostEnabled } from "./ghost";
import type { GhostStatus } from "./ghost";
import { ImageView, isImagePath } from "./ImageView";
import type { ImageInfo } from "./ImageView";
import { QuickOpen } from "./QuickOpen";
import TerminalPanel, { readTerminalHeight } from "./TerminalPanel";
import {
  hideTerminals,
  newTerminal,
  runInTerminal,
  setTerminalFont,
  showTerminals,
  useTerminals,
} from "./terminals";
import {
  addOrganizeImports,
  canTidy,
  diagnose,
  discardDoc,
  docOf,
  documentSymbols,
  findDoc,
  isDirty,
  loadDoc,
  loadFont,
  monaco,
  onFormatResult,
  onSemanticStatus,
  refreshDoc,
  refreshSemantics,
  releasePanel,
  scheduleCleanup,
  setDocListener,
  revertDoc,
  saveDoc,
  setOpener,
  setupMonaco,
  sizeSuggestWidget,
} from "./monaco";
import type { Doc } from "./monaco";
import { fontFace, fontOptions, readCodeFont, saveCodeFont, THEME } from "./theme";
import type { CodeFont } from "./theme";

const TREE_KEY = "graphcode.code.tree";
const WRAP_KEY = "graphcode.code.wrap";
const HINTS_KEY = "graphcode.code.inlayHints";
/** 手动拨过的「保存时格式化」,按工作区记;没拨过就看项目有没有 ruff 配置 */
const FORMAT_KEY = "graphcode.code.formatOnSave";
/** 面板窄于它时文件树盖在代码上面,选完文件就收起(与 code.css 的容器查询一致) */
const NARROW_PANEL = 560;
/** 编辑区窄于它时不显示缩略图:半屏下那 80px 留给代码更值 */
const MINIMAP_MIN_WIDTH = 720;
/** Agent 运行中每隔多久重读当前文件 */
const RUNNING_REFRESH_MS = 3000;
const HISTORY_LIMIT = 50;
/** 停止打字多久后查一次诊断:ty 只要几毫秒,这里主要是别让波浪线跟着光标闪 */
const DIAGNOSE_DELAY_MS = 400;
/** Monaco 的 SymbolKind:类、方法、构造器、枚举、接口、函数 */
const CRUMB_KINDS = new Set([4, 5, 8, 9, 10, 11]);
const IS_MAC = /Mac|iPhone|iPad/.test(navigator.platform);
const MOD = IS_MAC ? "⌘" : "Ctrl+";

type Spot = { path: string; position: monaco.IPosition };
type Memory = {
  tabs: string[];
  active: string;
  expanded: Set<string>;
  views: Map<string, monaco.editor.ICodeEditorViewState | null>;
  /** 选择看源码的 SVG;其余图片和 SVG 默认走预览 */
  source: Set<string>;
  back: Spot[];
  forward: Spot[];
};
const memories = new Map<string, Memory>();

function formatChoices(): Record<string, boolean> {
  try {
    return JSON.parse(localStorage.getItem(FORMAT_KEY) ?? "{}") ?? {};
  } catch {
    return {};
  }
}

/** 依赖库的路径又长又带缓存哈希,面包屑只留能认出来源的那段;完整路径在悬停提示里 */
function crumbParts(path: string, library: boolean): string[] {
  const parts = path.split(/[\\/]/).filter(Boolean);
  if (!library) return parts;
  const site = parts.lastIndexOf("site-packages");
  if (site >= 0) return parts.slice(site);
  const typeshed = parts.lastIndexOf("typeshed");
  if (typeshed >= 0) return ["typeshed", ...parts.slice(typeshed + 2)];
  const stdlib = parts.findIndex((part) => /^python\d+\.\d+$/.test(part));
  return stdlib >= 0 ? parts.slice(stdlib) : parts;
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function memoryOf(workspace: string): Memory {
  let memory = memories.get(workspace);
  if (!memory) {
    memory = {
      tabs: [],
      active: "",
      expanded: new Set(),
      views: new Map(),
      source: new Set(),
      back: [],
      forward: [],
    };
    memories.set(workspace, memory);
  }
  return memory;
}

type Props = {
  workspace: string;
  /** Agent 正在跑:文件随时可能被改 */
  running: boolean;
  maximized: boolean;
  onToggleMaximize: () => void;
  onClose: () => void;
  completion: CompletionView | null;
  onConfig: (config: ConfigView) => void;
  onOpenConfig: () => void;
};

export default function CodePanel(props: Props) {
  const { workspace, running } = props;
  const memory = memoryOf(workspace);
  // 标签、历史这些以 memory 为准(回调里读到的永远是最新值),改完 render() 一下
  const [, render] = useReducer((n: number) => n + 1, 0);
  const [ready, setReady] = useState(false);
  const [banner, setBanner] = useState("");
  const [cursor, setCursor] = useState({ lineNumber: 1, column: 1 });
  const [crumbs, setCrumbs] = useState<monaco.languages.DocumentSymbol[]>([]);
  const [semanticError, setSemanticError] = useState("");
  const [treeOpen, setTreeOpen] = useState(() => readFlag(TREE_KEY, true));
  const [wrap, setWrap] = useState(() => readFlag(WRAP_KEY, false));
  const [hints, setHints] = useState(() => readFlag(HINTS_KEY, true));
  const [font, setFont] = useState(readCodeFont);
  const [formatChoice, setFormatChoice] = useState<boolean | undefined>(() => formatChoices()[workspace]);
  const [quick, setQuick] = useState(false);
  const [refreshKey, setRefreshKey] = useState(0);
  const [terminalHeight, setTerminalHeight] = useState(readTerminalHeight);
  const [imageTick, setImageTick] = useState(0);
  const [imageInfo, setImageInfo] = useState<ImageInfo | null>(null);
  const [actualSize, setActualSize] = useState(false);
  const terminals = useTerminals(workspace);
  const [ghost, setGhost] = useState<GhostStatus>({ busy: false, error: "" });
  const panelRef = useRef<HTMLDivElement>(null);
  const hostRef = useRef<HTMLDivElement>(null);
  const editorRef = useRef<monaco.editor.IStandaloneCodeEditor | null>(null);
  const ticketRef = useRef(0);
  const diagnoseTimerRef = useRef(0);

  const showsImage = (path: string) => isImagePath(path) && !memory.source.has(path);
  const preview = memory.active !== "" && showsImage(memory.active);
  const activeDoc = memory.active ? findDoc(workspace, memory.active) : undefined;
  const isPython = activeDoc?.model.getLanguageId() === "python";
  const dirty = activeDoc ? isDirty(activeDoc) : false;
  const formats = (doc: Doc) => formatChoice ?? doc.ruffConfig !== "";
  // 编辑器回调靠它判断「改过/没改过」有没有翻转,打字时不用每个键都重渲染
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;
  const markers = activeDoc
    ? monaco.editor
        .getModelMarkers({ resource: activeDoc.model.uri })
        .filter((marker) => marker.owner === "ty" || marker.owner === "ruff")
    : [];
  const errors = markers.filter((m) => m.severity === monaco.MarkerSeverity.Error).length;
  const warnings = markers.filter((m) => m.severity === monaco.MarkerSeverity.Warning).length;

  const scheduleDiagnose = () => {
    window.clearTimeout(diagnoseTimerRef.current);
    diagnoseTimerRef.current = window.setTimeout(() => {
      const model = editorRef.current?.getModel();
      if (model) void diagnose(model);
    }, DIAGNOSE_DELAY_MS);
  };
  const applyAccess = (doc: Doc) => {
    editorRef.current?.updateOptions({ readOnly: !doc.editable, domReadOnly: !doc.editable });
  };

  const updateCrumbs = async () => {
    const editor = editorRef.current;
    const model = editor?.getModel();
    const position = editor?.getPosition();
    if (!model || !position || model.getLanguageId() !== "python") return setCrumbs([]);
    let level = await documentSymbols(model);
    if (editorRef.current?.getModel() !== model) return;
    const chain: monaco.languages.DocumentSymbol[] = [];
    for (;;) {
      const hit = level.find((s) => monaco.Range.containsPosition(s.range, position));
      if (!hit) break;
      chain.push(hit);
      level = hit.children ?? [];
    }
    setCrumbs(chain.filter((s) => CRUMB_KINDS.has(s.kind)));
  };

  const refresh = async (doc: Doc | undefined) => {
    if (doc) await refreshDoc(doc);
  };
  const refreshAll = () => {
    if (!editorRef.current) return;
    setRefreshKey((n) => n + 1);
    // 别的文件变了,当前文件的诊断也可能跟着变
    void Promise.all(memory.tabs.map((path) => refresh(findDoc(workspace, path)))).then(
      scheduleDiagnose,
    );
  };
  const refreshActive = () => {
    setImageTick((n) => n + 1);
    void refresh(findDoc(workspace, memory.active));
  };
  const onEnvironmentChange = () => {
    refreshSemantics();
    scheduleDiagnose();
    void updateCrumbs();
  };

  /** 当前看的位置,记进前进/后退历史;图片没有光标,记在开头 */
  const here = (): Spot | null =>
    memory.active
      ? { path: memory.active, position: editorRef.current?.getPosition() ?? { lineNumber: 1, column: 1 } }
      : null;

  const openPath = async (
    path: string,
    target?: monaco.IRange | monaco.IPosition,
    record = true,
  ) => {
    const editor = editorRef.current;
    if (!editor) return;
    const ticket = ++ticketRef.current;
    const stale = () => ticket !== ticketRef.current || editor !== editorRef.current;
    let doc: Doc | undefined;
    try {
      // 图片不经过 loadDoc。首次打开先解析别名,让标签、源码模式和草稿共用一个键。
      if (isImagePath(path) && !memory.tabs.includes(path)) {
        const resolved = await resolveCodePath(workspace, path);
        if (stale()) return;
        if (!resolved.ok) throw new Error(resolved.error);
        path = resolved.path;
      }
      doc = showsImage(path) ? findDoc(workspace, path) : await loadDoc(workspace, path);
    } catch (error) {
      if (stale()) return;
      setBanner(`${baseName(path)}:${error instanceof Error ? error.message : String(error)}`);
      // SVG 源码打不开(比如太大)时退回预览,别留一个空白编辑区
      if (memory.source.delete(path)) render();
      return;
    }
    if (stale()) {
      scheduleCleanup();
      return;
    }
    if (doc) doc.tab = true;
    const opened = doc?.path ?? path;
    setBanner("");
    const model = editor.getModel();
    const current = model ? docOf(model.uri) : undefined;
    const from = here();
    if (record && from && (from.path !== opened || target)) {
      memory.back = [...memory.back, from].slice(-HISTORY_LIMIT);
      memory.forward = [];
    }
    if (!memory.tabs.includes(opened)) {
      const at = memory.tabs.indexOf(memory.active) + 1;
      memory.tabs = [...memory.tabs.slice(0, at), opened, ...memory.tabs.slice(at)];
    }
    if (memory.active !== opened) {
      setImageInfo(null);
      setActualSize(false);
    }
    memory.active = opened;
    if (!doc?.external) {
      const parts = opened.split("/");
      for (let i = 1; i < parts.length; i++) memory.expanded.add(parts.slice(0, i).join("/"));
    }
    const shown = showsImage(opened) ? undefined : doc;
    if (current !== shown) {
      if (current) memory.views.set(current.path, editor.saveViewState());
      editor.setModel(shown?.model ?? null);
      if (shown) {
        applyAccess(shown);
        const view = memory.views.get(shown.path);
        if (view && !target) editor.restoreViewState(view);
        // 换模型不触发光标事件,不同步的话状态栏还是上一个文件的行列
        setCursor(editor.getPosition() ?? { lineNumber: 1, column: 1 });
      }
    }
    if (!shown) {
      setCrumbs([]);
      render();
      void refresh(doc);
      return;
    }
    if (target) {
      if ("startLineNumber" in target) {
        editor.setSelection(target);
        editor.revealRangeInCenterIfOutsideViewport(target);
      } else {
        editor.setPosition(target);
        editor.revealPositionInCenterIfOutsideViewport(target);
      }
    }
    editor.focus();
    render();
    void updateCrumbs();
    void refresh(shown).then(scheduleDiagnose);
  };
  const openRef = useRef(openPath);
  openRef.current = openPath;

  const openFromList = (path: string, target?: monaco.IRange) => {
    setQuick(false);
    if ((panelRef.current?.clientWidth ?? 0) < NARROW_PANEL) setTreeOpen(false);
    void openPath(path, target);
  };
  const onCreated = (path: string, directory: boolean) => {
    const parts = path.split("/");
    for (let i = 1; i < parts.length; i++) memory.expanded.add(parts.slice(0, i).join("/"));
    setRefreshKey((n) => n + 1);
    // 新建的 SVG 是空文件,直接进源码好往里写
    if (/\.svg$/i.test(path)) memory.source.add(path);
    if (directory) render();
    else openFromList(path);
    // 新模块会让别的文件里「找不到导入」的报错消失
    scheduleDiagnose();
  };

  const save = async (force = false) => {
    const doc = findDoc(workspace, memory.active);
    if (!doc) return;
    const recreated = doc.missing;
    const { error, note } = await saveDoc(doc, force, formats(doc));
    setBanner(error ? `保存失败:${error}` : note);
    if (recreated) setRefreshKey((n) => n + 1);
    render();
    scheduleDiagnose();
  };
  const revert = async () => {
    const doc = findDoc(workspace, memory.active);
    if (!doc) return;
    try {
      setBanner("");
      await revertDoc(doc);
    } catch (error) {
      setBanner(error instanceof Error ? error.message : String(error));
    }
    render();
    scheduleDiagnose();
  };

  const inTerminal = () => Boolean(document.activeElement?.closest(".code-terminal-screen"));
  // 和 VSCode 的 ⌃` 一样:没打开就打开,打开了但焦点不在终端就聚焦,在终端里就收起
  const toggleTerminal = () => {
    if (terminals.open && inTerminal()) {
      hideTerminals(workspace);
      editorRef.current?.focus();
    } else {
      showTerminals(workspace);
    }
  };
  const runFile = async () => {
    const path = memory.active;
    await save();
    const doc = findDoc(workspace, path);
    // 保存冲突时磁盘上不是眼前的内容,别拿旧版本去跑
    if (!doc || isDirty(doc)) return;
    runInTerminal(workspace, path);
    editorRef.current?.focus();
  };

  const closeTab = (path: string) => {
    const doc = findDoc(workspace, path);
    const unsaved = doc !== undefined && isDirty(doc);
    if (unsaved && !window.confirm(`${baseName(path)} 有未保存的修改,丢弃并关闭吗?`)) return;
    if (doc) doc.tab = false;
    scheduleCleanup();
    const index = memory.tabs.indexOf(path);
    memory.tabs = memory.tabs.filter((tab) => tab !== path);
    memory.views.delete(path);
    memory.source.delete(path);
    if (memory.active === path) {
      memory.active = "";
      editorRef.current?.setModel(null);
      setCrumbs([]);
      if (unsaved) discardDoc(doc);
      const next = memory.tabs[Math.min(index, memory.tabs.length - 1)];
      if (next) void openPath(next, undefined, false);
    } else if (unsaved) {
      discardDoc(doc);
    }
    render();
  };

  const travel = (direction: "back" | "forward") => {
    const from = direction === "back" ? memory.back : memory.forward;
    const spot = from.pop();
    if (!spot) return;
    const current = here();
    if (current) (direction === "back" ? memory.forward : memory.back).push(current);
    void openPath(spot.path, spot.position, false);
  };

  const togglePreview = () => {
    const path = memory.active;
    if (!memory.source.delete(path)) memory.source.add(path);
    void openPath(path, undefined, false);
  };

  const toggleTree = () => {
    // 窄面板里的开合只是临时看一眼,不能改掉宽面板下的偏好
    if ((panelRef.current?.clientWidth ?? 0) >= NARROW_PANEL) saveFlag(TREE_KEY, !treeOpen);
    setTreeOpen(!treeOpen);
  };
  // 面板窄到树只能浮在代码上时,有打开的文件就先收起;变宽后按原来的选择恢复
  useEffect(() => {
    const panel = panelRef.current;
    if (!panel) return;
    let narrow = false;
    const observer = new ResizeObserver(() => {
      const next = panel.clientWidth < NARROW_PANEL;
      if (next === narrow) return;
      narrow = next;
      setTreeOpen(next && memoryOf(workspace).active ? false : readFlag(TREE_KEY, true));
    });
    observer.observe(panel);
    return () => observer.disconnect();
  }, [workspace]);

  const toggleWrap = () => {
    saveFlag(WRAP_KEY, !wrap);
    setWrap(!wrap);
  };
  const toggleHints = () => {
    saveFlag(HINTS_KEY, !hints);
    setHints(!hints);
  };
  const toggleFormat = (doc: Doc) => {
    const next = !formats(doc);
    // 拨回和项目配置一致时不再记,之后接着跟配置走
    const choice = next === (doc.ruffConfig !== "") ? undefined : next;
    const all = formatChoices();
    if (choice === undefined) delete all[workspace];
    else all[workspace] = choice;
    try {
      localStorage.setItem(FORMAT_KEY, JSON.stringify(all));
    } catch {
      // 存不下就只在这次打开期间生效
    }
    setFormatChoice(choice);
  };
  const changeFont = (next: CodeFont) => {
    saveCodeFont(next);
    setFont(next);
    setTerminalFont(next);
  };
  const showOutline = () => {
    editorRef.current?.focus();
    void editorRef.current?.getAction("editor.action.quickOutline")?.run();
  };

  // ---------------------------------------------------------------- 编辑器生命周期
  useEffect(() => {
    let disposed = false;
    let editor: monaco.editor.IStandaloneCodeEditor | null = null;
    let observer: ResizeObserver | null = null;
    let markerListener: monaco.IDisposable | null = null;
    let timer = 0;
    setupMonaco()
      .then(() => {
        const host = hostRef.current;
        if (disposed || !host) return;
        editor = monaco.editor.create(host, {
          model: null,
          theme: THEME,
          readOnly: true,
          domReadOnly: true,
          readOnlyMessage: { value: "只读:依赖库、工作区外和非 UTF-8 的文件不能在这里改" },
          // 只用语言服务器的候选,不拿文件里出现过的单词凑数
          wordBasedSuggestions: "off",
          // 让列表优先,只预览和输入前缀吻合的部分,模糊匹配时避免在词中间插入多段灰字。
          suggest: { preview: true, previewMode: "prefix" },
          quickSuggestions: { other: "on", comments: "off", strings: "off" },
          automaticLayout: true,
          ...fontOptions(font),
          fontLigatures: false,
          "semanticHighlighting.enabled": true,
          minimap: { enabled: false, renderCharacters: false },
          stickyScroll: { enabled: true, maxLineCount: 4 },
          guides: { indentation: true, highlightActiveIndentation: true },
          renderLineHighlight: "all",
          smoothScrolling: true,
          scrollBeyondLastLine: false,
          lineNumbersMinChars: 4,
          padding: { top: 6, bottom: 6 },
          scrollbar: { verticalScrollbarSize: 10, horizontalScrollbarSize: 10 },
          // 悬停提示不能被面板边缘裁掉
          fixedOverflowWidgets: true,
          // 右键菜单默认画在 Shadow DOM 里,拿不到主题的颜色变量,背景是透明的
          useShadowDOM: false,
          // 中文注释里的全角标点会被当成「易混淆字符」框起来
          unicodeHighlight: { ambiguousCharacters: false, nonBasicASCII: false },
        });
        sizeSuggestWidget(editor);
        addOrganizeImports(editor);
        addGhostActions(editor);
        editorRef.current = editor;
        const created = editor;
        const later = () => {
          window.clearTimeout(timer);
          timer = window.setTimeout(() => void updateCrumbs(), 120);
        };
        editor.onDidChangeCursorPosition((event) => {
          setCursor(event.position);
          later();
        });
        editor.onDidChangeModelContent(() => {
          later();
          scheduleDiagnose();
          const model = created.getModel();
          const doc = model ? docOf(model.uri) : undefined;
          if (!doc || isDirty(doc) === dirtyRef.current) return;
          render();
          // 撤销回原样后,磁盘上这期间的改动可以直接载入了
          if (!isDirty(doc) && doc.conflict !== null) void refresh(doc);
        });
        markerListener = monaco.editor.onDidChangeMarkers(() => render());
        observer = new ResizeObserver(() => {
          const enabled = host.clientWidth >= MINIMAP_MIN_WIDTH;
          created.updateOptions({ minimap: { enabled, renderCharacters: false } });
        });
        observer.observe(host);
        setDocListener((doc) => {
          if (created.getModel() === doc.model) applyAccess(doc);
          render();
        });
        setOpener((path, target) => void openRef.current(path, target));
        setReady(true);
        if (memory.active) void openRef.current(memory.active, undefined, false);
      })
      .catch((error: Error) => setBanner(`代码查看器初始化失败:${error.message}`));
    return () => {
      disposed = true;
      window.clearTimeout(timer);
      window.clearTimeout(diagnoseTimerRef.current);
      markerListener?.dispose();
      observer?.disconnect();
      if (editor) {
        if (memory.active) memory.views.set(memory.active, editor.saveViewState());
        editor.dispose();
        setOpener(null);
        setDocListener(null);
        releasePanel(workspace);
      }
      editorRef.current = null;
    };
    // 编辑器只建一次;组件按工作区重建,memory 在生命周期内不变
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (ready) editorRef.current?.updateOptions({ wordWrap: wrap ? "on" : "off" });
  }, [ready, wrap]);

  useEffect(() => {
    if (ready) editorRef.current?.updateOptions({ inlayHints: { enabled: hints ? "on" : "off" } });
  }, [ready, hints]);

  useEffect(() => {
    if (!ready) return;
    const options = fontOptions(font);
    editorRef.current?.updateOptions(options);
    // 悬停提示里的代码走 CSS,挂在 body 下的浮层也要跟着换
    document.documentElement.style.setProperty("--code-font", options.fontFamily);
    document.documentElement.style.setProperty("--code-weight", options.fontWeight);
    void loadFont(fontFace(font));
  }, [ready, font]);

  useEffect(() => onSemanticStatus(setSemanticError), []);
  useEffect(() => onGhostStatus(setGhost), []);
  useEffect(() => setGhostEnabled(Boolean(props.completion?.enabled)), [props.completion?.enabled]);

  const toggleCompletion = async () => {
    const view = props.completion;
    if (!view) return;
    if (!view.api_key_set) return props.onOpenConfig();
    if (view.enabled_saved === null && !window.confirm(
      "开启后，输入停顿时会把光标附近的代码、导入和相关模块签名发送给 DeepSeek，按量计费。确认开启 AI 代码补全？",
    )) return;
    try {
      const result = await saveCompletion({ enabled: !view.enabled });
      if (result.config) props.onConfig(result.config);
      else setBanner(result.error || "保存失败");
    } catch (error) {
      setBanner(error instanceof Error ? error.message : String(error));
    }
  };
  useEffect(() => onFormatResult((error) => setBanner(error && `格式化失败:${error}`)), []);

  useEffect(() => {
    if (!ready || !running) return;
    const timer = window.setInterval(refreshActive, RUNNING_REFRESH_MS);
    // 运行结束时全部对齐一次
    return () => {
      window.clearInterval(timer);
      refreshAll();
    };
  }, [ready, running]);

  useEffect(() => {
    window.addEventListener("focus", refreshAll);
    return () => window.removeEventListener("focus", refreshAll);
  }, []);

  const keyRef = useRef<(event: KeyboardEvent) => void>(() => undefined);
  keyRef.current = (event) => {
    if (document.querySelector("dialog[open]")) return;
    const handle = (action: () => void) => {
      event.preventDefault();
      event.stopPropagation();
      action();
    };
    if (event.ctrlKey && !event.metaKey && !event.altKey && event.code === "Backquote") {
      return handle(() => (event.shiftKey ? newTerminal(workspace) : toggleTerminal()));
    }
    const terminalFocused = inTerminal();
    // Windows / Linux 的 Ctrl 组合键在终端里是给 shell 的(Ctrl+P 是上一条命令)
    if (terminalFocused && !IS_MAC) return;
    const mod = IS_MAC ? event.metaKey : event.ctrlKey;
    if (mod && !event.shiftKey && !event.altKey && event.code === "KeyP") {
      return handle(() => setQuick(true));
    }
    if (terminalFocused) return;
    // 其余快捷键只在焦点位于查看器里时接管,别抢输入框的按键
    if (!panelRef.current?.contains(document.activeElement)) return;
    if (mod && !event.shiftKey && !event.altKey && event.code === "KeyS") {
      handle(() => void save());
    } else if (IS_MAC && event.ctrlKey && !event.metaKey && event.code === "Minus") {
      handle(() => travel(event.shiftKey ? "forward" : "back"));
    } else if (!IS_MAC && event.altKey && event.code === "ArrowLeft") {
      handle(() => travel("back"));
    } else if (!IS_MAC && event.altKey && event.code === "ArrowRight") {
      handle(() => travel("forward"));
    } else if (event.altKey && !event.metaKey && !event.ctrlKey && event.code === "KeyZ") {
      handle(toggleWrap);
    }
  };
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => keyRef.current(event);
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, []);

  // ---------------------------------------------------------------- 界面
  const duplicated = new Set(
    memory.tabs
      .map(baseName)
      .filter((name, i, all) => all.indexOf(name) !== i),
  );
  const library = Boolean(
    activeDoc && (activeDoc.external || /^\.(venv|conda)\//.test(activeDoc.path)),
  );
  const parts = memory.active ? crumbParts(memory.active, library) : [];

  return (
    <div className="code-panel" ref={panelRef}>
      <div className="code-tabbar">
        <button
          type="button"
          className={`code-icon-btn ${treeOpen ? "on" : ""}`}
          onClick={toggleTree}
          aria-pressed={treeOpen}
          aria-label="文件树"
          title="文件树"
        >
          <svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" aria-hidden="true">
            <path d="M2 3.5h5M4.5 3.5v9H8M4.5 8H8M9.5 8h4.5M9.5 12.5h4.5M9.5 3.5h4.5" />
          </svg>
        </button>
        <div className="code-tabs" role="tablist" aria-label="打开的文件">
          {memory.tabs.map((tab) => {
            const name = baseName(tab);
            const active = tab === memory.active;
            const doc = findDoc(workspace, tab);
            const unsaved = doc !== undefined && isDirty(doc);
            return (
              <div
                key={tab}
                className={`code-tab ${active ? "active" : ""} ${unsaved ? "dirty" : ""}`}
                ref={active ? (node) => node?.scrollIntoView({ block: "nearest", inline: "nearest" }) : undefined}
              >
                <button
                  type="button"
                  role="tab"
                  aria-selected={active}
                  className="code-tab-open"
                  title={tab}
                  onClick={() => void openPath(tab)}
                  onAuxClick={(e) => e.button === 1 && closeTab(tab)}
                >
                  <FileIcon name={name} />
                  <span>{name}</span>
                  {duplicated.has(name) && (
                    <span className="code-tab-dir">{tab.split(/[\\/]/).slice(-2, -1)[0]}</span>
                  )}
                </button>
                <button
                  type="button"
                  className="code-tab-close"
                  onClick={() => closeTab(tab)}
                  aria-label={unsaved ? `关闭 ${name}(未保存)` : `关闭 ${name}`}
                >
                  <span className="code-tab-x">×</span>
                  {unsaved && <span className="code-tab-dot" />}
                </button>
              </div>
            );
          })}
        </div>
        <div className="code-actions">
          <button type="button" className="code-icon-btn" onClick={() => setQuick(true)} aria-label="快速打开" title={`快速打开 (${MOD}P)`}>
            <svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" aria-hidden="true">
              <circle cx="7" cy="7" r="4.2" />
              <path d="M10.2 10.2 14 14" />
            </svg>
          </button>
          <button
            type="button"
            className={`code-icon-btn code-maximize ${props.maximized ? "on" : ""}`}
            onClick={props.onToggleMaximize}
            aria-pressed={props.maximized}
            aria-label="最大化"
            title={props.maximized ? "还原" : "最大化(暂时收起对话)"}
          >
            <svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" aria-hidden="true">
              <path d="M9.5 2.5h4v4M13.5 2.5 9.2 6.8M6.5 13.5h-4v-4M2.5 13.5l4.3-4.3" />
            </svg>
          </button>
          <button type="button" className="code-icon-btn" onClick={props.onClose} aria-label="关闭代码查看器" title="关闭">
            ✕
          </button>
        </div>
      </div>

      <div className="code-toolbar">
        <button
          type="button"
          className="code-icon-btn"
          disabled={memory.back.length === 0}
          onClick={() => travel("back")}
          aria-label="后退"
          title={`后退 (${IS_MAC ? "⌃-" : "Alt+←"})`}
        >
          ←
        </button>
        <button
          type="button"
          className="code-icon-btn"
          disabled={memory.forward.length === 0}
          onClick={() => travel("forward")}
          aria-label="前进"
          title={`前进 (${IS_MAC ? "⌃⇧-" : "Alt+→"})`}
        >
          →
        </button>
        <nav className="code-crumbs" aria-label="当前位置" title={memory.active}>
          <div className="code-crumbs-inner">
            {parts.map((part, i) => (
              <span key={i} className="code-crumb">
                {part}
              </span>
            ))}
            {crumbs.map((symbol) => (
              <button
                type="button"
                key={`${symbol.name}-${symbol.range.startLineNumber}`}
                className={`code-crumb symbol ${symbol.kind === 4 ? "class" : "function"}`}
                onClick={() => {
                  const editor = editorRef.current;
                  editor?.setSelection(symbol.selectionRange);
                  editor?.revealRangeNearTop(symbol.selectionRange);
                  editor?.focus();
                }}
              >
                {symbol.name}
              </button>
            ))}
          </div>
        </nav>
        {isPython && !library && (
          <button type="button" className="code-text-btn code-run" onClick={() => void runFile()} title="保存并在终端里运行当前文件">
            ▷ 运行
          </button>
        )}
        <button
          type="button"
          className={`code-text-btn ${terminals.open ? "on" : ""}`}
          aria-pressed={terminals.open}
          disabled={!ready}
          onClick={() => (terminals.open ? hideTerminals(workspace) : showTerminals(workspace))}
          title="终端 (⌃`)"
        >
          终端
        </button>
        {dirty && (
          <button type="button" className="code-text-btn code-save" onClick={() => void save()} title={`保存 (${MOD}S)`}>
            保存
          </button>
        )}
        {/\.svg$/i.test(memory.active) && (
          <button type="button" className={`code-text-btn ${preview ? "on" : ""}`} aria-pressed={preview} onClick={togglePreview} title="在图片预览和源码之间切换">
            预览
          </button>
        )}
        {preview ? (
          <button type="button" className={`code-text-btn ${actualSize ? "on" : ""}`} aria-pressed={actualSize} onClick={() => setActualSize(!actualSize)} title="关闭时缩放到适应窗口">
            原始大小
          </button>
        ) : (
          <>
            {activeDoc && canTidy(activeDoc) && (
              <button
                type="button"
                className={`code-text-btn ${formats(activeDoc) ? "on" : ""}`}
                aria-pressed={formats(activeDoc)}
                onClick={() => toggleFormat(activeDoc)}
                title={[
                  formatChoice !== undefined
                    ? `已手动${formatChoice ? "开启" : "关闭"}`
                    : activeDoc.ruffConfig
                      ? `项目有 ruff 配置(${activeDoc.ruffConfig}),默认开启`
                      : "项目没有 ruff 配置,默认关闭",
                  "开启后保存时用 ruff 整理 import 并格式化,不删除未使用的 import",
                  "随时可用:⇧⌥F 格式化,⇧⌥O 整理 import",
                ].join("\n")}
              >
                保存格式化
              </button>
            )}
            <button type="button" className="code-text-btn" disabled={!isPython} onClick={showOutline} title={`大纲:跳到类或函数 (${MOD}⇧O)`}>
              大纲
            </button>
            {isPython && (
              <button type="button" className={`code-text-btn ${hints ? "on" : ""}`} aria-pressed={hints} onClick={toggleHints} title="行内显示推断出的类型和参数名">
                类型提示
              </button>
            )}
            <button type="button" className={`code-text-btn ${wrap ? "on" : ""}`} aria-pressed={wrap} onClick={toggleWrap} title={`自动换行 (${IS_MAC ? "⌥" : "Alt+"}Z)`}>
              换行
            </button>
            <FontPicker font={font} onChange={changeFont} />
          </>
        )}
        <button type="button" className="code-text-btn" onClick={refreshAll} title="重新读取磁盘上的文件">
          刷新
        </button>
      </div>

      {dirty && activeDoc && activeDoc.conflict !== null ? (
        <div className="code-banner" role="alert">
          {banner && <span>{banner}</span>}
          {activeDoc.conflict ? (
            <>
              <span>磁盘上的文件已经变了(可能是 Agent 改的),你的修改还没有保存</span>
              <button type="button" onClick={() => void revert()}>
                载入磁盘版本
              </button>
              <button type="button" onClick={() => void save(true)}>
                用我的覆盖
              </button>
            </>
          ) : (
            <>
              <span>这个文件已经从磁盘上删除,你的修改还没有保存</span>
              <button type="button" onClick={() => void save(true)}>
                写回磁盘
              </button>
            </>
          )}
        </div>
      ) : (
        (banner || activeDoc?.readError || activeDoc?.missing) && (
          <div className="code-banner" role="status">
            {banner || activeDoc?.readError || "这个文件已经从磁盘上删除,显示的是旧内容"}
          </div>
        )
      )}

      <div className="code-body">
        {treeOpen && (
          <FileTree
            workspace={workspace}
            activePath={memory.active}
            expanded={memory.expanded}
            refreshKey={refreshKey}
            onToggle={(path) => {
              if (!memory.expanded.delete(path)) memory.expanded.add(path);
              render();
            }}
            onOpen={openFromList}
            onCreated={onCreated}
          />
        )}
        <div className="code-editor-wrap">
          <div className="code-editor" ref={hostRef} />
          {preview && ready && (
            <ImageView
              key={memory.active}
              workspace={workspace}
              path={memory.active}
              revision={refreshKey + imageTick}
              draft={activeDoc && dirty ? activeDoc.model.getValue() : undefined}
              actualSize={actualSize}
              onInfo={setImageInfo}
            />
          )}
          {!memory.active && (
            <div className="code-empty">
              {ready ? (
                <dl>
                  <dt>快速打开文件</dt>
                  <dd>{MOD}P</dd>
                  <dt>保存</dt>
                  <dd>{MOD}S</dd>
                  <dt>格式化 / 整理 import</dt>
                  <dd>⇧⌥F / ⇧⌥O</dd>
                  <dt>补全</dt>
                  <dd>边打边出 / ⌃Space</dd>
                  {props.completion?.enabled && (
                    <>
                      <dt>接受候选 / AI 灰字</dt>
                      <dd>Tab</dd>
                      <dt>逐行接受 AI 灰字</dt>
                      <dd>{IS_MAC ? "⌥" : "Alt+"}Enter</dd>
                    </>
                  )}
                  <dt>跳转到定义</dt>
                  <dd>{MOD}点击 / F12</dd>
                  <dt>查找引用</dt>
                  <dd>⇧F12</dd>
                  <dt>跳到类或函数</dt>
                  <dd>{MOD}⇧O</dd>
                  <dt>全项目搜索符号</dt>
                  <dd>{MOD}P 后输入 #</dd>
                  <dt>快速修复</dt>
                  <dd>{MOD}.</dd>
                  <dt>终端</dt>
                  <dd>⌃`</dd>
                </dl>
              ) : (
                "载入编辑器…"
              )}
            </div>
          )}
        </div>
        {quick && ready && (
          <QuickOpen
            workspace={workspace}
            recent={memory.tabs}
            onPick={openFromList}
            onClose={() => {
              setQuick(false);
              editorRef.current?.focus();
            }}
          />
        )}
      </div>

      {terminals.open && ready && (
        <TerminalPanel workspace={workspace} height={terminalHeight} onHeight={setTerminalHeight} />
      )}

      <div className="code-status">
        <span className="code-status-root" title={workspace}>
          {baseName(workspace)}
        </span>
        {library && <span className="code-status-badge">依赖库</span>}
        {errors + warnings > 0 && (
          <button
            type="button"
            className="code-problems"
            title="跳到下一个问题 (F8)"
            onClick={() => {
              editorRef.current?.focus();
              void editorRef.current?.getAction("editor.action.marker.next")?.run();
            }}
          >
            <span className="errors">✕ {errors}</span>
            <span className="warnings">⚠ {warnings}</span>
          </button>
        )}
        <span className="code-status-space" />
        {props.completion && (
          <button
            type="button"
            className={`code-status-ghost ${props.completion.enabled ? "on" : ""} ${
              props.completion.enabled && ghost.error ? "error" : ""
            }`}
            aria-pressed={props.completion.enabled}
            onClick={() => void toggleCompletion()}
            title={
              !props.completion.api_key_set
                ? "代码补全需要 DeepSeek API Key,点击去配置"
                : props.completion.enabled && ghost.error
                  ? `${ghost.error}(点击关闭)`
                  : [
                      `AI 灰字补全(${props.completion.model}):${props.completion.enabled ? "已开启" : "已关闭"},点击切换`,
                      `Tab 优先接受列表候选，列表关闭后接受灰字 · ${IS_MAC ? "⌘" : "Ctrl+"}→ 接受一个词 · ${IS_MAC ? "⌥" : "Alt+"}Enter 接受一行 · Esc 忽略 · ${IS_MAC ? "⌥" : "Alt+"}\\ 手动触发`,
                    ].join("\n")
            }
          >
            {!props.completion.api_key_set
              ? "AI 补全:未配置"
              : !props.completion.enabled
                ? "AI 补全:关"
                : ghost.error
                  ? "AI 补全:出错"
                  : ghost.busy
                    ? "AI 补全 …"
                    : "✦ AI 补全"}
          </button>
        )}
        <EnvPicker workspace={workspace} running={running} onChange={onEnvironmentChange} />
        {preview && imageInfo && (
          <>
            <span>
              {imageInfo.width} × {imageInfo.height}
            </span>
            <span>{formatBytes(imageInfo.bytes)}</span>
          </>
        )}
        {activeDoc && !preview && (
          <>
            <span>
              行 {cursor.lineNumber},列 {cursor.column}
            </span>
            <span>{activeDoc.model.getLanguageId()}</span>
            {isPython && (
              <span
                className={`code-status-lsp ${semanticError ? "error" : ""}`}
                title={semanticError || "跳转、悬停、引用与语义着色由 ty 语言服务器提供"}
              >
                {semanticError ? `语义不可用:${semanticError}` : "● ty 语义"}
              </span>
            )}
          </>
        )}
        {activeDoc && (!preview || dirty) && (
          <span>{!activeDoc.editable ? "只读" : dirty ? "未保存" : "可编辑"}</span>
        )}
      </div>
    </div>
  );
}

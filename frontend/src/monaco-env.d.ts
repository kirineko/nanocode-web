// Monaco 自带的 Python 语言配置只发布了 JS,这里补上类型
declare module "monaco-editor/languages/definitions/python/python" {
  export const conf: import("monaco-editor/editor/editor.api").languages.LanguageConfiguration;
}

// 下面几个是内部模块:展开补全的说明面板,以及保存时按最小改动写入格式化结果
declare module "monaco-editor/editor/standalone/browser/standaloneServices" {
  type Edit = import("monaco-editor/editor/editor.api").languages.TextEdit;
  export const StandaloneServices: {
    get(id: unknown): {
      store(key: string, value: boolean, scope: number, target: number): void;
      computeMoreMinimalEdits(
        resource: import("monaco-editor/editor/editor.api").Uri,
        edits: Edit[],
      ): Promise<Edit[] | null | undefined>;
    };
  };
}
declare module "monaco-editor/editor/common/services/editorWorker" {
  export const IEditorWorkerService: unknown;
}
declare module "monaco-editor/editor/contrib/format/browser/formattingEdit" {
  export const FormattingEdit: {
    execute(
      editor: import("monaco-editor/editor/editor.api").editor.ICodeEditor,
      edits: import("monaco-editor/editor/editor.api").languages.TextEdit[],
      addUndoStops: boolean,
    ): void;
  };
}
declare module "monaco-editor/platform/storage/common/storage" {
  export const IStorageService: unknown;
}

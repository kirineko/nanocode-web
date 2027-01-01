// Monaco 自带的 Python 语言配置只发布了 JS,这里补上类型
declare module "monaco-editor/languages/definitions/python/python" {
  export const conf: import("monaco-editor/editor/editor.api").languages.LanguageConfiguration;
}

// 下面两个是内部模块,只用来展开补全的说明面板
declare module "monaco-editor/editor/standalone/browser/standaloneServices" {
  export const StandaloneServices: {
    get(id: unknown): { store(key: string, value: boolean, scope: number, target: number): void };
  };
}
declare module "monaco-editor/platform/storage/common/storage" {
  export const IStorageService: unknown;
}

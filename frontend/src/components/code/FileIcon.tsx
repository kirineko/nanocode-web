/** 文件类型的小色块(VSCode 文件图标的简化版),树、标签、快速打开共用。 */

const KINDS: Record<string, [label: string, color: string]> = {
  py: ["PY", "#0969da"],
  pyi: ["PY", "#0969da"],
  ts: ["TS", "#1b6ac9"],
  tsx: ["TS", "#1b6ac9"],
  js: ["JS", "#9a6700"],
  jsx: ["JS", "#9a6700"],
  mjs: ["JS", "#9a6700"],
  json: ["{}", "#9a6700"],
  md: ["M↓", "#57606a"],
  toml: ["⚙", "#8250df"],
  yaml: ["⚙", "#8250df"],
  yml: ["⚙", "#8250df"],
  ini: ["⚙", "#8250df"],
  css: ["#", "#8250df"],
  html: ["<>", "#bc4c00"],
  svg: ["<>", "#bc4c00"],
  png: ["▣", "#1a7f37"],
  jpg: ["▣", "#1a7f37"],
  jpeg: ["▣", "#1a7f37"],
  gif: ["▣", "#1a7f37"],
  webp: ["▣", "#1a7f37"],
  sh: ["$", "#1a7f37"],
};

export function FileIcon({ name }: { name: string }) {
  const extension = name.slice(name.lastIndexOf(".") + 1).toLowerCase();
  const [label, color] = KINDS[extension] ?? ["≡", "#8c959f"];
  return (
    <span className="code-file-icon" style={{ color }} aria-hidden="true">
      {label}
    </span>
  );
}

export function baseName(path: string): string {
  return path.split(/[\\/]/).pop() || path;
}

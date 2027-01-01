/** 代码查看器的配色与字体。底色是 GitHub 浅色主题(和界面同一套色板),
 *  在它上面叠一层语义着色:ty 认得出参数、类、装饰器,光靠语法规则认不出。 */

export const THEME = "github-light-default";

const FALLBACK = '"SF Mono", Menlo, Consolas, "PingFang SC", "Microsoft YaHei", monospace';

export const FONT_FAMILIES = [
  { id: "0xproto", label: "0xProto", face: '"0xProto"' },
  { id: "jetbrains", label: "JetBrains Mono", face: '"JetBrains Mono Variable"' },
] as const;
export const FONT_SIZES = [12, 13, 13.5, 14, 15, 16, 18, 20];
export const FONT_WEIGHTS = [
  { id: "normal", label: "常规" },
  { id: "bold", label: "加粗" },
] as const;

export type CodeFont = {
  family: (typeof FONT_FAMILIES)[number]["id"];
  size: number;
  weight: (typeof FONT_WEIGHTS)[number]["id"];
};

const DEFAULT_FONT: CodeFont = { family: "0xproto", size: 16, weight: "bold" };
const FONT_KEY = "graphcode.code.font";

export function readCodeFont(): CodeFont {
  let saved: Partial<CodeFont> = {};
  try {
    saved = JSON.parse(localStorage.getItem(FONT_KEY) ?? "{}") ?? {};
  } catch {
    // 存的东西坏了就用默认值
  }
  return {
    family: FONT_FAMILIES.find((f) => f.id === saved.family)?.id ?? DEFAULT_FONT.family,
    size: FONT_SIZES.find((size) => size === saved.size) ?? DEFAULT_FONT.size,
    weight: FONT_WEIGHTS.find((w) => w.id === saved.weight)?.id ?? DEFAULT_FONT.weight,
  };
}

export function saveCodeFont(font: CodeFont): void {
  try {
    localStorage.setItem(FONT_KEY, JSON.stringify(font));
  } catch {
    // 写不了就只对本次页面生效
  }
}

export function fontFace(font: CodeFont): string {
  return FONT_FAMILIES.find((f) => f.id === font.family)!.face;
}

/** 给 Monaco 的字体选项;行高沿用 VSCode 在 macOS 上的默认倍数 1.5 */
export function fontOptions(font: CodeFont) {
  return {
    fontFamily: `${fontFace(font)}, ${FALLBACK}`,
    fontSize: font.size,
    fontWeight: font.weight,
    lineHeight: Math.round(font.size * 1.5),
  };
}

/** 参与语义着色的 ty token 类型。字符串、数字、关键字交给语法高亮:
 *  它认得 f-string 插值和转义,语义 token 会把整串盖成一个颜色 */
export const SEMANTIC_TYPES = [
  "namespace",
  "class",
  "parameter",
  "selfParameter",
  "clsParameter",
  "variable",
  "property",
  "function",
  "method",
  "decorator",
  "builtinConstant",
  "typeParameter",
];

export const SEMANTIC_MODIFIERS = ["definition", "readonly", "async", "documentation"];

const TEXT = "1f2328";
const FUNCTION = "6639ba";
const CLASS = "953800";
const CONSTANT = "0550ae";
const PARAMETER = "0f6f78";

/** 加 py_ 前缀:语法高亮按颜色反查出 "variable" 这类作用域名,同名规则会互相覆盖 */
const rule = (token: string, foreground: string, fontStyle = "") => ({
  token: `py_${token}`,
  foreground,
  fontStyle,
});

export const SEMANTIC_RULES = [
  rule("namespace", TEXT),
  rule("class", CLASS),
  rule("class.definition", CLASS, "bold"),
  rule("typeParameter", CLASS, "italic"),
  rule("function", FUNCTION),
  rule("function.definition", FUNCTION, "bold"),
  rule("method", FUNCTION),
  rule("method.definition", FUNCTION, "bold"),
  rule("decorator", FUNCTION),
  rule("parameter", PARAMETER),
  rule("selfParameter", CONSTANT, "italic"),
  rule("clsParameter", CONSTANT, "italic"),
  rule("variable", TEXT),
  rule("variable.readonly", CONSTANT),
  rule("variable.definition.readonly", CONSTANT),
  rule("property", TEXT),
  rule("property.readonly", CONSTANT),
  rule("builtinConstant", CONSTANT),
];

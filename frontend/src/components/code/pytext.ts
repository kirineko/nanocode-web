/** ty 返回的类型和文档的排版:纯字符串处理,不碰 Monaco。 */

/** 超过这个长度的签名按参数换行:补全旁边的说明面板放不下一整行 */
const ONE_LINE_SIGNATURE = 60;

/** 按最外层的逗号切开,方括号和圆括号里的逗号不算 */
function splitTop(text: string): string[] {
  const parts: string[] = [];
  let depth = 0;
  let start = 0;
  for (let i = 0; i < text.length; i++) {
    if ("([{".includes(text[i])) depth++;
    else if (")]}".includes(text[i])) depth--;
    else if (text[i] === "," && depth === 0) {
      parts.push(text.slice(start, i));
      start = i + 1;
    }
  }
  parts.push(text.slice(start));
  return parts.map((part) => part.trim()).filter(Boolean);
}

function overloads(detail: string): string[] {
  return detail.startsWith("Overload[") ? splitTop(detail.slice("Overload[".length, -1)) : [detail];
}

function breakParams(signature: string): string {
  if (signature.length <= ONE_LINE_SIGNATURE) return signature;
  const open = signature.indexOf("(");
  if (open < 0) return signature;
  let depth = 0;
  for (let i = open; i < signature.length; i++) {
    if ("([{".includes(signature[i])) depth++;
    else if (")]}".includes(signature[i]) && --depth === 0) {
      const params = splitTop(signature.slice(open + 1, i));
      if (params.length < 2) return signature;
      return `${signature.slice(0, open)}(\n    ${params.join(",\n    ")},\n)${signature.slice(i + 1)}`;
    }
  }
  return signature;
}

export function formatSignature(detail: string, name: string): string {
  // 重载的每一条只有参数表,补上函数名
  return overloads(detail)
    .map((item) => breakParams(item.startsWith("(") ? `def ${name}${item}` : item))
    .join("\n");
}

/** 类的构造签名:`(a: int) -> Linear` 写成 `class Linear(a: int)` */
export function classSignature(name: string, labels: string[]): string {
  if (labels.length === 0) return `class ${name}`;
  return labels.map((label) => breakParams(`class ${name}${label.replace(/ -> [^()]*$/, "")}`)).join("\n");
}

/** 候选右侧的一小段:是类、哪个模块,或者签名和类型(名字左边已经有了) */
export function shortDetail(detail: string, kind: string): string {
  const module = /^<module '(.+)'>$/.exec(detail);
  if (module) return module[1];
  if (detail.startsWith("<class ") || (!detail && kind === "Class")) return "class";
  const [first, ...rest] = overloads(detail);
  const short = first.replace(/^(bound method |def )[\w.]+(?=[([])/, "");
  return rest.length ? `${short}  +${rest.length}` : short;
}

/** PyTorch 等库的文档是 reStructuredText,ty 原样当 Markdown 给出来,行内标记会露在外面 */
export function cleanDoc(text: string): string {
  return text
    .replace(/:(?:[\w]+:)+`~?([^`<]+?)\s*(?:<[^`>]*>)?`/g, "`$1`")
    .replace(/^\.\. (note|warning|seealso)::/gm, "**$1:**");
}

/** 定义所在的文件:依赖库只留包内路径 */
export function sourceFile(path: string): string {
  return path.replace(/^.*\/(site-packages|dist-packages)\//, "").replace(/^.*\/lib\/python[\d.]+\//, "");
}

"""查看器里的灰字补全:用 DeepSeek 的 FIM(按前后文填中间)接口续写光标处的代码。

三件事:拼提示(同项目被导入模块的签名 + 光标前后的窗口)、流式调用并在写完当前代码块时提前
断开、去掉和已有代码重复的部分。代码正文只进请求,不进日志。
"""

import ast
import asyncio
import json
import logging
import re
import time
from collections.abc import Iterator
from fnmatch import fnmatch
from functools import lru_cache
from pathlib import Path

import httpx

from graphcode import config
from graphcode.settings import (
    FIM_BLOCK_TOKENS,
    FIM_CONTEXT_CHARS,
    FIM_CONTEXT_FILE_BYTES,
    FIM_CONTEXT_FILES,
    FIM_IMPORT_CHARS,
    FIM_LINE_TOKENS,
    FIM_MAX_LINES,
    FIM_MODEL,
    FIM_PREFIX_CHARS,
    FIM_PREFIX_STEP,
    FIM_SECRET_NAMES,
    FIM_SUFFIX_CHARS,
    FIM_TIMEOUT,
    USER_AGENT,
)
from graphcode.viewer.files import own_source

logger = logging.getLogger(__name__)

PYTHON_SUFFIXES = (".py", ".pyi")
# 路径提示行用的注释符;没列出的类型不加,免得把注释语法插进 JSON、Markdown 之类
COMMENTS = {
    **dict.fromkeys((".py", ".pyi", ".sh", ".toml", ".yaml", ".yml", ".rb"), "#"),
    **dict.fromkeys(
        (".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".c", ".h", ".cpp", ".swift"), "//"
    ),
}
_IMPORT = re.compile(
    r"^[ \t]*(?:from[ \t]+[\w.]+[ \t]+import[ \t]+(?:\([^)]*\)|[^;\n#]+)|import[ \t]+[^;\n#]+)", re.M
)
_CONTINUATION = re.compile(r"^(\)|\]|\}|(else|elif|except|finally)\b)")


class FimError(RuntimeError):
    """给用户看的错误(中文)。"""


def is_secret(path: Path) -> bool:
    return any(fnmatch(path.name.lower(), pattern) for pattern in FIM_SECRET_NAMES)


# ------------------------------------------------------------------ 跨文件上下文
#
# 实测:不带上下文时模型会编字段名(`item.price_cents * item.quantity`),把被导入模块的签名放在
# 提示开头后写对了(`i.qty_units * i.unit_price_cents`)。用原样代码,注释掉的版本实测会返回空。


def _import_nodes(source: str) -> Iterator[ast.Import | ast.ImportFrom]:
    """正在敲的代码常有语法错误,只解析候选导入语句,绝不把整行原文拼到窗口外。"""
    for match in _IMPORT.finditer(source):
        if match.end() - match.start() > FIM_IMPORT_CHARS:
            continue
        try:
            node = ast.parse(match.group().strip()).body[0]
        except (SyntaxError, ValueError, RecursionError):
            continue
        if isinstance(node, ast.Import | ast.ImportFrom):
            yield node


def _imports(source: str) -> Iterator[tuple[str, tuple[str, ...] | None]]:
    for node in _import_nodes(source):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, None
        else:
            yield "." * node.level + (node.module or ""), tuple(alias.name for alias in node.names)


def _import_context(source: str) -> str:
    """只恢复导入本身,避免把同行注释、分号后的赋值和括号内的注释发给模型。"""
    lines = []
    remaining = FIM_IMPORT_CHARS
    for node in _import_nodes(source):
        line = ast.unparse(node) + "\n"
        if len(line) > remaining:
            break
        lines.append(line)
        remaining -= len(line)
    return "".join(lines)


def _module_file(spec: str, path: Path, root: Path) -> Path | None:
    level = len(spec) - len(spec.lstrip("."))
    parts = [p for p in spec[level:].split(".") if p]
    if level:
        base = path.parent
        for _ in range(level - 1):
            base = base.parent
        if not base.is_relative_to(root):
            return None
        bases = [base]
    else:
        # 从文件所在目录往上到工作区根,再加 src 布局
        bases = [p for p in path.parents if p.is_relative_to(root)] + [root / "src"]
    for base in bases:
        target = base.joinpath(*parts) if parts else base
        candidates = [target / "__init__.py"]
        if parts:
            candidates.insert(0, target.with_name(target.name + ".py"))
        for candidate in candidates:
            if not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if resolved != path and own_source(root, resolved) and not is_secret(resolved):
                return resolved
    return None


class _HideStrings(ast.NodeTransformer):
    """默认值里的字符串可能是密钥或大段文本,签名里只要知道有默认值。"""

    def visit_Constant(self, node: ast.Constant) -> ast.Constant:
        if isinstance(node.value, str) and len(node.value) > 16:
            return ast.Constant("...")
        return node


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef, indent: str) -> list[str]:
    lines = [
        f"{indent}@{d.id}"
        for d in node.decorator_list
        if isinstance(d, ast.Name) and d.id in ("property", "classmethod", "staticmethod")
    ]
    args = _HideStrings().visit(node.args)
    returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    keyword = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    lines.append(f"{indent}{keyword} {node.name}({ast.unparse(args)}){returns}: ...")
    return lines


def _variable(node: ast.stmt, indent: str) -> str | None:
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return f"{indent}{node.target.id}: {ast.unparse(node.annotation)}"
    if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
        # 不带值:常量里可能是密钥
        return f"{indent}{node.targets[0].id} = ..."
    return None


def _class(node: ast.ClassDef) -> list[str]:
    bases = ", ".join(ast.unparse(b) for b in node.bases)
    lines = [f"class {node.name}({bases}):" if bases else f"class {node.name}:"]
    for item in node.body:
        if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
            if item.name == "__init__" or not item.name.startswith("_"):
                lines.extend(_signature(item, "    "))
        elif line := _variable(item, "    "):
            lines.append(line)
    if len(lines) == 1:
        lines.append("    ...")
    return lines


@lru_cache(maxsize=128)
def _outline(
    path: str, stamp: tuple[int, int], names: tuple[str, ...] | None
) -> tuple[str, tuple[tuple[str, str], ...]]:
    """返回 (签名文本, 没在本文件定义、从别处再导出的 (模块, 名字))。stamp 只用来让缓存随文件更新。"""
    try:
        # stat 后文件仍可能被换掉,读取本身也要限长。
        with Path(path).open("rb") as stream:
            data = stream.read(FIM_CONTEXT_FILE_BYTES + 1)
        if len(data) > FIM_CONTEXT_FILE_BYTES:
            return "", ()
        tree = ast.parse(data.decode("utf-8-sig"))
    except (OSError, ValueError, SyntaxError, RecursionError):
        return "", ()
    lines: list[str] = []
    forwarded = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            wanted = node.name in names if names else not node.name.startswith("_")
            if wanted:
                lines.extend(_class(node) if isinstance(node, ast.ClassDef) else _signature(node, ""))
        elif isinstance(node, ast.ImportFrom) and names:
            spec = "." * node.level + (node.module or "")
            forwarded += [(spec, a.name) for a in node.names if (a.asname or a.name) in names]
        elif (line := _variable(node, "")) and (
            line.split(":")[0].split(" ")[0] in names if names else line[:1].isupper()
        ):
            lines.append(line)
    return "\n".join(lines), tuple(forwarded)


def _stamped_outline(path: Path, names: tuple[str, ...] | None):
    try:
        stat = path.stat()
    except OSError:
        return "", ()
    if stat.st_size > FIM_CONTEXT_FILE_BYTES:
        return "", ()
    try:
        return _outline(str(path), (stat.st_mtime_ns, stat.st_size), names)
    except RecursionError:
        # 过深的表达式可能在反解析签名时溢出,不影响当前文件的补全。
        return "", ()


def _want(wanted: dict, target: Path, names: tuple[str, ...] | None) -> None:
    """同一个文件只出一段:把名字并到一起,None(整个模块)盖过具体名字。"""
    if target not in wanted:
        if len(wanted) < FIM_CONTEXT_FILES:
            wanted[target] = names
    elif wanted[target] is not None:
        wanted[target] = None if names is None else tuple(dict.fromkeys((*wanted[target], *names)))


def related_context(root: Path, path: Path, source: str) -> str:
    """当前文件导入的同项目模块的签名。第三方库模型本来就认识,不带。"""
    wanted: dict[Path, tuple[str, ...] | None] = {}
    for spec, names in _imports(source):
        if len(wanted) >= FIM_CONTEXT_FILES:
            break
        if names is not None:
            joiner = "" if spec.endswith(".") else "."
            # `from pkg import mod`:名字本身是子模块
            modules = {n: _module_file(f"{spec}{joiner}{n}", path, root) for n in names}
            for target in modules.values():
                if target:
                    _want(wanted, target, None)
            names = tuple(n for n in names if not modules[n])
            if not names:
                continue
        if target := _module_file(spec, path, root):
            _want(wanted, target, names)

    # 包的 __init__ 只做再导出时,跟一层到真正定义的文件
    for target, names in list(wanted.items()):
        if len(wanted) >= FIM_CONTEXT_FILES:
            break
        for spec, name in _stamped_outline(target, names)[1]:
            if len(wanted) >= FIM_CONTEXT_FILES:
                break
            if origin := _module_file(spec, target, root):
                _want(wanted, origin, (name,))

    blocks: list[str] = []
    budget = FIM_CONTEXT_CHARS
    for target, names in wanted.items():
        text = _stamped_outline(target, names)[0]
        if not text:
            continue
        block = f"# Path: {target.relative_to(root).as_posix()}\n{text}\n\n"
        if len(block) > budget:
            block = block[: block.rfind("\n", 0, budget) + 1]
        blocks.append(block)
        budget -= len(block)
        if budget < 200:
            break
    return "".join(blocks)


# ------------------------------------------------------------------ 提示


def window(prefix: str, suffix: str) -> tuple[str, str]:
    """裁出光标前后的窗口。

    DeepSeek 缓存按前缀匹配:实测起点挪一行命中就归零(3644 token 全部未命中),起点不动时继续
    打字仍命中约 70%。所以起点按 FIM_PREFIX_STEP 整步移动,再对齐到行首。
    """
    if len(prefix) > FIM_PREFIX_CHARS:
        start = -(-(len(prefix) - FIM_PREFIX_CHARS) // FIM_PREFIX_STEP) * FIM_PREFIX_STEP
        line = prefix.find("\n", start - 1)
        prefix = prefix[line + 1 if line >= 0 else start :]
    if len(suffix) > FIM_SUFFIX_CHARS:
        end = suffix.rfind("\n", 0, FIM_SUFFIX_CHARS)
        suffix = suffix[: end + 1 if end > 0 else FIM_SUFFIX_CHARS]
    return prefix, suffix


def build_prompt(root: Path, path: Path, prefix: str, suffix: str) -> tuple[str, str]:
    head, tail = window(prefix, suffix)
    comment = COMMENTS.get(path.suffix.lower())
    context = ""
    if path.suffix in PYTHON_SUFFIXES:
        context = related_context(root, path, prefix + suffix)
        if len(head) < len(prefix):
            # 被裁掉的开头里有 import,模型需要知道名字从哪来
            head = _import_context(prefix[: len(prefix) - len(head)]) + head
    marker = f"{comment} Path: {path.relative_to(root).as_posix()}\n" if comment else ""
    return context + marker + head, tail


# ------------------------------------------------------------------ 结果处理


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def cut_block(generated: str, line_prefix: str, next_line: str, *, final: bool) -> tuple[str, bool]:
    """只留下光标所在代码块的这一段。返回 (保留的文本, 后面是否不用再等了)。

    实测模型会一路写下去(补一个 push 顺带写完 pop、peek、size),灰字太长既看不过来,
    也白花时间和输出费用。规则:缩进退到光标之外就停;空行之后回到同级也停;和下一行已有代码
    重复就停;最多 FIM_MAX_LINES 行。
    """
    pieces = generated.split("\n")
    # 流式时最后一段可能还没写完,不参与判断
    complete = pieces if final else pieces[:-1]
    if not complete:
        return generated, False
    base = _indent(line_prefix) if line_prefix.strip() else len(line_prefix)
    opener = (line_prefix + complete[0]).rstrip().endswith(":")
    kept = [complete[0]]
    blank = False
    for line in complete[1:]:
        stripped = line.strip()
        if not stripped:
            blank = True
            kept.append(line)
            continue
        indent = _indent(line)
        continuation = bool(_CONTINUATION.match(stripped))
        repeats = len(stripped) > 3 and stripped == next_line.strip() and indent == _indent(next_line)
        # 还没写出任何内容时的空行只是段落间隔,不能当成「这段写完了」
        written = any(kept_line.strip() for kept_line in kept)
        dedent = indent < base or (blank and written and indent <= base and not continuation)
        # `if x:` 后面只要缩进更深的行,同级的下一条语句不算
        outside = opener and bool(line_prefix.strip()) and indent <= base and not continuation
        if repeats or dedent or outside or len(kept) >= FIM_MAX_LINES:
            return "\n".join(kept).rstrip(), True
        blank = False
        kept.append(line)
    return generated if not final else "\n".join(kept).rstrip(), False


def _imbalance(text: str) -> int:
    brackets = sum(text.count(a) - text.count(b) for a, b in ("()", "[]", "{}"))
    return abs(brackets) + text.count('"') % 2 + text.count("'") % 2


def trim_overlap(text: str, line_prefix: str, rest: str) -> str:
    """去掉和光标后已有内容重复的结尾。实测 `print(|)` 会补出 `items[0])`,多一个右括号。

    只有去掉后括号和引号更配对才去,`foo(bar(|)` 补 `x)` 这种需要保留。
    """
    for size in range(min(len(text), len(rest)), 0, -1):
        if not text.endswith(rest[:size]):
            continue
        shorter = text[:-size]
        if _imbalance(line_prefix + shorter + rest) < _imbalance(line_prefix + text + rest):
            return shorter
    return "" if text.strip() == rest.strip() else text


def repeats_above(prefix: str, text: str) -> bool:
    """光标在空行上时,补出的第一行和上面最后一行代码一样。

    实测在函数末尾之后的空行上,模型常把刚写的 `return ...` 原样再抄一遍。
    """
    lines = prefix.split("\n")
    if lines[-1].strip():
        return False
    above = next((line.strip() for line in reversed(lines[:-1]) if line.strip()), "")
    first = next((line.strip() for line in text.split("\n") if line.strip()), "")
    # 很短的行(`)`、`else:` 之类)重复是正常的
    return len(first) > 5 and first == above


# ------------------------------------------------------------------ 请求

_clients: dict[asyncio.AbstractEventLoop, httpx.AsyncClient] = {}


def _client() -> httpx.AsyncClient:
    # 复用连接省掉每次的 TLS 握手;AsyncClient 绑定事件循环,换了循环(测试里)要另建
    loop = asyncio.get_running_loop()
    if loop not in _clients:
        for old in [key for key in _clients if key.is_closed()]:
            del _clients[old]
        _clients[loop] = httpx.AsyncClient(timeout=FIM_TIMEOUT)
    return _clients[loop]


async def close() -> None:
    client = _clients.pop(asyncio.get_running_loop(), None)
    if client is not None:
        await client.aclose()


def _status_error(status: int) -> FimError:
    reason = {
        401: "DeepSeek API Key 无效",
        402: "DeepSeek 账户余额不足",
        429: "请求太频繁,被 DeepSeek 限流",
    }.get(status, "DeepSeek 接口出错")
    return FimError(f"{reason}(HTTP {status})")


async def complete(root: Path, path: Path, prefix: str, suffix: str) -> dict:
    """返回 {"text": 要插入到光标处的内容};没有可补的时为空串。"""
    line_prefix = prefix[prefix.rfind("\n") + 1 :]
    rest, _, below = suffix.partition("\n")
    rest = rest.rstrip("\r")
    # 光标后这一行还有内容时只补这一行
    single = bool(rest.strip())
    next_line = next((line for line in below.split("\n") if line.strip()), "")
    prompt, tail = await asyncio.to_thread(build_prompt, root, path, prefix, suffix)
    body = {
        "model": FIM_MODEL,
        "prompt": prompt,
        "suffix": tail,
        "max_tokens": FIM_LINE_TOKENS if single else FIM_BLOCK_TOKENS,
        "temperature": 0,
        "stream": True,
        **({"stop": ["\n"]} if single else {}),
    }
    headers = {
        "Authorization": f"Bearer {config.api_key('deepseek')}",
        "User-Agent": USER_AGENT,
    }
    text, done = "", False
    started = time.perf_counter()
    try:
        async with _client().stream(
            "POST", f"{config.base_url('deepseek')}/beta/completions", json=body, headers=headers
        ) as response:
            if response.status_code != 200:
                raise _status_error(response.status_code)
            async for line in response.aiter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                chunk = json.loads(line[6:])
                piece = chunk["choices"][0].get("text") or ""
                text += piece
                if not single and "\n" in piece:
                    text, done = cut_block(text, line_prefix, next_line, final=False)
                    if done:
                        break  # 断开流,服务端停止生成
    except httpx.TimeoutException as exc:
        raise FimError(f"DeepSeek 超过 {FIM_TIMEOUT:g} 秒没有返回") from exc
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
        raise FimError("无法连接 DeepSeek 或返回格式异常") from exc
    if single:
        text = trim_overlap(text.split("\n")[0], line_prefix, rest)
    else:
        if not done:
            text, _ = cut_block(text, line_prefix, next_line, final=True)
        text = text.rstrip()
    if repeats_above(prefix, text):
        text = ""
    logger.debug(
        "代码补全 %.0fms,输入 %d 字符,输出 %d 字符",
        (time.perf_counter() - started) * 1000, len(prompt) + len(tail), len(text),
    )
    return {"text": text if text.strip() else ""}

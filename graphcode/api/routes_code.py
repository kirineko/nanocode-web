"""代码查看器接口:目录树、文件清单、读写文件、Python 语义查询与补全。

语义查询用 POST:编辑器里没保存的内容要随请求带上。app.py 把成功的查询记在 DEBUG。
"""

import asyncio
import hashlib
import logging
import os
from contextlib import suppress
from pathlib import Path

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from graphcode import config, envs
from graphcode.agent.tools.diagnostics import lsp_enabled
from graphcode.common.runtime import resolve_workspace
from graphcode.settings import (
    CODE_COMPLETION_DOC_CHARS,
    CODE_COMPLETION_MAX,
    CODE_DIAGNOSTICS_MAX,
    CODE_FILE_BYTES,
    CODE_INLAY_LABEL_CHARS,
    CODE_LIST_MAX,
    CODE_SYMBOLS_MAX,
    DEFAULT_CWD,
)
from graphcode.viewer import files, fim, formatting, pyls

logger = logging.getLogger(__name__)

router = APIRouter()

PYTHON_SUFFIXES = (".py", ".pyi")
# 对外的功能名 → (LSP 方法, 是否需要光标位置)
FEATURES = {
    "tokens": ("textDocument/semanticTokens/full", False),
    "symbols": ("textDocument/documentSymbol", False),
    "definition": ("textDocument/definition", True),
    "typedef": ("textDocument/typeDefinition", True),
    "references": ("textDocument/references", True),
    "hover": ("textDocument/hover", True),
    "highlights": ("textDocument/documentHighlight", True),
    "completion": ("textDocument/completion", True),
    "signature": ("textDocument/signatureHelp", True),
    "diagnostics": ("textDocument/diagnostic", False),
    "inlay": ("textDocument/inlayHint", False),
    "actions": ("textDocument/codeAction", False),
}
# 敲这些字符弹出的补全,要告诉 ty 是被哪个字符触发的
COMPLETION_TRIGGERS = (".", '"', "'")
# pet 的环境种类名 → 界面上的来源说明,没列的原样显示
MANAGERS = {
    "globalpaths": "系统",
    "linuxglobal": "系统",
    "windowsregistry": "系统",
    "windowsstore": "Microsoft Store",
    "maccommandlinetools": "Xcode 命令行工具",
    "macxcode": "Xcode",
    "macpythonorg": "python.org",
    "pyenvvirtualenv": "pyenv",
}


def _root(workspace: str) -> Path:
    resolved, error = resolve_workspace(workspace.strip() or DEFAULT_CWD)
    if error:
        raise files.ViewerError(error)
    return Path(resolved or DEFAULT_CWD).resolve()


def _fail(error: Exception) -> dict:
    return {"ok": False, "error": str(error)}


@router.get("/api/code/tree")
def code_tree(workspace: str = "", path: str = ""):
    try:
        return {"ok": True, "entries": files.list_dir(_root(workspace), path)}
    except files.ViewerError as err:
        return _fail(err)


@router.get("/api/code/files")
def code_files(workspace: str = "", mentions: bool = False):
    """快速打开用的全量文件清单。"""
    try:
        root = _root(workspace)
    except files.ViewerError as err:
        return _fail(err)
    paths = []
    for entry in files.walk_files(root):
        path = Path(entry.path)
        # 菜单插入的是相对路径,不应推荐发送时会被拒绝的外部链接。
        if mentions and entry.is_symlink():
            try:
                if not path.resolve(strict=True).is_relative_to(root):
                    continue
            except (OSError, RuntimeError):
                continue
        paths.append(files.display_path(root, path))
    return {"ok": True, "files": paths, "truncated": len(paths) >= CODE_LIST_MAX}


@router.get("/api/code/file")
def code_file(path: str, workspace: str = "", known: str = "", resolve_only: bool = False):
    """读一个文件。known 是前端手里的版本号,没变就不回传内容。"""
    try:
        root = _root(workspace)
        target = files.resolve_file(root, path)
        # 图片建标签前也要和源码共用规范路径,但不能按文本读取二进制或大图。
        if resolve_only:
            return {"ok": True, "path": files.display_path(root, target)}
        text, version, editable = files.read_text(root, target)
    except files.MissingFile as err:
        return {**_fail(err), "missing": True}
    except files.ViewerError as err:
        return _fail(err)
    body = {
        "ok": True,
        "path": files.display_path(root, target),
        "version": version,
        "external": not target.is_relative_to(root),
    }
    if target.suffix in PYTHON_SUFFIXES:
        # 配置文件可能随时被改,内容没变也要带上
        body["ruff_config"] = formatting.config_path(root, target)
    if known == version:
        return {**body, "unchanged": True}
    return {**body, "content": text, "editable": editable}


@router.get("/api/code/image")
def code_image(path: str, workspace: str = "", known: str = ""):
    """图片原始字节;版本号没变回 204,出错回 JSON。"""
    try:
        root = _root(workspace)
        data, media, version = files.read_image(root, files.resolve_file(root, path))
    except files.MissingFile as err:
        return {**_fail(err), "missing": True}
    except files.ViewerError as err:
        return _fail(err)
    headers = {
        "X-Graphcode-Version": version,
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        # SVG 能带脚本:直接访问这个地址时不能让它以本应用的身份运行
        "Content-Security-Policy": "sandbox",
    }
    if known == version:
        return Response(status_code=204, headers=headers)
    return Response(data, media_type=media, headers=headers)


def _locations(root: Path, result) -> list[dict]:
    """Location / LocationLink 两种形状统一成 {path, range};工作区外的目标登记放行。"""
    items = result if isinstance(result, list) else [result] if result else []
    out = []
    for item in items:
        uri = item.get("targetUri") or item.get("uri", "")
        if not uri.startswith("file:"):
            continue
        target = Path.from_uri(uri).resolve()
        if not target.is_relative_to(root):
            files.allow_external(target)
        out.append(
            {
                "path": files.display_path(root, target),
                "range": item.get("targetSelectionRange") or item["range"],
            }
        )
    return out


class SaveBody(BaseModel):
    path: str
    content: str
    base: str  # 编辑所基于的磁盘版本;空串表示文件已不存在
    workspace: str = ""


@router.post("/api/code/file")
def code_save(body: SaveBody):
    try:
        root = _root(body.workspace)
        target = files.resolve_file(root, body.path)
        saved, version = files.write_text(root, target, body.content, body.base)
    except files.ViewerError as err:
        return _fail(err)
    if not saved:
        return {"ok": False, "conflict": True, "version": version, "error": "磁盘上的文件已经变了"}
    logger.info("查看器保存文件 %s(%d 字符)", files.display_path(root, target), len(body.content))
    return {"ok": True, "version": version}


class FormatBody(BaseModel):
    path: str
    content: str
    workspace: str = ""
    imports: bool = False
    layout: bool = False
    lines: tuple[int, int] | None = None


@router.post("/api/code/format")
def code_format(body: FormatBody):
    """用 ruff 整理编辑器里的内容,只返回结果,不写盘。"""
    try:
        root = _root(body.workspace)
        target = files.resolve_file(root, body.path)
        if target.suffix not in PYTHON_SUFFIXES or not files.own_source(root, target):
            raise files.ViewerError("只能格式化工作区里的 Python 文件")
        if len(body.content.encode("utf-8")) > CODE_FILE_BYTES:
            raise files.ViewerError("文件过大")
        content = formatting.tidy(
            root, target, body.content, imports=body.imports, layout=body.layout, lines=body.lines
        )
    except files.ViewerError as err:
        return _fail(err)
    return {"ok": True, "content": content}


class LintBody(BaseModel):
    path: str
    workspace: str = ""
    content: str


@router.post("/api/code/lint")
def code_lint(body: LintBody):
    """ruff 检查编辑器内容(不写盘),和 ty 的诊断分开显示。"""
    try:
        root = _root(body.workspace)
        target = files.resolve_file(root, body.path)
        if target.suffix not in PYTHON_SUFFIXES or not files.own_source(root, target):
            raise files.ViewerError("只检查工作区里的 Python 文件")
        if len(body.content.encode()) > CODE_FILE_BYTES:
            raise files.ViewerError("文件太大")
        found = formatting.lint(root, target, body.content)
    except files.ViewerError as err:
        return _fail(err)
    return {"ok": True, "result": found[:CODE_DIAGNOSTICS_MAX]}


@router.get("/api/code/symbols")
def code_symbols(workspace: str = "", query: str = ""):
    """全项目符号搜索:类、函数、模块级变量。"""
    try:
        root = _root(workspace)
        if not lsp_enabled(str(root)):
            raise files.ViewerError("GRAPHCODE_LSP_ROOTS 未包含当前工作区,语义功能已关闭")
        found = pyls.workspace_symbols(root, query) or []
    except (files.ViewerError, pyls.PyLsError) as err:
        return _fail(err)
    symbols = []
    for item in found:
        location = item.get("location") or {}
        uri = location.get("uri", "")
        if not uri.startswith("file:") or "range" not in location:
            continue
        target = Path.from_uri(uri).resolve()
        if not files.own_source(root, target):
            continue
        symbols.append(
            {
                "name": item["name"],
                "kind": item.get("kind", 0),
                "container": item.get("containerName") or "",
                "path": files.display_path(root, target),
                "range": location["range"],
            }
        )
        if len(symbols) >= CODE_SYMBOLS_MAX:
            break
    return {"ok": True, "symbols": symbols}


class CompleteBody(BaseModel):
    path: str
    workspace: str = ""
    prefix: str
    suffix: str = ""
    explicit: bool = False


@router.post("/api/code/complete")
async def code_complete(body: CompleteBody, request: Request):
    """灰字补全。浏览器取消请求(用户又敲了字)时一起中断上游生成,不白花输出费用。"""
    if not config.fim_enabled():
        return {"ok": False, "disabled": True, "error": "代码补全未开启或未配置 DeepSeek API Key"}
    try:
        root = _root(body.workspace)
        target = files.resolve_file(root, body.path)
        if not files.own_source(root, target):
            raise files.ViewerError("只能补全工作区里的文件")
        if len(body.prefix) + len(body.suffix) > CODE_FILE_BYTES:
            raise files.ViewerError("文件过大")
    except files.ViewerError as err:
        return _fail(err)
    if fim.is_secret(target):
        return {"ok": True, "text": ""}
    task = asyncio.create_task(fim.complete(root, target, body.prefix, body.suffix, explicit=body.explicit))
    while not task.done():
        await asyncio.wait({task}, timeout=0.05)
        if not task.done() and await request.is_disconnected():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            return Response(status_code=204)
    try:
        return {"ok": True, "text": task.result()["text"]}
    except fim.FimError as err:
        logger.warning("代码补全失败: %s", err)
        return _fail(err)


class CreateBody(BaseModel):
    name: str
    parent: str = ""  # 工作区内的目录,空串是工作区根
    directory: bool = False
    workspace: str = ""


@router.post("/api/code/create")
def code_create(body: CreateBody):
    try:
        root = _root(body.workspace)
        path = files.create_entry(root, body.parent, body.name, body.directory)
    except files.ViewerError as err:
        return _fail(err)
    logger.info("查看器新建%s %s", "目录" if body.directory else "文件", path)
    return {"ok": True, "path": path}


class ReleaseBody(BaseModel):
    path: str
    workspace: str = ""


@router.post("/api/code/release")
def code_release(body: ReleaseBody):
    """放弃未保存的修改:语言服务器里那份编辑器内容要丢掉。"""
    try:
        root = _root(body.workspace)
        pyls.release(root, files.resolve_file(root, body.path))
    except files.ViewerError as err:
        return _fail(err)
    return {"ok": True}


def _describe(env: envs.PyEnv, root: Path) -> dict:
    prefix = Path(env.prefix)
    local = prefix.is_relative_to(root)
    if local:
        label = prefix.relative_to(root).as_posix()
    elif env.kind == "python":
        label = f"Python {env.version}".strip()
    else:
        label = env.name
    where = env.executable if env.kind == "python" else env.prefix
    home = str(Path.home())
    if where.startswith(home + os.sep):
        where = "~" + where[len(home) :]
    return {
        "id": env.id,
        "kind": env.kind,
        "label": label,
        "version": env.version,
        "manager": MANAGERS.get(env.manager, env.manager),
        "path": where,
        "local": local,
    }


def _environments(root: Path, refresh: bool) -> dict:
    found, warning = envs.discover(root, refresh)
    items = [_describe(env, root) for env in found]
    by_id = {item["id"]: item for item in items}

    def pick(choice: envs.Choice) -> dict | None:
        if choice.env is None:
            return None
        # 清单里的条目带 pet 给的版本和来源,比按路径认出来的全
        return {**(by_id.get(choice.env.id) or _describe(choice.env, root)), "source": choice.source}

    current = envs.resolve(root, root)
    return {
        "ok": True,
        "envs": items,
        "active": pick(current),
        "auto": pick(envs.automatic(root, root)),
        "manual": current.source == "manual",
        "note": current.note,
        "warning": warning,
    }


@router.get("/api/code/env")
def code_env(workspace: str = "", refresh: bool = False):
    """当前工作区用的 Python 环境和可选清单。"""
    try:
        return _environments(_root(workspace), refresh)
    except files.ViewerError as err:
        return _fail(err)


class EnvBody(BaseModel):
    id: str  # 空串表示回到自动选择
    workspace: str = ""


@router.post("/api/code/env")
def code_env_select(body: EnvBody):
    try:
        root = _root(body.workspace)
    except files.ViewerError as err:
        return _fail(err)
    # 选中的解释器会进命令的 PATH,只接受发现清单里的
    if body.id and body.id not in {env.id for env in envs.discover(root, refresh=False)[0]}:
        return _fail(ValueError("这个环境已经不在清单里,请刷新后再选"))
    envs.save_choice(root, body.id)
    pyls.drop(root)
    logger.info("工作区 Python 环境:%s", "手动选择" if body.id else "自动")
    return _environments(root, refresh=False)


class PythonBody(BaseModel):
    path: str
    workspace: str = ""
    version: str = ""
    content: str | None = None  # 编辑器里没保存的内容;None 表示以磁盘为准
    line: int = 0  # 按 LSP 约定:从 0 起
    character: int = 0  # UTF-16 码元
    end_line: int = 0  # 行内提示和代码操作的范围终点
    end_character: int = 0
    trigger: str = ""  # 触发补全或签名提示的字符
    retrigger: bool = False


def _params(feature: str, body: PythonBody) -> dict:
    extra: dict = {}
    if FEATURES[feature][1]:
        extra["position"] = {"line": max(0, body.line), "character": max(0, body.character)}
    if feature == "references":
        extra["context"] = {"includeDeclaration": True}
    elif feature == "completion":
        typed = body.trigger in COMPLETION_TRIGGERS
        extra["context"] = {"triggerKind": 2, "triggerCharacter": body.trigger} if typed else {"triggerKind": 1}
    elif feature == "signature":
        context: dict = {"triggerKind": 2 if body.trigger else 1, "isRetrigger": body.retrigger}
        if body.trigger:
            context["triggerCharacter"] = body.trigger
        extra["context"] = context
    return extra


def _range(body: PythonBody) -> dict:
    return {
        "start": {"line": max(0, body.line), "character": max(0, body.character)},
        "end": {"line": max(0, body.end_line), "character": max(0, body.end_character)},
    }


def _overlaps(a: dict, b: dict) -> bool:
    def key(position: dict) -> tuple[int, int]:
        return position["line"], position["character"]

    return key(a["start"]) <= key(b["end"]) and key(b["start"]) <= key(a["end"])


def _actions(root: Path, target: Path, text: str, version: str, wanted: dict) -> list[dict]:
    """范围内 ty 诊断的快速修复。诊断在这里重新拉一次,不信任浏览器传回来的诊断内容。"""
    report, _ = pyls.query(root, "textDocument/diagnostic", target, text, version)
    diagnostics = [d for d in (report or {}).get("items", []) if _overlaps(d["range"], wanted)]
    if not diagnostics:
        return []
    found, _ = pyls.query(
        root,
        "textDocument/codeAction",
        target,
        text,
        version,
        {"range": wanted, "context": {"diagnostics": diagnostics}},
    )
    actions = []
    for action in found or []:
        changes = (action.get("edit") or {}).get("changes") or {}
        edits = [
            edit
            for uri, items in changes.items()
            if uri.startswith("file:") and Path.from_uri(uri).resolve() == target
            for edit in items
        ]
        # 只做当前文件里的修改;需要改别的文件的动作先不提供
        if edits and len(changes) == 1:
            actions.append({"title": action["title"], "edits": edits})
    return actions


def _inlay(result) -> list[dict]:
    """去掉推不出类型的提示:满屏的 `: Unknown` 只是噪音。"""
    hints = []
    for hint in result or []:
        label = hint.get("label", "")
        if isinstance(label, list):
            label = "".join(part.get("value", "") for part in label)
        if "Unknown" in label:
            continue
        if len(label) > CODE_INLAY_LABEL_CHARS:
            label = label[:CODE_INLAY_LABEL_CHARS] + "…"
        hints.append(
            {
                "position": hint["position"],
                "label": label,
                "kind": hint.get("kind"),
                "paddingLeft": bool(hint.get("paddingLeft")),
                "paddingRight": bool(hint.get("paddingRight")),
            }
        )
    return hints


def _completion(result) -> dict:
    """裁掉过长的文档和多余的候选。裁过候选就标记不完整,让编辑器继续敲字时重新查。"""
    if isinstance(result, dict):
        items, incomplete = result.get("items", []), bool(result.get("isIncomplete"))
    else:
        items, incomplete = result or [], False
    if len(items) > CODE_COMPLETION_MAX:
        items = sorted(items, key=lambda item: item.get("sortText") or item["label"])[:CODE_COMPLETION_MAX]
        incomplete = True
    for item in items:
        doc = item.get("documentation")
        if isinstance(doc, dict) and len(doc.get("value", "")) > CODE_COMPLETION_DOC_CHARS:
            doc["value"] = doc["value"][:CODE_COMPLETION_DOC_CHARS] + " …"
    return {"items": items, "incomplete": incomplete}


@router.post("/api/code/python/{feature}")
def code_python(feature: str, body: PythonBody):
    """Python 语义查询。"""
    if feature not in FEATURES:
        return _fail(ValueError("未知的查询类型"))
    try:
        root = _root(body.workspace)
        if not lsp_enabled(str(root)):
            return _fail(ValueError("GRAPHCODE_LSP_ROOTS 未包含当前工作区,语义功能已关闭"))
        target = files.resolve_file(root, body.path)
        if target.suffix not in PYTHON_SUFFIXES:
            return _fail(ValueError("只支持 Python 文件"))
        if body.content is None:
            text, current, _ = files.read_text(root, target)
            # 前端内容过期时行列号对不上,让它先刷新
            if body.version and body.version != current:
                return {"ok": True, "stale": True}
        else:
            data = body.content.encode()
            if len(data) > CODE_FILE_BYTES:
                return _fail(ValueError("文件太大,语义功能已关闭"))
            text, current = body.content, "buffer:" + hashlib.sha256(data).hexdigest()[:16]
        if feature == "actions":
            return {"ok": True, "result": _actions(root, target, text, current, _range(body))}
        extra = {"range": _range(body)} if feature == "inlay" else _params(feature, body)
        result, legend = pyls.query(root, FEATURES[feature][0], target, text, current, extra)
    except (files.ViewerError, pyls.PyLsError) as err:
        return _fail(err)
    if feature == "tokens":
        return {"ok": True, "legend": legend, "data": (result or {}).get("data", [])}
    if feature in ("definition", "references", "typedef"):
        return {"ok": True, "locations": _locations(root, result)}
    if feature == "completion":
        return {"ok": True, **_completion(result)}
    if feature == "inlay":
        return {"ok": True, "result": _inlay(result)}
    if feature == "diagnostics":
        return {"ok": True, "result": (result or {}).get("items", [])[:CODE_DIAGNOSTICS_MAX]}
    return {"ok": True, "result": result}

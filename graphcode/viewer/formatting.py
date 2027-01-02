"""查看器的保存时格式化:用 ruff 整理 import、格式化。只改编辑器里的内容,写盘仍走保存接口。"""

import io
import json
import os
import re
import subprocess
import sysconfig
import tokenize
import tomllib
from pathlib import Path

from graphcode import envs
from graphcode.agent.lsp import server_env
from graphcode.agent.tools.diagnostics import project_root
from graphcode.settings import CODE_FORMAT_TIMEOUT
from graphcode.viewer.files import ViewerError, display_path

# 同一目录里 ruff 按这个顺序取配置
CONFIG_NAMES = (".ruff.toml", "ruff.toml", "pyproject.toml")


def config_path(root: Path, path: Path) -> str:
    """ruff 会给这个文件采用的项目配置;空串表示没有,界面上默认不开保存时格式化。"""
    for parent in path.parents:
        for name in CONFIG_NAMES:
            candidate = parent / name
            if not candidate.is_file():
                continue
            if name == "pyproject.toml":
                try:
                    data = tomllib.loads(candidate.read_text(encoding="utf-8"))
                except (OSError, ValueError, RecursionError):
                    return ""
                # 配置写坏不能妨碍打开源码,也不能误用祖先目录的配置开启自动格式化。
                tool = data.get("tool", {})
                if not isinstance(tool, dict):
                    return ""
                if "ruff" not in tool:
                    continue
                if not isinstance(tool["ruff"], dict):
                    return ""
            return display_path(root, candidate)
    return ""


def _scripts_name() -> str:
    return "ruff.exe" if os.name == "nt" else "ruff"


def ruff_binary(root: Path, path: Path) -> Path:
    """默认只运行应用自带的 ruff,手动选择环境后才使用环境里的版本。"""
    choice = envs.resolve(project_root(path, root, True), root)
    env = choice.env
    # 自动发现的 .venv / .conda 也可能随仓库一起检出,保存文件不应触发其中的程序。
    if env and env.kind != "python" and choice.source == "manual":
        exe = Path(env.prefix) / ("Scripts" if os.name == "nt" else "bin") / _scripts_name()
        if exe.is_file() and os.access(exe, os.X_OK):
            return exe
    return Path(sysconfig.get_path("scripts")) / _scripts_name()


def _run(exe: Path, args: list[str], text: str, cwd: Path, ok: tuple[int, ...] = (0,)) -> str:
    try:
        proc = subprocess.run(
            [str(exe), *args],
            input=text.encode("utf-8"),
            capture_output=True,
            cwd=cwd,
            # 和语言服务器一样只给白名单环境变量,项目里的 ruff 拿不到 API Key
            env=server_env(),
            timeout=CODE_FORMAT_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise ViewerError(f"ruff 超过 {CODE_FORMAT_TIMEOUT:g} 秒没有返回") from exc
    except OSError as exc:
        raise ViewerError(f"无法运行 {exe}: {exc.strerror}") from exc
    if proc.returncode not in ok:
        # 语法错误、配置写错、required-version 不符都在 stderr 里
        lines = proc.stderr.decode("utf-8", errors="replace").split("\n")
        reason = " ".join(line.strip() for line in lines if line.strip()).removeprefix("error: ")
        raise ViewerError(reason[:300] or f"ruff 退出码 {proc.returncode}")
    return proc.stdout.decode("utf-8")


def tidy(
    root: Path,
    path: Path,
    text: str,
    *,
    imports: bool,
    layout: bool,
    lines: tuple[int, int] | None = None,
) -> str:
    """整理 import(imports)和格式化(layout)。lines 是含首尾的行号,只格式化这几行。"""
    exe = ruff_binary(root, path)
    # --force-exclude:项目里排除的文件(生成代码等)经 stdin 传入时默认仍会被处理
    target = ["--force-exclude", "--stdin-filename", str(path), "-"]
    if imports:
        # 只选 I 规则:命令行的 --select 会盖掉项目的 select / extend-select,不会顺带删未使用的 import
        text = _run(exe, ["check", "--select", "I", "--fix-only", *target], text, root)
    if layout:
        span = [] if lines is None else ["--range", f"{lines[0]}-{lines[1] + 1}"]
        text = _run(exe, ["format", *span, *target], text, root)
    return text


_NOQA = re.compile(r"#\s*noqa\b(?:\s*:\s*([A-Z]+\d+(?:[,\s]+[A-Z]+\d+)*))?", re.I)


def _directives(text: str) -> dict[int, int]:
    """记录已有规则列表的末尾位置。只在注释里找,避免改到字符串里的 # noqa。"""
    ends = {}
    if "noqa" in text.lower():
        try:
            for token in tokenize.generate_tokens(io.StringIO(text).readline):
                if token.type == tokenize.COMMENT and (match := _NOQA.search(token.string)):
                    ends[token.start[0] - 1] = token.start[1] + match.end(1) if match[1] else -1
        except (tokenize.TokenError, IndentationError):
            # 正在输入的代码可能不完整,已识别的注释仍然有效。
            pass
    return ends


def _ignore_edit(lines: list[str], ends: dict[int, int], row: int, code: str) -> dict | None:
    # 语法错误不能用 noqa 忽略。整行已忽略时也不追加第二条指令。
    if not re.fullmatch(r"[A-Z]+\d+", code) or not 0 <= row < len(lines):
        return None
    end = ends.get(row, len(lines[row].rstrip("\r")))
    if end < 0:
        return None
    pos = {"line": row, "character": _column(lines[row], end + 1)}
    return {"range": {"start": pos, "end": pos}, "newText": f", {code}" if row in ends else f"  # noqa: {code}"}


def _column(line: str, column: int) -> int:
    """ruff 的列号按 Unicode 码点从 1 起;编辑器按 UTF-16 码元从 0 起(表情符号占两个)。"""
    return len(line[: column - 1].encode("utf-16-le")) // 2


def _lsp_range(lines: list[str], start: dict, end: dict) -> dict:
    def position(point: dict) -> dict:
        row = point["row"] - 1
        line = lines[row] if 0 <= row < len(lines) else ""
        return {"line": row, "character": _column(line, point["column"])}

    return {"start": position(start), "end": position(end)}


def lint(root: Path, path: Path, text: str) -> list[dict]:
    """`ruff check` 的结果,按项目配置;每条带位置、说明和可选的修复。"""
    exe = ruff_binary(root, path)
    # 项目开启 fix-only 会吞掉诊断,检查时同时关闭两个修复开关。退出码 1 表示有告警,不是失败
    output = _run(
        exe,
        [
            "check", "--no-fix", "--no-fix-only", "--output-format", "json",
            "--force-exclude", "--stdin-filename", str(path), "-",
        ],
        text,
        root,
        ok=(0, 1),
    )
    try:
        items = json.loads(output or "[]")
    except ValueError as exc:
        raise ViewerError("ruff 输出格式异常") from exc
    lines = text.split("\n")
    ends = _directives(text) if items else {}
    found = []
    for item in items:
        code = item.get("code") or item.get("name") or ""
        row = (item.get("noqa_row") or item["location"]["row"]) - 1
        entry = {
            "range": _lsp_range(lines, item["location"], item["end_location"]),
            "code": code,
            "message": item.get("message", ""),
            "url": item.get("url") or "",
            "ignore": _ignore_edit(lines, ends, row, code),
            "fix": None,
        }
        fix = item.get("fix")
        # display 级别的修复只给人看,不能直接应用
        if fix and fix.get("applicability") != "display":
            entry["fix"] = {
                "title": fix.get("message") or f"修复 {code}",
                "safe": fix.get("applicability") == "safe",
                "edits": [
                    {"range": _lsp_range(lines, edit["location"], edit["end_location"]), "newText": edit["content"]}
                    for edit in fix["edits"]
                ],
            }
        found.append(entry)
    return found

"""查看器的保存时格式化:用 ruff 整理 import、格式化。只改编辑器里的内容,写盘仍走保存接口。"""

import os
import subprocess
import sysconfig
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


def _run(exe: Path, args: list[str], text: str, cwd: Path) -> str:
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
    if proc.returncode != 0:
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

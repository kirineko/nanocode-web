"""工作区用哪个 Python 环境:默认选择、手动选择的保存,以及怎么交给 ty 和子进程。

只选择已有的环境,不创建也不安装。查看器、lsp_check、bash 和后台任务都从这里取,
免得编辑器说缺包、命令却能 import(或者反过来)。
"""

import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

import yaml

from graphcode import config
from graphcode.envs import pet
from graphcode.settings import ENV_LIST_TTL, ENV_PROBE_TIMEOUT, IGNORE_DIRS

logger = logging.getLogger(__name__)

WINDOWS = sys.platform == "win32"
# 这些来源是针对本工作区做出的决定,要在子进程里激活;activated / system 就是进程本来的环境
APPLIED_SOURCES = ("manual", "config", "project", "environment.yml")
ENVIRONMENT_FILES = ("environment.yml", "environment.yaml")


@dataclass(frozen=True)
class PyEnv:
    kind: str  # venv / conda / python(不属于任何环境目录的解释器)
    prefix: str
    executable: str
    name: str
    version: str = ""
    manager: str = ""  # uv / conda / poetry / pyenv …,只用于展示

    @property
    def id(self) -> str:
        # 同一前缀下可能有多个系统解释器(/usr/bin/python3 与 python3.12)
        return self.executable if self.kind == "python" else self.prefix


@dataclass(frozen=True)
class Choice:
    env: PyEnv | None
    source: str  # manual / config / project / environment.yml / activated / system / none
    note: str = ""


def _venv_config(prefix: Path) -> dict[str, str]:
    try:
        text = (prefix / "pyvenv.cfg").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    pairs = (line.split("=", 1) for line in text.splitlines() if "=" in line)
    return {key.strip(): value.strip().strip("'\"") for key, value in pairs}


def _conda_version(prefix: Path) -> str:
    for meta in (prefix / "conda-meta").glob("python-[0-9]*.json"):
        return meta.name.split("-")[1]
    return ""


def from_path(raw: str | Path) -> PyEnv | None:
    """环境目录或解释器路径 → PyEnv;不能用(没有解释器、软链接断了)返回 None。"""
    # 不 resolve:venv 里的 python 是指向基础解释器的软链接,跟过去就跳出环境了
    path = Path(os.path.abspath(raw))
    if path.is_file():
        if not path.name.lower().startswith(("python", "pypy")):
            return None
        parent = path.parent
        # venv / conda 里的解释器要认成环境本身
        for prefix in (parent, parent.parent):
            if (prefix / "pyvenv.cfg").is_file() or (prefix / "conda-meta").is_dir():
                return from_path(prefix)
        return PyEnv("python", str(parent if WINDOWS else parent.parent), str(path), path.name)
    if (path / "pyvenv.cfg").is_file():
        exe = path / ("Scripts/python.exe" if WINDOWS else "bin/python")
        cfg = _venv_config(path)
        version = (cfg.get("version_info") or cfg.get("version", "")).split(".final")[0]
        env = PyEnv("venv", str(path), str(exe), cfg.get("prompt") or path.name, version,
                    "uv" if "uv" in cfg else "venv")
    elif (path / "conda-meta").is_dir():
        exe = path / ("python.exe" if WINDOWS else "bin/python")
        # 只有 base 环境带 condabin
        name = "base" if (path / "condabin").is_dir() else path.name
        env = PyEnv("conda", str(path), str(exe), name, _conda_version(path), "conda")
    else:
        return None
    return env if exe.is_file() else None


def own_venv() -> Path | None:
    """graphcode 自己所在的 venv。装在 conda base 之类的共享环境里时返回 None。"""
    prefix = Path(sys.prefix)
    return prefix.resolve() if (prefix / "pyvenv.cfg").is_file() else None


def _is_own(raw: str) -> bool:
    own = own_venv()
    return own is not None and Path(raw).resolve() == own


def activated() -> PyEnv | None:
    """启动 graphcode 的终端里激活的环境。`uv run graphcode` 带来的应用自身环境不算。"""
    for key in ("VIRTUAL_ENV", "CONDA_PREFIX"):
        value = os.environ.get(key)
        if value and not _is_own(value) and (env := from_path(value)):
            return env
    return None


def system_python() -> PyEnv | None:
    """什么环境都没找到时命令里的 python。显式交给 ty,否则它会拿 graphcode 自己的依赖解析。"""
    own = own_venv()
    dirs = [
        d for d in os.environ.get("PATH", "").split(os.pathsep)
        if d and not (own and Path(d).resolve().is_relative_to(own))
    ]
    for name in ("python", "python3") if WINDOWS else ("python3", "python"):
        found = shutil.which(name, path=os.pathsep.join(dirs))
        # WindowsApps 里的是打开应用商店的占位程序
        if found and "WindowsApps" not in found:
            return from_path(found)
    return None


def _upward(root: Path, base: Path) -> Iterator[Path]:
    """从项目根到工作区根(单仓多包时环境常在上层)。"""
    for parent in (root, *root.parents):
        yield parent
        if parent == base:
            return


def _configured_python(root: Path) -> Path | None:
    """项目自己的 ty 配置指定了解释器时尊重它:编辑器传的参数会盖掉配置文件(实测)。"""
    try:
        if (root / "ty.toml").is_file():
            data = tomllib.loads((root / "ty.toml").read_text(encoding="utf-8"))
        else:
            data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["ty"]
        value = data["environment"]["python"]
    except OSError, ValueError, KeyError, TypeError:
        return None
    if not isinstance(value, str) or not value:
        return None
    return root / Path(value).expanduser()


def _declared_conda(root: Path, base: Path) -> str:
    """environment.yml 的 name: 字段。ty 不读它,由我们按名字找环境。"""
    for parent in _upward(root, base):
        for filename in ENVIRONMENT_FILES:
            path = parent / filename
            try:
                if not path.is_file() or path.stat().st_size > 64 * 1024:
                    continue
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except OSError, ValueError, yaml.YAMLError:
                return ""
            name = data.get("name") if isinstance(data, dict) else None
            return name if isinstance(name, str) else ""
    return ""


def automatic(root: Path, base: Path) -> Choice:
    """没有手动选择时的默认规则。"""
    if (configured := _configured_python(root)) and (env := from_path(configured)):
        return Choice(env, "config")
    for parent in _upward(root, base):
        for name in (".venv", ".conda"):
            if env := from_path(parent / name):
                return Choice(env, "project")
    note = ""
    if name := _declared_conda(root, base):
        envs, _ = listed(base)
        for env in envs:
            if env.kind == "conda" and env.name == name:
                return Choice(env, "environment.yml")
        note = f"没找到 environment.yml 指定的 conda 环境 {name}"
    if env := activated():
        return Choice(env, "activated", note)
    if env := system_python():
        return Choice(env, "system", note)
    return Choice(None, "none", note)


def resolve(root: Path, base: Path) -> Choice:
    """项目根 root(位于工作区 base 内)实际用哪个环境。手动选择对整个工作区生效。"""
    note = ""
    if saved := _load_saved().get(str(base)):
        if env := from_path(saved):
            return Choice(env, "manual")
        note = f"之前选的环境已不可用: {saved}"
    choice = automatic(root, base)
    return replace(choice, note=note) if note else choice


@lru_cache(maxsize=64)
def _sys_prefix(executable: str, mtime: int) -> str:
    try:
        proc = subprocess.run(
            [executable, "-I", "-c", "import sys;print(sys.prefix)"],
            capture_output=True,
            timeout=ENV_PROBE_TIMEOUT,
            check=True,
        )
    except OSError, subprocess.SubprocessError:
        return ""
    return proc.stdout.decode("utf-8", errors="replace").strip()


def ty_python(root: Path, base: Path) -> str | None:
    """交给 ty `environment.python` 的值:环境目录,或全局解释器的 sys.prefix。"""
    choice = resolve(root, base)
    env = choice.env
    if env is None:
        return None
    if env.kind != "python":
        return env.prefix
    # ty 只按路径推 site-packages,~/.local/bin 的软链接和 macOS 的 /usr/bin/python3 都会让它
    # 直接退出(实测),要问解释器本身。项目 ty 配置来自仓库内容,打开查看器不能执行它指定的程序。
    if choice.source != "config":
        try:
            mtime = os.stat(env.executable).st_mtime_ns
        except OSError:
            mtime = 0
        if prefix := _sys_prefix(env.executable, mtime):
            return prefix
    return env.executable


def package_dirs(python: str) -> list[Path]:
    """装包卸包会改这些目录的 mtime。"""
    path = Path(python)
    prefix = (path.parent if WINDOWS else path.parent.parent) if path.is_file() else path
    return [*prefix.glob("lib/python*/site-packages"), *prefix.glob("Lib/site-packages")]


# ---------------------------------------------------------------- 发现
_listed: dict[Path, tuple[float, list[PyEnv], str]] = {}
_listed_lock = threading.Lock()


def _search_paths(base: Path) -> list[Path]:
    # pet 只看给它的目录本身,子项目自带的环境要单独指出来(实测漏掉 sub/.venv)
    paths = [base]
    try:
        for child in sorted(base.iterdir()):
            if child.name not in IGNORE_DIRS and ((child / ".venv").is_dir() or (child / ".conda").is_dir()):
                paths.append(child)
    except OSError:
        pass
    return paths


def _from_pet(entry: dict, base: Path) -> PyEnv | None:
    prefix, executable = entry.get("prefix"), entry.get("executable")
    env = from_path(base / prefix) if prefix else None
    if env is None and executable:
        env = from_path(base / executable)
    if env is None:
        return None
    version = str(entry.get("version") or env.version).split(".final")[0]
    return replace(env, version=version, manager=str(entry.get("kind") or "").lower() or env.manager)


def listed(base: Path, refresh: bool = False) -> tuple[list[PyEnv], str]:
    """pet 发现的环境和一句警告(组件不可用时)。结果缓存 ENV_LIST_TTL 秒。"""
    with _listed_lock:
        hit = _listed.get(base)
    if hit and not refresh and time.monotonic() - hit[0] < ENV_LIST_TTL:
        return hit[1], hit[2]
    warning = ""
    envs: list[PyEnv] = []
    try:
        envs = [env for entry in pet.find(_search_paths(base)) if (env := _from_pet(entry, base))]
    except InterruptedError:
        return [], ""
    except Exception as exc:
        warning = str(exc) if isinstance(exc, OSError) else f"环境发现失败({type(exc).__name__})"
        logger.warning("pet find 失败: %s", type(exc).__name__)
    with _listed_lock:
        _listed[base] = (time.monotonic(), envs, warning)
    return envs, warning


def discover(base: Path, refresh: bool = True) -> tuple[list[PyEnv], str]:
    """可供选择的环境:pet 的结果,加上不依赖 pet 也一定能认出的那几个。"""
    found, warning = listed(base, refresh)
    extras = [from_path(base / ".venv"), from_path(base / ".conda"), activated(), resolve(base, base).env]
    merged: dict[str, PyEnv] = {}
    for env in [*found, *extras]:
        if env:
            key = os.path.realpath(env.executable) if env.kind == "python" else env.id
            merged.setdefault(key, env)
    order = {"venv": 0, "conda": 1, "python": 2}
    return sorted(
        merged.values(),
        key=lambda e: (not Path(e.prefix).is_relative_to(base), order[e.kind], e.name.lower(), e.version),
    ), warning


# ---------------------------------------------------------------- 手动选择
_saved_lock = threading.Lock()


def _store() -> Path:
    return Path(config.DATA_DIR) / "environments.json"


def _load_saved() -> dict[str, str]:
    try:
        data = json.loads(_store().read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def save_choice(base: Path, env_id: str) -> None:
    """记住工作区的手动选择;空串表示回到自动。"""
    with _saved_lock:
        data = _load_saved()
        if env_id:
            data[str(base)] = env_id
        else:
            data.pop(str(base), None)
        path = _store()
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".environments-")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        os.replace(temp, path)


# ---------------------------------------------------------------- 子进程环境
def _bin_dirs(env_kind: str, prefix: Path, executable: str = "") -> list[str]:
    if env_kind == "python":
        parent = Path(executable).parent
        return [str(parent), str(parent / "Scripts")] if WINDOWS else [str(parent)]
    if not WINDOWS:
        return [str(prefix / "bin")]
    if env_kind == "venv":
        return [str(prefix / "Scripts")]
    parts = ("", "Library/mingw-w64/bin", "Library/usr/bin", "Library/bin", "Scripts", "bin")
    return [str(prefix / part) for part in parts]


def _drop_path(variables: dict[str, str], dirs: list[str]) -> None:
    dropped = {os.path.normcase(os.path.normpath(d)) for d in dirs}
    variables["PATH"] = os.pathsep.join(
        p for p in variables.get("PATH", "").split(os.pathsep)
        if os.path.normcase(os.path.normpath(p)) not in dropped
    )


def _deactivate(variables: dict[str, str], key: str, kind: str) -> None:
    if old := variables.pop(key, None):
        _drop_path(variables, _bin_dirs(kind, Path(old)))


def _activate(variables: dict[str, str], env: PyEnv) -> None:
    """照 activate / conda activate 的效果改变量;conda 的 activate.d 脚本不会执行。"""
    _deactivate(variables, "VIRTUAL_ENV", "venv")
    variables.pop("PYTHONHOME", None)
    prefix = Path(env.prefix)
    if env.kind == "venv":
        # 和在 conda base 上 source activate 一样,保留 CONDA_*
        variables["VIRTUAL_ENV"] = env.prefix
    elif env.kind == "conda":
        # conda activate 会换掉旧环境的目录;condabin 不动,conda 命令还能用
        _deactivate(variables, "CONDA_PREFIX", "conda")
        variables["CONDA_PREFIX"] = env.prefix
        variables["CONDA_DEFAULT_ENV"] = env.name if env.name == "base" or prefix.parent.name == "envs" else env.prefix
        variables["CONDA_SHLVL"] = "1"
    dirs = _bin_dirs(env.kind, prefix, env.executable)
    variables["PATH"] = os.pathsep.join([*dirs, variables.get("PATH", "")])


def _drop_own(variables: dict[str, str]) -> None:
    """`uv run graphcode` 把应用自身环境排在 PATH 最前,子进程里的 python 会用到它的依赖。"""
    if (current := variables.get("VIRTUAL_ENV")) and _is_own(current):
        _deactivate(variables, "VIRTUAL_ENV", "venv")


def process_env(cwd: str) -> dict[str, str] | None:
    """工作区里运行命令用的完整环境变量;None 表示原样继承。出错不能挡住命令本身。"""
    try:
        base = Path(cwd).resolve()
        choice = resolve(base, base)
        variables = dict(os.environ)
        _drop_own(variables)
        if choice.env and choice.source in APPLIED_SOURCES:
            _activate(variables, choice.env)
        return None if variables == dict(os.environ) else variables
    except Exception:
        logger.warning("准备 Python 环境变量失败,沿用当前环境", exc_info=True)
        return None


# ---------------------------------------------------------------- 终端
def terminal_env(cwd: str) -> tuple[dict[str, str], Choice]:
    """交互终端的环境变量和实际选中的环境。

    POSIX 下不预先激活:登录 shell 的启动脚本会重排 PATH(macOS 的 path_helper、conda init),
    要等 shell 起来后执行 activation_command;提前改变量还会让 deactivate 复原不干净。
    Windows 的 PowerShell / cmd 不重排,直接改变量。
    """
    try:
        base = Path(cwd).resolve()
        choice = resolve(base, base)
    except Exception:
        logger.warning("解析终端的 Python 环境失败", exc_info=True)
        choice = Choice(None, "none")
    variables = dict(os.environ)
    _drop_own(variables)
    if WINDOWS and choice.env and choice.source in APPLIED_SOURCES:
        _activate(variables, choice.env)
    return variables, choice


def activation_command(shell: str, choice: Choice) -> str:
    """在已经启动的 POSIX shell 里激活所选环境的一行命令;不需要激活时返回空串。"""
    env = choice.env
    if WINDOWS or not env or choice.source not in APPLIED_SOURCES:
        return ""
    name = Path(shell).name
    bin_dir = _bin_dirs(env.kind, Path(env.prefix), env.executable)[0]
    if name == "fish":
        prepend = f"set -gx PATH {shlex.quote(bin_dir)} $PATH"
    elif name in ("csh", "tcsh"):
        prepend = f"setenv PATH {shlex.quote(bin_dir)}:$PATH"
    else:
        prepend = f"export PATH={shlex.quote(bin_dir)}:\"$PATH\""
    if env.kind == "venv":
        suffix = {"fish": "activate.fish", "csh": "activate.csh", "tcsh": "activate.csh"}.get(name, "activate")
        script = Path(bin_dir) / suffix
        if script.is_file():
            source = "." if name in ("sh", "dash") else "source"
            return f"{source} {shlex.quote(str(script))}"
    if env.kind == "conda" and name not in ("csh", "tcsh"):
        activate = f"conda activate {shlex.quote(env.prefix)}"
        # 没做过 conda init 的 shell 里 conda activate 会失败,退回只改 PATH
        return f"{activate}; or {prepend}" if name == "fish" else f"{activate} || {prepend}"
    return prepend

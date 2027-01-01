"""Python 环境的默认选择规则、手动选择、子进程环境变量和查看器接口。"""

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from graphcode import envs
from graphcode.api.app import app
from graphcode.envs import environments, pet

WINDOWS = sys.platform == "win32"


def touch(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def venv(path: Path) -> Path:
    touch(path / "pyvenv.cfg", "home = /usr/bin\nuv = 0.9\nversion_info = 3.14.0\n")
    touch(path / ("Scripts/python.exe" if WINDOWS else "bin/python"))
    return path


def conda(path: Path, base: bool = False) -> Path:
    touch(path / "conda-meta" / "python-3.12.1-h1_0.json")
    touch(path / ("python.exe" if WINDOWS else "bin/python"))
    if base:
        (path / "condabin").mkdir()
    return path


def bin_dir(prefix: Path, kind: str) -> str:
    if WINDOWS:
        return str(prefix / "Scripts" if kind == "venv" else prefix)
    return str(prefix / "bin")


@pytest.fixture
def world(isolated, monkeypatch):
    """工作区、一套假 conda(base + dl),终端里激活着 base;graphcode 自己装在一个 venv 里。"""
    ws = isolated["workspace"].resolve()
    tmp = isolated["tmp"].resolve()
    base = conda(tmp / "forge", base=True)
    dl = conda(base / "envs" / "dl")
    own = venv(tmp / "app")
    monkeypatch.setattr(sys, "prefix", str(own))
    monkeypatch.setenv("CONDA_PREFIX", str(base))
    monkeypatch.setenv("CONDA_DEFAULT_ENV", "base")
    monkeypatch.setenv("VIRTUAL_ENV", str(own))
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join([bin_dir(own, "venv"), bin_dir(base, "conda"), str(base / "condabin"), "/usr/bin"]),
    )
    found = [
        {"kind": "Conda", "prefix": str(base), "executable": None, "version": "3.12.1"},
        {"kind": "Conda", "prefix": str(dl), "version": "3.12.1.final.0"},
    ]
    monkeypatch.setattr(pet, "find", lambda paths: found)
    return {"ws": ws, "tmp": tmp, "base": base, "dl": dl, "own": own}


def chosen(ws: Path, root: Path | None = None) -> tuple[str, str]:
    choice = envs.resolve(root or ws, ws)
    return choice.source, choice.env.prefix if choice.env else ""


def test_default_order(world):
    ws = world["ws"]
    # 应用自己的 VIRTUAL_ENV 不算激活的环境
    assert chosen(ws) == ("activated", str(world["base"]))

    touch(ws / "environment.yml", "name: missing\n")
    assert chosen(ws)[0] == "activated"
    assert "missing" in envs.resolve(ws, ws).note

    touch(ws / "environment.yml", "name: dl\ndependencies: [numpy]\n")
    assert chosen(ws) == ("environment.yml", str(world["dl"]))

    venv(ws / ".venv")
    assert chosen(ws) == ("project", str(ws / ".venv"))
    env = envs.resolve(ws, ws).env
    assert env and (env.version, env.manager) == ("3.14.0", "uv")


def test_nearest_project_env_and_local_conda(world):
    ws = world["ws"]
    conda(ws / ".conda")
    sub = ws / "packages" / "api"
    sub.mkdir(parents=True)
    assert chosen(ws, sub) == ("project", str(ws / ".conda"))
    venv(sub / ".venv")
    assert chosen(ws, sub) == ("project", str(sub / ".venv"))
    assert chosen(ws) == ("project", str(ws / ".conda"))


def test_manual_choice_wins_and_can_be_reset(world):
    ws = world["ws"]
    project = venv(ws / ".venv")
    envs.save_choice(ws, str(world["dl"]))
    assert chosen(ws) == ("manual", str(world["dl"]))
    assert envs.automatic(ws, ws).source == "project"

    envs.save_choice(ws, str(world["tmp"] / "gone"))
    assert chosen(ws) == ("project", str(project))
    assert "gone" in envs.resolve(ws, ws).note

    envs.save_choice(ws, "")
    assert envs.resolve(ws, ws).note == ""


def test_ty_config_python_is_respected_until_manual_choice(world):
    ws = world["ws"]
    venv(ws / ".venv")
    touch(ws / "pyproject.toml", f"[tool.ty.environment]\npython = '{world['dl'].as_posix()}'\n")
    assert chosen(ws) == ("config", str(world["dl"]))
    envs.save_choice(ws, str(world["base"]))
    assert envs.ty_python(ws, ws) == str(world["base"])


def test_system_python_when_nothing_else(world, monkeypatch):
    monkeypatch.delenv("CONDA_PREFIX")
    system = touch(world["tmp"] / "sys" / "bin" / ("python.exe" if WINDOWS else "python3"))
    system.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([bin_dir(world["own"], "venv"), str(system.parent)]))
    choice = envs.resolve(world["ws"], world["ws"])
    # 显式给 ty 一个解释器,否则它会回落到 graphcode 自己的依赖
    assert choice.source == "system"
    assert Path(envs.ty_python(world["ws"], world["ws"]) or "") == system


@pytest.mark.skipif(WINDOWS, reason="用 shell 脚本冒充解释器")
def test_global_interpreter_gives_ty_its_sys_prefix(world, monkeypatch):
    monkeypatch.delenv("CONDA_PREFIX")
    real = touch(world["tmp"] / "uvpy" / "bin" / "python3.12", f"#!/bin/sh\necho {world['tmp'] / 'uvpy'}\n")
    real.chmod(0o755)
    link = world["tmp"] / "local" / "bin" / "python3"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    monkeypatch.setenv("PATH", str(link.parent))
    assert envs.ty_python(world["ws"], world["ws"]) == str(world["tmp"] / "uvpy")

    # 项目配置指定的程序不执行
    touch(world["ws"] / "ty.toml", f"[environment]\npython = '{link.as_posix()}'\n")
    assert envs.resolve(world["ws"], world["ws"]).source == "config"
    assert envs.ty_python(world["ws"], world["ws"]) == str(link)


def test_process_env_keeps_terminal_but_drops_app_venv(world):
    variables = environments.process_env(str(world["ws"]))
    assert variables is not None
    assert "VIRTUAL_ENV" not in variables
    assert bin_dir(world["own"], "venv") not in variables["PATH"].split(os.pathsep)
    assert variables["CONDA_PREFIX"] == str(world["base"])


def test_process_env_unchanged_without_app_venv(world, monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV")
    assert environments.process_env(str(world["ws"])) is None


def test_process_env_activates_conda_like_conda_does(world):
    envs.save_choice(world["ws"], str(world["dl"]))
    variables = environments.process_env(str(world["ws"]))
    assert variables is not None
    path = variables["PATH"].split(os.pathsep)
    assert path[0] == (str(world["dl"]) if WINDOWS else str(world["dl"] / "bin"))
    assert bin_dir(world["base"], "conda") not in path
    assert str(world["base"] / "condabin") in path
    assert variables["CONDA_PREFIX"] == str(world["dl"])
    assert variables["CONDA_DEFAULT_ENV"] == "dl"


def test_process_env_activates_venv_on_top_of_conda(world):
    project = venv(world["ws"] / ".venv")
    variables = environments.process_env(str(world["ws"]))
    assert variables is not None
    assert variables["VIRTUAL_ENV"] == str(project)
    assert variables["PATH"].split(os.pathsep)[0] == bin_dir(project, "venv")
    assert variables["CONDA_PREFIX"] == str(world["base"])


@pytest.mark.skipif(WINDOWS, reason="用 sh 打印变量")
def test_commands_run_inside_selected_env(world):
    from graphcode.agent.tools.shell import run_command

    project = venv(world["ws"] / ".venv")
    result = run_command("echo $VIRTUAL_ENV", 10)
    assert result and result[1].strip() == str(project)


def test_unusable_env_directory_is_ignored(world):
    ws = world["ws"]
    touch(ws / ".venv" / "pyvenv.cfg")  # 基础解释器被删掉后的样子:没有 python
    assert chosen(ws)[0] == "activated"


def test_discover_without_pet_still_lists_local_envs(world, monkeypatch):
    def broken(paths):
        raise OSError("环境发现组件下载失败(测试)")

    monkeypatch.setattr(pet, "find", broken)
    project = venv(world["ws"] / ".venv")
    found, warning = envs.discover(world["ws"])
    assert [e.prefix for e in found] == [str(project), str(world["base"])]
    assert "下载失败" in warning


def test_download_failure_is_remembered(world, monkeypatch):
    calls = []

    def download(key):
        calls.append(key)
        raise OSError("offline")

    monkeypatch.setattr(pet, "_download", download)
    for _ in range(2):
        with pytest.raises(OSError, match="下载失败"):
            pet.executable()
    assert len(calls) == 1


def test_env_api_lists_and_selects(world):
    ws = world["ws"]
    venv(ws / ".venv")
    with TestClient(app, base_url="http://127.0.0.1:8001", client=("127.0.0.1", 50000)) as client:
        body = client.get("/api/code/env", params={"workspace": str(ws)}).json()
        assert body["active"]["label"] == ".venv" and body["active"]["source"] == "project"
        assert not body["manual"]
        assert {"dl", "base", ".venv"} <= {item["label"] for item in body["envs"]}

        def select(env_id):
            return client.post("/api/code/env", json={"workspace": str(ws), "id": env_id}).json()

        assert not select("/usr/bin/evil")["ok"]
        body = select(str(world["dl"]))
        assert body["manual"] and body["active"]["label"] == "dl" and body["auto"]["label"] == ".venv"
        assert body["active"]["version"] == "3.12.1"
        assert not select("")["manual"]

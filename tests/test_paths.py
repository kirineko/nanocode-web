"""路径解析(target_path / display_path):工具与路径级审批共用的那一套。"""

from pathlib import Path

import pytest

from graphcode.common import artifacts
from graphcode.common.paths import display_path, target_path
from graphcode.common.runtime import set_workspace


def test_relative_path_joins_workspace(isolated):
    ws = isolated["workspace"]
    assert target_path("a/b.py") == ws / "a" / "b.py"


def test_absolute_path_is_kept(isolated):
    path = isolated["home"] / "hosts"
    assert target_path(str(path)) == path


def test_tilde_expands_before_joining_workspace(isolated):
    # 踩过的坑:`Path(workspace, "~/.zshrc")` 会变成 <ws>/~/.zshrc;现在先展开 ~
    out = target_path("~/.zshrc")
    assert out == isolated["home"] / ".zshrc"
    assert "~" not in str(out)


def test_workspace_virtual_root(isolated):
    assert target_path("/workspace") == isolated["workspace"]
    assert target_path("/workspace/src/a.py") == isolated["workspace"] / "src" / "a.py"


def test_artifacts_virtual_root_maps_to_session_dir(isolated):
    expected = Path(artifacts.session_dir("test-session"))
    assert target_path("/artifacts") == expected
    assert target_path("/artifacts/out.txt") == expected / "out.txt"


def test_memories_virtual_root_maps_to_data_dir(isolated):
    expected = isolated["data"] / "memories"
    assert target_path("/memories") == expected
    assert target_path("/memories/notes.md") == expected / "notes.md"


@pytest.mark.parametrize("path", [
    "/workspace/../etc/passwd",
    "/artifacts/../../secret",
    "/memories/~/.ssh/id_rsa",
    "/workspace/a/~/b",
])
def test_virtual_roots_reject_escape(path):
    with pytest.raises(ValueError):
        target_path(path)


def test_display_path_uses_workspace_virtual_root(isolated):
    # 工作区文件回显成 /workspace/... 虚拟路径(grep/glob 与 read 用同一套路径)
    ws = isolated["workspace"]
    assert display_path(ws / "src" / "app.py") == "/workspace/src/app.py"


def test_display_path_uses_virtual_root_for_artifacts(isolated):
    session_dir = Path(artifacts.session_dir("test-session"))
    session_dir.mkdir(parents=True, exist_ok=True)
    file = session_dir / "out.txt"
    file.write_text("x")
    assert display_path(file) == "/artifacts/out.txt"


def test_display_path_for_memories(isolated):
    mem = isolated["data"] / "memories"
    mem.mkdir(parents=True, exist_ok=True)
    file = mem / "notes.md"
    file.write_text("x")
    assert display_path(file) == "/memories/notes.md"


def test_workspace_switch_changes_resolution(isolated, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    set_workspace(str(other))
    assert target_path("x.py") == other / "x.py"

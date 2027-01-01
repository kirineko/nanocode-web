"""路径级守卫与审批闸门(approval_request / outside_workspace)。

这些是「开关关着时也生效」的安全边界,必须钉死。
"""

import tempfile
from pathlib import Path

import pytest

from graphcode.agent import permissions
from graphcode.agent.permissions import approval_request, outside_workspace
from graphcode.common.runtime import ApprovalSwitch, set_approval_switch, set_forced_approval


@pytest.fixture
def outside(isolated, tmp_path, monkeypatch):
    """造一个真正落在允许根之外的目录。

    pytest 的 tmp_path 在系统临时目录里,而 /tmp 与 $TMPDIR 本来就是豁免根(实测模型
    355/356 次越界就是往 /tmp 写脚本)—— 所以先关掉「系统临时目录豁免」,才造得出
    「工作区之外」的路径。
    """
    monkeypatch.setattr(permissions, "_temp_roots", lambda: [])
    path = tmp_path / "elsewhere"
    path.mkdir()
    return path


def test_inside_workspace_needs_no_approval(isolated):
    assert outside_workspace("src/app.py") == ""
    assert outside_workspace(str(isolated["workspace"] / "x.py")) == ""


def test_tmp_is_exempt():
    # /tmp 与 $TMPDIR 默认豁免(否则模型每写一个分析脚本都要弹审批)
    assert outside_workspace(str(Path(tempfile.gettempdir()) / "script.py")) == ""


def test_artifacts_dir_is_exempt(isolated):
    path = isolated["data"] / "artifacts" / "s1" / "out.txt"
    assert outside_workspace(str(path)) == ""


def test_memories_root_is_exempt(isolated):
    path = isolated["data"] / "memories" / "notes.md"
    assert outside_workspace(str(path)) == ""


def test_outside_path_is_returned_resolved(outside):
    target = outside / "x.py"
    assert outside_workspace(str(target)) == str(target.resolve())


def test_parent_escape_is_caught(isolated, outside):
    # ../ 跨出工作区:必须被解析后再判(resolve 之后再看在不在允许根里)
    result = outside_workspace("../x.py")
    assert result != ""
    assert Path(result).name == "x.py"


def test_symlink_escape_is_caught(isolated, outside):
    link = isolated["workspace"] / "link"
    link.symlink_to(outside, target_is_directory=True)
    result = outside_workspace("link/secret.txt")
    assert result == str((outside / "secret.txt").resolve())


def test_empty_path_never_triggers():
    assert outside_workspace("") == ""


# ---------------------------------------------------------------- approval_request
def test_tool_rule_fires_when_switch_on(isolated):
    set_approval_switch(ApprovalSwitch(True))
    assert approval_request("bash", {"command": "ls"}) == {"rule": "tool"}
    assert approval_request("write", {"path": "a.py", "content": "x"}) == {"rule": "tool"}


def test_no_approval_when_switch_off_and_path_inside(isolated):
    assert approval_request("bash", {"command": "ls"}) is None
    assert approval_request("write", {"path": "a.py", "content": "x"}) is None


def test_path_rule_fires_even_when_switch_off(outside):
    target = str(outside / "x.py")
    gate = approval_request("write", {"path": target, "content": "x"})
    assert gate is not None
    assert gate["rule"] == "path"
    assert gate["target"] == str(Path(target).resolve())


def test_path_rule_wins_over_tool_rule(isolated, outside):
    set_approval_switch(ApprovalSwitch(True))
    target = str(outside / "x.py")
    gate = approval_request("write", {"path": target, "content": "x"})
    assert gate is not None
    assert gate["rule"] == "path"


def test_readonly_tools_never_gated(isolated):
    set_approval_switch(ApprovalSwitch(True))
    for name in ("ls", "read", "grep", "glob"):
        assert approval_request(name, {"path": "a.py"}) is None


def test_delete_is_path_guarded(outside):
    gate = approval_request("delete", {"path": str(outside / "x.py")})
    assert gate is not None and gate["rule"] == "path"


def test_forced_approval_only_for_that_tool_call_id(isolated):
    set_forced_approval({"id": "call_1", "rule": "tool"})
    gate = approval_request("bash", {"command": "ls"}, "call_1")
    assert gate == {"rule": "tool"}
    # 别的 id 照常走会话开关(关着) —— 不能因为「有一个挂起」就全线拦
    assert approval_request("bash", {"command": "ls"}, "call_2") is None
    assert approval_request("bash", {"command": "ls"}, "") is None


def test_forced_approval_carries_target(isolated):
    set_forced_approval({"id": "c1", "rule": "path", "target": "/x/y"})
    gate = approval_request("write", {"path": "a.py", "content": "x"}, "c1")
    assert gate == {"rule": "path", "target": "/x/y"}


def test_forced_approval_ignores_non_gated_tools(isolated):
    set_forced_approval({"id": "c1", "rule": "tool"})
    assert approval_request("read", {"path": "a.py"}, "c1") is None


def test_allowed_roots_are_resolved_no_duplicates(isolated):
    roots = permissions.allowed_roots()
    assert len(roots) == len(set(roots))
    # 工作区必须在里面
    assert Path(isolated["workspace"]).resolve() in roots

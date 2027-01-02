"""代码查看器:读写的边界,以及真实 ty 语言服务器上的跳转、补全与磁盘同步。"""

import base64
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from graphcode.agent.tools.files import edit, write
from graphcode.api import routes_code
from graphcode.api.app import app
from graphcode.common.paths import file_write_lock
from graphcode.viewer import pyls

MAIN = "from pkg.util import greet\n\n\ndef run() -> str:\n    print('你好😀', greet('a'))\n    return greet('b')\n"
UTIL = 'def greet(name: str) -> str:\n    """打个招呼。"""\n    return "hi " + name\n'


@pytest.fixture
def root(isolated):
    root = isolated["workspace"].resolve()
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "util.py").write_text(UTIL, encoding="utf-8", newline="")
    (root / "main.py").write_text(MAIN, encoding="utf-8", newline="")
    (root / "node_modules").mkdir()
    return root


@pytest.fixture
def client(monkeypatch):
    # conftest 用 GRAPHCODE_LSP_ROOTS="" 关掉了语言服务,这里单独打开
    monkeypatch.setattr(routes_code, "lsp_enabled", lambda base=None: True)
    monkeypatch.setattr(pyls, "CODE_SYNC_INTERVAL", 0.0)
    with TestClient(app, base_url="http://127.0.0.1:8001", client=("127.0.0.1", 50000)) as c:
        yield c
    pyls.shutdown_all()


def get(client, url, root, **params):
    if url.startswith("python/"):
        return post(client, url, root, **params)
    response = client.get(f"/api/code/{url}", params={"workspace": str(root), **params})
    assert response.status_code == 200
    return response.json()


def post(client, url, root, **body):
    response = client.post(f"/api/code/{url}", json={"workspace": str(root), **body})
    assert response.status_code == 200, response.text
    return response.json()


def test_tree_and_file_list_hide_ignored(client, root):
    entries = get(client, "tree", root)["entries"]
    assert [(e["name"], e["dir"]) for e in entries] == [("pkg", True), ("main.py", False)]
    assert get(client, "files", root)["files"] == ["main.py", "pkg/__init__.py", "pkg/util.py"]


@pytest.mark.skipif(os.name != "posix", reason="Windows 创建符号链接需要额外权限")
def test_mention_list_omits_external_links(client, root, tmp_path):
    outside = tmp_path / "outside.py"
    outside.touch()
    (root / "outside.py").symlink_to(outside)
    (root / "alias.py").symlink_to(root / "main.py")
    paths = get(client, "files", root, mentions=True)["files"]
    assert "alias.py" in paths and "outside.py" not in paths


def test_file_read_and_unchanged(client, root):
    first = get(client, "file", root, path="main.py")
    assert first["content"] == MAIN and first["external"] is False
    again = get(client, "file", root, path="main.py", known=first["version"])
    assert again["unchanged"] and "content" not in again


def test_file_outside_workspace_is_refused(client, root, tmp_path):
    secret = tmp_path / "secret.py"
    secret.write_text("TOKEN = 1\n")
    for path in (str(secret), os.path.relpath(secret, root)):
        assert "工作区" in get(client, "file", root, path=path)["error"]
    if os.name == "posix":
        (root / "link.py").symlink_to(secret)
        assert "工作区" in get(client, "file", root, path="link.py")["error"]


def test_binary_and_huge_files_are_refused(client, root, monkeypatch):
    (root / "a.bin").write_bytes(b"\x00\x01")
    assert "二进制" in get(client, "file", root, path="a.bin")["error"]
    monkeypatch.setattr("graphcode.viewer.files.CODE_FILE_BYTES", 4)
    assert not get(client, "file", root, path="main.py")["ok"]


def test_definition_hover_references_across_files(client, root):
    # 第 5 行在 emoji 之后调用 greet:列号按 UTF-16 码元算(emoji 占 2)
    line = MAIN.split("\n")[4]
    column = len(line[: line.index("greet")].encode("utf-16-le")) // 2
    where = {"path": "main.py", "line": 4, "character": column}
    [target] = get(client, "python/definition", root, **where)["locations"]
    assert target["path"] == "pkg/util.py" and target["range"]["start"] == {"line": 0, "character": 4}
    hover = get(client, "python/hover", root, **where)["result"]["contents"]["value"]
    assert "def greet(name: str) -> str" in hover and "打个招呼" in hover
    refs = get(client, "python/references", root, **where)["locations"]
    assert {r["path"] for r in refs} == {"main.py", "pkg/util.py"}


def test_tokens_and_symbols(client, root):
    tokens = get(client, "python/tokens", root, path="pkg/util.py")
    assert "function" in tokens["legend"]["tokenTypes"] and len(tokens["data"]) % 5 == 0 and tokens["data"]
    [symbol] = get(client, "python/symbols", root, path="pkg/util.py")["result"]
    assert symbol["name"] == "greet"


def test_stdlib_definition_becomes_readable(client, root):
    # print 有两个重载,返回两个位置
    target = get(client, "python/definition", root, path="main.py", line=4, character=4)["locations"][0]
    assert target["path"].endswith("builtins.pyi")
    body = get(client, "file", root, path=target["path"])
    assert body["external"] and "def print(" in body["content"]


def test_disk_changes_reach_language_server(client, root):
    where = {"path": "main.py", "line": 5, "character": 11}
    assert get(client, "python/definition", root, **where)["locations"][0]["range"]["start"]["line"] == 0
    (root / "pkg" / "util.py").write_text("\n\n\n" + UTIL, encoding="utf-8")
    assert get(client, "python/definition", root, **where)["locations"][0]["range"]["start"]["line"] == 3
    # 新建文件也要能跳过去
    (root / "pkg" / "extra.py").write_text("VALUE = 1\n")
    (root / "main.py").write_text("from pkg.extra import VALUE\nVALUE\n")
    [target] = get(client, "python/definition", root, path="main.py", line=1, character=0)["locations"]
    assert target["path"] == "pkg/extra.py"


def test_stale_version_and_dead_server(client, root):
    version = get(client, "file", root, path="main.py")["version"]
    assert get(client, "python/tokens", root, path="main.py", version="0" * 16)["stale"]
    assert get(client, "python/tokens", root, path="main.py", version=version)["ok"]
    # 服务器进程没了,下一次查询自动换一个
    pyls.server_for(root)._proc.kill()
    pyls.server_for(root)._proc.wait()
    assert get(client, "python/tokens", root, path="main.py")["data"]


def test_semantic_features_respect_limits(client, root, monkeypatch):
    (root / "a.txt").write_text("x")
    assert "Python" in get(client, "python/tokens", root, path="a.txt")["error"]
    assert not get(client, "python/rename", root, path="main.py")["ok"]
    monkeypatch.setattr(routes_code, "lsp_enabled", lambda base=None: False)
    assert "GRAPHCODE_LSP_ROOTS" in get(client, "python/tokens", root, path="main.py")["error"]


def test_completion_uses_unsaved_buffer(client, root):
    typed = UTIL + "\n\ndef extra_helper(count: int) -> None:\n    pass\n"
    assert post(client, "python/completion", root, path="pkg/util.py", content=typed, line=0, character=0)["ok"]
    # 别的文件补全要能看到 util.py 里还没保存的新函数
    main = "from pkg import util\nutil."
    found = post(
        client, "python/completion", root, path="main.py", content=main, line=1, character=5, trigger="."
    )
    labels = [item["label"] for item in found["items"]]
    assert "greet" in labels and "extra_helper" in labels
    # 放弃修改后改回以磁盘为准
    assert post(client, "release", root, path="pkg/util.py")["ok"]
    found = post(client, "python/completion", root, path="main.py", content=main, line=1, character=5)
    assert "extra_helper" not in [item["label"] for item in found["items"]]


def test_completion_auto_import_and_trimming(client, root, monkeypatch):
    found = post(client, "python/completion", root, path="main.py", content="gree", line=0, character=4)
    [item] = [i for i in found["items"] if i["label"] == "greet"]
    assert item["additionalTextEdits"][0]["newText"].startswith("from pkg.util import greet")
    monkeypatch.setattr(routes_code, "CODE_COMPLETION_MAX", 2)
    monkeypatch.setattr(routes_code, "CODE_COMPLETION_DOC_CHARS", 1)
    found = post(
        client, "python/completion", root, path="main.py", content="x = ''\nx.", line=1, character=2
    )
    assert len(found["items"]) == 2 and found["incomplete"]
    assert all(len(i["documentation"]["value"]) <= 3 for i in found["items"] if "documentation" in i)


def test_signature_and_diagnostics(client, root):
    text = "from pkg.util import greet\ngreet(\n"
    signature = post(
        client, "python/signature", root, path="main.py", content=text, line=1, character=6, trigger="("
    )["result"]
    assert "name: str" in signature["signatures"][0]["label"]
    problems = post(client, "python/diagnostics", root, path="main.py", content="undefined_thing\n")["result"]
    assert [p["code"] for p in problems] == ["unresolved-reference"]
    assert post(client, "python/diagnostics", root, path="main.py")["result"] == []


def test_save_checks_version_and_keeps_bom_crlf(client, root):
    path = root / "main.py"
    path.write_bytes(b"\xef\xbb\xbfa = 1\r\n")
    if os.name == "posix":
        path.chmod(0o755)
    loaded = get(client, "file", root, path="main.py")
    assert loaded["editable"] and loaded["content"] == "a = 1\r\n"
    saved = post(client, "file", root, path="main.py", content="a = 2\r\n", base=loaded["version"])
    assert saved["ok"] and path.read_bytes() == b"\xef\xbb\xbfa = 2\r\n"
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o755
    # Agent 改过了:旧版本号不能覆盖,拿到新版本号后才可以强制写
    path.write_text("a = 3\n")
    refused = post(client, "file", root, path="main.py", content="a = 4\n", base=saved["version"])
    assert refused["conflict"] and path.read_text() == "a = 3\n"
    assert post(client, "file", root, path="main.py", content="a = 4\n", base=refused["version"])["ok"]
    # 删掉之后用空 base 写回
    path.unlink()
    assert post(client, "file", root, path="main.py", content="a = 5\n", base="")["ok"]
    assert not list(root.glob(".*.tmp"))


def test_save_is_refused_outside_own_sources(client, root, tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n")
    (root / "node_modules" / "lib.py").write_text("x = 1\n")
    (root / "latin.py").write_bytes(b"# caf\xe9\n")
    for path in (str(outside), "node_modules/lib.py", "latin.py"):
        body = post(client, "file", root, path=path, content="boom", base="")
        assert not body["ok"]
    assert outside.read_text() == "x = 1\n" and (root / "latin.py").read_bytes() == b"# caf\xe9\n"
    assert not get(client, "file", root, path="latin.py")["editable"]
    assert not get(client, "file", root, path="node_modules/lib.py")["editable"]


@pytest.mark.skipif(os.name != "posix", reason="需要目录符号链接")
def test_tree_ignores_directory_links(client, root):
    (root / "loop").symlink_to(".")
    (root / "alias.py").symlink_to("main.py")
    paths = {entry["path"] for entry in get(client, "tree", root)["entries"]}
    assert paths == {"pkg", "main.py", "alias.py"}


def test_only_absent_file_is_missing(client, root, monkeypatch):
    assert get(client, "file", root, path="gone.py")["missing"]
    (root / "data").write_bytes(b"\0")
    for path in ("data", "pkg"):
        result = get(client, "file", root, path=path)
        assert not result["ok"] and not result.get("missing")
    monkeypatch.setattr("graphcode.viewer.files.CODE_FILE_BYTES", 4)
    assert not get(client, "file", root, path="main.py").get("missing")


def test_save_rechecks_before_replace(client, root, monkeypatch):
    path = root / "main.py"
    base = get(client, "file", root, path="main.py")["version"]
    chmod = os.chmod

    def change_during_save(temp, mode):
        chmod(temp, mode)
        path.write_text("external")

    monkeypatch.setattr(os, "chmod", change_during_save)
    result = post(client, "file", root, path="main.py", content="mine", base=base)
    assert result["conflict"] and path.read_text() == "external"
    assert not list(root.glob(".*.tmp"))


@pytest.mark.skipif(os.name != "posix", reason="用 SIGSTOP 模拟停止读管道")
def test_stalled_pipe_restarts_server(client, root, monkeypatch):
    import signal

    server = pyls.server_for(root)
    os.kill(server._proc.pid, signal.SIGSTOP)
    with monkeypatch.context() as patch:
        patch.setattr(pyls, "CODE_TY_TIMEOUT", 0.25)
        with pytest.raises(pyls.PyLsError, match="写入超时"):
            server.query("textDocument/documentSymbol", root / "main.py", "x" * 2**20, "v1")
    assert not server.alive
    assert get(client, "python/symbols", root, path="main.py")["ok"]


def test_agent_writes_share_viewer_lock(root, monkeypatch):
    original_read = Path.read_text
    original_write = Path.write_text
    calls = []

    def checked_read(path, *args, **kwargs):
        if path == root / "main.py":
            calls.append(("read", file_write_lock.locked()))
        return original_read(path, *args, **kwargs)

    def checked_write(path, *args, **kwargs):
        if path == root / "main.py":
            calls.append(("write", file_write_lock.locked()))
        return original_write(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", checked_read)
    monkeypatch.setattr(Path, "write_text", checked_write)
    write.invoke({"path": "main.py", "content": "one"})
    edit.invoke({"path": "main.py", "old_text": "one", "new_text": "two"})
    assert calls == [("write", True), ("read", True), ("write", True)]


def test_create_file_and_directory(client, root):
    made = post(client, "create", root, parent="pkg", name="new.py")
    assert made == {"ok": True, "path": "pkg/new.py"}
    opened = get(client, "file", root, path=made["path"])
    assert opened["content"] == "" and opened["editable"] is True
    assert post(client, "create", root, name=" a/b/c.py ")["path"] == "a/b/c.py"
    assert post(client, "create", root, parent="a", name="empty/", directory=True)["path"] == "a/empty"
    assert (root / "a" / "empty").is_dir()


def test_create_refuses_bad_or_taken_names(client, root, tmp_path):
    for body, message in (
        ({"name": "  "}, "请输入名称"),
        ({"name": "../escape.py"}, ".."),
        ({"name": str(tmp_path / "abs.py")}, "绝对路径"),
        ({"name": "main.py"}, "已经存在"),
        ({"name": "pkg", "directory": True}, "已经存在"),
        ({"name": "main.py/x.py"}, "是文件"),
        ({"name": "dir/"}, "结尾"),
        ({"name": "build/x.py"}, "忽略"),
        ({"name": "x.py", "parent": "node_modules/pkg"}, "忽略"),
        ({"name": "x.py", "parent": str(tmp_path)}, "工作区"),
    ):
        result = post(client, "create", root, **body)
        assert result["ok"] is False and message in result["error"], (body, result)
    assert (root / "main.py").read_text(encoding="utf-8") == MAIN
    assert not (tmp_path / "escape.py").exists() and not (tmp_path / "x.py").exists()
    assert not (root / "node_modules" / "pkg").exists()


@pytest.mark.skipif(os.name != "posix", reason="Windows 建符号链接要管理员权限")
def test_create_rejects_hidden_link_target(client, root):
    (root / "vendor").symlink_to(root / "node_modules", target_is_directory=True)
    for parent, name in (("", "vendor/pkg/a.py"), ("vendor", "pkg/a.py")):
        result = post(client, "create", root, parent=parent, name=name)
        assert result["ok"] is False and "忽略" in result["error"]
    assert not list((root / "node_modules").iterdir())


@pytest.mark.skipif(os.name != "posix", reason="Windows 建符号链接要管理员权限")
def test_preview_resolves_same_path_as_source(client, root, tmp_path, monkeypatch):
    (root / "pkg" / "real.svg").write_text("<svg/>")
    (root / "alias.svg").symlink_to(root / "pkg" / "real.svg")
    source = get(client, "file", root, path="alias.svg")
    # 预览只解析路径,不能受文本大小限制,也不能绕过工作区检查。
    monkeypatch.setattr("graphcode.viewer.files.CODE_FILE_BYTES", 1)
    preview = get(client, "file", root, path="alias.svg", resolve_only=True)
    assert preview == {"ok": True, "path": source["path"]}
    assert preview["path"] == "pkg/real.svg"
    (root / "outside.svg").symlink_to(tmp_path / "outside.svg")
    assert not get(client, "file", root, path="outside.svg", resolve_only=True)["ok"]


@pytest.mark.skipif(os.name != "posix", reason="Windows 建符号链接要管理员权限")
def test_create_does_not_follow_links_out(client, root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    (root / "dangling.py").symlink_to(outside / "later.py")
    for name in ("link/x.py", "dangling.py"):
        assert post(client, "create", root, name=name)["ok"] is False
    assert not list(outside.iterdir())


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def fetch_image(client, root, **params):
    return client.get("/api/code/image", params={"workspace": str(root), **params})


def test_image_bytes_version_and_svg_sandbox(client, root):
    (root / "dot.jpg").write_bytes(PNG)  # 类型看文件头,后缀写错也认得
    first = fetch_image(client, root, path="dot.jpg")
    assert first.content == PNG and first.headers["content-type"] == "image/png"
    again = fetch_image(client, root, path="dot.jpg", known=first.headers["x-graphcode-version"])
    assert again.status_code == 204 and not again.content
    (root / "a.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    svg = fetch_image(client, root, path="a.svg")
    assert svg.headers["content-type"] == "image/svg+xml"
    assert svg.headers["content-security-policy"] == "sandbox"


def test_image_refusals(client, root, tmp_path, monkeypatch):
    (tmp_path / "secret.png").write_bytes(PNG)
    (root / "fake.png").write_text("not an image")
    (root / "dot.png").write_bytes(PNG)
    assert "工作区" in fetch_image(client, root, path=str(tmp_path / "secret.png")).json()["error"]
    assert "有效" in fetch_image(client, root, path="fake.png").json()["error"]
    assert fetch_image(client, root, path="gone.png").json()["missing"] is True
    monkeypatch.setattr("graphcode.viewer.files.CODE_IMAGE_BYTES", 8)
    assert "超过" in fetch_image(client, root, path="dot.png").json()["error"]


def format_code(client, root, content, path="m.py", **options):
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text("")
    body = {"workspace": str(root), "path": path, "content": content, **options}
    return client.post("/api/code/format", json=body).json()


def test_format_sorts_imports_without_removing_any(client, root):
    # 项目启用了 F 和自动修复时,保存也不能删掉刚写下、还没用到的 import
    (root / "pyproject.toml").write_text(
        '[tool.ruff.format]\nquote-style="single"\n[tool.ruff.lint]\nselect=["ALL"]\nextend-fixable=["F401"]\n'
    )
    result = format_code(client, root, 'import sys\nimport os\nx="a"\n', imports=True, layout=True)
    assert result["content"] == "import os\nimport sys\n\nx = 'a'\n"
    # 单独格式化不动 import 顺序
    result = format_code(client, root, "import sys\nimport os\n", layout=True)
    assert result["content"] == "import sys\nimport os\n"


def test_format_range_exclude_and_errors(client, root):
    source = "a=1\nb=2\nc=3\n"
    assert format_code(client, root, source, layout=True, lines=[2, 2])["content"] == "a=1\nb = 2\nc=3\n"
    assert format_code(client, root, source, layout=True, lines=[3, 3])["content"] == "a=1\nb=2\nc = 3\n"
    (root / "ruff.toml").write_text('extend-exclude=["gen"]\n')
    assert format_code(client, root, source, path="gen/m.py", layout=True)["content"] == source
    broken = format_code(client, root, "def f(:\n", imports=True, layout=True)
    assert not broken["ok"] and "parse" in broken["error"]
    assert "Python" in format_code(client, root, "x", path="a.txt", layout=True)["error"]


def test_format_config_decides_default(client, root):
    (root / "m.py").write_text("x = 1\n")
    (root / "pyproject.toml").write_text('[project]\nname="x"\n')
    assert get(client, "file", root, path="m.py")["ruff_config"] == ""
    (root / "pyproject.toml").write_text("[tool.ruff]\n")
    assert get(client, "file", root, path="m.py")["ruff_config"] == "pyproject.toml"


@pytest.mark.parametrize("config", ["tool = 1", 'tool = "ruff"', "[tool]\nruff = false", "[tool.ruff"])
def test_invalid_config_keeps_python_readable(client, root, config):
    # 父目录有配置时,子目录的配置损坏也要安全退回关闭状态。
    (root / "ruff.toml").write_text("")
    (root / "pkg" / "pyproject.toml").write_text(config)
    result = get(client, "file", root, path="pkg/util.py")
    assert result["content"] == UTIL and result["ruff_config"] == ""


def test_format_only_trusts_manually_selected_env(root):
    from graphcode import envs
    from graphcode.viewer import formatting

    bundled = formatting.ruff_binary(root, root / "m.py")
    venv = root / ".venv"
    scripts, suffix = (venv / "Scripts", ".exe") if os.name == "nt" else (venv / "bin", "")
    scripts.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("version = 3.14\n")
    for name in ("python", "ruff"):
        (scripts / (name + suffix)).write_text("")
        (scripts / (name + suffix)).chmod(0o755)
    assert formatting.ruff_binary(root, root / "m.py") == bundled
    envs.save_choice(root, str(venv))
    assert formatting.ruff_binary(root, root / "m.py") == scripts / ("ruff" + suffix)
    envs.save_choice(root, "")
    assert formatting.ruff_binary(root, root / "m.py") == bundled
    # 项目 ty 配置指定的环境来自仓库内容,不执行它里面的程序
    (root / "ty.toml").write_text('[environment]\npython = ".venv"\n')
    assert formatting.ruff_binary(root, root / "m.py") == bundled


def test_lint_returns_fixes_in_editor_columns(client, root):
    content = 'import os\n\nprint("😀", f"x", missing)\n'
    found = post(client, "lint", root, path="main.py", content=content)["result"]
    by_code = {item["code"]: item for item in found}
    # ty 可能没启动,只有前端拿到两边的结果后才能去重。
    assert "F821" in by_code
    assert by_code["F401"]["fix"]["safe"] and by_code["F401"]["ignore"]["newText"] == "  # noqa: F401"
    # 表情符号在 UTF-16 里占两个位置
    assert by_code["F541"]["range"]["start"] == {"line": 2, "character": 12}


def test_lint_merges_noqa_with_fix_only(client, root):
    (root / "ruff.toml").write_text('fix-only = true\n[lint]\nselect = ["E401", "F401"]\n')
    content = "import os, sys  # 😀 # noqa: E401  # 保留说明\n"
    found = post(client, "lint", root, path="main.py", content=content)["result"]
    edit = next(item["ignore"] for item in found if item["code"] == "F401")
    index = content.index("  # 保留")
    assert edit["range"]["start"] == {"line": 0, "character": index + 1}
    assert edit["newText"] == ", F401"
    fixed = content[:index] + edit["newText"] + content[index:]
    assert not post(client, "lint", root, path="main.py", content=fixed)["result"]


def test_lint_preserves_syntax_errors_and_string_literals(client, root):
    found = post(client, "lint", root, path="main.py", content="if :\n")["result"]
    assert found and all(item["ignore"] is None for item in found)
    content = 'print(f"# noqa: E401")\n'
    item = post(client, "lint", root, path="main.py", content=content)["result"][0]
    assert item["ignore"]["newText"] == "  # noqa: F541"
    assert item["ignore"]["range"]["start"]["character"] == len(content.rstrip())


def test_quick_fix_adds_import(client, root):
    content = 'p = Path(".")\n'
    result = post(
        client, "python/actions", root, path="main.py", content=content, line=0, character=4, end_line=0, end_character=8
    )["result"]
    action = next(a for a in result if a["title"] == "import pathlib.Path")
    assert any("from pathlib import Path" in edit["newText"] for edit in action["edits"])


def test_inlay_hints_skip_unknown(client, root):
    content = 'x = missing()\ny = len("a")\n'
    hints = post(client, "python/inlay", root, path="main.py", content=content, end_line=2)["result"]
    # x 推不出类型,提示被滤掉
    assert [h["position"]["line"] for h in hints] == [1]


def test_type_definition_and_workspace_symbols(client, root):
    content = "class Order:\n    pass\n\n\nmine = Order()\nmine\n"
    found = post(client, "python/typedef", root, path="main.py", content=content, line=5, character=1)
    assert found["locations"][0]["range"]["start"]["line"] == 0
    symbols = get(client, "symbols", root, query="greet")["symbols"]
    assert [(s["name"], s["path"]) for s in symbols] == [("greet", "pkg/util.py")]


def test_completion_adds_parentheses(client, root):
    content = "from pkg.util import greet\n\ngre"
    items = post(client, "python/completion", root, path="main.py", content=content, line=2, character=3)["items"]
    greet = next(item for item in items if item["label"] == "greet")
    assert greet["insertTextFormat"] == 2 and greet["insertText"] == "greet($0)"

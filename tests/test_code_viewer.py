"""代码查看器:读写的边界,以及真实 ty 语言服务器上的跳转、补全与磁盘同步。"""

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

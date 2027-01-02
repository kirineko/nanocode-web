"""灰字补全(DeepSeek FIM):提示构造、结果裁剪、上游请求和开关。不真调接口。"""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from graphcode import config
from graphcode.api.app import app
from graphcode.settings import FIM_PREFIX_CHARS, FIM_PREFIX_STEP
from graphcode.viewer import fim

MODELS = '''from dataclasses import dataclass

API_TOKEN = "sk-this-is-a-very-long-default"


@dataclass
class Item:
    qty_units: int
    unit_price_cents: int

    def label(self, prefix: str = "a-default-that-is-long") -> str:
        return prefix
'''
SERVICE = "from shop.models import Item\n\n\ndef total(item: Item) -> int:\n    "


@pytest.fixture
def root(isolated):
    root = isolated["workspace"].resolve()
    (root / "shop").mkdir()
    (root / "shop" / "__init__.py").write_text("")
    (root / "shop" / "models.py").write_text(MODELS)
    (root / "shop" / "service.py").write_text(SERVICE)
    return root


def test_prompt_carries_imported_signatures(root):
    prompt, suffix = fim.build_prompt(root, root / "shop" / "service.py", SERVICE, "\n")
    assert "class Item:" in prompt and "unit_price_cents: int" in prompt
    assert "def label(self, prefix" in prompt and "return prefix" not in prompt
    # 长字符串默认值可能是密钥
    assert "a-default-that-is-long" not in prompt and "sk-this-is" not in prompt
    assert "# Path: shop/service.py\n" in prompt and prompt.endswith(SERVICE)
    assert suffix == "\n"


def test_clipped_imports_only_restore_bounded_statements(root):
    imports = (
        "import os as system; token = 'secret'\n"
        "from sys import (\n    path,  # secret\n)\n"
        "import json  # secret" + "x" * 60_000 + "\n" + "import math\n" * 300
    )
    prefix = imports + "pass\n" * FIM_PREFIX_CHARS
    prompt, _ = fim.build_prompt(root, root / "main.py", prefix, "")
    assert "import os as system\nfrom sys import path\nimport json\n" in prompt
    assert "secret" not in prompt
    assert len(prompt) <= len("# Path: main.py\n") + FIM_PREFIX_CHARS + fim.FIM_IMPORT_CHARS


def test_context_limits_direct_and_forwarded_modules(root, monkeypatch):
    names = [f"part{i}" for i in range(9)]
    for name in names:
        (root / "shop" / f"{name}.py").write_text(f"class C{name}: pass\n")
    path = root / "main.py"
    context = fim.related_context(root, path, "from shop import " + ", ".join(names))
    assert context.count("# Path:") == fim.FIM_CONTEXT_FILES
    (root / "shop" / "__init__.py").write_text("".join(f"from .{name} import C{name}\n" for name in names))
    context = fim.related_context(root, path, "from shop import " + ", ".join("C" + n for n in names))
    assert context.count("# Path:") == fim.FIM_CONTEXT_FILES - 1
    monkeypatch.setattr(fim, "FIM_CONTEXT_FILE_BYTES", 32)
    assert not fim.related_context(root, path, "from shop.models import Item")


def test_window_start_moves_in_whole_steps():
    def head(length: int) -> str:
        return fim.window(("x" * 99 + "\n") * (length // 100), "")[0]

    long = FIM_PREFIX_CHARS + FIM_PREFIX_STEP
    # 继续打字时窗口起点不变,缓存才能命中
    assert len(head(long + 100)) - len(head(long + 200)) in (-100, FIM_PREFIX_STEP - 100)
    assert len(head(long)) <= FIM_PREFIX_CHARS
    assert head(long).startswith("x" * 99 + "\n")


def test_cut_block_stops_when_the_block_ends():
    text = "total = 0\n    return total\n\ndef other():\n    pass\n"
    assert fim.cut_block(text, "    ", "", final=True) == ("total = 0\n    return total", True)
    # `if x:` 只要缩进更深的行
    assert fim.cut_block("x:\n        y()\n    z()", "    if ", "", final=True)[0] == "x:\n        y()"
    # 和下一行已有代码重复就停
    assert fim.cut_block("a = 1\n    return a", "    ", "    return a", final=True)[0] == "a = 1"


def test_trim_overlap_and_repeated_line():
    assert fim.trim_overlap("items[0])", "print(", ")") == "items[0]"
    # 内层括号是该补的
    assert fim.trim_overlap("x)", "foo(bar(", ")") == "x)"
    prefix = "def f():\n    return [Order(x)]\n\n"
    assert fim.repeats_above(prefix, "\n    return [Order(x)]")
    assert not fim.repeats_above(prefix, "def g():\n    pass")
    assert not fim.repeats_above("    return [Order(x)]\n    y = ", "return [Order(x)]")


def _upstream(monkeypatch, handler):
    monkeypatch.setattr(fim, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def _stream(*pieces: str) -> httpx.Response:
    lines = [f"data: {json.dumps({'choices': [{'text': p}]})}\n\n" for p in pieces]
    return httpx.Response(200, content="".join([*lines, "data: [DONE]\n\n"]).encode())


def test_complete_sends_fim_request_and_cuts_block(root, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), auth=request.headers["authorization"], body=json.loads(request.content))
        return _stream("return item.qty_units", "\n\n", "def more():\n", "    pass\n")

    _upstream(monkeypatch, handler)
    result = asyncio.run(fim.complete(root, root / "shop" / "service.py", SERVICE, "\n"))
    assert result == {"text": "return item.qty_units"}
    assert seen["url"].endswith("/beta/completions") and seen["auth"] == "Bearer sk-test"
    assert seen["body"]["stream"] and "stop" not in seen["body"]


def test_complete_in_middle_of_line_is_single_line(root, monkeypatch):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return _stream("item.qty_units)")

    _upstream(monkeypatch, handler)
    result = asyncio.run(fim.complete(root, root / "shop" / "service.py", "print(", ")\n"))
    assert result["text"] == "item.qty_units" and bodies[0]["stop"] == ["\n"]


def test_complete_reports_upstream_errors(root, monkeypatch):
    _upstream(monkeypatch, lambda request: httpx.Response(402))
    with pytest.raises(fim.FimError, match="余额不足"):
        asyncio.run(fim.complete(root, root / "shop" / "service.py", SERVICE, ""))


@pytest.fixture
def client():
    with TestClient(app, base_url="http://127.0.0.1:8001", client=("127.0.0.1", 50000)) as c:
        yield c


def test_switch_and_route(client, root, monkeypatch):
    def complete(path: str, prefix: str = SERVICE):
        body = {"workspace": str(root), "path": path, "prefix": prefix}
        return client.post("/api/code/complete", json=body).json()

    async def answer(*args, explicit):
        return {"text": "long" if explicit else "pass"}

    monkeypatch.setattr(fim, "complete", answer)
    # 没有 key 时不开
    assert client.get("/api/config").json()["completion"]["enabled"] is False
    assert complete("shop/service.py")["disabled"]

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    view = client.get("/api/config").json()["completion"]
    assert not view["enabled"] and view["enabled_saved"] is None and "sk-test" not in view["api_key_hint"]
    assert complete("shop/service.py")["disabled"]
    assert client.post("/api/config/completion", json={"enabled": True}).json()["ok"]
    assert complete("shop/service.py") == {"ok": True, "text": "pass"}

    body = {"workspace": str(root), "path": "shop/service.py", "prefix": SERVICE, "explicit": True}
    assert client.post("/api/code/complete", json=body).json()["text"] == "long"

    (root / ".env").write_text("TOKEN=1\n")
    assert complete(".env", "TOKEN=") == {"ok": True, "text": ""}

    assert client.post("/api/config/completion", json={"enabled": False}).json()["ok"]
    assert config.fim_enabled() is False
    assert complete("shop/service.py")["disabled"]


@pytest.mark.parametrize(
    ("prefix", "generated", "expected"),
    [
        ("    total = ", "sum(items)\n    return total\n    extra()", "sum(items)\n    return total"),
        (
            "    ",
            "if not items:\n        return 0\n    return sum(items)\n    extra()",
            "if not items:\n        return 0\n    return sum(items)",
        ),
        ("", "a = 1\nb = 2\nif a:\n    use(b)\nextra()", "a = 1\nb = 2\nif a:\n    use(b)"),
        ("    ", "a = 1\n    b = call(\n        a,\n    )\n    extra()", "a = 1\n    b = call(\n        a,\n    )"),
        (
            "def total(items):",
            "\n    value = sum(items)\n    return value\n    extra()",
            "\n    value = sum(items)\n    return value",
        ),
    ],
)
def test_automatic_stops_at_complete_statements(prefix, generated, expected):
    assert fim.cut_block(generated, prefix, "", final=True) == (expected, True)


def test_short_completion_waits_for_whole_lines():
    partial = "a = 1\nb = 2\ntot"
    assert fim.cut_block(partial, "", "", final=False) == (partial, False)
    full = partial + "al = a + b"
    assert fim.cut_block(full + "\nmore()", "", "", final=False) == (full, True)
    assert fim.cut_block(full + "\nmore()", "", "", final=True, explicit=True)[0].endswith("more()")
    assert fim.cut_block("a();\nb();\nc();\nd();", "", "", final=True, python=False)[0] == "a();\nb();\nc();"


def test_short_completion_respects_existing_suffix():
    assert fim.cut_block("return value", "    ", "    return value", final=True) == ("", True)
    assert fim.cut_block("a,\n    b,\n    )", "    ", "    )", final=True)[0] == "a,\n    b,"
    assert fim.cut_block("call(\n    a,\n)", "", ")", final=True)[0] == "call(\n    a,\n)"


def test_complete_breaks_stream_before_unused_lines(root, monkeypatch):
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for piece in ("a = 1\r", "\n    b = 2\n    tot", "al = a + b\n"):
                yield _stream(piece).content.split(b"data: [DONE]")[0]
            pytest.fail("三行已经完整,不应等待下一个分块")

    _upstream(monkeypatch, lambda request: httpx.Response(200, stream=Stream()))
    result = asyncio.run(fim.complete(root, root / "shop" / "service.py", SERVICE, ""))
    assert result["text"] == "a = 1\n    b = 2\n    total = a + b"


def test_manual_completion_keeps_longer_block(root, monkeypatch):
    block = "a = 1\n    b = 2\n    c = 3\n    return a + b + c"
    _upstream(monkeypatch, lambda request: _stream(block))
    result = asyncio.run(fim.complete(root, root / "shop" / "service.py", SERVICE, "", explicit=True))
    assert result["text"] == block

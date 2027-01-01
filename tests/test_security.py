"""API 暴露面收窄(SecurityMiddleware):同源/Host 校验与进程级 token。

这些测试用 TestClient 直接打真 app(路由用 /api/health 这种无副作用的)。
"""

import base64
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from graphcode.api import security
from graphcode.api.app import app, mount_frontend
from graphcode.common import artifacts, images, logging_setup


@pytest.fixture
def client():
    security.reset_token()
    with TestClient(app, client=("127.0.0.1", 50000)) as c:
        yield c


def token() -> str:
    return security.current_token()


# ---------------------------------------------------------------- Host 校验
def test_local_host_is_allowed(client):
    assert client.get("/api/health", headers={"host": "127.0.0.1:8001"}).status_code == 200
    assert client.get("/api/health", headers={"host": "localhost:8001"}).status_code == 200


def test_foreign_host_is_rejected(client):
    response = client.get("/api/health", headers={"host": "evil.example.com"})
    assert response.status_code == 403
    assert "本机地址" in response.json()["error"]


def test_foreign_host_with_valid_token_is_allowed(client):
    response = client.get(
        "/api/health",
        headers={"host": "evil.example.com", "X-Graphcode-Token": token()},
    )
    assert response.status_code == 200


def test_wrong_token_is_rejected(client):
    response = client.get(
        "/api/health",
        headers={"host": "evil.example.com", "X-Graphcode-Token": "wrong-token"},
    )
    assert response.status_code == 403


# ---------------------------------------------------------------- Origin 校验
def test_same_origin_request_is_allowed(client):
    # 页面是后端自己托管的,浏览器带同源 Origin —— 不需要 token
    response = client.post(
        "/api/chat",
        headers={"host": "127.0.0.1:8001", "origin": "http://127.0.0.1:8001"},
        json={"session_id": "s1", "message": ""},
    )
    assert response.status_code == 200


def test_cross_origin_write_is_rejected(client):
    # 恶意网站从 evil.example.com 向本机 API 发请求:Origin 不同源,403
    response = client.post(
        "/api/chat",
        headers={"host": "127.0.0.1:8001", "origin": "https://evil.example.com"},
        json={"session_id": "s1", "message": ""},
    )
    assert response.status_code == 403
    assert "跨站" in response.json()["error"]


def test_vite_dev_origin_is_allowed(client):
    # 本地开发:页面在 vite(5173)上,Origin 是 5173,放行(与 CORS 里那两条一致)
    response = client.post(
        "/api/chat",
        headers={"host": "127.0.0.1:8001", "origin": "http://127.0.0.1:5173"},
        json={"session_id": "s1", "message": ""},
    )
    assert response.status_code == 200


def test_origin_mismatched_host_port_is_rejected(client):
    # Origin 的主机部分与 Host 不一致(不同端口也算跨源):拒
    response = client.post(
        "/api/chat",
        headers={"host": "127.0.0.1:8001", "origin": "http://127.0.0.1:9999"},
        json={"session_id": "s1", "message": ""},
    )
    assert response.status_code == 403


def test_non_http_origin_is_rejected(client):
    response = client.post(
        "/api/chat",
        headers={"host": "127.0.0.1:8001", "origin": "chrome-extension://abcdef"},
        json={"session_id": "s1", "message": ""},
    )
    assert response.status_code == 403


# ---------------------------------------------------------------- 静态资源
def test_index_page_is_served_without_token(client):
    # 直接打开首页(导航请求)不该被拦:否则用户拿到带 token 的 URL 也进不来
    response = client.get("/", headers={"host": "127.0.0.1:8001"})
    assert response.status_code == 200


def test_index_with_foreign_host_is_rejected(client):
    response = client.get("/", headers={"host": "evil.example.com"})
    assert response.status_code == 403


# ---------------------------------------------------------------- token 入口
def test_lan_entry_assets_refresh_and_image(isolated, sid, monkeypatch):
    from fastapi import FastAPI

    # CI 的后端测试先于前端构建,用相同的静态挂载函数和独立目录模拟构建产物。
    root = isolated["tmp"] / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text('<script src="/assets/app.js"></script>')
    (root / "assets/app.js").write_text("void 0")
    (root / "assets/app.css").write_text("body {}")
    (root / "favicon.svg").write_text("<svg/>")
    site = FastAPI()
    site.add_middleware(security.SecurityMiddleware)
    mount_frontend(site, str(root))
    origin = "http://192.168.1.10:8001"
    peer = ("192.168.1.11", 51000)
    with TestClient(site, base_url=origin, client=peer) as browser:
        entry = browser.get("/", params={"token": token()})
        assert entry.status_code == 200
        assert entry.headers["referrer-policy"] == "strict-origin"
        for path in ("/assets/app.js", "/assets/app.css", "/favicon.svg", "/"):
            assert browser.get(path).status_code == 200

    # 图片和登记副本都放在隐藏目录,防止外层会话运行 pytest 时误收测试图片。
    hidden = isolated["tmp"] / ".fixtures"
    hidden.mkdir()
    monkeypatch.setattr(artifacts, "ARTIFACT_DIR", str(hidden / "artifacts"))
    file = hidden / "image.gif"
    file.write_bytes(base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="))
    src = images.store_image(sid, images.read_image(file))["src"]
    with TestClient(app, base_url=origin, client=peer) as browser:
        for path in ("/api/health", src):
            assert browser.get(path).status_code == 403
            headers = {"origin": origin, "X-Graphcode-Token": token()}
            assert browser.get(path, headers=headers).status_code == 200
        assert browser.get(src, headers=headers).content == file.read_bytes()


def test_token_is_stable_within_process():
    assert security.current_token() == security.current_token()
    security.reset_token()
    new_token = security.current_token()
    assert new_token and new_token != "wrong-token"
    assert len(new_token) >= 24


# ---------------------------------------------------------------- 非浏览器带 token
def test_api_call_with_token_header(client):
    response = client.get(
        "/api/health",
        headers={"X-Graphcode-Token": token(), "host": "127.0.0.1:8001"},
    )
    assert response.status_code == 200


def test_no_origin_no_token_on_local_host_passes(client):
    # 本机脚本没有浏览器来源头,由回环连接与本机 Host 共同判断。
    response = client.get("/api/health", headers={"host": "127.0.0.1:8001"})
    assert response.status_code == 200


def test_insecure_flag_disables_guard(monkeypatch):
    """GRAPHCODE_INSECURE_API=1:兼容旧的自动化客户端(明确知道风险才设)。"""
    monkeypatch.setenv("GRAPHCODE_INSECURE_API", "1")
    security.reset_token()
    with TestClient(app, client=("127.0.0.1", 50000)) as c:
        # 不带 token、伪造 Host 也能通(用户明确放弃了这层防护)
        assert c.get("/api/health", headers={"host": "evil.example.com"}).status_code == 200
        assert c.post(
            "/api/chat",
            headers={"host": "127.0.0.1:8001", "origin": "http://evil.example.com"},
            json={"session_id": "s1", "message": ""},
        ).status_code != 403


def test_same_origin_lan_requires_valid_credentials(client):
    host = "192.168.1.10:8001"
    headers = {"host": host, "origin": f"http://{host}"}
    assert client.get("/api/health", headers=headers).status_code == 403
    assert client.get("/api/health", headers=headers, params={"token": token()}).status_code == 200
    headers["X-Graphcode-Token"] = "wrong"
    assert client.get("/api/health", headers=headers).status_code == 403
    headers["X-Graphcode-Token"] = token()
    assert client.get("/api/health", headers=headers).status_code == 200
    headers["origin"] = "https://example.org"
    assert client.get("/api/health", headers=headers).status_code == 403


def test_remote_peer_requires_token_even_for_local_host():
    with TestClient(app, client=("192.168.1.11", 51000), base_url="http://localhost") as browser:
        assert browser.get("/api/health").status_code == 403
        assert browser.get("/api/health", headers={"X-Graphcode-Token": token()}).status_code == 200


def test_rejected_referer_not_in_log(capsys, client):
    headers = {"host": "localhost", "referer": f"https://example.org/private-page?token={token()}"}
    assert client.get("/api/health", headers=headers).status_code == 403
    for log in (Path(logging_setup.log_file()).read_text(), capsys.readouterr().err):
        assert "拒绝跨站" in log
        assert token() not in log and "private-page" not in log


def test_origin_normalization_and_bad_ports(client):
    headers = {"host": "[::1]:8001", "origin": "http://[::1]:8001"}
    assert client.get("/api/health", headers=headers).status_code == 200
    for origin in ("https://[::1]:8001", "http://[::1]:bad", "http://[::1]:99999"):
        headers["origin"] = origin
        assert client.get("/api/health", headers=headers).status_code == 403

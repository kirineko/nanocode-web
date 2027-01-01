"""入口页与构建资源不含会话数据。其他路由同时校验请求来源和访问凭据。

只有回环连接配合本机 Host 才能免 token。局域网的同源请求同样要验证 token,
因为来源检查只说明页面和服务的关系,不能证明访问者有权读取会话。
"""

import hmac
import logging
import os
import secrets
from ipaddress import ip_address
from urllib.parse import urlsplit

from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, QueryParams
from starlette.types import ASGIApp, Receive, Scope, Send

from graphcode.settings import LOOPBACK_HOSTS, VITE_ORIGINS

logger = logging.getLogger(__name__)

TOKEN_HEADER = "x-graphcode-token"
TOKEN_QUERY = "token"

# 导入时生成,避免直接用 uvicorn 启动时并发首请求各取到不同的值。
_token = os.environ.get("GRAPHCODE_TOKEN", "").strip() or secrets.token_urlsafe(24)


def current_token() -> str:
    return _token


def reset_token() -> None:
    """测试之间隔离凭据,不改变进程环境。"""
    global _token
    _token = secrets.token_urlsafe(24)


def _local_peer(scope: Scope) -> bool:
    peer = scope.get("client")
    if not peer:
        return False
    try:
        return ip_address(peer[0]).is_loopback
    except ValueError:
        return False


def _static_host(hostname: str) -> bool:
    # 局域网用户清掉入口参数后也要能刷新。只对本机名和 IP 公开首页,不信任任意域名。
    if hostname in LOOPBACK_HOSTS:
        return True
    try:
        ip_address(hostname)
    except ValueError:
        return False
    return True


def _authority(url: str) -> tuple[str, str, int] | None:
    """Origin、Referer 和 Host 统一规范化。解析端口也可能抛错,无效值一律拒绝。"""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
            return None
        port = parsed.port
        if port is None:
            port = 443 if parsed.scheme == "https" else 80
        return parsed.scheme, parsed.hostname.rstrip("."), port
    except ValueError:
        return None


def _reject(message: str) -> JSONResponse:
    return JSONResponse(status_code=403, content={"error": message})


class SecurityMiddleware:
    """只放行明确列出的前端资源,防止新加的非 API 路由意外公开。"""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or os.getenv("GRAPHCODE_INSECURE_API", "").lower() in ("1", "true", "yes"):
            await self.app(scope, receive, send)
            return

        method, path = scope["method"], scope["path"]
        headers = Headers(scope=scope)
        host = headers.get("host", "")
        authority = _authority(f"{scope['scheme']}://{host}")
        if not authority or len(headers.getlist("host")) != 1 or any(c in host for c in "/?#@\\"):
            await _reject("无效的 Host")(scope, receive, send)
            return

        # 初次导航、去掉查询参数后的刷新和浏览器自动加载资源都早于 apiFetch。
        static = method in ("GET", "HEAD") and (
            path == "/favicon.svg" or path.startswith("/assets/")
        )
        index = method in ("GET", "HEAD") and path == "/"
        if not static and not (index and _static_host(authority[1])):
            local = authority[1] in LOOPBACK_HOSTS and _local_peer(scope)
            origin = headers.get("origin", headers.get("referer"))
            if origin is not None and _authority(origin) != authority and not (local and origin in VITE_ORIGINS):
                # Referer 可能带完整入口 URL,拒绝时也不能把它写进明文日志。
                logger.warning("拒绝跨站请求: %s %s", method, path)
                await _reject("跨站请求被拒绝,请从服务入口打开页面")(scope, receive, send)
                return

            supplied = headers.get(TOKEN_HEADER)
            if supplied is None:
                supplied = QueryParams(scope["query_string"]).get(TOKEN_QUERY)
            if supplied is None and not local:
                await _reject("非本机地址需要 X-Graphcode-Token")(scope, receive, send)
                return
            if supplied is not None and not hmac.compare_digest(supplied.encode(), current_token().encode()):
                await _reject("无效的 X-Graphcode-Token,请重新打开启动时的入口链接")(scope, receive, send)
                return

        await self.app(scope, receive, send)

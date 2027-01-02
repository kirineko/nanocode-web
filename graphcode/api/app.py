"""FastAPI 应用装配:中间件、路由、以及生产模式下的前端静态文件托管。

前端产物(frontend/dist)在打包时被放进 wheel 的 `graphcode/web/`(见 pyproject 的
force-include),从仓库直接跑时用 `frontend/dist`。两处都找不到时仍然能起服务(只有 API),
根路径会返回一条「请先构建前端」的提示,方便本地开发排查。
"""

import asyncio
import logging
import os
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from graphcode import terminal
from graphcode.api import (
    routes_aux,
    routes_chat,
    routes_code,
    routes_config,
    routes_jobs,
    routes_sessions,
    routes_skills,
    routes_terminal,
)
from graphcode.api.security import SecurityMiddleware
from graphcode.common.logging_setup import setup_logging
from graphcode.settings import VITE_ORIGINS
from graphcode.viewer import fim, pyls

logger = logging.getLogger(__name__)

# graphcode/api/app.py → graphcode/api → graphcode → 项目根目录
PACKAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(PACKAGE_DIR)

MISSING_FRONTEND_HTML = (
    "<h1>graphcode</h1>"
    "<p>没有找到前端构建产物,目前只有接口在跑。</p>"
    "<p>源码运行时请先构建前端:<code>cd frontend &amp;&amp; npm install "
    "&amp;&amp; npm run build</code>,或开发模式用 <code>npm run dev</code>"
    "(会把 /api 代理到 127.0.0.1:8001)。</p>"
    "<p>接口文档:<a href='/docs'>/docs</a></p>"
)


def find_dist() -> str:
    """找到前端构建产物所在目录:先看打包进 wheel 的,再看仓库里的;都没有返回空串。"""
    for path in (
        os.path.join(PACKAGE_DIR, "web"),  # wheel:graphcode/web
        os.path.join(REPO_ROOT, "frontend", "dist"),  # 仓库:frontend/dist
    ):
        if os.path.exists(os.path.join(path, "index.html")):
            return path
    return ""


def mount_frontend(app: FastAPI, dist_dir: str) -> None:
    """把前端产物挂到根路径(/ 与 /assets、/favicon.svg)。"""
    assets_dir = os.path.join(dist_dir, "assets")
    if os.path.isdir(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/")
    def index():
        return FileResponse(os.path.join(dist_dir, "index.html"), headers={"Referrer-Policy": "strict-origin"})

    # 站点图标由 vite 从 frontend/public 复制到 dist 根目录;只挂了 /assets,
    # 这里单独把它暴露出来,否则生产模式下 /favicon.svg 会 404
    @app.get("/favicon.svg")
    def favicon():
        path = os.path.join(dist_dir, "favicon.svg")
        if not os.path.exists(path):
            return JSONResponse(status_code=404, content={"error": "favicon not found"})
        return FileResponse(path, media_type="image/svg+xml")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """进程级初始化:配置日志(库代码自己不做配置,见 common/logging_setup.py)。

    lifespan 也做初始化:开发时直接 `uvicorn graphcode.api.app:app` 起服务
    也要有日志文件,而且测试里 import 本模块不该顺手在真实 ~/.graphcode 下建目录。
    """
    path = setup_logging()
    logger.info("服务就绪(日志 %s)", path or "仅终端")
    yield
    terminal.shutdown_all()
    pyls.shutdown_all()
    await fim.close()
    logger.info("服务退出")


app = FastAPI(title="graphcode Web", lifespan=lifespan)


class AccessLogMiddleware:
    """流式响应在发完最后一块时才算完成,只等响应头会漏掉生成时间和断流。"""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method, path = scope["method"], scope["path"]
        started = time.perf_counter()
        status = 0
        complete = False

        async def logged_send(message: Message) -> None:
            nonlocal status, complete
            await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.pathsend" or (
                message["type"] == "http.response.body" and not message.get("more_body", False)
            ):
                complete = True
                # 状态和历史每 1.5 秒轮询一次,补全每敲一个字查一次,成功时只在调试级记录。
                quiet = status < 400 and (
                    method in ("GET", "HEAD") or path.startswith(("/api/code/python/", "/api/code/complete"))
                )
                logger.log(
                    logging.DEBUG if quiet else logging.INFO,
                    "%s %s → %d %.0fms", method, path, status, (time.perf_counter() - started) * 1000,
                )

        try:
            await self.app(scope, receive, logged_send)
        except asyncio.CancelledError:
            if not complete:
                logger.warning("请求取消: %s %s %.0fms", method, path, (time.perf_counter() - started) * 1000)
            raise
        except Exception:
            logger.exception("请求出错: %s %s %.0fms", method, path, (time.perf_counter() - started) * 1000)
            raise
        else:
            if not complete:
                logger.warning("请求中断: %s %s %.0fms", method, path, (time.perf_counter() - started) * 1000)


# Starlette 后注册的在外层:先记录耗时,再检查来源与凭据。CORS 单独处理开发预检。
app.add_middleware(
    CORSMiddleware,
    allow_origins=VITE_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(SecurityMiddleware)
app.add_middleware(AccessLogMiddleware)

for module in (
    routes_config,
    routes_sessions,
    routes_chat,
    routes_jobs,
    routes_aux,
    routes_skills,
    routes_code,
    routes_terminal,
):
    app.include_router(module.router)

DIST_DIR = find_dist()

if DIST_DIR:
    mount_frontend(app, DIST_DIR)
else:

    @app.get("/")
    def index_missing():
        return HTMLResponse(MISSING_FRONTEND_HTML, status_code=200)

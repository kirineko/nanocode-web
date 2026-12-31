"""FastAPI 应用装配:中间件、路由、以及生产模式下的前端静态文件托管。

前端产物(frontend/dist)在打包时被放进 wheel 的 `graphcode/web/`(见 pyproject 的
force-include),从仓库直接跑时用 `frontend/dist`。两处都找不到时仍然能起服务(只有 API),
根路径会返回一条「请先构建前端」的提示,方便本地开发排查。
"""

import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from graphcode.api import (
    routes_aux,
    routes_chat,
    routes_config,
    routes_jobs,
    routes_sessions,
    routes_skills,
)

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
        return FileResponse(os.path.join(dist_dir, "index.html"))

    # 站点图标由 vite 从 frontend/public 复制到 dist 根目录;只挂了 /assets,
    # 这里单独把它暴露出来,否则生产模式下 /favicon.svg 会 404
    @app.get("/favicon.svg")
    def favicon():
        path = os.path.join(dist_dir, "favicon.svg")
        if not os.path.exists(path):
            return JSONResponse(status_code=404, content={"error": "favicon not found"})
        return FileResponse(path, media_type="image/svg+xml")


app = FastAPI(title="graphcode Web")

# vite dev server (5173) 等本地前端跨域调试用;生产走同域/代理
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)

for module in (
    routes_config,
    routes_sessions,
    routes_chat,
    routes_jobs,
    routes_aux,
    routes_skills,
):
    app.include_router(module.router)

DIST_DIR = find_dist()

if DIST_DIR:
    mount_frontend(app, DIST_DIR)
else:

    @app.get("/")
    def index_missing():
        return HTMLResponse(MISSING_FRONTEND_HTML, status_code=200)

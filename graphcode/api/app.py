"""FastAPI 应用装配:中间件、路由、以及生产模式下的前端静态文件托管。"""

import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from graphcode.api import routes_chat, routes_config, routes_jobs, routes_sessions

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DIST_DIR = os.path.join(BASE_DIR, "frontend", "dist")

app = FastAPI(title="graphcode Web")

# vite dev server (5173) 等本地前端跨域调试用;生产走同域/代理
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)

for module in (routes_config, routes_sessions, routes_chat, routes_jobs):
    app.include_router(module.router)


# 生产模式:若前端已构建(frontend/dist),直接由本服务托管
if os.path.exists(os.path.join(DIST_DIR, "index.html")):
    assets_dir = os.path.join(DIST_DIR, "assets")
    if os.path.isdir(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/")
    def index():
        return FileResponse(os.path.join(DIST_DIR, "index.html"))

    # 站点图标由 vite 从 frontend/public 复制到 dist 根目录;只挂了 /assets,
    # 这里单独把它暴露出来,否则生产模式下 /favicon.svg 会 404
    @app.get("/favicon.svg")
    def favicon():
        path = os.path.join(DIST_DIR, "favicon.svg")
        if not os.path.exists(path):
            return JSONResponse(status_code=404, content={"error": "favicon not found"})
        return FileResponse(path, media_type="image/svg+xml")

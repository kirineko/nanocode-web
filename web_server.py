#!/usr/bin/env python3
"""兼容入口:`uv run uvicorn web_server:app` 仍指向 graphcode.api.app 的同一个 app。

服务实现都在 graphcode/api/ 下(见那里的模块说明与流式事件协议)。
"""

from graphcode.api.app import app

__all__ = ["app"]

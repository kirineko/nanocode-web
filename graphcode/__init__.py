"""graphcode: 极简编码 Agent(LangGraph) + FastAPI 服务 + Web 前端。

模块划分:
  settings.py   全局常量(模型名、各种上限与阈值)
  config.py     用户配置(~/.graphcode/config.json 里的 API Key)
  common/       通用工具:运行时 ContextVar、文本处理、token 估算
  storage/      SQLite 持久化(checkpoint + 会话列表)
  jobs/         后台任务(常驻进程)管理
  agent/        Agent 本体:LangGraph 图、节点、工具、上下文压缩
  api/          HTTP 服务:路由、流式事件、worker
  cli.py        命令行交互入口
"""

# 版本号只在 pyproject.toml 里维护一份(release.sh 用 uv version 改它),这里用
# importlib.metadata 读已安装分发的元数据,避免出现第二处要同步的数字。
# 从源码目录直接跑(没装成分发)时读不到,回落到 "dev"。
try:
    from importlib.metadata import version as _metadata_version

    __version__ = _metadata_version("graphcode-cli")
except Exception:  # 包没安装(比如源码目录里直接跑)时不影响导入
    __version__ = "dev"

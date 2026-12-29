# coding-agent

极简编码 Agent:LangGraph Agent Loop(`agent.py`)+ FastAPI 流式服务(`web_server.py`)+ Vite/React 前端(`frontend/`)。

## 架构

```
frontend/ (Vite + React + TS)
   │  /api/chat (NDJSON 流式事件)
   ▼
web_server.py (FastAPI)
   │  agent.agent.stream(stream_mode=["messages","updates"])
   ▼
agent.py (LangGraph StateGraph: llm_call ⇄ tool_node)
   工具: bash / read / write / edit / grep / glob
```

流式事件协议(NDJSON,每行一个):

| 事件 | 说明 |
|---|---|
| `meta` | session_id、模型、cwd |
| `token` | 助手文本增量 |
| `tool_start` | 工具调用开始(name + args) |
| `tool_end` | 工具返回(result) |
| `stopped` | 用户停止,状态已存入 checkpoint |
| `error` / `done` | 错误提示 / 本轮结束 |

停止/恢复基于 LangGraph checkpointer(`agent.py` 中的 `MemorySaver`):
`POST /api/stop` 中断流式迭代(已完成步骤保留在 checkpoint),
`POST /api/resume` 以 `input=None` 从最后一个 checkpoint 继续运行;
session_id 即 LangGraph thread_id。

## 快速启动

需要 [uv](https://docs.astral.sh/uv/)(Python ≥3.11)、Node.js ≥18 和 DeepSeek API Key。

```bash
uv sync                                   # 安装 Python 依赖
export DEEPSEEK_API_KEY="你的 DeepSeek API Key"
```

**开发模式**(前后端分离,前端热更新):

```bash
# 终端 1:后端
uv run uvicorn web_server:app --host 127.0.0.1 --port 8001

# 终端 2:前端(vite 将 /api 代理到 8001)
cd frontend && npm install && npm run dev
```

打开 <http://localhost:5173>。

**生产模式**(前端构建后由 FastAPI 直接托管):

```bash
cd frontend && npm run build && cd ..
uv run uvicorn web_server:app --host 127.0.0.1 --port 8001
```

打开 <http://127.0.0.1:8001>。

**纯命令行**:

```bash
uv run python agent.py
```

## 功能

- 多轮会话上下文,支持清空会话
- Token 级流式展示模型回复
- 工具调用卡片:命令/参数、运行状态、可折叠输出
- 6 个编码工具:执行命令、读/写/编辑文件、正则搜索、glob 匹配

## 开发

```bash
uv run ty check agent.py web_server.py   # Python 静态检查
cd frontend && npm run build             # 前端类型检查 + 构建
```

## 安全提示

该应用允许模型执行 Shell 命令,且 API Key 通过环境变量读取。请仅在本地受信任环境运行,不要将服务直接暴露到公网,也不要将真实密钥提交到仓库。

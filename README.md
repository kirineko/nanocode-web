# coding-agent

极简编码 Agent:LangGraph Agent Loop(`agent.py`)+ FastAPI 流式服务(`web_server.py`)+ Vite/React 前端(`frontend/`),会话与历史由 SQLite 持久化(`storage.py`)。

## 架构

```
frontend/ (Vite + React + TS)  ← 侧栏会话列表
   │  /api/chat (NDJSON 流式事件)
   ▼
web_server.py (FastAPI)
   │  agent.agent.stream(stream_mode=["messages","updates"])
   ▼
agent.py (LangGraph StateGraph: llm_call ⇄ tool_node)
   本地工具: bash / read / write / edit / grep / glob
   联网工具: web_search / web_fetch (DeepSeek 工具 API)

storage.py (SQLite)
   ├─ checkpointer (SqliteSaver) → 每个 thread_id 的消息历史 / 中断点
   └─ sessions 表                → 会话列表(标题、时间、状态)
```

流式事件协议(NDJSON,每行一个):

| 事件 | 说明 |
|---|---|
| `meta` | session_id、模型、cwd |
| `token` | 助手文本增量 |
| `tool_start` | 工具调用开始(name + args) |
| `tool_end` | 工具返回(result) |
| `context` | 上下文占用(tokens / 百分比 / 消息条数),每次模型调用与压缩后推送 |
| `compacting` | 开始压缩历史(`manual` 表示是主动压缩) |
| `compaction` | 压缩完成(压缩/保留条数、前后 token) |
| `stopped` | 本轮因用户暂停而挂起(`resumable=true` 表示可点「继续运行」恢复) |
| `error` / `done` | 错误提示 / 本轮结束 |

停止/恢复基于 LangGraph checkpointer(`storage.py` 中的 `SqliteSaver`)与 `interrupt()`:
- `POST /api/stop` 暂停当前运行:正在执行的工具(如 bash 进程组)会被真正中止;通过 `interrupt()` 把当前挂起点写入 checkpoint,被中止的工具不产生结果,等待恢复后重新执行(若工具在暂停信号到达前已经跑完,则照常提交其真实结果,恢复时不会重复执行)。
- `POST /api/resume` 以 `input=None` 从最后一个挂起点继续运行:继续执行未完成的工具调用或重新生成被暂停的模型回复。没有挂起任务时返回错误「没有可恢复的中断点」,不修改会话状态。
- 多工具批次逐个执行并逐个提交结果,暂停在后续工具时,前面已完成的工具不会在恢复时重复执行。
- 进程被杀/重启后,挂起 checkpoint 仍在 SQLite 中,可以继续恢复;正常暂停也会留下可恢复的 `stopped` 状态。
- session_id 即 LangGraph thread_id。

## 持久化

单个 SQLite 文件,默认 `.data/nanocode.db`(可用 `NANOCODE_DB` 环境变量指定):

| 表 | 用途 |
|---|---|
| `checkpoints` / `writes` / `blobs` | `SqliteSaver` 管理,保存每步 Agent 状态与中断点 |
| `sessions` | 会话列表:`session_id / title / created_at / updated_at / status` |

- 标题自动取首条用户消息(截断到 60 字符)
- `status` 为 `idle`(空闲)、`running`(后台运行中)或 `stopped`(已暂停,存在可恢复的挂起 checkpoint;侧栏显示「待恢复」)
- 重启 uvicorn 后历史、会话列表、待恢复的中断点都还在

会话相关接口:

| 接口 | 说明 |
|---|---|
| `GET /api/sessions` | 会话列表,按最近活动时间倒序 |
| `GET /api/sessions/{id}` | 会话元数据 + 由 checkpoint 还原的对话历史 + `context`(占用)/`summary`(摘要)/`compaction`(最近一次压缩) |
| `DELETE /api/sessions/{id}` | 删除会话,同时清掉其 checkpoint 状态(运行中会先取消并等待 worker 收尾,避免记录复活) |

## 上下文管理

### 显示

顶栏右侧的占用条显示当前上下文用量(百分比 + tokens / 窗口),悬停可看到明细,竖线是自动压缩阈值。数值来自 `agent.context_usage(messages, summary, compaction)`:

- **以模型返回的 `usage` 为锚点(准)**:最近一次 `llm_call` 的 `usage_metadata.input_tokens` 就是当时的完整提示词大小(system + 工具 schema + 摘要 + 历史),加上它自己的输出,再补上之后新增消息(工具结果等)的估算。
- **没有锚点时(估算)**:刚压缩完、或历史来自旧版本时,按字符类别加权估算。实测 `deepseek-flash` 每 1k 字符约:中文 523 / 英文 156 / 代码 253 / JSON 344 / 数字 454 tokens,估算按偏保守(偏高)的权重取,宁可早压缩也不贴着上限。
- 同样的明细也会随流式 `context` 事件推给前端,所以运行中占用条实时更新。

### 自动压缩

图里新增 `compact_node`,在两个入口被路由到:

- `START → route_entry`:手动请求或用量已达阈值时先压缩,再进 `llm_call`;
- `tool_node → after_tool_node`:每批工具执行完也检查一次,因为一次 `bash`/`read` 的输出就可能顶掉几万 token。

阈值由 `agent.CONTEXT_WINDOW`(1M,deepseek-flash 的官方窗口)与 `agent.AUTO_COMPACT_RATIO`(0.4,即约 400K)决定。压缩后继续本轮对话,不需要用户干预。

### 主动压缩

- 网页端顶栏「🗜 压缩上下文」按钮(可填「压缩重点」,例如「只保留和登录相关的改动」);
- `POST /api/compact`(`{"session_id","focus"}`),流式返回 `compacting` / `compaction` / `context` 事件;
- 命令行 `/compact [重点提示]`。

有未完成的挂起任务时拒绝压缩(先恢复或停止,避免与中断点交错)。

### 压缩怎么做

`compact_node`(agent.py):

1. 把消息按「不可拆分单元」分组:带 `tool_calls` 的 `AIMessage` 与其全部 `ToolMessage` 必须在一起,切分只发生在组边界,否则会造出「有 tool_call 没有结果」的非法历史;
2. 从后往前保留最近的若干组,直到同时满足 `KEEP_RECENT_MESSAGES`(10 条)和 `KEEP_RECENT_TOKENS`(150K)两个下限——都满足才算够,所以保留段取两者中较长的那段;并让保留段从一条用户消息开始(不把某一轮劈开);手动压缩保留更少(`KEEP_RECENT_MANUAL_MESSAGES=4`)且不看 token 下限;
3. 其余旧消息交给模型按固定 5 段结构生成摘要(会话意图 / 决策与发现 / 文件与产物 / 当前状态 / 下一步),摘要写入 `state.summary`;
4. 状态里用 `RemoveMessage(REMOVE_ALL_MESSAGES)` + 保留段整体替换历史(所以 `messages` 的 reducer 从 `operator.add` 换成了支持删除的 `add_messages`);
5. `llm_call` 把摘要拼进 system prompt 的 `## Summary of earlier conversation` 段,模型据此继续工作。

多次压缩是增量的:已有摘要会一起送给模型,要求在**保留原有全部仍然相关信息**的前提下补充新内容(否则第二次压缩会把第一次的结论浓缩掉)。

其他细节:

- 摘要调用是独立的模型调用(`agent.summary_model`,`max_tokens=SUMMARY_MAX_TOKENS=4000`),不走 `llm_call`,因此不计入 `MAX_LLM_CALLS` 步数预算,也不会把摘要文本推给前端当 token;
- 送进摘要的单条消息按 `SUMMARY_MSG_MAX_CHARS=8000`(保留头尾)截断,总量按 `SUMMARY_INPUT_MAX_CHARS=240K` 截断,避免摘要请求本身就超窗口;
- 摘要调用自己消费流式 chunk 并轮询停止信号,压缩途中点停止同样能立刻中断;
- 步数预算改用 `state.llm_calls` 计数(`should_continue`),不再数消息条数——否则压缩删掉消息会把本轮的步数预算清零。
- 压缩后 checkpoint 里只剩「摘要 + 最近若干条」,所以界面上的历史也会相应变短;被压掉的旧消息可通过顶栏「📝 摘要」查看。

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

- 多轮会话上下文,支持新建会话
- 会话列表侧栏:历史会话持久化在 SQLite,点击即可载入完整历史(含工具调用与输出),可删除
- Token 级流式展示模型回复
- 工具调用卡片:命令/参数、运行状态、可折叠输出
- 6 个编码工具:执行命令、读/写/编辑文件、正则搜索、glob 匹配
- 2 个联网工具:`web_search` 搜索、`web_fetch` 抓取网页正文(Markdown),见下文「联网工具」
- 暂停/续跑:停止会真正中止当前工具并保留挂起点,点「继续运行」从断点继续;挂起状态随 SQLite 持久化,重启服务后也可恢复
- 上下文显示与压缩:顶栏占用条实时显示 token 用量;用量超过窗口 40% 时自动压缩历史,也可点「压缩上下文」主动压缩(见下文「上下文管理」)
- 步数预算:超过 `agent.MAX_LLM_CALLS`(默认 200 次 LLM 调用)时优雅收尾并提示,不抛 `GraphRecursionError`

## 联网工具

两个工具都调用 DeepSeek 工具 API,复用模型用的 `DEEPSEEK_API_KEY`(根地址默认 `https://api.deepseek.com`,可用 `DEEPSEEK_API_BASE` 覆盖)。

| 工具 | 接口 | 参数 |
|---|---|---|
| `web_search` | `POST /v1/tools/search` | `query`(支持 `site:` / `-site:` / `lang:` / `after:` / `before:` / `"精确短语"` 等语法)、`count` 1–50、`need_content` 是否带网页正文、`ori_question` |
| `web_fetch` | `POST /v1/tools/fetch` | `url`(HTTP/HTTPS,≤8192 字符) |

- `web_search` 返回每条结果的标题、URL、站点、发布时间、权威性、排序分、`snippet`(短摘要)与 `summary`(长摘要,给模型阅读);`need_content=true` 时附带正文,输出量明显变大。
- `web_fetch` 返回 `title` + Markdown 正文,整体按 `agent.MAX_OUTPUT` 截断。
- 图片搜索(`text_to_image` / `image_to_image`)未暴露给模型。
- 请求在后台线程执行,主线程轮询停止信号:点停止可立即返回(不必等请求超时);后台请求随超时/进程结束收尾。
- 按文档建议对 HTTP 408 / 429 / 5xx 退避重试(`agent.WEB_RETRIES`,默认 2 次,仅只读请求重试);402 余额不足直接报错。
- 费用:Search 与 Fetch 均按成功请求计费(每 1,000 次 5 元),限速 Search 100 QPS、Fetch 25 QPS(账号级)。

## 开发

```bash
uv run ty check agent.py web_server.py storage.py   # Python 静态检查
cd frontend && npm run build                        # 前端类型检查 + 构建
```

## 安全提示

该应用允许模型执行 Shell 命令,且 API Key 通过环境变量读取。请仅在本地受信任环境运行,不要将服务直接暴露到公网,也不要将真实密钥提交到仓库。

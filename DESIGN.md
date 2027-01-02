# graphcode 设计说明

> 这份文档讲**每个设计「为什么这么做」**：架构、数据结构、机制取舍、踩过的坑（都带实测数字）。
> 想安装、想知道界面怎么用，看 [README.md](README.md)。

极简编码 Agent:LangGraph Agent Loop(`graphcode/agent/`)+ FastAPI 流式服务(`graphcode/api/`)+ Vite/React 前端(`frontend/`),会话与历史由 SQLite 持久化(`graphcode/storage/`)。

界面上的品牌标识是一枚「三节点循环图」(两条实线 + 一条虚线),对应项目自身的 LangGraph 结构 `llm_call ⇄ tool_node`:
- 顶栏 logo 是 `frontend/src/components/HeaderBar.tsx` 里的 `Logo` 组件(内联 SVG,尺寸可调);
- 站点图标是 `frontend/public/favicon.svg`,构建时由 vite 复制到 `dist/`,生产模式下由 `graphcode/api/app.py` 的 `/favicon.svg` 路由提供。

## 代码结构

项目最低版本是 Python 3.14,仓库的 `.python-version` 让 uv 用同一版本开发和验证。
3.14 默认延迟求值类型注解,可以直接引用后面定义的 `EventQueue`。同名遮蔽也要留意,
`JobManager.list` 的返回类型写作 `builtins.list[Job]`,否则求值时可能把方法当成容器类型。

运行时临时切换模型服务或研究工具组时,用 `with` 管理 `ContextVar.set()` 返回的
Token。即使建图抛错、提前返回或调用方关闭备用模型的生成器,退出时也会恢复原值。
主图和研究子图都用 LangChain 的 `message_chunk_to_message` 还原消息,避免手工复制字段
漏掉工具调用或用量。摘要和完整历史共用消息渲染,只对摘要截断。

研究子图直接用 LangGraph 实现。项目只借鉴了 DeepAgents 的设计,移除未使用的
`deepagents` 依赖并显式声明直接导入的库后,本次 uv 解析从 72 个包降到 59 个。

```
graphcode/
├─ settings.py      全局常量(模型名、上限与阈值)
├─ config.py        API Key 配置(~/.graphcode/config.json)
├─ launch.py        `graphcode` 命令入口:起 Web 服务(随机端口 + 自动开浏览器)/ `chat` 走终端
├─ cli.py           终端交互(REPL:对话、/c、/compact)
├─ common/          通用:runtime.py(按线程隔离的停止信号/审批/思考强度/工作区)、paths.py(工具与审批共用的路径解析)、
│                   text.py(截断、content 解析、token 估算)、artifacts.py(超大工具输出落盘)、
│                   instructions.py(AGENTS.md 项目说明书注入)、mentions.py(输入框 `@路径` 附带文件)、
│                   images.py(图片识别与存取)、capture.py(收集本轮产生的图片)
├─ storage/         db.py(连接/表结构/checkpoint 清理)、sessions.py(会话表读写)、
│                   history.py(界面历史流水:只追加、分页、增量)
├─ jobs/            job.py(Job 模型/端口探测)、process.py 和 windows.py(进程树管理)、manager.py(JobManager + 单例 JOBS + 会话归属)
├─ agent/           graph.py(状态/节点/路由/组图)、llm.py(模型客户端 + 系统提示词 + llm_call)、
│                   history.py(历史切分与修复)、permissions.py(审批的两条规则:工具名级开关 + 路径级守卫)、
│                   usage.py(上下文计量)、compact.py(压缩 + 摘要)、
│                   tools/{files,shell,web,background,images}.py
├─ viewer/          代码查看器后端:files.py(目录树/读写与越界判定)、pyls.py(常驻 ty 语言服务器)
├─ terminal/        网页终端:pty.py(登记/回收/选 shell)、posix.py 和 windows.py(伪终端)
└─ api/             app.py(装配)、schemas.py、runtime.py(Session 表)、snapshot.py(读快照 + 流水转 turns)、
                    stream.py(NDJSON 响应)、worker.py(跑图 + 事件翻译 + 写流水 + 收尾)、
                    routes_{chat,sessions,config,jobs,code,terminal}.py

frontend/src/
├─ App.tsx          页面装配(只连线)
├─ api.ts           后端接口调用
├─ constants.ts / types.ts
├─ index.css + styles/  样式按区域分文件;index.css 只有 @import,顺序就是层叠顺序(responsive.css 必须最后)
├─ hooks/           useChatStore(状态容器)、useChatRun(发消息 + 事件流)、useRunControl(审批/继续/停止/压缩)、
│                   useSessions(会话切换/工作区/开关)、useAttachments(图片)、useAppShell(启动加载 + 滚动 + 轮询)、useSidebar(开合与抽屉)、
│                   useCodePanel(查看器开合与最大化)
├─ components/      Sidebar、HeaderBar(含 Logo/审批开关/界面模式)、ChatArea(含 Markdown/思考块/工具卡/
│                   精简模式的过程折叠块)、Composer、ConfigToggle + ConfigModal(配置弹窗)、
│                   WorkspacePicker、ApprovalModal、ContextBar、JobsDrawer、Modal、icons、
│                   CodeDock(右侧停靠区)、code/(懒加载的代码查看器:CodePanel、FileTree、QuickOpen、TerminalPanel、terminals.ts、monaco.ts、theme.ts)
└─ utils/           turns.ts(工具卡片状态变换)、exchanges.ts(精简模式分组)、workspace.ts(工作区归拢/时间格式)、
                    mentions.ts(`@` 引用)、fileMatch.ts(文件模糊匹配)

`graphcode` 命令(`graphcode/launch.py`)默认起 Web 服务。
```

## 架构

```
frontend/ (Vite + React + TS)  ← 侧栏会话列表
   │  /api/chat (NDJSON 流式事件)
   ▼
graphcode/api/ (FastAPI)
   │  agent.agent.stream(stream_mode=["messages","updates"])
   ▼
graphcode/agent/graph.py (LangGraph StateGraph: llm_call ⇄ tool_node)
   本地工具: bash / ls / read / write / edit / delete / grep / glob
   联网工具: web_search / web_fetch (DeepSeek 工具 API)
   后台服务: job_start / job_list / job_logs / job_stop  → jobs.JOBS

graphcode/jobs/ (后台任务登记表,进程级单例 JOBS)
   └─ 每个 job 独立管理进程树 + 有界日志缓冲;Web 端 /api/jobs 与 Agent 工具共用同一份

graphcode/storage/ (SQLite)
   ├─ checkpointer (SqliteSaver) → 模型的上下文(每步状态 / 中断点;压缩会改它)
   ├─ messages 表                → 界面历史流水(只追加,压缩不影响;分页/增量都读它)
   └─ sessions 表                → 会话列表(标题、时间、状态)
```

流式事件协议(NDJSON,每行一个):

| 事件 | 说明 |
|---|---|
| `meta` | session_id、模型、cwd(该会话实际使用的工作区) |
| `reasoning` | 思考模式的思维链增量(前端展示成可折叠的「思考过程」) |
| `token` | 助手文本增量 |
| `tool_start` | 工具调用开始(name + args) |
| `tool_end` | 工具返回(result;脚本另带 `calls`) |
| `script_call` | 脚本里的一次工具调用开始或结束(挂在脚本卡片下,按序号覆盖) |
| `task_progress` / `segment_continue` | 长任务进度(段号、调用数、Token);后者表示已进入下一段 |
| `budget_limit` | 阶段预算用尽且不会自动续跑,等用户决定(`calls`、`budget`) |
| `images` | 本轮新产生的图片引用(`images`)和超限未展示的张数(`skipped`) |
| `context` | 上下文占用(tokens / 百分比 / 消息条数),每次模型调用与压缩后推送 |
| `compacting` | 开始压缩历史(`manual` 表示是主动压缩) |
| `lsp_status` | 语言服务的慢操作提示(下载 TS 组件);`text` 为空串表示结束 |
| `compaction` | 压缩完成(压缩/保留条数、前后 token) |
| `approval_request` | `bash`/`write`/`edit` 等待人工审批(`id` = tool_call_id、`name`、`args`) |
| `stopped` | 本轮因用户暂停而挂起(`resumable=true` 表示可点「继续运行」恢复) |
| `title` | 模型给这个会话起好标题了(`session_id`、`title`),前端直接改侧栏那一行 |
| `error` / `done` | 错误提示 / 本轮结束 |

`tool_start` 的去重(`api/worker.py: emit_tool_starts`):

- 一次模型调用可能一口气给多个 tool_call,`llm_call` 节点结束时**全部**广播 `tool_start`;
- 同一个 `id` 只广播一次:本次运行已广播过的、以及运行开始时 checkpoint 里已有的消息(重放)都跳过
  —— 用 `announced_ai_ids`(从 `replay_ai_ids` 打底)记录;
- 为什么必须记:`llm_call` 的 update 里**不只是**新回复 —— 旧工具参数截短 / 工具结果替身会把被改过的
  **旧消息**一起写回状态(同 id 原位替换)。那些旧消息的 `tool_start` 早就发过了,再发一遍会让前端
  把已经跑完的卡片重新标成 `running`(而且永远等不到 `tool_end`),折叠块标题就一直显示那个旧工具
  (实测症状:标题卡在「工具调用中 `write`」,而预览行全是后来的 `bash`)。

停止/恢复基于 LangGraph checkpointer(`graphcode/storage/db.py` 中的 `SqliteSaver`)与 `interrupt()`:
- `POST /api/stop` 暂停当前运行:正在执行的工具(如 bash 进程组)会被真正中止;通过 `interrupt()` 把当前挂起点写入 checkpoint,被中止的工具不产生结果,等待恢复后重新执行(若工具在暂停信号到达前已经跑完,则照常提交其真实结果,恢复时不会重复执行)。
- `POST /api/resume` 以 `input=None` 从最后一个挂起点继续运行:继续执行未完成的工具调用或重新生成被暂停的模型回复。没有挂起任务时返回错误「没有可恢复的中断点」,不修改会话状态。
- 多工具批次逐个执行并逐个提交结果,暂停在后续工具时,前面已完成的工具不会在恢复时重复执行。
- 进程被杀/重启后,挂起 checkpoint 仍在 SQLite 中,可以继续恢复;正常暂停也会留下可恢复的 `stopped` 状态。
- session_id 即 LangGraph thread_id。

### 多会话并行(为什么切走不会停掉上一个会话)

LangGraph 这边本来就支持并发:**session_id 就是 thread_id**,不同 thread_id 的事件流、state、
checkpoint 互不相干,同一个进程里可以同时跑。实测 3 个会话并发、每次模型调用睡 0.3s → 总耗时
0.32s(串行会是 0.9s)。把会话「锁住」的是我们自己的两处:

- 后端 `Session.lock`(`api/runtime.py`)只在**同一个**会话重复启动时返回 409 —— 不同会话各拿
  自己的锁,互不阻塞(实测:一个会话的流断掉后立刻发另一条消息,两个会话都在跑,都跑完);
- 前端以前干脆不让切:`useSessions.openSession` 开头 `if (store.streaming) return`,而
  `newSession` 会先 `POST /api/stop` 把后台那轮停掉。

现在改成「**同屏多路流**:切走只是把界面切到另一个会话,连接、事件、状态全都不动」(见下一节)。

### 同屏多路流(前端按会话分桶)

「切走不断流」要成立,前端就不能只有一份全局 state —— 不然后台那个会话的 token 往哪写?
所以 `hooks/useChatStore.ts` 改成了**按会话 id 分桶**:turns / 历史窗口 / streaming / 审批请求 /
上下文与用量 / 输入框草稿 / 会话级开关……每个会话一份 `SessionState`,互不干扰。

两种取法:

| 写法 | 拿到什么 | 谁在用 |
|---|---|---|
| `store.xxx` | **当前激活**那个桶的值/方法 | 界面组件(消息区、输入区、顶栏) |
| `store.slice(key)` / `store.slice()` | 指定会话 / 当前激活会话的**固定句柄** | 流式事件处理函数(绑死发起那一轮) |

- `createEventHandler(store, slice, parts)` 里所有读写都走 `slice`(只有全局的
  `refreshSessions` 走 store):事件永远写回发起那一轮的会话,用户中途切走也不会串台;
- 所以 `useChatRun.send` / `useRunControl` 的 `decide` / `resume` / `compact` / `stop` 都是开头
  `const slice = store.slice()` 把这一轮钉住;`useSessions` 里改开关、切工作区同理;
- **草稿会话**(还没发过消息、后端还没给 id)用 `draft#N` 当 key,`sessionId` 对外仍报空串
  (接口层靠它判断"新会话")。为什么不用空串:上一个草稿的流还没收到 `meta` 就点「新会话」,
  两个桶会撞在同一个 key 上。`meta` 回来时 `slice.rebind(真实 id)` 把桶搬过去,句柄跟着改用
  新 key,激活的会话也跟着走;
- 状态存在 ref 上的普通对象里,改完 `force()` 触发重渲染 —— 桶的数量是动态的,没法用固定
  数量的 `useState`(桶的 setter 都是「现取 key 再写」的闭包,所以 `store.setX` 转发即可);
- `openSession` 只在**本地还活着一条流**(`streaming`)时跳过重新拉取 —— 重新拉会覆盖掉正在
  流式接收的内容;其余情况(第一次打开、只靠后端在跑、上次已经跑完)都 `GET /api/sessions/{id}`
  一次,把历史与状态对齐;
- 后端在跑、本地没有流的情况(刚刷新过页面、或从别的端续上)仍然走 `remoteRunning` +
  `/status?after_seq=<窗口末条>` 的 1.5s 增量轮询,两种路互不冲突;
- 侧栏的运行圆点靠 2.5s 一次 `refreshSessions`,以前 `store.streaming` 为真时不做,现在不挡
  (不然「前台在跑的那个」会把「后台在跑的另一个」的状态刷新一起憋住);
- `remoteRunning` 的会话输入区也显示「■ 停止」:并行之后用户随时可能站在一个后台运行的会话上,
  不给停止就只能干等;
- 后台会话卡在人工审批上时,侧栏那张卡片会显示「待审批」(它的 `approval` 在自己的桶里,只有
  切过去才会弹窗 —— 不标出来它就无声地一直等着);
- 删除会话的拦截放宽成「不许删正在流式接收的那个」,后台运行中的可以删(后端先置 `deleted`
  再请求停止,收尾时不会把记录写回来)。

顺带修掉一个只在并行下才暴露的浪费:前端断开后 worker 还在跑,而 `events` 是无界队列 —— 没人读
的 token 事件会一直堆(一次长回答约 3 万个事件)。`api/runtime.py: EventQueue` 在流式生成器被
关闭时置 `abandoned`,之后 `put` 全部丢弃;前端再连上是靠 `/status` 轮询,不依赖这些事件。
实测:读到 `meta` 就断开连接 → 1.6s 后队列 `qsize()==0`、worker 正常跑完、历史照常落库、
会话锁也释放了。

验证(临时脚本,已删):用 vitest + jsdom 起了真的 React 渲染,8 条断言全过 —— 切走之后往旧
会话写不会污染新会话、草稿跟着会话走、会话级设置分桶、新会话是空桶且不动上一个会话、
`meta` 触发的 `rebind` 把桶搬过去且激活会话跟着走、两个草稿不撞 key、事件处理函数写的永远是
自己绑定的那个桶、草稿不进「待审批」列表;另外用无头 Chrome 点侧栏第二项,确认切换后标题和
消息区都换过来了(App 没崩、没有 vite 报错层)。

### 会话锁的归属(`spawn_worker_locked` 的契约)

`Session.lock` 在「起 worker」这一刻**交接**:拿锁的是请求线程,线程起来之后锁归 worker,
由它的收尾 `finish_session` 释放。所以 `spawn_worker_locked` 的契约必须写死:

- 正常返回 = 锁已交给 worker(之后只有 worker 能释放);
- 抛异常 = 线程没起来,锁仍在调用方手里,由调用方释放;
- 函数自己**绝不** `release()`,调用方也只在「还没交出去」时释放(启动线程是 try 块的最后一步)。

以前的写法是两边各自 `if session.lock.locked(): session.lock.release()`,而 `locked()` 判不出
「锁是不是我拿着的」。实测(假 worker + 让 `storage.set_*` 抛 `RuntimeError`):`/api/chat` 里
`spawn` 之后那三行落库一抛错,`except` 就把**正在跑的 worker** 的锁放掉了 → 同一会话第二次
`/api/chat` 不再返回 409、又起一个 worker(两个 worker 写同一份 checkpoint / 流水),原 worker
收尾在 `release()` 上抛 `release unlocked lock`,连 `done` 事件都发不出去(前端那条 NDJSON 流
只能挂到进程退出)。现在:

- 起线程前用一条 SQLite UPSERT 同时记录标题、运行状态和会话设置。过去要分六次写,
  中途失败会留下半份配置。只更新状态时用 COALESCE 保留原值,显式传入 false 或空串仍能关闭审批或清空目录。
- `finish_session` 的 `release()` 包一层 `except RuntimeError`,即使锁状态异常也不能让收尾
  抛错把 `done` 一起带走;
- worker 的 `finally` 里 `prune_checkpoints` 也包了 `try`(清理只是省空间);

### 运行中再发消息:排队与插队(double texting)

LangGraph 官方把这叫 double texting,四种策略(reject / enqueue / interrupt / rollback)
只有 Platform 里实现;本项目自己做了其中两种:

| 模式 | 语义 | 入口 |
|---|---|---|
| `enqueue`(默认) | 当前这轮**自然跑完**再处理新消息 | `POST /api/chat` 带 `mode=enqueue`,前端 Enter |
| `interrupt` | 请求当前执行尽快收尾,整批消息接着跑 | `mode=interrupt`,前端「优先处理」按钮 / ⌘+Enter |

**队列规则是 FIFO + 批次加速,不是优先级重排**:`排队 A → 排队 B → 插队 C` 必须按
A、B、C 消费,不能让 C 越过 A/B;`插队 A → 插队 B` 只发一次加速,不反复中断;
`插队 A → 排队 B` 也作为同批按 A、B 处理,不能把 B 留到后面挨饿。交接开始后新到的
消息进下一批,不能插入已经开始的批次。

`Session.queued` 是仍可撤销的等待队列,`Session.handing_off` 是已取出、正在交接的
批次。撤销接口 `POST /api/chat/queued/cancel` 只按服务端 id 从 `queued` 删除(相同
文本可重复入队);已经开始交接时返回 409 + 最新快照,不能只在界面上假装撤回。
`queued_messages` 随会话详情/轮询返回,跨窗口与刷新可恢复。

`StopSignal` 把 `manual` 与 `queue_interrupt` 分开计数,共享底层 Event 给工具取消。
撤销最后一条插队只取消 `queue_interrupt`,**不能清掉用户另外点的「停止」**;交接时
也只消费该批的加速信号,不把它泄漏给下一轮。手动停止不会隐式丢弃等待消息。

**交接的提交点**。worker 把整批消息追加到 checkpoint 的 `user_input` 后才写界面
流水、发 `queue_consumed`。自然结束时用 `as_node=START` 从入口重新路由,挂起时保留原节点。
写 checkpoint 失败就把批次放回队首,避免界面多出一条模型没收到的正式消息。
`queue_updated` 只带仍在等待的消息,已交接的批次不会又被画成占位气泡。

**插队必须走 `Command(resume="interrupt")`**:插队点落在节点边界,checkpoint 里正挂着一个
`interrupt()`(停止信号 / 人工审批)。探针实测(`/tmp/probe_resume.py` 那类脚本):
- `stream(None)` 不会把挂起的 `interrupt()` 顶回去 —— 节点重跑一遍、又 interrupt 一次;
- `update_state` 会清掉 pending interrupt,但 `next` 仍指向那个节点,还是得靠 resume 值。

于是插队续跑固定用 `resume="interrupt"` 这个**暗号值**:挂起节点从入口重跑时,
第一个 `interrupt()` 会拿到它。`tool_node` 看到它就把当前那个 `tool_call` 作废(补一条
`CANCELLED_TOOL_RESULT` 的 ToolMessage,不真的执行它);`llm_call` 看到它直接往下走。
"只生效一次"靠 `common/runtime.py` 的 `should_abandon()`(ContextVar 里放一个可变盒子,
LangGraph 的节点跑在工作线程里、ContextVar 是按值拷贝的,盒子共享才能跨线程生效一次)。

**悬空 tool_call 是这条路最大的坑**:插队点可能停在「AI 发起了工具调用、结果还没回来」,
直接把 `HumanMessage` 追加到历史末尾会让模型 API 直接 400。所以 `llm_call` 在
`ensure_tool_results()` **之后**才把 `user_input` 并进 `messages`,并一起写回状态。

**收尾和下一批消息的边界**

- 一个 worker 持有会话锁跑完整条流,每轮用独立的 `Context().run` 隔离运行状态。
  以前续跑线程要重新抢锁,新请求可能先一步写 checkpoint。现在只有最后一轮会落最终状态、
  放锁并发 `done` 和 `None`。聊天、恢复、审批和压缩都登记事件队列,续跑复用同一条流。
- chat 判断忙闲并入队、worker 取批次或放锁都在 `queued_lock` 里完成。否则取完队列
  到放锁之间收到的消息会一直没人处理。撤销和插队信号的变更也在这把锁内完成。
- 清理停止信号时原子读取手动停止标记。是否恢复挂起节点看图实际返回的原因,避免
  清掉信号后丢失插队语义,也避免给自然结束的图发送无处消费的 resume 值。
- 手动停止、预算暂停和断流都保留等待队列。审批时普通排队不能取消待批工具。
  流响应在每次队列读取超时后回到异步迭代器,断开时即使模型尚未出字也能结束等待。
  等待队列只在进程内,交接写入 checkpoint 后才可跨重启恢复。

前端:`Composer` 在运行中不再禁用输入框,Enter /「稍后处理」= 排队、⌘/Ctrl+Enter
或「优先处理」按钮 = 插队。
这条消息在界面上必须**立刻看得见**(踩过的坑:一开始后端回 202 时把乐观追加的回合撤掉,
结果到被消费之前界面什么都不显示,用户以为没发出去):

- 本地流用 `queue_updated`,远程运行时用 202 快照更新桶里的 `queued`,ChatArea 在对话末尾画成**虚线
  气泡 + 处理顺序 + 等待/插队状态**;每条等待消息都可单独撤销,撤销中只禁用该条
  按钮。状态跟消息放一起,不复用红色错误横幅;发送后只在原本跟随底部时平滑滚动一次,
  正在向上阅读历史时不抢滚动条;
- 后端把消息真正交给模型时(`enqueue_queued`)发一条 `queue_consumed` 事件,前端收到后:
  撤掉占位气泡 → 把文本和图片正式追加进对话 → **另起一个空助手回合**。
  不另起的话,续跑的 token 会接着写进上一轮那个助手气泡里(同一条流的 token 都往那儿写);
- 轮询与刷新直接用服务端 `queued_messages`。按文本匹配会把旧回合里的同名消息当作刚刚落地的消息。
  图片只随 `queue_consumed` 传一次,避免每次排队都重复发送大图。

**运行中发消息不能抢 `slice.abortRef`、也不能改 `streaming`**(踩过的坑):那是正在跑
那条流的收尾依据 —— 抢过来的话,原来那条流收尾时发现 abortRef 不是自己就不复位
`streaming` 了,而这条只拿到 202 的请求又直接 return,`streaming` 永远停在 true,
输入框一直显示「运行中」、发不出新消息。所以 202 分支只登记占位,状态交给原来那条流收尾。

### 阶段预算暂停与无损续跑

`settings.MAX_LLM_CALLS=200` 是**每段模型调用预算**,不是工具次数,也不是 LangGraph 的
`recursion_limit`。`state.llm_calls` 由新任务入口和续期节点显式归零。插队、审批和压缩沿用当前计数,摘要调用不计入。
`recursion_limit` 仍按预算推导,只做路由死循环保险,不承担正常收尾。

达到阶段预算时,`should_continue` 在下一批工具**执行前**把流程交给 `limit_node`。
`limit_node` 用 `interrupt({"reason":"budget_limit",...})` 保存现场,而不是先给未执行工具
伪造「跳过」结果再 `END`:checkpoint 里的 `AIMessage(tool_calls)` 和已完成的
`ToolMessage` 保持原样,等待执行的那一批工具仍悬而未决。这样恢复后才能无损地执行它。

恢复协议复用 `/api/resume`,请求体 `ResumeRequest.action` 只接受 `continue|stop`,仅在预算挂起时可用 `additional_segments` 指定继续段数:

- `continue`:把 `llm_calls` 归零后用 `Command(update=..., goto="tool_node")` 继续,
  重新执行挂起的工具调用;已完成的工具不重复。
- `stop`:只为未执行工具补一条取消结果并结束,历史里的每个 `tool_call` 仍有配对
  `ToolMessage`,不会留下会让模型 API 报 400 的悬空调用。
- `/api/approve` 仍只走 `approve|reject`;审批挂起时 `/api/resume` 明确拒绝,不能被
  预算恢复绕过。普通停止恢复 `continue` 的语义也保持不变。

为什么预算暂停优先于排队消息:如果收尾时立刻 `enqueue_queued` 自动续跑,用户还没决定
续期/停止就会被下一轮接走,提示看不到且等待消息无法撤销。worker 在 `budget_limit`
挂起时跳过自动交接,等待队列留在 `Session.queued`;新消息发送仍可按既有确认流程开启新任务。
会话详情/轮询返回 `pending_budget_limit`(调用数与预算),刷新或切会话后前端仍显示
「✅ 本段 N 次模型调用已完成」以及「▶ 继续下一段 / 停止任务」。CLI 也在同一挂起处
按授权自动续期,额度用尽后询问继续、追加或停止。

回归(临时 SQLite + 假模型/假工具,临时预算=2):继续后第二个工具只执行一次且计数归零;
停止后未执行工具补取消结果、不执行;清空进程内 Session 后可从 SQLite checkpoint 恢复;
审批挂起时 `/api/resume` 被拒;预算暂停时排队消息仍在队列;预算暂停后发送新消息可正常
开启新任务。

### 长任务的分段授权

网页发送时可带 `max_segments`,默认 1,选项由 `settings.TASK_SEGMENT_OPTIONS` 提供。每次授权包含首段,最多 10 段。CLI 的 `--max-segments` 应用于每条新任务。任务结束后自然接手的排队批次回到一段,插队补充沿用当前预算,避免一条消息无意中追加 200 次调用。

`MessagesState.task_budget` 随 checkpoint 保存当前段号、授权截止段号、累计主模型调用和已报告 Token。只在 `llm_call` 返回更新时累计,重放历史和压缩都不重复计数。旧检查点没有授权时只允许人工续期。用户明确追加时从当前段号起再授权,例如第 3 段暂停后追加 3 段,下一段显示 4/6。累计数保留,无需改动 SQLite 表。

Worker 每段单独运行图,沿用同一会话锁与事件流,每段都能独立清理旧检查点并使用原来的递归上限。只有最新检查点恰好有一个预算中断时才考虑续跑。在队列锁内先处理停止、关闭服务、删除会话和待处理消息,再检查剩余额度。自动恢复使用内部值 `auto`,由 `limit_node` 再校验授权并一次性提交段号和计数归零,再进入原工具节点。审批仍在原节点等待,外部接口不接受 `auto`。

用户在预算暂停处选择继续或追加时,`take_queued_on_resume` 先处理仍在队列里的消息。含「优先处理」时整批并入当前任务,沿用预算、不取消挂起的工具。只有「稍后处理」时继续排队并标记为已确认,之后的段末不再因它们暂停;重新授权之后新发的消息照旧在段末暂停。踩过的坑:以前只要队列非空就不续跑,而队列要等任务自然结束才消费,追加 5 段实际只跑 1 段。

界面是否按长任务展示看 `task_budget.long_task`(一次授权过多段才置位),不看 `max_segments`:手动继续也会让段号递增,默认任务续一段后是 2/2。

`task_progress` 更新调用量,`segment_continue` 表示已进入下一段。只有确实暂停时才发 `budget_limit`,整条流最后只发一次 `done`。浏览器断开只丢弃事件,已授权的任务继续运行。详情与轮询读取同一检查点进度,服务启动时不会自行开启新执行线程。

## 人工审计(工具审批)

`bash` / `write` / `edit` / `delete` 会改动文件或执行任意命令,可以要求**先由用户批准才能执行**;只读工具
(`ls` / `read` / `grep` / `glob` / `web_search` / `web_fetch`)永远不审批,避免打扰。要审批的工具由
`settings.APPROVAL_TOOLS` 定义。

### 两条规则(工具名级 + 路径级)

闸门只有**一个** `interrupt()` 调用点(`agent/graph.py` 的 `tool_node`),「弹不弹」由
`agent/permissions.py: approval_request(name, args)` **一次判定完**并返回 `{rule: ...}`:

| 规则 | `rule` | 触发条件 | 看开关吗 |
|---|---|---|---|
| 工具名级 | `"tool"` | 开关打开 + 工具在 `APPROVAL_TOOLS` 里 | 看 |
| 路径级 | `"path"` | `write` / `edit` / `delete` 的 `path` 解析后落在**允许的根之外** | **不看**(它守的就是开关关着的时候) |

为什么只能有一个 interrupt 调用点:LangGraph 按调用顺序把 `Command(resume=...)` 的值配给
`interrupt()`,分两处写就会出现「判定变了 → resume 的值没人消费 → 用户的「拒绝」被悄悄丢弃」。
所以判定必须是纯函数(只看工具名、`path` 参数、会话开关、工作区),恢复时重算得到同一结果;
相应地有两条纪律:**有待审批时不许改工作区**(`/api/workspace` 会拒绝)、**不许关开关**
(`/api/approval-mode` 会拒绝)。

路径级的细节(`agent/permissions.py`):

- **允许的根**:工作区 + 系统临时目录(`/tmp`、`$TMPDIR`)+ 本应用的输出落盘目录
  `~/.graphcode/artifacts`,再加 `settings.PATH_GUARD_EXTRA_ROOTS`;
  - 为什么必须豁免临时目录:真实 4 个会话里 356 次越界有 **355 次是模型往 `/tmp` 写临时分析脚本**,
    不豁免就等于天天弹窗;豁免之后 4 个会话只会弹 1 次(`/opt/homebrew/...`);
- **比较前必须 `resolve()`**:否则 `../x` 和「工作区里指向外面的符号链接」都能绕过
  (`ws/link/new.txt`,link→外部目录);工作区自己也可能是符号链接,所以两侧都 resolve;
- **工具与审批用同一套解析**(`common/paths.py: target_path`):绝对路径直接用、相对路径拼工作区,
  `~` 先展开(踩过的坑:`Path(ws, "~/.zshrc").expanduser()` 不展开,文件被写进 `ws/~/` 目录);
- 只在**写**操作上做:读/搜索的越界在真实数据里几乎没有(豁免 /tmp 后 1 次),而它们要判定
  「搜索范围可能碰到规则子树」—— 实测 `glob(pattern="/etc/*")` 直接无视工作区列出 `/etc`,
  得为它单独做一套锚点/重叠判定,等真需要再说;
- **挡不住 `bash`**:`bash` 没有 `path` 参数,可以 `cat`/`rm` 任何文件。这条守卫的目标是
  「模型用 `write`/`edit`/`delete` 悄悄改工作区外的文件」,不构成沙箱;
- 整条守卫可以关:`settings.PATH_GUARD = False`(没有 UI,只在代码里改)。
- 弹窗里 `rule === "path"` 时顶部显示一行警告 + 外面的那个绝对路径
  (`target`),终端模式的 `describe_approval` 也打印它 —— 说不清为什么被拦,用户只能盲点。

### 开关

- 输入区工具条(输入框下方)的「人工审批」开关是**会话级**的,状态存在 `sessions.approval_required`;
- **默认关闭**(`storage.DEFAULT_APPROVAL = False`),新会话直接执行,不弹窗;
- 打开后**立即生效且本轮生效**:开关对象被正在运行的 worker 共享,翻转后下一个工具调用就走新策略;
- 持久化在 SQLite,重开会话 / 重启服务后保持;
- 有待审批的工具调用时不允许关闭(前端置灰、后端也会拒绝),先把那个调用批准或拒绝掉;
- 命令行模式不受该开关影响,始终逐个 `[y/N]` 询问。

### 闸门

- 判定为要批准时,`tool_node` 在执行前调用
  `interrupt({reason:"approval", tool_call_id, name, args, rule, target?})`,
  **未批准前工具不会执行**,也不产生任何副作用;
- 前端收到 `approval_request` 事件后弹出确认窗口(命令原文 / 写入内容 / old→new diff),
  点「允许执行」或「拒绝」;
  - 弹窗内容只由「工具名 + args」决定,所以有两个坑要防:`APPROVAL_TOOLS` 里有 5 个工具
    (`bash` / `write` / `edit` / `delete` / **`job_start`**),以前只写了前三个分支,`job_start`
    掉进 edit 的模板里 → 空路径 + 空 diff,一整个空白弹窗;
  - args 的键名也不一定对得上工具签名:实测本库 1244 次 `bash` 调用里有 **549 次(44%)**
    传的是 `command` 而不是 `cmd`(模型把工具描述里的 "shell command" 当成了键名)。
    现在按别名认(`command`→`cmd`、`file_path`→`path`…),认不出就在弹窗顶部明说
    「参数对不上工具要求:缺少 cmd(模型给的是 shell),批准后工具会直接报错」;
  - 未知工具(`job_start` 及以后新增的)一律把 args **原样列出来**(键一行、值一块),
    空值显示「（空）」——宁可难看,也不能让人对着空白弹窗点批准;
- `POST /api/approve`(`{"session_id","decision":"approve"|"reject","tool_call_id"}`)以
  `Command(resume=...)` 恢复图:批准则真正执行该工具;拒绝则回一条
  `error: tool call rejected by user (未通过人工审批)` 的 `ToolMessage`,让模型换个做法继续;
- 审批挂起点同样存在 SQLite 的 checkpoint 里:刷新页面、重启服务后仍能看到并处理待审批,
  `GET /api/sessions/{id}` 的 `pending_approval` 字段就是它;
- 一批里有多个审批工具时逐个询问;每次新的 `bash`/`write`/`edit`/`delete` 都会重新询问(审批结论不会被记住);
- 待审批时也可以直接发新消息(前端会确认),等于放弃这次审批,挂起的工具调用不会执行;
- **安全约束(踩过的坑)**:checkpoint 里已有待审批挂起时,恢复运行的这次一定要让**那一条**
  工具调用重新命中闸门(`common/runtime.py: set_forced_approval` 只认它的 `tool_call_id`),
  否则关掉开关后点「拒绝」会被悄悄丢弃(实测过:那样命令会被执行)。
  以前的做法是「有挂起就把审批开关整个强制打开」——**批完一次之后这条会话所有工具调用
  都要审批**,用户明明关着开关也逃不掉(bug:路径守卫拦一次,之后每次 bash/write 都弹窗);
  同理,待审批期间 `/api/workspace` 会拒绝切换工作区
  (路径级的判定依赖工作区,换了以后重新判定的结果会不一样);

## 持久化

单个 SQLite 文件,默认 `~/.graphcode/graphcode.db`(`GRAPHCODE_DB` 环境变量可指定别的路径)。
用户数据统一放在 `~/.graphcode/` 下,跟项目目录解耦:

```
~/.graphcode/
├─ config.json      # DeepSeek API Key(权限 600;见「配置」章节)
├─ graphcode.db     # LangGraph checkpoint + 会话列表 + 界面历史流水
├─ graphcode.db-wal # SQLite WAL 附属文件
└─ graphcode.db-shm
```

这样重新 clone 仓库、切换工作区、清理项目目录都不会丢会话历史;`git status` 里也不会
冒出数据文件。目录权限 700、库文件 600。

| 表 | 用途 |
|---|---|
| `checkpoints` / `writes` / `blobs` | `SqliteSaver` 管理,保存每步 Agent 状态与中断点 |
| `sessions` | 会话列表:`session_id / title / created_at / updated_at / status / approval_required / reasoning_effort / workspace / provider / code_mode` |
| `messages` | **界面历史流水**:`session_id / seq / key / kind / payload / created_at`,只追加不删除(见下节) |
| `session_usage` | **会话级用量累计**:`session_id / calls / input_tokens / cache_hit_tokens / output_tokens / updated_at`,一行一个会话,给界面的缓存命中率用(见「DeepSeek 前缀缓存」) |

- 标题自动取首条用户消息(截断到 60 字符)
- `status` 为 `idle`(空闲)、`running`(运行中)或 `stopped`(已暂停,存在可恢复的挂起 checkpoint;侧栏在会话卡片上用**小圆点**标出来:蓝色脉动 = 运行中,黄色 = 待恢复)
- `approval_required` 为会话级人工审批开关(0=关闭,1=开启;老库启动时自动 `ALTER TABLE` 补列,默认 0)
- `reasoning_effort` 为会话级思考强度(`none` / `low` / `high` / `max`,默认 `high`,同样自动补列)
- `workspace` 为会话级工作区(绝对路径,空串 = 默认工作区;同样自动补列)
- `provider` 为会话绑定的模型服务(provider 名;空串 = 还没绑,按全局默认那家解析;同样自动补列)
- 重启 uvicorn 后历史、会话列表、待恢复的中断点都还在

### 界面历史流水(为什么聊天记录不会越聊越短)

原来界面历史直接读 checkpoint 的 `messages`:但上下文压缩会把旧消息**换成摘要**
(`compact.py` 里用 `RemoveMessage(REMOVE_ALL_MESSAGES)` 整体替换),那些消息就真的没了 ——
聊久了往回翻会发现前面的对话不见了。所以界面历史单独记一份只追加的流水
(`storage/history.py` 的 `messages` 表):

| 列 | 说明 |
|---|---|
| `session_id` | 会话 id |
| `seq` | 会话内从 1 开始连续自增的序号,前端按它分页/增量拉取 |
| `key` | 去重键:用户消息按 id、AI 消息按消息 id(没有 id 才退回内容哈希)、工具结果按 `tool_call_id` |
| `kind` | `human` / `ai` / `tool` / `notice` / `images` |
| `payload` | JSON(进库前 zlib 压缩,存成 BLOB):`human` 是 `{text, images}`,`ai` 是 `{text, reasoning, tool_calls}`,`tool` 是 `{tool_call_id, name, result}`,`images` 是 `{id, images, skipped}` |

- 写入在 `api/worker.py`:用户消息一发出就记,AI 消息与工具结果在 `updates` 流里记
  (`llm_call` / `tool_node` / `limit_node` 的产物);`compact_node` 不碰流水;
- 恢复运行时同一个节点会被重放,重放出来的消息按 `key` 去重(`INSERT OR IGNORE`),
  所以界面历史里不会有重复条目;
- 每行都是一个小 JSON,不是 LangChain 消息对象,所以按页读很便宜(不必反序列化 checkpoint)。

### payload 的 zlib 压缩(为什么流水不会把库撑大)

checkpoint 有 `KEEP_CHECKPOINTS` + 上下文压缩封顶,是**有界**的;流水只追加,是**线性增长**的。
所以每条记录都尽量存小(`history.py` 的 `_compress` / `_decompress`,zlib level 6):

- **文本能压到约一半**:实测真实会话 payload 1.07MB → 0.52MB(48%);
  中文、代码、重复的工具输出这类内容压缩比高(单条 AI 消息 / 代码输出分别能压到 11% / 5%);
- **图片(data URL)只能压掉 base64 的膨胀**:base64 把二进制放大约 33%,zlib 能还回来一部分
  (实测一个 PNG 转成 data URL 后 55.4KB → 41.4KB),对已经压缩的 JPEG/PNG 本身无能为力 ——
  带图会话要省空间得另想办法(把图挪出 SQLite、按 hash 去重);
- 读的时候一律是 `zlib.decompress` 后 `json.loads`(payload 列只存 BLOB);
- 代价:读一页 80 条要解压几十 KB(实测 1MB 全量解压 3.9ms),可忽略;
- 压缩省下的空间在 SQLite 里先变成空闲页(文件不会立刻变小),空闲页超过 32MB 时
  启动的 `reclaim_space()` 会 `VACUUM` 还回去;不 VACUUM 的话这些页会被后续写入复用。

### 历史分页与增量

打开会话时只读**最新一页**,不是整个历史;`GET /api/sessions/{id}` 与 `/history` 都支持:

| 参数 | 说明 |
|---|---|
| `turns` | 按**提问**分页:一次取最近 N 个用户提问连同它们的全部内容(精简模式用,默认 `HISTORY_PAGE_TURNS=3`) |
| `limit` | 按**记录条数**分页(详细模式用,默认 `HISTORY_PAGE_MESSAGES=80`);`turns` 模式下它变成条数上限兜底(默认 `HISTORY_MAX_MESSAGES=500`) |
| `before_seq=N` | `seq < N` 里最新的一页(「↑ 加载更早的消息」按钮用它往前翻) |
| `from_seq=N` | `seq >= N` 到末尾的全部(流结束后对齐已加载窗口用) |

**为什么精简模式按提问分页**:精简模式的显示单位是一问一答,而一个提问平均上百条记录
(思考 / 工具调用循环,实测 3 个会话里中位 74~110 条、最多 396 条)。按 80 条记录分页时,
`你好呀`(1611 条 / 15 个提问)要翻 20 页,其中 **8 页一个提问都没多出来**——点了按钮界面
没有任何变化。改成按提问分页后:

| | 按记录条数(80) | 按提问(3) |
|---|---|---|
| `你好呀`(1611 条 / 15 提问) | 20 页(8 页无变化) | **5 页** |
| `看看当前项目`(1104 条 / 10 提问) | 13 页(7 页无变化) | **4 页** |
| `hi`(1239 条 / 15 提问) | 15 页(3 页无变化) | **5 页** |

两种分页翻到底后拿到的 turns 完全一致(实测 622 / 552 / 809 turns,seq 连续无重复)。

规则细节:

- 按提问分页:页首一定是某个提问的 `human` 记录(不会把提问从中间劈开);
  一个提问可能几百条记录,所以先用 `limit` 兜底 —— 超了就从最老的提问开始丢,但**至少保留
  一个完整提问**(否则那个提问的用户消息会不见);
- 按记录条数分页:不会把「带 tool_calls 的 AI 消息 + 它的全部工具结果」这组切开
  (页首若是工具结果,会往回把它的 AI 消息一起带上),否则前端会出现「有调用没结果」的卡片;
- 响应里带 `history: {total, first_seq, last_seq, earlier_turns}`:`first_seq > 1` 就说明窗口
  前面还有更早的消息,`earlier_turns` 是窗口前面还剩多少个提问(按钮文案用);
- 增量接口 `GET /api/sessions/{id}/status?after_seq=N` 只返回 `seq > N` 的新记录 + 会话状态
  (status / 上下文 / 摘要 / 压缩记录 / 待审批),不再每次重传整个历史;`tool_results` 是这批
  增量里找不到调用方的工具结果(调用在窗口里已有的卡片上,前端按 id 回填)。

前端(`ChatArea` / `useSessions` / `useAppShell`):

- 打开会话只挂载一页,往上翻一页是 `before_seq` 请求,滚动位置保持在原来的消息上
  (记录的是「离底部多远」,插入后挪回同一距离);
- 精简模式传 `turns=3`,详细模式传 `limit=80`(`useSessions` 里的 `pageQuery(compact)`);
- 「↑ 加载更早的消息」按钮只在 `first_seq > 1` 时显示,文案带剩余提问数
  (`↑ 加载更早的消息（还有 7 个提问）`);
- 打开的后台运行会话改为轮询 `/status`(1.5s,只拉增量),结束时再用 `from_seq=<窗口首条>`
  对齐一次;每 1.5 秒拉 11MB 全量历史的情况不会再出现。

### checkpoint 清理(为什么库不会涨到几 GB)

LangGraph 的 `SqliteSaver` 每走一步(superstep)就把**整份状态**(全部消息)写成一个新的
`checkpoints` 行。所以历史越长、步数越多,占用是平方级增长:一个 1600 条消息、跑了两千
多步的会话留了两千多份快照,光它自己就占了 3GB —— 而这些老快照永远不会被读(我们只用
「最新状态」和「最新挂起点」)。

`storage.prune_checkpoints(keep=KEEP_CHECKPOINTS=3)` 每个会话只保留最近 3 个
checkpoint(连同它们的 `writes` 记录),删掉的都是不会再被读的旧快照:

- 为什么是 3(以前是 10):我们只用「最新状态」和「最新挂起点」,两者都在最新的那几个里,
  再留一份回溯余量就够,10 份里那 7 份是白留。实测 4 个会话的 `~/.graphcode/graphcode.db`
  82.23MB 里 checkpoints 占 69MB(85%,每会话 10 份、单份最大 2.35MB);改成 3 并 prune 之后
  同一份库变成 **31.29MB**(checkpoints 69MB → 20.3MB),功能上没有任何依赖更早快照的地方;

- 每轮对话结束(`api/worker.py` 的 `agent_worker` 的 finally)对本会话做一次;
- 进程启动时对所有会话做一次,顺手 `VACUUM` 把腾出来的页还给文件系统
  (`storage.reclaim_space`,只在空闲页超过 32MB 时才做);
- 新建库会设 `auto_vacuum=INCREMENTAL`,以后删数据能直接回收空间。

效果:一次实测把 4.2GB 的库缩到 ~50MB(4.2GB → 删掉 3106 份旧快照 → `VACUUM` 0.2 秒)。
长会话仍在增长的部分是**当前状态本身**(消息越多每份快照越大),这部分由上下文压缩
(`config.auto_compact_ratio()` 的全局阈值)控制。

### 写 checkpoint 前剥掉思考内容(`reasoning_content`)

DeepSeek 的思考内容只给界面看,**从不发给模型**(实测 `_get_request_payload` 里没有它),
却跟着 `additional_kwargs` 一起存在每份快照里。实测 45 行 checkpoint 有 43 行带着它,
占消息内容的 26%(582KB 里 204KB、1.15MB 里 351KB)≈ 14MB 白占 × 10 份快照。

`storage/db.py` 的 `ReasoningFreeSqliteSaver` 在 `put()` 之前把 `messages` 通道里的
`reasoning_content` 剥掉(用 `model_copy` 而不是原地删:同一个对象还在图里跑,
worker 还要从它读出 reasoning 写进**界面历史流水**)。为什么放在 checkpointer 这一层:
消息产出时不能删(流水要它),真正落盘的那一刻才是合适的时机。

会话相关接口:

| 接口 | 说明 |
|---|---|
| `GET /api/sessions` | 会话列表,按最近活动时间倒序 |
| `GET /api/sessions/{id}` | 会话元数据 + **一页**对话历史(`turns` / `history`,支持 `limit` / `before_seq` / `from_seq`) + `context`(占用)/`summary`(摘要)/`compaction`(最近一次压缩)/`pending_approval`(待审批的工具调用)/`approval_required`(人工审批开关)/`reasoning_effort`(思考强度)/`provider`(会话绑定的模型服务;没绑过报全局默认那家) |
| `GET /api/sessions/{id}/history` | 历史分页(「加载更早的消息」),只查流水不读 checkpoint |
| `GET /api/sessions/{id}/status?after_seq=N` | 轻量轮询:会话状态 + `seq > N` 的新消息(增量),不重传整个历史 |
| `GET /api/sessions/{id}/images/{filename}` | 读取本会话收集到的图片,只认登记过的文件名 |
| `POST /api/approval-mode` | 切换会话的人工审批开关(`{"session_id","enabled"}`),立即生效(本轮也生效) |
| `POST /api/code-mode` | 切换会话的脚本模式(`{"session_id","enabled"}`),下一轮生效 |
| `POST /api/reasoning-effort` | 切换会话的思考强度(`{"session_id","effort"}`,取值 `none`/`low`/`high`/`max`),下一轮生效 |
| `POST /api/workspace` | 切换会话的工作区(`{"session_id","workspace"}`,空串 = 默认工作区),下一轮生效 |
| `POST /api/provider` | 切换**会话绑定**的模型服务(`{"session_id","provider"}`),下一轮生效;响应带回按新 provider 重算的 `context`(窗口变了)与 `model` |
| `GET /api/fs/dirs?path=` | 列出某目录下的子目录(给前端的「选择工作区」用),返回 `path` / `parent` / `dirs` |
| `DELETE /api/sessions/{id}` | 删除会话,同时清掉其 checkpoint 状态与界面历史流水(运行中会先取消并等待 worker 收尾,避免记录复活) |
| `POST /api/suggest` | 输入框的幽灵补全(`{"session_id","draft"}` → `{"suggestion"}`;失败/超时/太短一律返回空串);`provider` 可空(草稿会话还没建库,不带就按会话绑定的那家) |

## 工作区

默认工作区是 uvicorn 的启动目录(`settings.DEFAULT_CWD`),**每个会话可以有自己的工作区**。

### 界面

侧栏分三层:顶部(工作区 + 新会话 + 搜索)、中间可滚动的会话列表、底部配置入口。

```
┌ 工作区
│ nanocode           ▾     ← 两行:上面一行 10px 灰字说明,下面是加粗的目录名
├ ＋ 新会话          草稿   ← 实心主按钮;「草稿」= 有一条没发出去的新会话
└ [ 搜索会话标题      ]
───────────────────────
▾ nanocode        8  ＋    ← 分组:名字 + 会话数 + 在这个工作区新建
▌ 修复登录超时   10 分钟前  ← 一行一条;当前会话左侧 2px 竖线 + 白底
  ● 给接口加分页    10:55   ← 小圆点:蓝=运行中(脉动)、黄=待恢复
  待审批 排查内存   09:25   ← 悬停 / 键盘聚焦时 × 盖住时间
▾ client-a/frontend  8 ＋   ← 目录重名时带上一级目录名
```

- 点工作区那行打开选择器:最近用过的目录(标签)、逐级浏览、输入路径回车跳转、`↑` 上一级、
  或「用默认」。打开着某个会话时给两个动作:**在此新建会话** / **切换当前会话**。只有
  「切换当前会话」在运行中禁用(新开一个不影响正在跑的那轮);
- 会话列表**按工作区归拢**,分组按组内最近活动时间排序。**当前工作区不再置顶**:以前点开
  别组的会话,那一组立刻跳到最前,滚动位置却没动,刚点的那一项反而滚出视野;
- 分组的收起状态记在 localStorage;搜索时一律展开(命中项不能藏在收起的组里);
- 当前工作区即使还没有会话也会列出一个空分组,提示「这个工作区还没有会话」;
- 「＋ 新会话」沿用当前工作区;有没发出去的草稿时切回它,而不是再开一个空桶(以前打过的字
  就再也回不去了)。组头的「＋」指定那个工作区;
- 删除会话先 `confirm`:记录删了无法恢复,而 × 就在打开会话的按钮旁边;
- 选择器背后的接口是 `GET /api/fs/dirs?path=`,只看目录、隐藏 `.` 开头的和 `IGNORE_DIRS` 里的;
- 选定后 `POST /api/workspace` 保存(没有会话时先记在前端,随首条消息以 `workspace` 字段带给
  `/api/chat`),**下一轮生效**;
- 顶栏左侧按钮收起 / 展开侧栏(记住选择)。720px 以下改成盖在对话上的抽屉,默认收起:固定
  260px 的栏在 390px 手机上只给对话区留 130px。抽屉打开时主区域 `inert`,Esc 或点遮罩关闭,
  焦点还给开关;收着时别的会话有待审批,开关上显示提示点。

几个视觉上的取舍(`Sidebar.tsx` / `styles/sidebar.css`):

- **一行一条**:两行卡片在 900px 高的窗口只放得下 13 条,单行放得下 17 条;
- **打开和删除是两个并排的 `button`**:整行做成可点的 `div` 时键盘根本到不了;
- **状态用圆点不用文字**:列表是为了扫得快,「运行中 / 待恢复」做成小圆点(运行中的带脉动
  动画,`prefers-reduced-motion` 下不动);只有「待审批」用文字,它需要用户动手;
- **当前会话用左侧 2px 竖线**,不用整块描边 + 灰底:长列表里更好扫;
- **标题溢出时靠 `title` 悬停看全**:260px 放不下长标题,截断是必然的;
- **时间是渐进式的**(`utils/workspace.ts: formatTime`):刚刚 / N 分钟前 / 今天 HH:mm / 昨天 /
  MM-DD —— 原来统一显示 HH:mm,根本看不出哪个是刚聊过的;
- 会话列表的滚动条改成 6px 细条(`scrollbar-width: thin`),默认宽滚动条在窄栏里太占地方。

### 实现

- 存储:agent 用 ContextVar 保存"当前运行的工作区",worker 每次运行开始时按
  `session.workspace` 设置;`bash` 的 `cwd`、`read`/`write`/`edit`/`grep`/`glob` 的相对路径解析、
  系统提示词里的 `Working directory:` 都读它——所以模型"看到"的就是这个目录;
- 路径校验在 `common.runtime.resolve_workspace()`:展开 `~`、转成绝对路径(跟随符号链接),不存在
  或不是目录时直接报错,不会把会话改坏;
- `workspace` 存在 `sessions` 表,重开会话/重启服务后保持;`GET /api/sessions` 的每条会话都带
  `workspace`(侧栏据此分组),`GET /api/sessions/{id}` 与流式 `meta` 事件的 `cwd` 返回该会话
  实际使用的工作区;
- `grep`/`glob` 的结果路径仍相对工作区显示;模型若给了工作区之外的绝对路径,会原样显示(不再报错);
- 命令行模式始终用启动目录(`settings.DEFAULT_CWD`),不参与会话级设置。

## 文件诊断和修复循环

`lsp_check(paths)` 和自动检查共用 `agent/tools/diagnostics.py`。工具 schema 的按需加载不提供权限隔离。原生服务器由应用管理，默认启用。设置 `GRAPHCODE_LSP_ROOTS` 时对显式调用和自动检查同时限制，空值关闭。文件统一经 `target_path` 展开，再解析符号链接并校验归属。这个限制只约束请求的文件，语言服务器本身能读取项目依赖。

写入成功时，`tool_node` 将路径放在 `ToolMessage.artifact`。同一轮工具全部返回后，`lsp_node` 从末尾连续的工具回执提取变更，去重并按语言、最近配置目录分组。独立节点让写入先进入 checkpoint，诊断中途暂停只需重跑检查。结果按消息 id 追加到模型上下文中最近一次成功写入的回执，界面历史保留原始回执。这样既不伪造工具调用，也不把诊断当成系统指令。修复沿用原有模型预算、写工具和审批。提示词要求连续两次未改善时说明阻塞原因，实际硬上限仍由阶段预算控制。

`agent/lsp.py` 每组启动一个短生命周期 stdio 进程。ty 1.5.0 和原生 TypeScript 7.1.2 都支持主动拉取，省去旧 TS 服务端无版本推送的等待和乱序处理。实测原生 TS 要求响应配置监听注册，并且拒绝带 `params: null` 的 shutdown。最后重新核对磁盘内容，外部修改过的结果作废。服务器的 stderr 落到临时文件，异常退出时带上退出码和末尾 160 字符；以前只有一句看不出原因的 `IncompleteReadError`。

`ty` 只在项目根找 `.venv`，子进程环境又是白名单。单仓多包(子包有自己的 `pyproject.toml`、依赖装在根 `.venv`)和工作区外已激活的环境都实测误报 `import-not-found`，而提示词让模型修自己引入的错误，误报会让它改正确的代码。现在用哪个环境由「Python 环境选择」决定，以 `environment.python` 交给 ty。

工作区外的写入(最常见是 `/tmp` 临时脚本)不进自动检查，回执里不再追加「未检查: 超出工作区」。

### 让安装包自己提供语言服务器

`ty` 是正式依赖，按 Python 安装环境的 scripts 目录定位。微软的 [TypeScript 7](https://devblogs.microsoft.com/typescript/announcing-typescript-7-0/) 用 `tsc --lsp --stdio` 启动。直接调用对应平台的原生程序，不从工作区查找脚本，不依赖 Node.js。编译前端仍使用项目锁定的 TypeScript。

六个平台的原生包压缩后各约 10–12 MB。为避免只写 Python 的用户也下载它们，`agent/tsgo.py` 首次检查 TS 才下载匹配的一份。下载上限 16 MiB，超时 60 秒，与诊断分开计时。先核对固定的 npm SHA-512，再解包到临时目录，保留标准库、LICENSE 和 NOTICE。检查程序的 SHA-256 后原子发布，按版本和平台缓存，每批复用前再验程序；缓存损坏就重新下载，新包校验通过后才替换旧目录。升级需要同步更新版本和六组摘要。

隔离 wheel 安装实测，在 PATH 没有 node、tsc 和 ty 的环境下，两个会话并发首次检查只下载一次。禁止再次下载后，真实图和假模型仍可完成三种文件的修复循环。下载失败只影响 TS 诊断，不将失败当成零错误。

网络不通时以前每批 TS 改动都卡满 60 秒(实测 60.07 / 60.08 秒)。现在连接超时 10 秒，失败后 300 秒内直接报「未确认」(实测第二批 0.02 秒)；只记在进程内，修好网络后重启即可重试。用户按停止不算失败。下载期间推 `lsp_status` 事件，界面用横幅提示。

`settings.py` 里整批共用 12 秒预算，最多 12 份 512 KiB 文件，限制多个子项目冷启动和大文件占用。每文件优先展示前 8 条错误或警告。实测用假模型驱动真实图，一批写入 Python、TS 和 TSX 各一处赋值错误，第二轮逐项审批修复，复检中暂停再继续，三个文件均清零且修改时间未变。

## Python 环境选择(`graphcode/envs/`)

只选择已有环境，不创建也不安装。查看器、`lsp_check`、bash 和后台任务都从同一处取，免得编辑器说缺包、命令却能 import(或者反过来)。

默认顺序：项目 ty 配置的 `environment.python` → 从项目根向上到工作区根最近的 `.venv` / `.conda` → `environment.yml` 的 `name:` 对应的 conda 环境 → 启动终端里激活的环境 → PATH 上的 Python。状态栏手动选择按工作区存在 `~/.graphcode/environments.json`，优先于以上全部。

- 项目配置排第一：编辑器传给 ty 的解释器会盖掉 `ty.toml`(实测)，不单独处理就等于无视项目配置。
- 必须显式给 ty 一个解释器。实测只有传入路径不存在时它才回落到自己的安装环境，也就是 graphcode 的依赖，缺包会漏报。
- 全局解释器要问它的 `sys.prefix`。ty 只按路径推 `site-packages`，`~/.local/bin/python` 这种软链接和 macOS 的 `/usr/bin/python3` 占位程序都让它直接退出(实测)。项目 ty 配置指定的程序来自仓库内容，打开查看器时不执行。
- `uv run graphcode` 会带进应用自己的 `VIRTUAL_ENV` 和 PATH，子进程里一律摘掉。前三种自动来源和手动选择会在命令里激活(venv 和 conda 分别照 activate 的效果改变量，conda 的 `activate.d` 脚本不执行)；已激活和 PATH 两种本来就是进程环境，不改。
- 装包要让查看器重新解析：所选环境 `site-packages` 的 mtime 进了常驻服务器的指纹，变了就重启。以前只看项目根 `.venv`，装到 conda 环境里的包要重启服务才认得。

环境发现用微软的 [pet](https://github.com/microsoft/python-environment-tools)(VSCode Python 扩展同款，MIT)，能认 venv、uv、conda、pyenv、poetry、系统解释器等。它不在 PyPI，GitHub Release 也没有二进制，所以首次使用时从 Open VSX 下载 `ms-python.python` 扩展包，只取出 pet 和 LICENSE，缓存到 `~/.graphcode/pet/`。版本和六个平台的包、程序 SHA-256 写死在 `pet.py`。下载失败后 300 秒内不重试，仍能认出项目里的 `.venv` / `.conda` 和已激活的环境。实测本机首次发现(含下载) 24 秒，之后 0.07 秒；`pet find` 本身 100~130ms，单次解析约 0.05ms。pet 只看给它的目录本身，子项目的 `.venv` 要单独列给它。

## 代码查看器(网页端)

顶栏「代码」打开右侧停靠区，默认占视口一半。它用来读 Agent 改过的代码，也能顺手改。语义功能只做 Python。

### 编辑器、配色与字体

- 内核用 Monaco(VSCode 的编辑器)，整个 `components/code/` 懒加载：单独一个分包，未压缩约 4.4 MB(gzip 约 1.15 MB)，首页主包几乎没变。分包下载失败(比如服务重新构建过)只坏这一栏，`CodeDock` 的错误边界兜住，不会整页白屏。
- 语法高亮用 Shiki 的 TextMate 语法和 `github-light-default` 主题，跟界面同一套色板。正则引擎选 JavaScript 版，省掉 600 KB 的 oniguruma wasm。
- 上面再叠一层 ty 的语义着色，区分参数、类、装饰器、只读变量。字符串、数字、关键字仍交给语法高亮，它认得 f-string 插值和转义，语义 token 会把整串盖成一个颜色。本地图例加 `py_` 前缀：语法高亮按颜色反查出 `variable` 这类作用域名，同名规则会互相覆盖。
- 字体随包自带 0xProto 和 JetBrains Mono(都是 OFL 许可)。工具栏「字体」可改字体、字号、粗细,记在 localStorage;默认 0xProto 16 号加粗,对齐使用者在 VSCode 里的设置。行高按字号 1.5 倍(VSCode 在 macOS 上的默认)。打包而不是只写本机字体名：Safari 不让网页读用户自己装的字体。0xProto 没有粗斜体,由浏览器合成。Monaco 按实测字宽定位光标，字体晚到会让光标和选区错位，所以初始化和每次换字体都先 `document.fonts.load` 再 `remeasureFonts`。
- 中文语言包必须在所有 Monaco 模块之前 import，否则菜单还是英文。

### 常驻语言服务器(`viewer/pyls.py`)

写后诊断每批起一个短命 ty 就够。查看器要在悬停时毫秒级响应，所以每个工作区常驻一个，最多 `CODE_TY_SERVERS=2` 个，按最久没用淘汰，每个最多打开 `CODE_TY_DOCS=32` 个文档。环境变量与写后诊断共用白名单(`lsp.server_env`)，API Key 不传给子进程。实测 initialize 约 20 ms，跳转和悬停 <10 ms，首次语义着色约 120 ms。

常驻的代价是过期：ty 不自己监听磁盘，实测改了被引用文件后跳转仍给旧行号。现在每次查询前扫一遍 `.py` 和配置文件的 mtime(两次扫描至少隔 `CODE_SYNC_INTERVAL=1s`，连续悬停不重复扫)，发 `didChangeWatchedFiles`，并关掉变过的已打开文档，让服务器重新读盘。装卸依赖会改 `site-packages` 的 mtime，直接重启服务器。服务器退出或超时后换一个重试一次。

### 补全、签名提示与诊断

实测 ty 1.5.0：补全触发字符是 `.`、`"`、`'`，没有 `completionItem/resolve`(文档直接内联)，结果标 `isIncomplete`，自动导入项用 `additionalTextEdits` 插 import 行。一般 1–24 ms，首次自动导入约 170 ms、178 项 80 KB，大头是文档，所以裁到 `CODE_COMPLETION_MAX=300` 项、单项文档 `CODE_COMPLETION_DOC_CHARS=2000` 字符。裁过候选就标不完整，继续敲字时重新查。

候选旁的说明面板默认展开。Monaco 默认收起，`nn.` 下几乎全是类，只剩一列名字；独立版没有对应选项，只能写它读的存储键 `expandSuggestionDocs`。

Monaco 默认列表 430px、面板 330px，签名和文档里的示例代码被截断。现在列表 370px，面板 600px；右侧放不下 600 就缩到剩余宽度，连列表的宽度都放不下才交给 Monaco 翻到左侧。两个宽度都没有公开选项，`sizeSuggestWidget` 包装了补全部件的内部方法，升级 Monaco 后要看一眼；内部结构对不上时保持默认宽度。面板高度按内容量，所以要先按新宽度排版再量，否则底部留白。

ty 对类只给 `<class 'Linear'>`。选中某一项时(Monaco 的 `resolveCompletionItem`)，前端假装已经写下 `名字(`，再问一次签名提示和跳转定义，补上构造参数和定义文件，0–5 ms。自动导入项要连 import 一起补进这份临时内容，而且它们不带文档(签名提示对类也不给)，另从悬停取。问完调 `/api/code/release` 让服务器丢掉临时内容，免得别的文件查引用时看到它。重载函数的每条签名只有参数表，函数名由前端补。库的文档是 reStructuredText，`:class:` 这类行内标记在前端去掉。

诊断用拉取模式，约 1 ms。initialize 里声明 `diagnostic` 能力后 ty 才不主动推送。停止输入 400 ms 后查一次，只查能编辑的 Python 文件(依赖库的告警看了也没法处理)，返回时内容又变了就丢掉。

ty 停止读 stdin 时，大文件的 didOpen 或 didChange 能填满管道，线程卡在写入或刷新缓冲区，根本走不到等待响应的超时检查。每次写入由独立定时器看守，超过 `CODE_TY_TIMEOUT` 就直接终止子进程，让持锁的写线程退出并触发重启。

函数和方法补出来自动带括号(ty 的 `completions.completeFunctionParentheses`，走 LSP 片段)，光标停在括号里并弹出参数提示。ty 按上下文决定：装饰器、基类列表、`except`、类型注解和后面已有 `(` 时不补。

`ruff check` 单独走 `/api/code/lint`，按编辑器内容和项目配置检查，和 ty 分开标记(来源 `ruff`)。检查时传 `--no-fix --no-fix-only`，避免项目的自动修复配置吞掉告警。只有 ty 在同一位置报了同类错误，前端才隐藏重复的 F821 或语法错误。列号从码点换成 UTF-16，否则表情符号后的波浪线错位。F401、F841 画成淡色。文件有语法错误时 ruff 只报语法错误，所以其他告警要等代码能解析才出现。

快速修复：ruff 的修复用检查结果里带的编辑(`display` 级别的不给)，另加「忽略本行」。用 Python 分词器定位已有注释，把规则并入原来的 `noqa`，因为 Ruff 只认第一条指令。ty 的修复在后端按范围重新拉一次诊断再调 `codeAction`，不信任浏览器传回的诊断；只保留改当前文件的动作。自动导入会给多个候选且都标 `isPreferred`，不自动应用。

行内类型提示丢掉含 `Unknown` 的项(否则缺依赖时满屏噪音)，过长截到 `CODE_INLAY_LABEL_CHARS=60`。转到类型定义、全项目符号(`workspace/symbol`，`⌘P` 输入 `#`)只返回工作区自己的源码。符号搜索结果绑定工作区和查询词，防止防抖期间回车误选旧结果。`return`、`raise` 等之后回车退一级缩进，用 Monaco 的 `onEnterRules`。

Monaco 0.58 默认 `quickSuggestions.other = "offWhenInlineCompletions"`：有灰字时不弹候选列表，打开 AI 补全后类型补全像坏了一样，所以显式设回 `on`。

### 灰字补全(`viewer/fim.py` + `components/code/ghost.ts`)

用 DeepSeek 的 FIM 接口(`POST /beta/completions`，`deepseek-flash`，带 `suffix`，流式)。实测首字 0.2–0.4 s，整段 0.35–0.6 s。和联网搜索一样用 DeepSeek 模型服务那份 Key，开关存在 `config.json` 的 `completion.enabled`，默认关闭。聊天和搜索也会用到这份 Key，自动发送代码需要用户单独开启。

提示构造：

- 不带跨文件上下文时模型会编字段名(实测 `item.price_cents * item.quantity`)。把被 `import` 的同项目模块的类字段和函数签名按原样代码放在提示开头后就写对了；换成注释形式的实测会返回空。最多 `FIM_CONTEXT_FILES=6` 个、`FIM_CONTEXT_CHARS=4000` 字符。直接导入和再导出共享文件数预算，超过 256 KiB 的模块跳过，避免每次停顿都解析大文件。超过 16 个字符的字符串默认值换成 `...`。
- 光标前最多 `FIM_PREFIX_CHARS=12000` 字符。缓存按前缀匹配：同一提示命中约 94%，继续打字约 70%，窗口起点挪一行就归零。所以起点按 `FIM_PREFIX_STEP=3000` 整步移动。对裁掉的开头用正则找到候选导入，再用 AST 单独解析并重建导入语句，最多补回 `FIM_IMPORT_CHARS=1000` 字符，避免带出同行的赋值和注释。
- 价格(每百万 token，平时/高峰)：命中 $0.003/$0.006，未命中 $0.15/$0.3，输出 $0.6/$1.2；北京时间工作日 9–12、14–18 点为高峰。按 3K 提示、命中 70% 估算，非高峰 1000 次约 $0.17。

结果处理(都是实测遇到的)：

- 自动补全优先给两三行。流式分块可能断在半个词上，只按收到换行的完整行判断。用 Python AST 检查光标所在行和生成片段，第二行以顶层 `return` 或 `raise` 收尾即可断流，否则到 `FIM_AUTO_LINES=3` 个非空行后在完整语句处停下。遇到未闭合的调用或缺正文的分支允许多等几行。其他语言只在括号配平且有明确结束符时提前停。手动触发通过 `explicit` 跳过短段限制，仍按缩进、与下文重复的位置和 `FIM_MAX_LINES=12` 行硬上限截断。
- 逐行接受走 Monaco 的 `acceptNextLine`，剩余灰字继续保留。部分接受后若光标落在行首，Tab 优先接受剩余灰字，否则 Monaco 会因为灰字开头有缩进而只插入空格。光标移走就恢复默认行为。
- 光标后这一行还有代码时只补一行(`stop: ["\n"]`)。`print(|)` 会补出多余的右括号，按括号配对去掉。
- 在函数后面的空行上，模型常把上一行 `return ...` 原样再抄一遍，整段丢掉。

前端停顿 200 ms 才请求，继续打字或移走光标就 `abort`，后端发现浏览器断开后取消上游请求(实测 27 ms 关闭连接)。照着灰字打、按词接受、撤销时直接用缓存。出错(余额、限流)后静默 30 s。光标在单词中间时不自动请求。ty 仍在查候选时，自动补全最多额外等一个防抖周期，让列表优先显示，避免冷启动一直拖住灰字。

列表打开时由 Monaco 按前缀预览候选，不再为上下浏览的每个候选请求 AI。候选可能带自动导入或函数片段，只有实际插入后才知道完整上下文和光标位置。通过 `onWillInsertSuggestItem` 在插入后触发自动续写，覆盖鼠标点选不经过键盘命令的情况。Esc 先停止本轮续写再关列表，避免刚关掉就出现灰字。手动触发 AI 时取消正在加载的候选，防止迟到的列表盖住结果。升级 Monaco 时要回归验证这两个控制器的接口。

隐私：开启后光标前后代码和上述签名会发给 DeepSeek，界面和 README 写明了这一点。`.env`、密钥和证书类文件(`FIM_SECRET_NAMES`)既不能补全，也不会作为跨文件上下文；只补全工作区自己的源码。代码正文不进日志，只记耗时和字符数。

### 编辑与保存

补全要打字才用得上，所以工作区里的文本文件可以改，`⌘/Ctrl+S` 保存。依赖库、工作区外、非 UTF-8 的文件只读(按 UTF-8 存回去会损坏)。

- 保存带上编辑所基于的版本号(内容 SHA-256 前 16 位)。查看器和同进程 Agent 的 write、edit、delete 共用一把锁，edit 从读取到写回都持锁。外部进程不受这把锁约束，所以写完同目录临时文件后再核对一次磁盘内容，才做 `os.replace`，保留 BOM、换行符和权限位。磁盘版本对不上(多半是 Agent 改的)就不写，界面给「载入磁盘版本」和「用我的覆盖」两个选择；文件已删除时给「写回磁盘」。
- 有未保存修改时，语义查询把编辑器内容一起发过去。关掉标签页、载入磁盘版本、离开页面时调 `/api/code/release`，否则常驻服务器会一直按那份没保存的内容回答。
- 刷新只替换首尾之间有差异的那一段(`pushEditOperations`)，光标、滚动和撤销栈都保留；有未保存修改时只记冲突，绝不覆盖。
- 刷新按文档编号，新刷新、保存或载入磁盘版本都会让旧响应失效。内容、版本和可编辑性来自同一次读盘，载入后同步编辑器的只读选项。只有文件确实不存在时才返回 `missing`，否则保留缓冲区并提示读取错误。
- 关闭标签或退出工作区后回收闲置的干净模型。Monaco 的预览按 URI 找模型，定义和引用各保留最近一批目标(各最多 200 个位置)，已挂到编辑器的模型等脱离后再回收。
- Agent 运行中每 3 秒刷新当前文件，运行结束和窗口重新聚焦时刷新全部。
- 新建只创建空文件或目录，用排他创建(`open("xb")`)，绝不覆盖。路径 `resolve()` 后必须仍在工作区内，指向外面的符号链接(包括目标不存在的)一律拒绝。文件树不显示的名称(`node_modules`、`build` 等)也拒绝：建出来看不见，里面的源码还会因为被当成依赖而只读。输入名称和解析后的完整相对路径都要检查，否则通过父目录参数或目录链接仍能建进隐藏目录。和保存共用写锁。新模块由常驻服务器的磁盘扫描发现，建完顺带重查当前文件的诊断。
- 图片标签页不建 Monaco 模型，在编辑区上盖一层预览。类型按文件头认(PNG、JPEG、GIF、WebP)，写错后缀也能看；SVG 是文本，只能看后缀。图片要带 token 请求，所以先 fetch 再喂给 `<img>`。SVG 里能写脚本：`<img>` 里不会执行，但 `blob:` 地址继承本应用的源，右键「在新标签页打开」就会执行，所以 SVG 用 `data:` 地址(源是隔离的)，接口本身也带 `Content-Security-Policy: sandbox`。SVG 可以切到源码编辑，有未保存修改时预览编辑器里的内容。首次打开图片用文件接口的 `resolve_only` 获取规范路径，确保符号链接和目标共用标签、源码模式和草稿。下载期间的刷新合并为一次补查，否则每 3 秒刷新会反复取消还没下完的图片。
- 未保存的内容只在内存里：关面板不丢，刷新页面会丢，`beforeunload` 拦一下。打开的标签页也不跨刷新保存。

### 保存时格式化(`viewer/formatting.py`)

用 `ruff`，单个源文件约 5 ms，2 MB 约 82 ms，放在保存路径上感觉不到。

- 写盘前在编辑器里改，不在保存接口里改：返回时用户可能已经又敲了字，服务端直接写盘会覆盖。前端请求期间内容变过就丢掉结果，按当前内容保存。改动交给 Monaco 拆成最小编辑，光标和滚动留在原处，`⌘Z` 只撤掉格式化。
- 默认开关看项目：从文件往上找得到 `ruff` 配置才开，免得保存一次就把没用 `ruff` 的项目整个改写。配置无法解析或表类型异常时默认关闭，仍允许打开 Python 文件。手动拨过的按工作区记在 localStorage，拨回和配置一致时删掉记录。
- import 排序是单独一步 `ruff check --select I --fix-only`，`ruff format` 不排序。命令行的 `--select` 会盖掉项目的 `select` / `extend-select`(实测项目开了 `ALL` 加 `F401` 自动修复也不受影响)，所以不会删掉刚写下、还没用到的 import；完全重复的 import 行会合并。项目把 `I` 设为不可修复时不排序。
- 传 `--force-exclude`：经 stdin 传入的文件默认无视项目的排除列表。
- 默认用应用自带的 `ruff`，只有用户手动选择虚拟环境或 Conda 环境后，才优先使用该环境里的可执行文件。自动找到的 .venv、.conda 和 ty 配置都可能来自仓库，不能因为点了保存就运行其中的程序。子进程环境和语言服务器一样走白名单。
- 选区格式化时 Ruff 返回全文，先按当前模型统一换行符，再去掉相同的首尾。这样交给 Monaco 的编辑只覆盖实际变化，避免多选区时因全文范围重叠而连中间未选中的行一起格式化。只有整篇格式化才应用项目换行符。
- Monaco 右键菜单默认画在 Shadow DOM 里，拿不到主题的颜色变量，背景是透明的，要设 `useShadowDOM: false`。

### 接口与访问范围

| 接口 | 说明 |
|---|---|
| `GET /api/code/tree` / `files` | 列一层目录 / 快速打开用的全量清单(广度优先，最多 `CODE_LIST_MAX=20000`) |
| `GET /api/code/file` | 读文件；带 `known` 版本号且没变时不回传内容。超过 `CODE_FILE_BYTES=2MB` 或二进制拒绝 |
| `POST /api/code/file` | 保存，返回新版本号或 `conflict` |
| `POST /api/code/release` | 丢掉语言服务器里某个文件的编辑器内容 |
| `POST /api/code/create` | 在工作区里新建空文件或目录 |
| `POST /api/code/format` | 用 `ruff` 整理编辑器内容并返回，不写盘；只接受工作区里的 `.py` / `.pyi` |
| `POST /api/code/lint` | `ruff check` 编辑器内容，带位置和可用修复 |
| `GET /api/code/symbols` | 全项目符号搜索，最多 `CODE_SYMBOLS_MAX=200` |
| `POST /api/code/complete` | DeepSeek FIM 灰字补全；浏览器断开时取消上游请求 |
| `GET /api/code/image` | 预览用的图片原始字节；版本号没变回 204。最大 `CODE_IMAGE_BYTES=10MB` |
| `POST /api/code/python/{feature}` | 语义着色、大纲、定义、类型定义、引用、悬停、高亮、补全、签名提示、诊断、行内提示、快速修复 |

文件树和快速打开都跳过目录符号链接，避免展开指向祖先的链接时无限递归。路径先 `resolve()` 再判归属。工作区外只放行语言服务器跳转到过的文件(标准库、typeshed)，否则读接口等于任意文件读取。工作区由客户端指定，但能过 `SecurityMiddleware` 的人本来就能在对话里跑 `bash`，这里没有另设限制。语义功能受 `GRAPHCODE_LSP_ROOTS` 限制，和写后诊断一致。补全每敲一个字请求一次，成功的语义查询只记 DEBUG。

### 布局上踩过的坑

- `register.all` 只带按视口请求的语义着色，整篇版本的 provider 从不被调用，要另外 import `semanticTokens/browser/documentSemanticTokens`。
- 应用自己的 `.main` 类和 Monaco 补全行的 `.main` 撞名：`flex-direction: column` 让补全项的名字看不见，最大化时的 `.app.code-max .main` 还会把它整个藏掉。现在应用样式一律限定成 `.app > .main`、`.main > .header`、`svg.icon`。
- 打开查看器后对话栏变窄：视口 ≤1600px 隐藏顶栏占用条的进度槽，≤1450px 只留 logo；≤900px 查看器盖住整页。面板窄于 560px 时文件树浮在代码上。

## 网页终端(`graphcode/terminal/`)

查看器底部的终端，让改代码和跑代码在一处。和 Agent 的 bash 工具无关：它是用户自己的交互 shell，不经过审批，也不进会话历史。

### 生命周期

一个 WebSocket 一个 shell，连接断开就结束进程。不做「断线重连 + 回放」：那样页面关掉后 shell 还在后台跑，用户看不见也关不掉。代价是刷新页面会结束终端。前端把 xterm 和连接放在组件外(`terminals.ts`)，收起面板、关掉查看器、切换工作区都不断开。同时最多 `TERMINAL_MAX=8` 个。

创建进程和断开后的清理放在 AnyIO 的取消保护区里。连接断开时框架会取消请求，线程池里排队的关闭操作也可能被一起取消，导致进程和终端名额残留。测试把名额限制为 1 个并故意延迟回收，验证断开后能立刻重新连接。前台任务是否退出用文件锁释放判断，避免依赖 Linux 回收僵尸进程的时机。

关闭时和关掉系统终端窗口一样发 SIGHUP，`TERMINAL_STOP_TIMEOUT=1s` 后对 shell 和前台进程组补 SIGKILL。实测带着 `sleep 60` 按 Ctrl+C 停服务，0.3s 退出，无残留。踩过的坑：macOS 上 shell 已退出(或还没接管终端)时 `tcgetpgrp` 返回 0，而 `killpg(0, …)` 是发给自己这一组，第一版关一个已退出的终端会把服务进程一起杀掉。

### 伪终端

POSIX 用 `openpty`。控制终端由一个极小的中间解释器接管(`os.login_tty` 后 `execv`)，不用多线程进程里不安全的 `preexec_fn`。忽略的信号会穿过 exec 继承，要复位：Python 自己忽略 SIGPIPE(`yes | head` 会报 Broken pipe)，后台启动的服务忽略 SIGINT(终端里 Ctrl+C 失效)。Windows 用 ConPTY(`pywinpty`)，拿不到前台进程组，已有输入的终端不再接收新的「运行」命令，避免把命令送进上一个程序的 stdin；Windows 上还没有人工用过，靠类型检查和 CI 里的测试把关。

### 传输与反压

服务端发二进制帧(终端原始字节，拆开的 UTF-8 由 xterm 拼回)，控制消息走 JSON 文本帧。页面渲染完一段才回 `ack`，未确认超过 `TERMINAL_OUTPUT_HIGH=512KB` 就暂停读取，降到 128KB 再继续。程序写满终端缓冲后自然阻塞；不限的话 `yes` 会让浏览器内存暴涨，Ctrl+C 也要等积压渲染完才生效。

启动队列和伪终端写入队列都按字节限制在 `TERMINAL_INPUT_MAX` (4 MiB)，超限只拒绝新到的一帧，保留先前输入。ConPTY 的同步写放在单独的写线程里，正在写的字节也计入上限。写时不持队列锁，否则程序不读 stdin 时连 WebSocket 的确认帧和断开都处理不了。输入超限、运行文件消失等错误带 `recoverable`，页面提示后保留连接。

### Python 环境

macOS 和 Linux 不能只改环境变量：登录 shell 的启动脚本会重排 PATH(`path_helper`、conda init)。做法同 VSCode，shell 起来后执行一次激活命令(venv 用 `source .../activate`，conda 用 `conda activate`，没做过 conda init 时退回改 PATH)，然后清屏。「就绪」按有过输出且安静 0.3s 判断，最多等 5s(本机登录 zsh 约 1.1s)；在这之前用户敲的字和「运行」命令排队，终端应答(ESC 开头)直接放行，免得提示符主题干等光标查询。Windows 直接改环境变量。

「运行」直接用所选解释器的绝对路径，不指望 `python` 指向它；在 macOS 和 Linux 上还会检查前台进程组。但启动排队和命令刚写入时，前台可能仍是 shell，所以从接受请求起就标记忙碌。命令末尾追加 printf，让 shell 在程序返回后输出带随机串的 OSC 控制序列，收到才允许复用。回显中的转义文本不会触发它。中断导致标记没发出时，下一次运行会另开终端。

### 访问控制

浏览器不对 WebSocket 做同源限制，而原来的 `SecurityMiddleware` 只检查 HTTP。不补上的话任何网页都能连本机端口拿到 shell。现在握手走同样的 Host / Origin / token 检查，不通过回 403。浏览器给握手设不了请求头，token 放在子协议 `token.<base64url>` 里；不用查询参数，uvicorn 会把带查询串的 WebSocket 路径写进日志。`websockets` 列为直接依赖：uvicorn 自己不带任何 WebSocket 实现。

## 项目说明书(AGENTS.md)

工作区根目录放一个 `AGENTS.md`,内容会被注入 **system 提示词**(每轮都带),模型不用自己去翻:

```markdown
# 这个项目的几条约定

- 跑测试:`uv run pytest -q`
- 代码风格:单引号、行宽 100
- 目录:`graphcode/` 后端、`frontend/` 前端
```

- 两份文件:全局 `~/.graphcode/AGENTS.md`(所有工作区共用,写在前面)+ 工作区的
  `<workspace>/AGENTS.md`(更具体,写在后面);都有就都注入,每份带一行来源路径;
- 注入在 system 提示词的 `## Project instructions (AGENTS.md)` 段里,位置是**基础说明之后、
  压缩摘要之前**:说明书是稳定的一段,放在会变的摘要前面,前缀缓存才不会被白白改掉;
- **HTML 注释 `<!-- ... -->` 会被剥掉** —— 写给自己看的备注不该占模型的上下文;围栏代码块与
  行内代码里的 `<!--` 保留原样(那多半是文档在讲 HTML);
- 整段最多 `settings.AGENTS_MAX_CHARS`(8000 字符),超了截断并在末尾说明(别悄悄少半截);
- 每次重读全局和项目两份说明。Windows CI 实测快速等长改写可能保留相同时间戳,按时间和大小缓存会继续使用旧指令。文件不存在时**一个字都不加**
  (不然会白改前缀、让整个会话的缓存冷掉);
- 它属于缓存前缀的一部分(跟摘要段、`Working directory` 一样):改了内容 = 这个会话的
  DeepSeek 前缀缓存冷一次;
- 实现在 `common/instructions.py`,`build_system_prompt()` 调用 `load_instructions()` ——
  `llm_call`、分叉摘要(`compact.summarize`)、上下文估量(`usage.context_usage`)都走同一个
  函数,所以三处的提示词永远一致;
- 读不了(权限/当成目录)就当没有,不会让对话失败。

仓库根目录就有本项目自己的 `AGENTS.md`(开发命令、中文注释与「为什么」的要求、验证与
清理临时文件的硬规矩、提交格式),在本仓库里跑 graphcode 时它会自动注入。

## 技能(Agent Skills)

把一份 `SKILL.md` 放对位置,就是给模型装了个「按需加载的能力说明书」。格式照
[Agent Skills](https://agentskills.io) 标准:一个目录 + 一份 `SKILL.md`,YAML frontmatter 里的
`name` / `description` 必需,正文写「这件事怎么做」(步骤、踩过的坑、配套脚本)。

### 渐进披露:为什么提示词里只放名字和描述

system 提示词里只有 `- **name**: description` 加一行 SKILL.md 的绝对路径,**正文一个字都不放**;
模型觉得描述对得上,自己用 `read` 去读那份文件。一份 SKILL.md 动辄几千字,全塞进提示词
= 每轮都为没用上的 skill 付 token(还是按未命中的高价算);只列描述,装 50 个 skill 也只多
几 KB 提示词。配套脚本和参考文档不用另立机制:SKILL.md 里写相对路径,模型按它所在目录
拼出来再 `read`。

这一段在 system 提示词里的位置是 **AGENTS.md 之后、压缩摘要之前**(稳定段靠前),
跟说明书一个道理:顺序一变前缀就变,整个会话的 DeepSeek 前缀缓存全冷。

### 可选 tools 元数据与显式工具组激活

在标准 `name` / `description` 之外,graphcode 允许可选 `tools: [research, web, jobs, lsp, artifacts]`。
它是**声明**,不是让 SKILL.md 注册 Python 工具或绕过权限:`agent/tools/__init__.py`
只认这五组,未知组忽略,基础文件/shell 工具不因声明而减少。旧 skill 不写 tools,
`Skill.tools=()`,行为不变。

声明会显示在渐进披露的元数据里;显式 `/skill-name` 才通过 worker ContextVar 开启
该组,覆盖本次命令的连续工具循环,worker 收尾清空。普通匹配只 read 正文,不临时加
schema。web 仍受 `config.search_enabled()` 限制,jobs 仍走人工审批,研究子代理用
`active_tools_base()` 再套只读白名单,主会话的 jobs 激活不能漏进去。工具合并按名
保序去重,不能 set 打乱 schema 顺序让前缀缓存冷掉。

本项是**元数据与激活基础**,不宣称所有工具已延迟加载:实测当时 14 个工具 schema
约 10282 字符,skill 元数据提示约 6211 字符。后续正文驱动的工具延迟加载在独立改动
实现。验证(临时 skill + 假模型):旧格式、有效/未知声明、展示、斜杠激活、配置边界、
子代理隔离、run_stream 内层保持与外层清空均通过;ty/tsc 通过。

### 正文驱动的工具延迟加载

`agent/tool_selection.py` 只分析**当前用户消息**和显式 `/skill` 声明,不分析 skill 正文、
网页或工具结果。文件读写/shell 与轻量 `tool_search` 是基础工具;`research`、`web`、
`jobs`、`lsp`、`artifacts` 组按需加载。明确意图词可直接选组,模型也可先调用 `tool_search` 发现能力。

发现工具返回结构化 `{content, tool_groups}`,由 `tool_node` 写图状态;不能直接依赖
工具内部 ContextVar,因为 `StructuredTool.invoke` 会恢复它。新工具 schema **下一次
模型调用才生效**,当前响应不能调用尚未展示的工具。`llm_call` 合并 checkpoint 与当前
意图,`compact_node` 恢复同组,主模型/摘要/用量估算共用 `tools_for_groups()`;新用户
消息显式重置组,恢复与压缩沿用 checkpoint,防止历史无限累积。

实测默认 schema 约 **7119** 字符,全集(含 tool_search)约 **11018** 字符,默认少约
35%;代价是发现工具需要一次工具往返,故基础能力不走发现流程。web 仍受搜索开关/Key
控制,jobs 仍走审批,研究子代理仍只读白名单。

验证(真实图 + 假模型 + 临时 DB):默认基础 schema、意图加载、显式 skill、tool_search
→ tool_node → 下一轮 schema、工具循环稳定、新任务重置、压缩恢复、子代理隔离均通过;
`uv run ty check graphcode`、`npx tsc --noEmit`、前端 build 通过。

### 扫哪四个目录

| 来源 | 路径 | 优先级 |
|---|---|---|
| 用户级 · 跨客户端约定 | `~/.agents/skills/` | 最低 |
| 用户级 · graphcode 原生 | `~/.graphcode/skills/` | ↑ |
| 项目级 · 跨客户端约定 | `<工作区>/.agents/skills/` | ↑ |
| 项目级 · graphcode 原生 | `<工作区>/.graphcode/skills/` | 最高 |

同名 skill **后者覆盖前者**(项目级压用户级;同一级里原生目录压标准目录)。`.agents/skills/`
是 Agent Skills 规范的事实约定(规范只管 SKILL.md 里面长什么样,不管它放哪),认它 = 别的
客户端装的 skill 自动就能用;`.graphcode/skills/` 是本项目自己的位置,跟
`~/.graphcode/AGENTS.md` 一个路子。工作区恰好是 `~` 时两份来源会重合,按路径去重。

发现规则:每个**含 `SKILL.md` 的子目录**算一个 skill(没有 SKILL.md 的目录、`README.md`
这类散文件都不算);源目录自己直接放着 `SKILL.md` 时,整个源目录也算一个(名字取源目录名)。

### 容错(照规范的宽松建议)

- `name` 不合规范(不匹配目录名、超 64 字符、有大写或连续连字符)只告警,**仍然加载** ——
  别的客户端写的 skill 不一定守规范,不能因为名字难看就整个看不见;
- `description` 缺失或为空就**跳过**(打日志):描述是模型判断「什么时候该用」的唯一依据,
  没有它这个 skill 装了也永远触发不了;
- frontmatter 解析不了同样跳过。有一种常见的坏法要单独救:值里带「冒号 + 空格」
  (`description: Use this skill when: the user asks about PDFs`)会被 YAML 当成嵌套映射,
  解析失败时给含冒号的值补上引号再试一次(只救顶层单行的 `key: value`,别的坏法照样跳过);
- description 超 1024 字符 → 截断到 1024(超出的那截模型看不到,日志里说明);SKILL.md
  超 1MB → 跳过;
- 目录不存在、没权限读:当没有 skill,不影响对话。

### 缓存

解析结果按 `(路径, mtime_ns, size)` 缓存:改完
SKILL.md 立刻生效、不用重启;输出按 name 排序保持稳定(顺序一变就是白改前缀)。
**一个 skill 都没有时一个字都不加** —— 空标题也是提示词变化,会让缓存冷掉。

实现在 `common/skills.py`,`llm.py: build_system_prompt()` 调 `skills_prompt()`;`llm_call`、
分叉摘要(`compact.summarize`)、用量估算(`usage.context_usage`)三处走同一个函数,提示词
永远一致。技能本身的正文**不进提示词**,所以压缩上下文时不需要为它做任何特殊处理。

### 斜杠命令:输入框里 `/` 选技能

渐进披露是「模型自己判断要不要用」的省法;可用户已经知道要用哪个 skill 时,再让模型花一次
`read` 调用就是白花。所以**输入框里打 `/` 弹出技能菜单**,选中哪条就把输入框变成
`/技能名 `,后面接着写要问的话(或什么都不写)。发送时后端把那份 SKILL.md 的正文**展开进
这一条消息**。

- 前端:`utils/slashCommands.ts`(纯函数:识别 / 匹配 / 排序)+ `hooks/useSlashCommands.ts`
  (拉列表、缓存、键盘)+ `components/SlashMenu.tsx`(菜单)。列表来自
  `GET /api/skills?workspace=`,只读目录、不碰会话锁 —— 输入框每敲一个字都可能来问一次,
  不能挡在正在跑的那一轮后面;
- **匹配在前端**,因为菜单必须每敲一个字立刻变(一次往返会让候选先错一下再跳);skill 列表
  很小(十几条几 KB),一次拉回来本地筛。列表按工作区缓存在模块级 Map 里(切来切去不用再等),
  菜单每次弹出来时后台刷新一次(刚装好的 skill 不用刷新页面);
- **触发规则**:`/` 必须在消息开头,且整段还没有空白(`/web-research 帮我…` 已经在写正文了,
  不该再弹菜单);`看下 /usr/bin`、`/usr/bin/python` 里的斜杠不算命令;
- **排序**:名字完全相同 < 名字前缀 < 名字某个连字符分段的前缀(`/research` 命中
  `web-research`)< 名字包含 < 名字按顺序出现(`wrs`,子序列兜底)< **描述里包含**(按
  「它是干嘛的」找:`/翻译` 翻出描述里写了翻译的 skill)。同分按名字排,顺序稳定,回车选到的
  永远是同一个;比较时不看大小写、`_` 当 `-`(敲 `/web_research` 也该命中 `web-research`);
- **键盘**:↑↓(循环)/ Enter / Tab 选中 · Esc 关掉这次(同一个输入串不再自动弹)。没有候选时
  菜单提示「没有匹配的技能」但**回车照常发送** —— `/usr/bin/python 报错` 是条普通消息,
  不能被菜单吞掉。鼠标走 `onMouseDown` + `preventDefault`:点菜单时 textarea 不能失焦;
- **菜单布局**(踩过的两个坑):滚动区只包候选(`.slash-list`),底部那行按键提示放在滚动区
  外面 —— 原先提示在滚动区里,14 个 skill 只露 6 条时它就滚没了,等于没有;候选高度固定、
  滚动区 `max-height` 按**整条 + 条目间距**算(6 条 = 46×6+2×5 = 286px),少算间距就会把
  第 6 条切掉 10px,看着像布局坏了;键盘把高亮移到可见区外时 `scrollIntoView({block:
  "nearest"})` 把它滚进来,否则选了哪条根本看不见。候选上限从 8 放宽到 50:菜单能滚了,
  截断就只剩「偷偷藏掉 skill」这一种后果(本机 14 个 skill 时后 6 个不敲字就选不到);
- **后端展开**(`common/skills.py: expand_command`):只对**名字精确等于某个已加载 skill**
  的消息生效,不认识的 `/xxx` 原样放行。展开成
  `<skill name="…" path="…">\n{正文}\n</skill>\n\n{用户剩下的话}`(正文 = SKILL.md 去掉
  frontmatter,超 `settings.SKILL_BODY_MAX_CHARS`(30K 字符)截断并提示去 read 原文件)。
  system 提示词里也加了一句「看到 `<skill>` 块就不用再去读那个文件」;
- **界面流水里记的仍是用户打的那行字**,给模型的是展开后的内容 —— 两者共用同一个消息 id
  (流水按 id 去重),否则历史回放一屏都是技能正文。消息开头的 `/name` 如果对得上当前工作区
  的某个 skill,前端把它渲染成蓝色芯片(`.skill-chip`),一眼看出这条消息激活了谁;
- **会话标题**取「用户真正说的话」(`strip_command`):`/web-research 帮我调研 …` 的标题是
  「帮我调研 …」,只有命令没有正文时用 skill 名。`routes_chat.touch_session` 与
  `worker.start_title_task` 必须用同一份文本,否则「标题还是截断版吗」的判断永远不成立;
- **幽灵补全**在打斜杠命令时不请求(`useSuggestions` 里显式跳过):那会儿输入框弹的是技能
  菜单,再叠一层灰字补全既没用又乱。

**刻意没做的**:按 skill 动态增删工具 schema(`include_tools` 那套)。现在的 14 个工具常驻
也没多大 schema 开销,而动态工具集要把静态的 `bind_tools(tools)` 拆开 —— 等真有一个 skill
需要它再算。

## 输入框 `@` 引用文件

用户已经点名了文件,让模型再花一次 `read` 往返是白费。消息里的 `@路径` 在发给模型前读出
内容,作为 `<attached_files>` 附在这条消息后面(`common/mentions.py`)。

- **和斜杠命令同一个结构**:界面流水记原话,给模型的是带附件的内容,两者同一个消息 id。
  排队/插队消息走另一条路(`worker.enqueue_queued`),那里同样补附件,读的是交接那一刻的
  文件,也就是上一轮改完之后的内容。CLI 不处理 `@`;
- **只认存在的普通文件和目录**,所以邮箱、`@dataclass`、`@types/node` 原样放行。`@` 前面是
  ASCII 字母数字时不算引用;中文后面直接跟 `@`、路径后面紧跟中文(「看@a.py然后…」)都要认,
  裸路径在下一个 `@` 前结束,路径里含 `@` 时用引号。先试整段,再从最后一段的中文字符处往短了试,
  但不能退到上一级目录,否则文件名打错可能附上整个目录清单。FIFO 和设备文件不收,读起来会卡住整轮;
- 相对路径在交接时解析符号链接并检查归属,不能借工作区里的链接读取外部文件。候选清单也过滤
  越界链接,发送时仍须重查,因为排队期间链接可能变了。工作区里以 `~` 开头的名称插入时加 `./`,
  避免和手打的主目录路径混淆。是否展开 `~` 必须看原文,Path 会先去掉 `./`;
- 只从用户打的字里找引用:技能正文里提到的 `@README.md` 不算;
- **限额**:实测本仓库 169 个源文件与文档,字符数中位 5K、p95 21K,只有 4 个超过 30K。
  单文件 30K(超出的截在整行上,并写明 `read` 的起始行),一条消息合计 60K、最多 10 个路径,
  目录按完整条目截断并标明省略数量。标签、分隔符和提示也占总额度,超出的路径只列名字,
  剩余空间不够时只报数量。二进制文件和图片只说明没附内容;
- **附件内容不进日志**,也不参与工具组选择(`select_tool_groups` 看的还是原话,免得文件里
  出现「搜索」之类的词就多加载一组工具);
- **菜单**:清单用查看器的 `GET /api/code/files?mentions=true`(同一套忽略目录和上限),目录由文件路径
  推出来。匹配和 ⌘P 共用 `utils/fileMatch.ts`。和斜杠菜单不同,`@` 可以出现在任意位置,
  所以按光标处的记号判断;运行中也弹,因为排队消息同样生效。Esc 之后接着往下打不再弹,
  删短或整段改写算新的引用;
- 历史气泡只高亮**工作区里确实有的**路径,匹配规则和后端一致。清单里没有的(绝对路径、
  被忽略目录里的文件)不高亮,但后端照样附带;删掉的文件翻历史时也不再高亮。

## 图片输入与思考强度

`deepseek-flash` 支持**图片输入**和**思考模式**(可调思考强度),两者都已接入。

### 图片输入

- 前端输入区点 📎 选图、直接 **Ctrl/Cmd+V 粘贴**、或把图片**拖进输入区**;最多 6 张;
- 图片在前端先转成 data URL,超过 1.5MB 的会用 canvas 压到最长边 1600px 再以 JPEG 重编码,
  免得把几十 MB 的原图塞进请求体和 checkpoint;
- `POST /api/chat` 的 `images` 字段是 data URL 列表(JPEG/PNG/GIF/WebP),后端以 OpenAI 兼容的
  `{"type":"image_url","image_url":{"url":...}}` content-block 挂进 `HumanMessage`;
- 只发图片不打字也可以(`message` 可以为空串);
- 图片和文本一起存在 checkpoint 里,历史回放(`GET /api/sessions/{id}`)会还原成
  `{"kind":"image","url":...}`;压缩历史时图片不会进摘要文本,只留一个 `[N 张图片]` 占位;
- 上下文占用按每张图一个粗略常数估算,真正的值由模型返回的 usage 给出(那才是锚点)。

### 思考强度

- 取值与 DeepSeek 的 `reasoning_effort` 一一对应:`none`(关闭思考)/ `low` / `high` / `max`,
  默认 `high`(与 DeepSeek 的默认一致);
- 输入区工具条的「思考」下拉是**会话级**的,存在 `sessions.reasoning_effort`,重启后保持,**下一轮生效**;
- 实现:`agent` 用 ContextVar 存本次运行的强度,`llm_call` 通过 `model_for_effort()` 取模型——
  默认强度直接用 `model_with_tools`(不传参数与传 `high` 等价),其他强度临时
  `bind(reasoning_effort=...)`;
- 思考模式下模型的思维链通过 `reasoning` 事件流式推给前端,展示成可折叠的「思考过程」块;
  历史里的思维链存在 `AIMessage.additional_kwargs.reasoning_content`,
  `GET /api/sessions/{id}` 会还原成 `{"kind":"reasoning","text":...}`;
- 思考模式不支持 `temperature` 等采样参数(DeepSeek 侧会忽略,不会报错)。

## AI 辅助(自动命名标题 + 输入框幽灵补全)

两个都用**非思考的小模型调用**(`agent/llm.py: aux_model`)—— 不绑 tools、关思考、独立
`max_tokens` + `timeout`。为什么另起一个函数而不是复用主模型的三样差异:

- **不绑 tools**:工具 schema 占 1668 token,标题和补全这种几十字的活儿用不上;
- **关思考**(`settings.AUX_REASONING_EFFORT = "none"`):实测同一句「17*23=?」,思考开着
  `prompt_tokens=43 / completion_tokens=20`(其中 `reasoning_tokens=18`),关掉后是 `17 / 1`
  —— 连请求都变短了(思考模式会额外塞一段格式要求)。顺便确认了输入区那个「思考:关」
  选项是真的有效(`reasoning_effort="none"` 与文档里的 `{"thinking":{"type":"disabled"}}`
  实测等价,都是 `reasoning_tokens=0`);
- **独立上限**:补全绝不能长篇,也不能拖住输入框。

**用哪个模型**:跟主对话同一个(`chat_model()` 按当前 provider + 模型构造),所以配置里
切到本地模型(比如 `export`)后,起标题和补全也打本地服务,不再固定是 deepseek-flash。
关思考这两家都验过:实测同一句「17*23=?」,不绑 effort 时本地 Qwen4-35B-A3B-UD-Q4_K_XL
`reasoning_tokens=3`,绑 `none` 后 0(正文一样是 `391`);DeepSeek 绑 `none` 后
`reasoning_tokens=0`、正文正常返回。**这两样不吃会话的思考强度**(输入区那个下拉只管
主对话与摘要),也不绑 tools —— 与 `model_for_effort` 是两条独立的路。

两者都**不计入 `session_usage`** 的缓存命中率统计:它们的前缀和主请求完全不同(没绑 tools、
system 也不一样),记进去只会把界面上那个 99% 拉下来,那不是缓存失效。

配置面板(侧栏底部 ⚙)里各有一个开关,存在 localStorage,默认都开。

### 自动命名会话标题

建会话时 `touch_session` 就把标题设成首条用户消息的截断版(`derive_title`,`TITLE_MAX=60`),
列表里立刻有字;第一轮跑起来后再用模型压成短标题(`AUTO_TITLE_MAX_CHARS=20`)替换:

- **触发在 `api/worker.py: start_title_task`**:只在 `title == derive_title(user_message)` 时做
  —— 用户手动改过名、已经命名过、或者这根本不是首轮(`/api/resume` 的 `user_message=None`)
  都不动;
- **另起线程,和本轮生成并行**:命名要发一次模型请求(实测 0.4~0.9s),同步做会给首屏回答
  凭空加近一秒;并行跑的话答案还没吐完标题就已经回来了。收尾
  `join(timeout=AUTO_TITLE_JOIN_TIMEOUT=2.0)`,超时就先发 `done`(标题下次刷新列表时出现);
- 标题写好立刻广播 `{"type":"title","session_id","title"}`,前端 `useChatRun` 收到就直接改
  `store.sessions` 里的那一行(不用等列表刷新);
- `storage.set_title` **不动 `updated_at`**:那列是侧栏的排序键,改它会让列表在回答还没结束
  时就跳一下;
- 模型输出要洗(`naming.clean_title`):只取第一行、去引号、去「标题:/Title:」前缀、压空白、
  超长截断 + `…`;命名失败/超时一律静默(保留截断标题,不弹 banner);
- 开关:前端配置面板的勾选框 → `POST /api/chat` 的 `auto_title` → `Session.auto_title`
  (不落库,每次请求都带)。

### 输入框幽灵补全

打字停顿后,把最近几轮对话 + 已经打的草稿发给模型,让它续写接下来该说的话,以灰字紧接在
输入框内容后面(Tab / 光标在末尾按 `→` 接受,Esc 忽略)。

**提示词的形状是刻意排的**(`agent/suggest.py`):**稳定前缀在前、每次变化的草稿在最后**

```
[SystemMessage: 固定指令 + 最近几轮对话]   ← 同一轮里每次都一样(命中前缀缓存,0.02 元/M)
[HumanMessage: 用户已经打的字 + 「接着写」]  ← 每次都不一样(未命中价,1 元/M)
```

DeepSeek 的缓存按前缀匹配(见「DeepSeek 前缀缓存」),这样连打几个停顿只付「草稿那一小段」
的未命中价:离线拿真实会话估过,上下文 ≈415 tokens、草稿 ≈10 tokens,命中后每次约 0.00013 元,
最坏全未命中约 0.00055 元。上下文只送 human/ai 的**正文**(工具结果对「下一句想说什么」毫无
帮助,而一个 grep 的结果就几千 token),用 `history.page(turns=SUGGEST_CONTEXT_TURNS=3)` 取
最近 3 个提问,每条截 `SUGGEST_CONTEXT_CHARS=800`。

- **`POST /api/suggest`**(`api/routes_aux.py`)刻意不拿 `session.lock`、不写任何东西:
  这只是打字停顿时的一个建议,不能挡住正在跑的那一轮;失败/超时/草稿太短
  (`SUGGEST_MIN_DRAFT=3`)/会话不存在一律返回空串,不报错;
- 模型输出要洗(`suggest.clean_suggestion`):只取第一行、去引号、**剥掉模型复述的草稿前缀**、
  截到 `SUGGEST_MAX_CHARS=60`(再长就是开始编答案了);
- **前端(`hooks/useSuggestions.ts`)**:防抖 `SUGGEST_DEBOUNCE_MS=600`(一直打字时一个请求都
  不发);切会话 / 发送 / 开始生成 / 草稿变了都立刻作废(响应回来时校验 `slice.input === draft`,
  对不上就丢);`store.slice()` 钉住发起时的会话,响应写回它自己的桶(同屏多路流);
  Esc 关掉的草稿记进 `dismissedRef`,同一个草稿不再问(接受之后也一样,等用户继续打字再问);
  输入法组合中(`compositionstart/end`)跳过,免得拿拼音去问模型;
- **显示(`components/Composer.tsx`)**:textarea 没法只给后半截上灰色,所以叠一个「镜像层」
  `.composer-ghost` —— 已输入的文本透明(还是由 textarea 自己显示)、补全那段是灰字,字体 /
  行高 / 内边距和 textarea 完全一致。踩过的坑:textarea 默认是 `inline-block`,底部有约 5px
  的基线空隙,镜像层就比它高 5px(实测 26px vs 31px)—— 给它 `display: block` 之后两个盒子
  四个边完全重合;文本超过 `MAX_TEXTAREA_HEIGHT` 后 textarea 内部滚动,镜像层要跟着同步
  `scrollTop`;
- 开关:配置面板的勾选框,关掉后前端根本不请求 `/api/suggest`。

## 上下文管理

### 显示

顶栏右侧的占用条显示当前上下文用量(百分比 + tokens / 窗口),悬停可看到明细,竖线是自动压缩阈值。数值来自 `agent.usage.context_usage(messages, summary, compaction)`:

- **以模型返回的 `usage` 为锚点(准)**:最近一次 `llm_call` 的 `usage_metadata.input_tokens` 就是当时的完整提示词大小(system + 工具 schema + 摘要 + 历史),加上它自己的输出,再补上之后新增消息(工具结果等)的估算。
- **没有锚点时(估算)**:刚压缩完、或历史来自旧版本时,按字符类别加权估算。实测 `deepseek-flash` 每 1k 字符约:中文 523 / 英文 156 / 代码 253 / JSON 344 / 数字 454 tokens,估算按偏保守(偏高)的权重取,宁可早压缩也不贴着上限。
- 同样的明细也会随流式 `context` 事件推给前端,所以运行中占用条实时更新。
- 占用条旁边的**缓存灯**是 DeepSeek 前缀缓存的命中率(见下文「DeepSeek 前缀缓存」)。

### 顶栏与输入区工具条(谁是状态,谁是操作)

顶栏只放「看一眼就知道状态」的东西:`graphcode` 品牌、缺 Key 警告、上下文占用条 + 缓存灯、
「服务」、界面模式(`精简 / 详细`)。**会话级设置搬到输入区工具条**了(同一行的「长任务」是例外,只对本次发送有效。工具条在输入框下方,
`frontend/src/components/SessionTools.tsx`):人工审批开关、**模型服务下拉**(这条会话用
哪家,见「会话绑定的模型服务」)、思考强度下拉、「摘要」、「压缩上下文」。

「缺 Key 警告」看的是**这条会话要用的那家**(`App.tsx` 里按 `store.provider || 全局默认`
找到那家的 `ProviderView`,再看它的 `api_key_set`),title 里写明是哪家 —— 以前看全局默认
那家,会话绑到别家时提示是错的。侧栏底部「配置」入口的圆点同理(交给 `ConfigToggle`
的 `provider` prop)。

为什么搬:这些控件原来都在顶栏右侧,窄窗口下整行放不下,`.header-title` 会被压成 0 宽而里面的
品牌 logo 溢出、**压在按钮上**。搬走之后顶栏常驻只有 5 项,900px 宽也不重叠(`.header-title`
另外加了 `overflow: hidden` 兜底)。摘要面板跟着挂在输入区,所以它向上弹(`.summary-panel.up`)。

### 自动压缩

图里新增 `compact_node`,在两个入口被路由到:

- `START → route_entry`:手动请求或用量已达阈值时先压缩,再进 `llm_call`;
- `tool_node → after_tool_node`:每批工具执行完也检查一次,因为一次 `bash`/`read` 的输出就可能顶掉几万 token。

阈值由 `config.context_window()`(当前模型的上下文窗口:选模型时从 `/v1/models` 带回来的
值,兜底 DeepSeek 1M / 本地 128K,见「模型列表与上下文窗口」)与 `config.auto_compact_ratio()`
决定。比例在「配置 → 辅助功能」全局设置,可选 **40% / 50% / 60% / 70% / 80% / 90%**,
未配置时保持 40%。默认 40% 下,DeepSeek 约 400K、本地 Qwen4-35B 约 51K、export 约 13K
时触发。压缩后继续本轮对话,不需要用户干预。

比例以整数百分比 `auto_compact_percent` 存在 `config.json` 顶层,由 `POST
/api/config/auto-compact` 修改;它不是 provider 字段,也不进 sessions 表,因此换模型只改变
窗口,不会把比例重置,所有会话共用同一档。后端只接受上述 6 个整十档位(脏配置回落 40%),
不能绕过界面存 45%。`needs_compaction` 与 `context_usage` 都现读配置,不用模块导入时复制
常量,所以修改后下一次压缩判断与下一次界面快照就生效,无需重启或新开 session;正在生成
摘要的那次不会回头改阈值。顶栏竖线同用这份配置,不会出现界面标 70%、实际仍按 40% 压缩。

### 主动压缩

- 网页端输入区工具条的「压缩上下文」按钮(可填「压缩重点」,例如「只保留和登录相关的改动」);
- `POST /api/compact`(`{"session_id","focus"}`),流式返回 `compacting` / `compaction` / `context` 事件;
- 命令行 `/compact [重点提示]`。

有未完成的挂起任务时拒绝压缩(先恢复或停止,避免与中断点交错)。

### 压缩怎么做

`compact_node`(`graphcode/agent/compact.py`):

1. 把消息按「不可拆分单元」分组:带 `tool_calls` 的 `AIMessage` 与其全部 `ToolMessage` 必须在一起,切分只发生在组边界,否则会造出「有 tool_call 没有结果」的非法历史;
2. 从后往前保留最近的若干组,直到同时满足 `KEEP_RECENT_MESSAGES`(10 条)和 `KEEP_RECENT_TOKENS`(40K)两个下限——都满足才算够,所以保留段取两者中较长的那段;并尽量让保留段从一条用户消息开始(不把某一轮劈开),但为此多留的 token 超过 `KEEP_RECENT_TURN_EXTRA_TOKENS`(20K) 就放弃对齐、从组边界切(长 agent loop 的一个用户回合可能有十几万 token,一路往前找用户消息会让保留段失控);手动压缩保留更少(`KEEP_RECENT_MANUAL_MESSAGES=4`)且不看 token 下限;
3. 其余旧消息交给模型按固定 5 段结构生成摘要(会话意图 / 决策与发现 / 文件与产物 / 当前状态 / 下一步),摘要写入 `state.summary`;
4. 状态里用 `RemoveMessage(REMOVE_ALL_MESSAGES)` + 保留段整体替换历史(所以 `messages` 的 reducer 从 `operator.add` 换成了支持删除的 `add_messages`);
5. `llm_call` 把摘要拼进 system prompt 的 `## Summary of earlier conversation` 段,模型据此继续工作。

多次压缩是增量的:已有摘要会一起送给模型,要求在**保留原有全部仍然相关信息**的前提下补充新内容(否则第二次压缩会把第一次的结论浓缩掉)。

其他细节:

- 摘要调用是独立的模型调用(`agent.llm.summary_model`,`max_tokens=settings.SUMMARY_MAX_TOKENS=12000`),不走 `llm_call`,因此不计入 `MAX_LLM_CALLS` 步数预算,也不会把摘要文本推给前端当 token;
- **这份 `max_tokens` 里含思考,所以不能按纯正文估**(踩过的坑):`SummaryAttempt` 之前只回一个字符串,
  空内容一律报「模型返回空内容」,看不出原因。真实案例:会话「LangChain 调研」(1398 条待压缩消息,
  渲染成 24 万字符)用 Kimi Code(`k3.1-pro-highspeed`,思考 high)自动压缩,`SUMMARY_MAX_TOKENS=4000`
  时 `output_tokens=4000` **全是 reasoning**(思维链写到 18686 字符还没想完)、`finish_reason=length`、
  正文空串 → 压缩直接失败、会话卡在 `compact_node`。Kimi 的思维链和正文共用这一份额度;放宽到
  12000 后同一输入正常完成(输出 8497,其中思考 3922,摘要 10254 字符,`finish_reason=stop`)。
  现在的降级链(`compact_node`,最多各一次):
  1. 首次 `summarize`(`fork` 按缓存命中率定);
  2. `finish_reason=length`(空内容 = 思考吃光预算,有半截正文 = 摘要被切断)→ 原样重试,
     `max_tokens=SUMMARY_RETRY_MAX_TOKENS=24000` 且 `disable_thinking=True`(关思考把预算让给正文)。
     这两个参数都不进前缀(实测换 `max_tokens` 仍命中 95.8%),分叉路径照旧吃缓存;
  3. 还是没正文、或者模型跑去调了工具(`tool_calls`,它写的常只是一句开场白)→ 退回截断渲染
     (`fork=False`,**不绑 tools**、同样 24K + 关思考)再要一次;
  4. 都不行才报错,错误信息带上诊断:`finish_reason` / 思考字数 / 工具调用次数。
  非分叉路径现在不绑 tools:换了 system 提示词前缀本来就 100% 未命中,绑着只会白送 1668 token
  的 schema,还容易诱发模型去调工具(实测 Kimi 会真的调 `ls` 而不是写摘要);`tool_choice="none"`
  解决不了(它把 tools 整个删掉,一样 0% 命中);
- **压缩掉的历史原文会落盘**:`_offload_history` 把这次被摘要替换的消息追加进
  `~/.graphcode/artifacts/<session>/conversation_history.md`(每次压缩一段),`compaction.history_path`
  记下路径,`llm_call` 把它拼进 system prompt 的 `## Compacted history (full text)` 段 —— 摘要是有损的,
  有了路径模型可以自己用 `read`/`grep` 把被压掉的细节翻回来(以前压缩是**彻底丢弃**:界面流水还在,
  但模型看不到)。落盘必须在 `summarize` **之后**:分叉摘要要求请求前缀与主请求一致,若提前写出来,
  system 提示词里就会多一段路径说明,前缀对不上、缓存白费;落盘失败会返回空串,这时保留**上一次**
  的路径(`_offload_history(...) or prev_history`)—— 不然 system 里那条「原文在这个文件」的指路
  就没了,之前压掉的细节彻底失联;
- 送进摘要的单条消息按 `SUMMARY_MSG_MAX_CHARS=8000`(保留头尾)截断,总量按 `SUMMARY_INPUT_MAX_CHARS=240K` 截断,避免摘要请求本身就超窗口;
- 摘要调用自己消费流式 chunk 并轮询停止信号,压缩途中点停止同样能立刻中断;
- 步数预算改用 `state.llm_calls` 计数(`should_continue`),不再数消息条数——否则压缩删掉消息会把本段的步数预算清零。
- 压缩只改 checkpoint(模型上下文),**不改界面历史流水**(`storage/history.py` 的 `messages` 表):
  压缩后 checkpoint 里只剩「摘要 + 最近若干条」,但界面上往回翻仍能看到完整对话;
  摘要文本可在输入区工具条的「摘要」查看(面板向上弹出)。

### 历史修复(为什么每次请求前都要补 ToolMessage)

`agent/history.py: ensure_tool_results` 在 `llm_call` 组装 prompt 前跑一遍,修前两类不合法历史
——模型 API 对这两类都会直接返回 400(`An assistant message with 'tool_calls' must be followed
by tool messages`);第三类是 2027-01 补的「空正文 assistant 消息」,由 `repair_empty_assistant`
负责:

1. **工具调用没有结果**:运行在 `tool_node` 中途被停止/抛错时,checkpoint 里可能只剩
   `AIMessage(tool_calls)`;补一条 `INTERRUPTED_TOOL_RESULT`。孤立的 `ToolMessage` 直接丢掉。
2. **`invalid_tool_calls`(模型把 arguments 写成坏 JSON)**:`_convert_message_to_dict` 会把它们
   **混在 `tool_calls` 里**发给模型,所以它们同样必须有配对的 `ToolMessage` —— 补一条
   `MALFORMED_TOOL_RESULT`(文案与「被中断」分开,免得模型以为工具跑过一半)。
   以前只遍历 `msg.tool_calls`,这类调用没人补结果,下一轮请求必然 400。两个补充:
   - **已经有结果的必须原样保留**:以前那条分支对「id 已在 tool_results 里」写的是 `continue`,
     而循环末尾 `i = j` 会把收集到的 ToolMessage 整段跳过 —— 等于把合法配对删掉(下次必然 400),
     与上面 `tool_calls` 分支的写法也不一致;
   - 没有 `id` 的 `invalid_tool_calls` 没法造配对的 `ToolMessage`(只有 `None` 可填),原样留着
     —— langchain 解析流式 chunk 时通常会给 id,真没有属于上游丢信息,这里不编造。

`group_messages`(压缩切分的最小单元)也跟着把 `invalid_tool_calls` 算进「带调用」的消息:它们
同样要有配对结果,不能被切到另一组去。

3. **空正文的 assistant 消息**(`repair_empty_assistant`,2027-01 新增):模型只写思考、正文和
   `tool_calls` 都空的时候,`llm_call` 会把一条 `content=""` 的 `AIMessage` 写进 checkpoint,
   而这条消息就是历史里的毒药 —— Kimi 的 API 直接 400「the message at position N with role
   'assistant' must not be empty」,每次请求都带着它,**会话永久卡死**(点「继续运行」只是再报
   一次同样的 400;DeepSeek 容忍空 content,所以这坑只在 Kimi 上炸)。实测案例:会话
   「LangChain 调研」用 Kimi Code(`k3.1-pro-highspeed`)跑,它把自家聊天模板的工具调用标记
   `<|open|>tools<|sep|><|open|>call tool="edit" …` 写进了 `reasoning_content`,API 回来的是
   `content=""` + `tool_calls=[]`(usage 里 149 个 output token 全是 reasoning),
   `should_continue` 见没有 tool_call 就当本轮结束 → 空消息落库 → 下一条「继续」400。
   两处一起修:
   - **写**:`llm_call` 收到「没正文、没 `tool_calls`、没 `invalid_tool_calls`」的回复时,
     落库前把 content 填成 `settings.EMPTY_REPLY_PLACEHOLDER`(空流 `full is None` 同样覆盖);
   - **读**:`llm_call` 组装 prompt 前调 `repair_empty_assistant`(顺带 `compact.summarize`
     的分叉路径也调),把历史里已有的空 assistant 换成同一个占位并写回状态(原位替换,id 不变)
     —— 这样**已经卡死的会话**按一次「继续运行」就自愈,不用手工改库。
   选占位而不是丢弃:空 content 本身非法;保留这条 turn 才看得出「模型这轮什么都没说」,
   也保住 user/assistant 交替。

### DeepSeek thinking 模式要求回传 `reasoning_content`

真实故障(2027-01):会话「LangChain 调研」的 Kimi 额度用完(429),在输入区切到 DeepSeek 后
点「继续运行」,一直报 400
`The \`reasoning_content\` in the thinking mode must be passed back to the API.`
—— 换模型也走不下去。

**规则(用 openai SDK 直连 api.deepseek.com 逐条实测)**:

| 情形 | 结果 |
|---|---|
| 最后一个 user 消息**之后**的 assistant(带 `tool_calls`) 缺 `reasoning_content` | **400** |
| 当前 turn 里第一条带 tool_calls 的缺 rc、第二条有 | 400(每一条都要) |
| 上一轮(最后一个 user 之前)的 assistant 缺 rc | 200(不受影响) |
| 当前 turn 里有 rc,但值为空串 / 占位文本 | 200(只要求字段存在) |
| 列表里没有 user 消息(压缩后的保留段常这样) | 全部 assistant 都要带 rc |
| 当前 turn 只有纯文本 assistant(无 tool_calls) | 200(不要求) |
| `reasoning_effort=none` 或整段前补一条 user 消息 | 200(thinking 才要) |

为什么我们一直踩:**思考内容在写 checkpoint 前就被剥掉了**(`storage.strip_reasoning_content`,
为了省空间,见上),而且 langchain 的 `_convert_message_to_dict` 根本不看
`additional_kwargs["reasoning_content"]` —— 实测即使消息上带着它,payload 里也没有。
于是「当前 turn 以工具结果收尾」时(停止后继续运行、插队续跑、换模型接着跑都会这样),
发出去的请求里那条 assistant 永远缺 rc → 400。DeepSeek 自己的会话也一样会撞(只是
平时一轮跑完不中断,就没暴露)。

**修复两处**:

1. **回传**:`agent/llm.py: _ReasoningEchoChat`(ChatDeepSeek 子类,重写
   `_get_request_payload`)—— 发请求前把「最后一个 user 之后、带 tool_calls 的 assistant」
   的 `reasoning_content` 补回 payload:有真 rc 发真的,没有发
   `settings.REASONING_PLACEHOLDER` 占位。用 `graphcode_provider` 记住是哪家,**只对
   deepseek 生效**(Kimi / 本地 omlx 的 OpenAI 兼容接口不认识这个字段,别乱加)。
   `chat_model()` 因此对 deepseek 不再走 `init_chat_model`(返回的实例没法换方法)。
2. **保留**:`storage.strip_reasoning_content` 改成「当前 turn(最后一个 user 消息之后)的
   思考内容不剥」—— 这样回传的是真实思考,而不是占位。下一轮用户消息进来后它们变成
   「上一轮」,下次写 checkpoint 照旧剥掉,所以只多占一个 turn(几十条 × 几 KB),不是
   原来那种整段历史 14MB 的浪费。压缩后的保留段若没有 user 消息,仍全剥、靠占位兜底。

实测验证:用该会话真实 checkpoint 的 489 条消息(19.6 万 token,带 system + tools)发
DeepSeek,修之前 400、修之后 200;另测 Kimi / local 的 payload 里没有被加这个字段。

不用改代码的两条临时绕过(当时告诉用户的):把「思考」切到**关**(`none` 不要求回传),
或者在输入框直接**发一条消息**(新 user 把旧 turn 封口,旧 turn 的 assistant 不再受约束)。

### Monty 产物分析与命令后处理

`analyze_artifact` 和 `bash(result_code=...)` 共用 `agent/tools/analysis.py`。前者处理已保存的文本，后者在输出进入模型前聚合。实测 188,341 字节的模拟日志，普通头尾预览约 9,260 token，按错误码去重的结果与引用约 43 token（不含脚本、消息封装和退出信息）。简单计数直接用 grep 即可。

`artifacts.save_ref` 原子发布原文，用 `tool_artifacts` 表登记会话、文件名和完整 SHA-256。短哈希只用于文件名。分析入口只认文件名和 `/artifacts/` 引用，不接受能指向任意位置的通用路径。读取前检查登记，打开后验证普通文件、链接数、大小和摘要。历史文件和升级前未登记的旧文件不自动授权。CLI 切换线程时也切换产物会话。删除会话清理登记和文件。

命令通过原审批后，`tool_node` 只执行一次命令，把退出信息、引用、脚本和调用 ID 写入 `pending_analysis`。独立的 `analysis_node` 读取产物并产生配对的 bash 回执。分析阶段暂停后只重试脚本，插队时保留命令已执行的事实，不把整条调用当作未执行。这个保证从回执进 checkpoint 后开始，不能消除命令执行中途进程崩溃的风险。

两个 worker 按需启动，每次 checkout 使用新会话，不挂载目录或暴露宿主回调。输入限制 2 MiB，代码 8,000 字符，堆 64 MiB，沙箱执行 1 秒，排队 2 秒，宿主请求兜底 3 秒。打印单独限制 4,000 字节，返回文本限制 4,000 字符，错误与预览各保留约 600 字符。限额集中在 `settings.py`。失败不调用宿主 Python 兜底。

### Code Mode(脚本模式)

会话级开关(默认关,输入区工具条「脚本模式」,存 `sessions.code_mode`)。打开后模型看不到
`read/ls/glob/grep/bash/write/edit/show_image`,改用一个 `code_mode(code)` 工具:在 Monty 沙箱里写
Python,把这些能力当 async 函数调用,只有打印和最后一个表达式回到上下文。`delete`、
`tool_search`、任务清单、后台任务、`research_task`、`lsp_check` 仍是直接工具;联网开启时
`web_search/web_fetch` 也能在脚本里调。研究子代理固定用直接的只读工具。

切换模式后,历史消息仍保留旧工具调用,模型可能照着旧格式再调一次。每次模型回复时把当时的
模式写入 checkpoint,执行前按该模式拦截已撤下的工具,返回纠正提示,不弹审批也不执行。
这样即使等待审批时切换开关,原调用仍能按原模式恢复。旧 checkpoint 没有该字段时沿用原流程。

**为什么是替换而不是并存**:8 个任务的 A/B(DeepSeek 3 次、本地 1 次,全部成功),两者并存时
模型很少写脚本(DeepSeek 24 次里 6 次,本地 0 次),总输入基本不变;只走脚本时 DeepSeek 输入
492K→228K(未命中缓存 112K→70K,耗时 104s→87s),本地 80K→39K。默认仍关,因为样本小、
任务偏小,弱模型起手容易写错(实测出现过写成 JavaScript、引用未定义名字,都在执行前被拦下)。

**执行模型**(`agent/codemode.py: code_node`):

- 脚本里的调用返回 future,`await` 到结果时 Monty 冻结成几 KB 快照,宿主执行后再恢复。
  没 `await` 的调用永远不执行。执行工具期间沙箱进程归还进程池。
- 只读调用在同一步里并行(最多 8 个),可以安全重放。
- **每个写入/命令占一个图步骤,且是步骤里的第一个动作**:参数和快照先进 checkpoint,
  审批的 `interrupt()` 恢复后看到同一组参数,结果和新快照随即落盘,之后的暂停、重启不会
  重做它。进程恰好在工具执行途中崩溃时会重做这一个,与直接工具一致。
- 审批 id 是 `<脚本调用 id>:<序号>`,带 `parent_id`,界面挂到脚本卡片上。拒绝会终止脚本,
  回执列出已经执行的写入和命令。规则(开关、工作区外路径守卫)与直接工具相同。
- 停止后续跑的 `"continue"` 值可能落到审批的 `interrupt()` 上,识别后重新询问,不当成
  拒绝。直接工具的 `tool_node` 做同样处理(踩过的坑:停止后点继续,工具直接回「用户拒绝」,
  连弹窗都没有)。
- 脚本停在半路时用户发了新消息,先补一条列出已执行操作的回执,免得模型重跑命令。
- 写过的文件汇总在回执 artifact 里,沿用写后 LSP 复检。

**类型检查只拦确定会失败的诊断**(语法错、参数错、TypedDict 错键、漏 `await`、未定义名字),
其余放行,因为 ty 会把 `re.search(...).group()` 这类正常写法也报出来。放行「可能是 None」
时只看实参类型,否则 `str["content"]` 会因为消息里带 `slice[... | None]` 漏过(踩过的坑)。

限额在 `settings.py` 的 `CODE_MODE_*`:单脚本 200 次调用、30 次写入/命令、沙箱计算 2 秒
(不含工具执行)、返回 12,000 字符(超出落盘)、审批前快照 4 MiB。

进行中脚本的调用记录只在 checkpoint 里,会话详情和状态接口从 `pending_script` 补到卡片上;
完成后写进历史流水的 tool 记录(`calls`)。实时事件是 `script_call`(按序号覆盖)。

### 对话里的图片(本轮产生的截图与图表)

命令画出来的图、E2E 截图、agent-browser 的截屏,用户应该直接在对话里看到。这是**纯界面功能**:
工具返回值、图状态、checkpoint 和模型上下文都不带图片,收集只发生在 worker 层
(`api/worker.py` + `common/capture.py`)。

**判定标准是「本段运行开始后改过的图」**,而不是某几个固定目录的前后快照。第一版在
`test-results`、`screenshots` 这类约定目录上做命令前后对比,实测漏掉了:写到 `/tmp`、工作区根、
`output/` 的图,首次运行才创建的 `test-results`、`.playwright-cli`,子目录里的 `test-results`,
超时命令和后台任务写出的图,以及超过 2000 个文件的目录。还因为把图片塞进 `bash` 的返回值,
弄坏了分析回执和 Code Mode 的类型。

一轮对话一个 `ImageCapture`,候选来自三处:

1. **显式指定**:`show_image(path, caption)`,直接工具和脚本函数都有;老图也能展示。
2. **路径线索**:工具参数和输出里提到的图片路径(带引号、裸路径、`file://`、`cd X` 后的相对路径、
   紧贴中文的路径),任意目录都认。
3. **扫描**:工作区、`/tmp`、`$TMPDIR` 和 `~/.agent-browser/tmp/screenshots`,脚本没打印路径也能发现。

时间取 mtime 和 ctime 的较大值,所以 `mv`、`cp -p`、解压出来的旧时间戳文件也算。只有本轮用过
能跑命令的工具(`IMAGE_CAPTURE_TOOLS`)才扫描,纯问答不会收进别的程序刚写的图。扫描跳过依赖目录、
隐藏目录(`.playwright-cli` 除外)、临时目录里的 git 仓库和 `~/.graphcode`;广度优先,条目额度用完时
丢掉的是深层文件。实测本机仓库工作区和 `/tmp`(549 个条目)不到 2ms,`$TMPDIR`(1807 个条目)
5~30ms,一次边界收集约 5ms。

**什么时候收**:每个工具节点结束后,以及这次运行收尾时(`finally`,覆盖超时、停止、审批挂起和
异常)。审批或停止后续跑沿用同一个收集器,但起点重置为续跑时刻,暂停期间别处改的图不算进来;
新消息(包括排队消息)换新收集器。

**怎么存**:按内容寻址复制到 `artifacts/<session>/images/<sha256 前 32 位>.<后缀>`,同一内容一轮只
展示一次(视觉回归测试常把同一张图同时写进 `test-results` 和 `playwright-report`)。自动收集会
检查文件结尾是否完整,写到一半的图等下一次边界;单张超过 10MB 或单次超过 20 张(保留最新的)
只计数,界面提示「还有 N 张图片未显示」。`GET /api/sessions/{id}/images/{filename}` 只认
`tool_artifacts` 里登记给该会话的文件名。删除会话时整个产物目录一起删掉。

**界面**:图片是独立的 `images` 事件和流水记录(`kind="images"`),不挂在某张工具卡上:后台任务、
超时命令的图没有可靠的归属卡片。详细模式按出现顺序显示;精简模式收集到折叠块外、最终答案下方,
看结果不用先展开过程。缩略图和用户附图共用 `ImageLightbox.tsx` 的灯箱;灯箱状态放在消息区一层,
运行结束同步历史导致回合重挂载时不会被关掉。

已知限制:后台任务在两轮之间写出的图不会自动出现(让模型 `show_image`);并行会话共用工作区和
`/tmp`,可能收到彼此的图;忽略目录里的图只有路径被提到时才收;SVG 和 PDF 不支持(SVG 要先处理
脚本注入)。CLI 不显示图片,`show_image` 返回文件路径。

思考、脚本、输出三种 `<details>` 的标题行共用 `.disclosure-summary`:12px 字号、20px 行高、
32px 最小高度、12px 水平留白与 6px 箭头间距。箭头用同一 CSS 三角形,不再让思考块使用
「▸ 」文本而工具卡依赖浏览器原生 marker(字号与基线会随浏览器变);展开时统一旋转 90°。
思考块也去掉额外的 3px 左侧竖线,跟工具卡一样使用 1px 边框和 8px 圆角。这样三类次级信息
看起来属于同一层,而不是思考块比脚本/输出大一圈。隔离页面实测三行的上述计算值完全一致,
390px 下无横向溢出,展开/收起与箭头旋转正常。

### 工具输出落盘与「旧结果替身」

`MAX_OUTPUT`(30K 字符)原来是把中段**永久丢弃**:模型想看被丢掉的那段只能重跑命令(有副作用
的命令还不能重跑)。现在分三层:

1. **单次输出过大 → 落盘**(`common/text.py: truncate_output`):完整内容写进
   `~/.graphcode/artifacts/<session>/<label>-<hash>.txt`(内容寻址,重复落盘幂等),工具结果里
   只留头尾 + 路径 + 一句「用 `read(path, offset, limit)` 或 `grep` 看剩下的」。落盘失败(磁盘/权限)
   退回中段截断,不让工具因此报错。删除会话时该目录一并清掉。
2. **较早的超大工具「参数」→ 截短**(`agent/history.py: shrink_old_tool_args`):`write` 的
   `content`、`edit` 的 `old_text`/`new_text` 都在 `AIMessage.tool_calls` 里,压缩前一直全量
   留在上下文。实测三个真实会话的当前上下文:工具参数占 **21% / 44% / 26%**(最大头是
   `write.content`,一个会话累计 12 万 token),比工具结果还猛。单个字符串参数截到
   `EVICT_ARG_MAX_CHARS`(2000 字符)+ 一句说明;预算 `EVICT_TOOL_ARG_TOKENS`(60K)→
   `EVICT_TOOL_ARG_KEEP_TOKENS`(20K),同样带滞后。
   - **只截已经有 `ToolMessage` 结果的调用**:待执行的调用把参数截了,工具就会收到残缺参数。
3. **较早的超大工具「结果」→ 替身**(`agent/history.py: evict_old_tool_results`):把较早的
   `ToolMessage` 换成「头尾预览 + 落盘路径」。预算 `EVICT_TOOL_RESULT_TOKENS`(80K)→
   `EVICT_TOOL_RESULT_KEEP_TOKENS`(40K)。

两层的预算都**带滞后**:合计超过阈值才动手,一动就砍到 keep 以下 —— 一次替换一整批,不是每轮
动一点。为什么带滞后:每改一次前缀,DeepSeek 的前缀缓存就整个冷掉(见下文),小步频改比整段
摘要还亏。

被改动的消息**保留原 id** 写回状态(`add_messages` 同 id 原位替换),所以模型看到的顺序不变。
界面历史流水(`messages` 表)里记的是原文(`INSERT OR IGNORE`,同 key 不会覆盖)。
这两层的目的是推迟整段摘要 —— 摘要要调模型、还要换掉整个前缀,比这里贵得多。

### DeepSeek 前缀缓存(怎么提高命中率)

DeepSeek 的**上下文硬盘缓存**对所有请求默认开启,规则和 Anthropic/OpenAI 的提示缓存不一样,值得单独说:
(官方文档:<https://api-docs.deepseek.com/guides/kv_cache>)

- **按前缀匹配,从第 0 个 token 起**:只有请求的**开头**和以前某次请求完全相同才算命中;
  中间某一段重复不算(「只有当两个请求的前缀内容相同时才算重复」);
- 缓存以「前缀单元」为单位落盘(请求的用户输入结束处、模型输出结束处、以及长输入按固定间隔),
  后续请求必须**完整匹配**某个单元才命中;最小 64 token 一个单元;
- 命中部分按 **0.02 元/百万 token** 计费,未命中按 **1 元/百万 token**(差 50 倍);
- 「尽力而为」,不保证 100% 命中;长时间不用的缓存会被清掉(一般几小时到几天)。

响应里的 `usage.prompt_cache_hit_tokens` / `prompt_cache_miss_tokens` 就是每次请求的实际命中/未命中,
`langchain_deepseek` 把它们映射进 `usage_metadata.input_token_details.cache_read`。

**顶栏占用条旁边的缓存灯显示的是「本会话缓存命中率」**(标签只写「缓存 99.4%」),不是最近一次请求:

- 数据来自 `session_usage` 表(`graphcode/storage/usage.py`):每个会话一行,每次模型调用
  (`llm_call` 和压缩摘要那次)把 `input_tokens / cache_hit_tokens / output_tokens` 累加上去。
  为什么单独一张表:每次调用的 usage 挂在 checkpoint 的 AIMessage 上,而**上下文压缩会把旧消息
  删掉**,那些调用的用量就查不到了。累计表不受压缩影响,也不随对话增长(一行一个会话)。
- 命中率 = 累计命中 / 累计输入,直接对应成本(命中 0.02 元/M,未命中 1 元/M);
- 指示灯分**四档**(`ContextBar.cacheTier`),颜色 + 圆点 + 百分比一起看:
  `99% 以上` 绿 / `97%~99%` 黄绿 / `90%~97%` 琥珀 / `90% 以下` 红
  (差 50 倍单价,99% 与 90% 的花费差了近 5 倍,所以值得分档);
- 悬停可看明细(三行):命中率 + 调用次数、命中/未命中 tokens、当前档位说明;
- 运行中实时更新:`context` 流式事件里带了这份累计(`{"type":"context","context":...,"usage":...}`),
  每次 `llm_call` / 压缩后都会发一次。

**实测(用真实接口验证过的规则,`tests` 里没有,数字来自开发时的实验):**

| 实验 | 结果 |
|---|---|
| 同一个请求连发两次 | 第二次命中 95.8% |
| 「分叉」:上次的 messages 原样 + 末尾追加一条 | 命中 95.5%(只有追加的那条是未命中) |
| 同样的 messages 但**不绑 tools** | **0%**(tools 的 schema 也算在前缀里,少了 1668 token,从第 0 个 token 起就对不上) |
| 绑 tools,只改 `max_tokens` | 命中 95.8%(不影响前缀) |
| 绑 tools,改 `reasoning_effort`(low/high/max) | 命中 95.8%;只有 `none` 会换掉前缀 |
| 绑 tools + `tool_choice="none"` | **0%**(那样 tools 会被整个从请求里去掉) |

**这个项目里未命中 token 都花在哪**(拿真实库的 usage 统计,4 个会话 / 2125 次模型调用):

| 会话 | 累计输入 | 命中率 | 未命中 | 其中「压缩后第一次调用」(100% 未命中) |
|---|---|---|---|---|
| hi | 180.9M | 99.6% | 0.69M | 0.19M |
| 你好呀 | 241.1M | 99.6% | 0.95M | 0.23M |
| 看看当前项目 | 164.1M | 99.4% | 0.99M | 0.45M |
| 你好呀(短) | 1.9K | 88.5% | — | — |

- 稳态(agent 循环里一步步追加消息)本来就是 **99.4~99.6% 命中**——前缀只增不改,不用改;
- 未命中的大头就三块:① **压缩之后第一次调用**(换掉了整个前缀,必然 100% 未命中,约等于「保留段」那么大);
  ② **摘要调用本身**(以前用独立的 `SUMMARY_PROMPT` 当 system 提示词,和主对话前缀完全不同 → 100% 未命中重读);
  ③ 零散的大块未命中;
- 换句话说:压缩越频繁、保留段越大,未命中越多。

**为此做的三件事:**

1. **分叉摘要**(`compact.summarize(..., fork=True)`):摘要请求不再换 system 提示词,而是
   **原样复用主请求的前缀**(`system(build_system_prompt(summary))` + 待压缩的那些原始消息)再在末尾
   追加一条摘要指令。摘要的格式要求(`SUMMARY_PROMPT`)、旧摘要合并、用户重点全部塞进末尾那条指令。
   实测端到端:热身一次之后,分叉摘要命中 **89.9%**(未命中的只有那条 ~500 token 的指令),
   而旧的独立提示词是 100% 未命中(真实会话里 240K 字符 ≈ 十万 token 重读一遍)。
   为此 `agent.llm.summary_model()` 也要**绑上同一套 tools / 思考强度**——前缀必须逐字节一样。
   `fork` 只在「前缀还热」时用(`compact.cache_hit_ratio(messages) >= settings.CACHE_WARM_RATIO=0.5`,
   看最近一次调用的 usage);冷缓存(新会话、隔天回来手动压缩)仍走旧的截断渲染,送的 token 少,更划算。
   分叉那条路万一模型去调工具、没写正文(返回空正文,或只写一句开场白 + `tool_calls`),
   会自动退回截断渲染(不绑 tools)再要一次;`finish_reason=length`(思考把预算吃光)导致的空内容
   则先放大 `max_tokens` 并关思考重试一次(详见上面「压缩怎么做」里的降级链)。
2. **把保留段压小**:`KEEP_RECENT_TOKENS` 150K → **40K**,并给「往前找用户消息」加 20K 预算。
   压缩后第一次调用的未命中大小 ≈ 保留段大小,实测从 161K/238K/195K 降到 **42K/59K/40K**
   (压缩周期也变长:留着 40K + 摘要,要再攒 360K 才触发下一次,原来只攒 250K)。
3. **让命中率看得见**:顶栏缓存灯「缓存 xx%」(四档配色) + 悬停明细(命中/未命中 tokens、调用次数),
   这样调参数之后能立刻看到有没有用。

要注意的边界:换模型 / 换 API Key / 改思考强度到 `none`、以及**压缩本身**,都会让前缀冷掉;
压缩之后那一次调用无论如何都是全量未命中(上下文已经被换掉了),能做的只是让它尽量小。

## 配置(模型服务 / 搜索服务)

配置分两类,**各存各的**:

- **模型服务(provider)** —— 聊天用哪家:一家一份设置(API Key / 接口地址 / 模型名 /
  上下文窗口),另记「**新会话默认**用哪家」。**具体到每条会话用哪家是会话自己绑的**
  (见下「会话绑定的模型服务」),`agent/llm.py` 按当前会话绑定的那家构造模型客户端。
- **搜索服务(search provider)** —— web_search / web_fetch 打哪儿(见下面「搜索服务」
  一节)。

两张表都在 `providers.py`,`config.py` 负责存与取。

### 会话绑定的模型服务(全局默认只是「新会话的默认值」)

以前「用哪家 provider」是**全局一个**开关,改一次全部会话一起变 —— 想「这条会话用本地
小模型省钱、那条用 Kimi 写长代码」做不到;上下文窗口(以及按它算的用量条 / 自动压缩阈值)
也只能全局跟着那一家。现在拆成两层:

- **全局默认**(`config.json` 的 `provider`,配置面板里「设为新会话默认」):新会话照它建;
- **会话绑定**(`sessions.provider` 列):每条会话自己一家。在输入区工具条的「模型」下拉里
  切(会话级、下一轮生效,草稿会话随首条 `/api/chat` 的 `provider` 字段一起送上去),
  也可以 `/api/chat` 直接带 `provider` 新建;`POST /api/provider` 单独切。

**怎么让「会话自己的 provider」生效**(关键实现,免得以后再被全局状态绕进去):
`common/runtime.py` 多了一个 `_provider` ContextVar,worker 每次运行开始时按
`session.provider` 设上(`set_provider`),`config.py` 里所有「不带名字」的取值
(`api_key()` / `base_url()` / `model_name()` / `context_window()`)都走 `_name()`:
**显式给的 > 本次运行绑定的 > 全局默认**。这样同一个进程里两条会话可以同时跑、各用各的
模型与窗口,互不干扰(ContextVar 按线程隔离,和停止信号 / 审批开关那套一样)。
不在 worker 线程里的读(快照算上下文窗口、`/api/suggest` 的补全、meta 事件里的模型名、
自动起标题那个另起的线程)用 `config.bound_provider(name)` 现绑一下。
`agent/llm.py` 的客户端缓存清理也跟着改了:只清**同一家**换过 key 的旧实例(以前是
「provider 不是当前那家或 key 不一样就清」,多会话并行时会把别家正在用的客户端清掉)。

**换家以后相关配置跟着切**:模型名、上下文窗口、自动压缩阈值(`context_window() *
config.auto_compact_ratio()`,比例为全局配置)、`split_history` 的保留段预算(`keep_tokens = min(KEEP_RECENT_TOKENS,
窗口 × 0.25)`)全部按新那家重算;`POST /api/provider` 与 `/api/chat` 都会把按新 provider
算好的上下文占用带回来,前端立刻刷新用量条(实测:切成 `local` 后用量条从
`6.1K / 1.00M` 变成 `6.1K / 128K`,百分比 0.6% → 4.7%)。思考强度仍是会话自己那份
(`sessions.reasoning_effort`),三家都认 `none/low/high/max`,不随 provider 重置。

**`meta` 事件多带一个 `provider`**(实际用的是哪家):没选过 provider 的会话(老会话 / 刚从
「新会话」点出来的)桶里是空串,前端按它对齐显示;发起 `/api/chat` 时如果会话还没绑过,
后端就把它定在当时的全局默认上并落库 —— 之后改全局默认不会把这条会话带走。「缺少 API Key」
的红色提示和侧栏「配置」入口的圆点也都改成看**这条会话要用的那家**(不是全局默认那家)。

| 模型 provider | label | 接口地址(默认) | 模型(默认) | 上下文窗口(兜底) |
|---|---|---|---|---|
| `deepseek` | DeepSeek | `https://api.deepseek.com` | `deepseek-flash` | 1M |
| `local` | 本地模型 | `http://127.0.0.1:8000` | `Qwen4-35B-A3B-UD-Q4_K_XL` | 128K |
| `kimi` | Kimi Code | `https://api.kimi.com/coding` | `k3.2-flash` | 1M(1048576) |

| 搜索 provider | label | 用哪家的凭据 | 环境变量 |
|---|---|---|---|
| `deepseek` | DeepSeek Search | `deepseek` 模型服务(同一套 DeepSeek API Key / 地址) | 还是 `DEEPSEEK_API_KEY` / `DEEPSEEK_API_BASE` —— 没有另起一套 |

**为什么本地模型和 Kimi Code 也用 `model_provider="deepseek"`(ChatDeepSeek 适配器)**:
本机 omlx 和 Kimi Code 的 OpenAI 兼容响应里都带 `reasoning_content`(思维链),而
langchain 的 ChatOpenAI 会把它整个丢掉 —— 实测同一台 omlx 服务、同一句「17*23=?」:
ChatDeepSeek 拿到 56 字思维链,ChatOpenAI 是 0 字。ChatDeepSeek 就是「DeepSeek 风格的
OpenAI 兼容客户端」,模型名随手填,它发的 `reasoning_effort` 两家都认(`none` 关思考、
`low/high/max` 开),usage 里的缓存命中也都映射到 `input_token_details.cache_read`
(实测 Kimi 回 `prompt_tokens_details.cached_tokens`,ChatDeepSeek 读成 cache_read=98)。
所以三家共用同一个适配器,区别只在 base_url / 模型名(联网工具是搜索服务那边的事,跟
选哪家模型无关)。

**三家缓存灯统一靠 `stream_usage=True`**(2027-01-01 用现有 `~/.graphcode` 凭据真实请求
验证):Kimi / 本地模型非流式响应本来就带 `cached_tokens`,但生产用的流式请求不显式
要 usage 时,末片没有 usage,缓存灯自然没有数据。客户端构造时设
`stream_usage=True` 即可,适配器会生成 `stream_options.include_usage=true`;只
`bind(stream_options=...)` 不够,抓包时 payload 里仍是 `stream_options: None`。

- Kimi `k3.1-pro-highspeed`:相同 4898-token 前缀,第二次回 `cached_tokens=4898`,
  映射 `cache_read=4898`;真实 `llm_call` 带完整工具集两次为 `5376/6818 → 6818/6818`,
  `session_usage` 同步累计。
- 本地 `Qwen4-35B-A3B-UD-Q4_K_XL`(omlx):相同 4897-token 前缀,第二次回
  `cached_tokens=4864`,映射 `cache_read=4864`;真实 `llm_call` 冷/热两次为
  `0/7712 → 7680/7712`,缓存单元为 32 tokens。
- 缓存灯仍显示**会话累计命中率**,冷启动 0 是正常状态,不是“本地不支持缓存”。本地
  其他 OpenAI 兼容服务是否回报 `cached_tokens` 仍取决于服务端实现,不能靠客户端伪造。

**Kimi Code(会员订阅制的编程套餐,不是按量付费的开放平台)实测要点**:

- **地址带 `/coding`**:OpenAI 兼容端是 `https://api.kimi.com/coding/v1`(海外
  `api.kimi.ai/coding/v1`;按量付费的开放平台是另一个域 `api.moonshot.cn/v1`,key 不通用)。
  所以 `default_base` 填 `https://api.kimi.com/coding`,`base_url()` 统一不带末尾 `/v1`、
  由 `chat_model()` 拼;`verify_api_key` / `fetch_models` 打 `/coding/v1/models` 通,
  错 key 回 401(带 `invalid_authentication_error`)。
- **模型 7 个**(`/v1/models` 实测):`k3.2-flash`(1M、图片/视频、默认 high 档,官方推荐
  日常用,选它做默认)、`k3.1-pro` / `k3.1-pro-highspeed`(1M)、`k3`(1M) / `k3-256k`(262K,
  两个即将下线)、`kimi-for-coding`(1M,K2.8 Preview,2027-01-12 下线)、
  `kimi-for-coding-highspeed`(262K)。会员档位决定能用哪些、能不能解锁 1M,但 `/v1/models`
  不看档位都报同一个 `context_length`。
- **`reasoning_effort: "none"` 能关思考,和文档不一致**:官方文档说 K3.2 Flash / K3.1 Pro
  系列「仅支持思考模式,`none` / `disabled` 会被 400 拒绝」,实测 OpenAI 兼容端传
  `reasoning_effort: "none"` 仍 200 且思维链为 0(关思考真生效:同一句 prompt_tokens
  98 → 26);真正 400 的是 `thinking: {"type": "disabled"}`
  (`"K3.2 Flash does not support disabled thinking mode"`)。所以 `aux_model`(标题 /
  补全恒绑 none)和「思考:关」都能用;万一以后收紧,这两条路失败是静默兜底(补全返回空
  串、标题回落到截断版),不影响主对话。`low/high/max` 三档也都有效(思维链字数
  3 / 27 / 117)。
- **User-Agent 必须是真实身份**:官方接入文档写明「保持工具的真实身份标识,篡改客户端
  标识(User-Agent)视为违规,可能导致会员权益暂停」—— 我们本来就发
  `graphcode/<版本>`(`settings.USER_AGENT`),别为了「像官方客户端」去改 UA。
- **Kimi 自己的联网搜索不走我们的搜索服务**:那个端点支持联网,但走的是 Responses API 的
  内置工具(`web_search = "live"`);我们的 web_search / web_fetch 还是打 DeepSeek 的
  `/v1/tools/*`(见下「搜索服务」),选 kimi 时如果没配 DeepSeek key 就没有联网工具。
- 环境变量用 `KIMI_API_KEY`(跟官方 Codex 接入文档里的名字一致)、`KIMI_API_BASE`、
  `KIMI_MODEL`。

**三档取值**:每一项都是 **本地保存(面板写入) > 环境变量 > provider 默认值**。
环境变量名按家分开:`DEEPSEEK_API_KEY` / `DEEPSEEK_API_BASE` / `DEEPSEEK_MODEL`,
`LOCAL_API_KEY` / `LOCAL_API_BASE` / `LOCAL_MODEL`,
`KIMI_API_KEY` / `KIMI_API_BASE` / `KIMI_MODEL`(定义在 `providers.py` 的 `Provider` 上)。

**配置文件** `~/.graphcode/config.json`(目录 700、文件 600,`GRAPHCODE_CONFIG` 可改路径):

```json
{
  "provider": "deepseek",
  "providers": {
    "deepseek": {"api_key": "sk-…"},
    "local": {"api_key": "sk-…", "model": "export", "context_window": 32768}
  },
  "search": {
    "providers": {"deepseek": {"enabled": true}}
  }
}
```

每家可存 `api_key` / `base_url` / `model` / `context_window`(最后一个是从模型列表里带回来
的整数,见下);搜索那段只有 `{"enabled": bool}`(见下)。不认识的 provider 段直接忽略(配置
被手改坏时不至于起不来)。保存后**立即生效**,不用重启 —— `agent.llm.chat_model()` 按
(provider, model, base, key) 懒加载并缓存。

### 搜索服务(search provider)与联网开关

**凭据是一套**:DeepSeek 的 API Key 就一个,搜索**跟同名模型服务共用**——`search_api_key()`
= `api_key("deepseek")`(保存的 > `DEEPSEEK_API_KEY`),`search_base_url()` =
`base_url("deepseek")`。所以「在模型里填了 key,搜索就不用再填」,反过来在搜索面板里填
也是写进 `providers.deepseek.api_key`(一边填好另一边就亮)。环境变量就是
`DEEPSEEK_API_KEY` / `DEEPSEEK_API_BASE`(没有单独的 `DEEPSEEK_SEARCH_*`)。

**config.json 的 search 段只剩开关**:

```json
"search": { "providers": { "deepseek": { "enabled": false } } }
```

`enabled` 的语义(`config.search_enabled()`):

- 没存过(默认)→ **有 DeepSeek API key 就算开** ——「只要配置了 DeepSeek API key 则默认
  开启联网」;没 key 则不算开(调了也是 401,不如别让模型看见);
- 存了 `false` → 关(用户显式关掉过);存了 `true` → 开(前提还是得有 key)。

**联网工具只在开着时才暴露**:`agent/tools/__init__.py: active_tools()` 按
`config.search_enabled()` 返回工具集 —— 关掉时 `web_search` / `web_fetch` **不绑给模型**
(`llm.model_with_tools` / `summary_model` 都走它;每轮现算,所以在配置弹窗里一开一关下一轮
就生效)。三处跟着一起变:

- 工具 schema 的 token 估算(`usage.tool_schema_tokens`)按工具名组合缓存 —— 少了两个工具
  就少算它们(实测 2651 → 2295 token);
- 系统提示词里那两句「Use web_search for …」只在开了时才写(没绑工具还教它用等于误导);
- `web.py: tool_api_post` 兜底:关掉/没 key 时回一条说得清的错误(老会话里还留着
  web_search 的调用,或模型自己硬编工具名时不至于白发一次注定失败的请求)。
  `tools_by_name` 仍是**全集**(回放老会话的 web_search 调用要能找到它)。

搜索配置不记 `provider`:现在只有一家搜索服务,接口里没有「切换搜索服务」(等有第二家再加
`POST /api/config/search/active` + 弹窗里的选择)。

接口上保存搜索 key 的校验沿用 `verify_api_key`(现存搜索服务就是 DeepSeek 自家 API,
`/v1/models` 能验 key),按**搜索的地址**(`search_base_url`)验,不能按「当前模型」的
—— 模型切到本机 omlx 时拿本地地址去验 DeepSeek key 会 401(踩过,测试抓到)。

### 模型列表与上下文窗口

三家都有 `GET /v1/models`,配置弹窗据此给「模型」下拉(`config.fetch_models`)。各家报的
窗口字段名不一样 —— DeepSeek 是 `context_window`,omlx / vLLM 是 `max_model_len`,
Kimi Code 是 `context_length`(另有同值的 `limit.context`),统一成 `context_window` 回给
前端;选项后面就带着它(实测:`deepseek-flash` 1.05M、`Qwen4-35B-A3B-UD-Q4_K_XL` 128K、
`export` 32.8K、`k3.2-flash` 1.05M / `k3-256k` 262K)。

**为什么窗口不能写死 1M**(以前 `settings.CONTEXT_WINDOW = 1_000_000` 就是常量):本机
omlx 里 Qwen4-35B 报的 `max_model_len` 只有 **128000**,`export` 只有 **32768**;按 1M 算
自动压缩阈值(40%)会拖到 400K,早就「context length exceeded」了。现在 `config.context_window()`
= **选模型时存下的值 > provider 兜底值**(`Provider.default_context_window`:deepseek 1M,
local 128K,kimi 1048576);**按会话绑定的那家算**(见「会话绑定的模型服务」),三处跟着它走:

- 用量条:`context_usage()` 的 `window` / `percent`(顶栏显示成 `5.9K / 128K`);
- 自动压缩:`needs_compaction` 的阈值 `context_window() * config.auto_compact_ratio()`;
- 保留段预算:`split_history` 里 `keep_tokens = min(KEEP_RECENT_TOKENS, 窗口 × 0.25)`
  —— 小窗口模型不能按 40K 保留,那比整个窗口还大,会把全部历史当成保留段、返回空的
  可压缩部分(自动压缩于是「一直触发、每次跳过」)。32K → 8K、128K → 32K、DeepSeek 1M 不变。

换模型时前端把新模型的窗口一起提交;`POST /api/config/providers/{name}` 收到 `model` 却
没收到 `context_window` 时会把旧窗口值清掉(换了模型,旧数字不作数),空串/0 也清掉 →
回落兜底值。**模型列表按 id 去重**(重复的窗口不一致时取大的):实测本地 omlx 会把
同一个模型报两次、窗口还不同(128K / 256K 各一份),前端 `<option>` 用 id 当 value、
同名项只能选中第一项,不去重的话下拉里会出现两条看着不同的选项、选了也保存不了。

**配置弹窗**(`ConfigModal.tsx`):侧栏底部只有一行入口(配置 · 状态圆点 ·
就绪/缺少 Key;Key 是保存的还是来自环境变量放在悬停提示里),点它打开约 920×700 的弹窗。**这里是全局设置**(每家服务一份 +
「新会话默认」用哪家);某个会话实际用哪家在**输入区工具条**切(会话级,见「会话绑定的
模型服务」)。当前为「左栏分类 + 右栏单一内容区」:

```
模型服务           │  DeepSeek  [新会话默认]
 ● DeepSeek 默认   │  DeepSeek 官方 API
 ● 本地模型         │  ─────────────────────────────
 ● Kimi Code       │  API Key / 接口地址 / 模型 …
工作方式           │
 ● 备用服务        │  (独立页面,不再抢主服务首屏)
 ● 联网搜索        │
 ● 辅助功能        │
```

为什么这样改:上一版把 fallback 卡片放在 DeepSeek 标题之前,首屏先看到高级故障策略,
主服务表单反而被推到下面;辅助开关又常驻左栏底部,设置层级不清。现在主服务、备用
服务、联网、辅助各有入口;默认/清除 Key 在左侧次级操作区,保存
在右侧主操作区,反馈不与按钮挤在一起。控件统一约 40px,内容说明保持短句。

左栏每一项的 `title` 是它的说明(`Provider.hint`,一句「谁家什么形态」),右栏抬头把那句
说明和「新会话默认」角标一起显示 —— 左栏只有名字的宽度,放不下整句。
模型服务的表单:**API Key**(密码框 + 👁,下面一行短状态:`已保存 sk-…bfzK` /
`环境变量 sk-…d250`(环境变量名在 title 里)/ `未配置`)、**接口地址**、**模型**、
按钮,最后一行 `config-meta` 汇总「生效模型 + 上下文窗口」(按已保存的值算,给个
「保存才变」的 title)。模型那一格:打开时若这家有 key 就自动拉一次列表
(`GET .../models`,约一次请求),拉到了就变成下拉(选项形如
`Qwen4-35B-A3B-UD-Q4_K_XL · 128K`),拉不到(服务没起/没 key)退回手打模型名;下拉右边
并排一个「↻ / 获取列表」小按钮手动再拉(上一版把它塞在标题行里、顶到右边框,看着挤;
下拉本身也用自绘箭头 + 右留 26px,别让原生箭头贴边)。
按钮:**保存** / **设为新会话默认**(不是当前全局默认那家才有) / **清除 Key**(有本地
保存的 key 才有)。模型表单按「连接 / 模型」两张 `settings-card` 分组;备用、搜索、
辅助页复用同一卡片、行间距与开关样式。
搜索字段明确为「DeepSeek API Key」,只保留一句「与 DeepSeek 模型服务共用同一个 Key」,
状态行不再重复共用说明。

搜索服务的表单:一个 **☑ 启用联网（DeepSeek Search）** 勾选框(立即生效,不用点保存) +
API Key(就是 DeepSeek 那一份,状态行写着 `已保存 sk-…d250 · 与「DeepSeek」模型服务共用`)
+ 保存 / 清除 Key。没 key 时那行是 `未配置 · 填在「DeepSeek」模型服务里也行` ——
在模型或搜索哪边填都行。左栏里搜索那一项的圆点看的是**联网是否真的生效**
(有 key 且没被关掉)。

弹窗行为上的几条约定:

- **开关和下拉改了就存,手打的内容要保存**(回车也行)。备用服务原来靠一个「保存」按钮,
  而它在开关关闭时是灰的,结果备用服务关不掉。没有改动时「保存更改」置灰;改了没存就切
  分类或关窗会先确认(切分类会重建表单,以前改动无声丢掉);
- **高度固定**:以前随内容撑开,切换分类在 505px 和 780px 之间跳。操作栏吸底,表单再长
  保存按钮也看得见;
- **用原生 `<dialog>` + `showModal`**(`components/Modal.tsx`,工作区选择器同用):以前的
  `div` 遮罩挡不住 Tab,焦点会跑到背后的页面;原生弹窗自带焦点圈定和关闭后归位。Esc 在
  `keydown` 里拦下再走自己的关闭逻辑,否则浏览器直接关掉、React 状态还以为开着;
- **圆点**:红色只表示「用得上却没配 Key」(新会话默认那家、启用中的备用),用不上的没配是
  灰色;「辅助功能」没有配不配之说,不画点;
- 连不上接口时说人话,`Connection refused` 原文放在悬停提示里。

刻意做得很素 —— 默认值已经在 placeholder 里,配置路径属于排错信息。两个**界面辅助**
开关(输入框补全 / 自动命名会话标题,默认都开,存在 localStorage,见「AI 辅助」一节)
与全局**自动压缩上下文**比例下拉(默认 40%,40~90% 每 10% 一档,存服务端 `config.json`)
都在独立「辅助功能」页,不与服务商配置混在一起。前两项只管当前浏览器,比例则跨会话、
跨浏览器共用。左栏底部说明用 `.config-nav-note` 单独收口(细分隔线、弱化小字、沉底),
窄屏隐藏,不能与导航项一样用普通正文展示。

响应式:≤640px 缩小留白,≤480px 左栏改为顶部横向分类导航、内容全宽;不再保留
148px 侧栏挤压表单。顺带修复两个窄屏底层问题:关闭的 jobs 抽屉 `display:none`
(不能参与文档宽度),顶栏/输入区允许收缩换行。Playwright + 模拟 API 验证桌面、
640px、390px 无横向溢出,四入口切换、备用启用与保存反馈、保存按钮可见均通过;
未读取或修改真实 Provider 配置。

保存语义:API Key 留空 = 不改(只改地址/模型不会把 key 弄丢);填了就先校验再存
(`POST /api/config/providers/{name}` 给的 `api_key` 会走 `verify_api_key`:**401/403 拒绝
保存**,402 余额不足提示仍可存,网络不通也提示但放行);接口地址 / 模型**只提交改过的**
(输入框里预填的是当前生效值,全量提交会把环境变量和默认值写死进 `config.json`;空串 =
清掉,回落到默认值)。校验用的地址是**这一家自己的**:表单带了 `base_url` 用它,
没带就用 `config.base_url(name)`,不能落到 `verify_api_key` 的默认值(那个是「当前正在用的
那家」的地址,验别家的 key 会拿错地址 → 明明有效却 401)。「检测环境变量」按钮已去掉 ——
`GET /api/config` 每次都会现算环境变量,原来那个按钮只是把同一件事再问一遍。

为什么从侧栏内联面板改成弹窗:配置项从「一个 key」长成了「两家服务好几家 provider 各一份」,
边栏 260px 塞不下。

**key 校验**走 `GET {base}/v1/models` + Bearer:路径带 `/v1` 是因为本机 omlx 只有
`/v1/models`(`/models` 是 404),DeepSeek 两个都通(实测 200),Kimi Code 也是
`/coding/v1/models` 通;与 `llm.py` 拼的 base_url 保持一致。

未配置 key 时:顶栏会显示红色「⚠ 缺少 API Key」按钮(点它打开配置弹窗),发消息时
后端返回明确错误「未配置<provider label>的 API Key:请在左侧「配置」面板填写,
或设置环境变量 XXX」。

接口:

| 接口 | 说明 |
|---|---|
| `GET /api/config` | 概览:`provider`(当前模型服务)、`providers`(每家一份,脱敏,含 `context_window`)、`search`(`{providers:[…]}` 搜索服务:含 `enabled`/`enabled_saved` 与共用的 key 状态)、`config_path`,外加当前生效三字段 `model`/`api_base`/`api_key_set`(顶栏等老读者) |
| `POST /api/config/active` | `{"provider"}`:切当前用哪家模型服务(下一轮生效) |
| `POST /api/config/providers/{name}` | `{api_key?, base_url?, model?, context_window?}`:保存这家模型服务设置(给了 key 先校验;给了 model 没给窗口就清掉旧窗口) |
| `DELETE /api/config/providers/{name}/api-key` | 清除这家模型服务本地保存的 key(回退到环境变量) |
| `GET /api/config/providers/{name}/models?base_url=` | 拉这家的模型列表(每项 `{id, context_window, type}`);`base_url` 可覆盖(还没保存的新地址) |
| `POST /api/config/search/{name}` | `{api_key?, enabled?}`:存联网开关(`enabled`);给了 `api_key` 就先校验,再写到**同名模型服务**上(凭据是一套) |
| `DELETE /api/config/search/{name}/api-key` | 清除共用的那份 key(= 清掉同名模型服务保存的 key;环境变量里的不受影响) |
| `GET /api/health` | 带 `provider` / `model` / `has_api_key` |

顶栏不显示模型名,只在缺 key 时显示警告按钮;模型名可从 `GET /api/health` 取到。
`launch.py` / `cli.py` 启动时打印的是「当前 provider label / 模型名」。

### 出站请求的 User-Agent

所有出站 HTTP 统一带 `settings.USER_AGENT` = `graphcode/<版本>`(版本取安装元数据
`importlib.metadata`,源码直接跑时是 `graphcode/dev`)。三个出口:

- **模型客户端**(`agent/llm.py`):`init_chat_model(..., default_headers={"User-Agent": ...})`
  —— openai SDK 默认发 `OpenAI/Python 3.x`,我们把它覆盖掉;
- **联网工具**(`agent/tools/web.py: tool_api_post`):`httpx.post` 的 headers 里带;
- **key 校验**(`config.py: verify_api_key`):`httpx.get(.../v1/models)` 的 headers 里带。

为什么:`httpx` 默认 UA 是 `python-httpx/0.28.x`、openai SDK 默认是 `OpenAI/Python 3.x`
—— 两者都不带我们自己的身份;不少网关/WAF 会按 UA 拦掉不像正常客户端的请求,出问题时
对方日志里也看不出是谁在调。注意 UA 只在**客户端构造时**读一次(模型客户端连
`default_headers` 一起缓存),改了 `USER_AGENT` 要重启进程才生效。

## 启动与分发(`launch.py` / `pyproject.toml`)

- 端口默认 **0 = 系统随机分配空闲端口**(同时开几个也不会撞车;先自己 bind 再把 socket 交给
  uvicorn,不存在「查完端口被抢走」的竞态),实际地址会打印出来;
- 服务真正启动(`uvicorn` 报告 started)之后才 `webbrowser.open`,不会出现浏览器先打开看到
  「无法连接」;没有图形环境(服务器/容器)时静默跳过,只打印 URL;
- `--port 8001` 指定端口(被占用会报错退出并提示去掉 `--port`)、`--host 0.0.0.0` 对外监听
  (`--host ::` 走 IPv6 双栈:`bind_socket` 按地址里有没有冒号选 `AF_INET6` 并关掉
  `IPV6_V6ONLY`,不然 macOS 默认只收 IPv6,而 `serve()` 拼给浏览器的地址是 `127.0.0.1`)、
  `--no-browser`(或环境变量 `GRAPHCODE_NO_BROWSER=1`)不自动开浏览器;
- **Ctrl+C 能真正退出**:收到 SIGINT/SIGTERM 时先置位进程级 `SHUTDOWN`(`api/runtime.py`),
  流式响应(`api/stream.py` 的 NDJSON 生成器)看到它以 0.2s 轮询粒度收尾返回;同时给 uvicorn
  配了 `timeout_graceful_shutdown=3` 兜底。以前生成器死等 `events.get()`,只要浏览器还挂着
  一条流连接,uvicorn 的优雅关闭就无限等它结束,表现是 Ctrl+C 没反应、只能 `kill -9`;
- `graphcode chat` 走终端交互(与网页端功能对应:/q 退出、/c 清空会话、/compact 压缩);
- **`graphcode version` 打印版本号 + 代码位置 + Python 解释器**。为什么连后两行一起打:
  本机常常同时存在「uv tool 装的分发」和「仓库 `.venv` 里的开发版」两个 `graphcode`,
  实测 PATH 里命中的是 `.venv` 那个、版本还比 PyPI 上的旧(0.2.1 vs 0.3.0),只报一个
  数字分不清跑的是哪份。版本号不在代码里写死:`graphcode/__init__.py` 用
  `importlib.metadata.version("graphcode-cli")` 读已安装分发的元数据(源码目录直接跑
  读不到时回落 `dev`),`release.sh` 的 `uv version` 只改 `pyproject.toml` 一处;
- `python -m graphcode` 等价于 `graphcode` 命令;`uvicorn graphcode.api.app:app` 直接起 API;
- 数据在 `~/.graphcode/`(`graphcode.db` + `config.json`),与项目目录无关,换工作区/重装都不丢历史。

分发名是 **`graphcode-cli`**(PyPI 上的 `graphcode` 已被别人占用),装完命令是 `graphcode`,
入口点 `[project.scripts] graphcode = "graphcode.launch:main"`。前端产物(`frontend/dist`)
在构建 wheel 时被放进包的 `graphcode/web/`(见 `pyproject.toml` 的
`[tool.hatch.build.targets.wheel.force-include]`),所以发版前必须先构建前端;
`frontend/dist` 在 `.gitignore` 里,靠 hatch 的 `artifacts` 配置才能进 sdist/wheel。
运行时由 `api/app.py` 的 `find_dist()` 先找 wheel 里的 `graphcode/web/`、再找仓库的
`frontend/dist/`;两处都没有时仍能起服务(只有 API),根路径会提示先构建前端。

安装与常用命令见 [README.md](README.md)。

## API 访问控制

`/api/chat` 能执行命令和改文件。CORS 决定浏览器能否读取响应,写操作需要在路由执行前
拦截。请求依次经过访问日志、`SecurityMiddleware`、CORS 和路由。

- 静态页面不包含会话数据。本机名和 IP 地址可以读取首页,`/assets/` 和站点图标允许
  GET/HEAD。浏览器请求这些文件时前端还没运行,要求它们带请求头会导致首页 200、JS 和
  CSS 403。地址栏清掉 token 后刷新也需要重新加载首页。
- 其余请求先检查 Origin 或 Referer 的协议、主机与端口。Vite 开发来源与 CORS 共用
  `VITE_ORIGINS`,只在本机放行。拒绝时不记录来源原文,避免 Referer 带出查询参数。
- 仅当连接来自回环地址且 Host 属于 `LOOPBACK_HOSTS` 时允许省略 token。非本机请求
  即使同源也必须提供有效凭据。显式提供的凭据始终用 `hmac.compare_digest` 检查,
  优先取 `X-Graphcode-Token`,兼容查询参数。传入 token 不豁免来源检查。
- 进程启动生成随机 token,可由 `GRAPHCODE_TOKEN` 覆盖。启动链接对参数做 URL 编码。
  首页设置 `Referrer-Policy: strict-origin`。前端读取入口参数后立即清掉地址栏参数,
  保存到当前标签页的 sessionStorage,存储不可用时保留内存副本。API 请求限定为同源。
- 原生 img 无法附带自定义请求头。缩略图进入视口才通过 `apiFetch` 取图片,灯箱打开时
  立即读取,用 Blob URL 展示,卸载时取消请求并释放 URL。按凭据区分图片缓存。
  用户上传的 data URL 仍直接展示。历史只保存原来的图片路径。
- `GRAPHCODE_INSECURE_API=1` 仅供隔离环境使用,会关闭整层检查。

`tests/test_security.py` 覆盖入口、静态资源、刷新、会话图片、来源校验、凭据与日志脱敏。

## 质量门禁(lint / 类型检查 / 测试 / CI)

本地和 CI 使用同一组检查命令:
`uv run ruff check` → `uv run ty check graphcode` → `uv run pytest` → 前端
`npm run typecheck` / `npm run build`。
Python 在 Ubuntu 和 Windows 上分别运行,前端在 Ubuntu 上独立构建。后端检查先建空的 `frontend/dist`,因为 Hatchling 在可编辑安装时也会检查打包目录是否存在。
本地先跑一遍是纪律:`ci.yml` 只在推 `main` / 开 PR / 手动 `workflow_dispatch` 时触发,
推别的分支不跑(同一提交在分支和 PR 上各跑一遍纯属浪费 runner);同一 ref 连着推时
`concurrency` 取消上一次未完成的,结论只看最新提交。

`ruff` 的规则写在 `pyproject.toml` 的 `[tool.ruff]` / `[tool.ruff.lint]`,`line-length`
按 120 列但**不卡 `E501`**:系统提示词(`agent/llm.py`)和 codemode 的工具说明
(`agent/tools/codemode.py`)是逐行写死在字符串里的,中文注释也常是一整句「为什么」,
硬折行只会让 diff 更吵。选 `E/F/I/B/UP/SIM/RUF` 而**不选** `ANN`、`BLE`:`ANN` 会把
全仓补类型注解那件事混进来(`ty` 已经在管类型),`BLE` 会把清理/收尾路径上故意用的
宽泛 `except Exception` 全标红(实测 52 处,写日志、关进程失败都不该打断主流程)。
`RUF001`~`RUF003`(易混淆字符)是给中文全角标点留的,`SIM105` 是给 `try/except/pass`
里那句「为什么忽略」的注释留的。

其余取舍:

- **`__init__.py` 放开 `F401`**:`agent/`、`storage/`、`jobs/` 的包入口只做统一出口
  (见各自 docstring),import 是故意「不用」的,否则每个文件都得维护 `__all__`;
- **`uv sync --locked`**:`uv.lock` 与 `pyproject.toml` 不一致时 CI 直接失败,不允许
  runner 上偷偷重锁;
- **ruff / pytest 在 `dev` 依赖组**(`uv sync` 默认装),版本由 `uv.lock` 锁死,本地与
  CI 用同一个 ruff 版本,不会出现「本地新规则、CI 旧规则」的差异;
- **`uv` 自己按 `.python-version` 装 Python 3.14**(硬门槛,见 README),CI 不用再
  `setup-python`;前端 job 用 Node 24,与开发机一致(vite 7 要求 ≥20.19 或 ≥22.12)。

## 测试层(`tests/`)

以前验证全靠 `/tmp/verify_*.py` 一次性脚本,跑完就删 —— 问题不是没法测,是**测过的
不变量没沉淀**:删某个 `if` 之前没人能跑一遍「这个分支以前踩过坑」。现在把这些
不变量写进 pytest 用例(不联网、不碰 `~/.graphcode/`)。

**隔离(`tests/conftest.py`)**:

- `GRAPHCODE_DB` / `GRAPHCODE_CONFIG` / `GRAPHCODE_LSP_ROOTS` 在 conftest **模块顶层**
  就设到临时目录 —— `storage/db.py` 在 import 时就按 env 建库开连接、`config.CONFIG_PATH`
  也是 import 时算的,fixture 里再改已经晚了。整个会话共用一个临时 SQLite(用例间用
  `sid` fixture 拿唯一会话 id,不撞号),会话结束 `pytest_sessionfinish` 删掉临时根目录。
- autouse `isolated` fixture:把 `HOME`、`config.DATA_DIR`、`artifacts.ARTIFACT_DIR`、
  配置路径指到 `tmp_path`,清掉真实 API Key 环境变量(否则测试会读到你本机凭据),
  重置全部运行时 ContextVar(工作区/会话 id/审批开关/停止信号/code mode/工具组…),
  清空通知。每个测试拿到 `isolated["workspace"]`(临时工作区)与 `sid`。
- `use_model` fixture:替掉 `agent.llm.model_for_effort`,返回按脚本吐
  `AIMessageChunk` 的假模型(`conftest.text_chunks` / `tool_chunks`),**不真调接口**;
  `make_graph` fixture:`build_graph().compile(checkpointer=InMemorySaver())`,组一份
  真图 + 内存 checkpointer,支持 `interrupt` / `Command(resume=...)`。

**覆盖的不变量**(按模块):

| 文件 | 钉住的「为什么」 |
|---|---|
| `test_permissions.py` | 路径级守卫(越界必定拦、`/tmp` 与 artifacts/memories 豁免、符号链接逃逸、`..` 逃逸)、工具名级开关、`forced_approval` 只认那一个 `tool_call_id`、path 规则优先于 tool |
| `test_paths.py` | `target_path` 先展开 `~` 再拼工作区(踩过的坑)、三种虚拟根与 `..` / `~` 拒绝、grep/glob 回显虚拟路径 |
| `test_history.py` | `ensure_tool_results` 补齐/清理(少一条 ToolMessage 就 400)、`invalid_tool_calls` 补 MALFORMED、`repair_empty_assistant` 占位、`pending_tool_call`、`group_messages` 不拆调用与结果、`split_history` 不切半组、旧参数截短/旧结果替身 |
| `test_text_and_tasks.py` | 截断/落盘 artifact 引用、图片 content-block 解析、token 估算、任务清单校验与渲染 |
| `test_config.py` | 脏配置归一化、saved > env > default 优先级、`fallback` 规则(同名/未启用忽略、与默认同名拒绝)、自动压缩比例只收整十档位、`fetch_models` 各家字段归一 + 按 id 去重取大窗口 |
| `test_storage.py` | 会话元数据/去重键幂等追加(节点重放不重复写流水)、按 turns 分页、zlib payload、用量累计(命中率)、`strip_reasoning_content` 只保当前 turn、checkpoint 只留最新 3 个 |
| `test_artifacts_images.py` | 内容寻址 idempotent、artifact_id 白名单防遍历/跨会话、登记后篡改拒绝、PNG/GIF/JPEG/WebP 头解析、图片按会话授权、符号链接不跟随 |
| `test_runtime_retry_notices.py` | `StopSignal` manual 与 queue_interrupt 分开撤销、`should_abandon` 只 True 一次、审批开关活对象、`resolve_workspace`、可重试错误分类、**吐过 chunk 后不重试**、通知去重/有界/归还顺序 |
| `test_skills_and_instructions.py` | frontmatter 冒号兜底、缺 description 跳过、同名来源优先级、斜杠命令展开/放行、渐进披露(正文不进提示词)、AGENTS.md 剥注释但保留代码围栏 |
| `test_tool_selection_and_usage.py` | 意图选组不误开、已加载组粘住、code_mode 替换直接工具但保留 delete、web 组受 key 开关控制;`context_usage` 优先用真实 usage 锚点、压缩边界后的旧锚点作废 |
| `test_long_task.py` | 假模型跑真实 worker 与 SQLite,覆盖续期上限、追加授权、断流、审批和队列竞争 |
| `test_graph_flow.py` | 用假模型跑真图:工具调用往返、审批中断→批准/拒绝、批量调用逐个弹窗、路径守卫关着也拦、停止中断、`user_input` 插队并清空、历史悬空工具调用先修复、空回复占位、步数预算暂停→继续/停止 |
| `test_compact.py` | `needs_compaction` 手动/自动阈值、`split_history` 完整组切分、压缩后 `RemoveMessage` + 保留段 + 摘要 + 历史落盘 + task_list 保留、摘要空内容报错 |
| `test_codemode.py` | Monty 沙箱真跑短脚本(读目录/读文件)、脚本里的写入单独一步并弹审批、拒绝后脚本停住且打印不出现、调用预算上限、host 函数与 stub 一一对应 |
| `test_snapshot.py` | `approval_payload` 白名单(不漏多余字段)、挂起识别、`records_to_turns` 的取消/暂停/运行中标记、worker 事件翻译去重 |
| `test_smoke.py` | 隔离本身:数据库/配置都在临时目录 |
| `test_db_migrations.py` | schema 版本号(新库直接标 v1)、老库自动迁移并保留数据、迁移幂等、迁移失败整步回滚(DDL 也回滚)、来自未来的版本拒绝打开、迁移不产生 backups 目录 |
| `test_security.py` | Host/Origin 校验(伪造 Host、跨站 POST、非本机 Host 无 Origin 均 403)、token 放行(头或 query)、vite dev 放行、静态资源和图片分开校验、`GRAPHCODE_INSECURE_API=1` 逃生门、启动 URL 带 token 且 token 不进日志 |
| `test_terminal.py` | WebSocket 握手拒绝跨站与错误 token、真实 shell 输入输出与退出码、运行文件、忙碌时拒绝、断开回收前台任务、不向自己的进程组发信号、数量上限、激活命令 |
| `test_observability.py` | 日志落到 `<DATA_DIR>/logs/graphcode.log` 并带 `[会话/run]` 前缀、幂等 setup、默认只收 INFO/终端只收 WARNING、`GRAPHCODE_LOG_LEVEL=debug` 放开、模型/工具/审批/压缩/HTTP 请求都在日志里留痕、**密钥与用户消息原文不进日志** |

**取舍**:不追求行覆盖率,只钉「改错就会坏、手动复现很贵」的边界(路径守卫、工具配对、
审批闸门、压缩切点、重试语义)。依赖真实模型/网络的路径(真接口、tsgo 下载)不在
单测里,仍用假模型图测 + 一次性脚本兜底。


## 数据安全(schema 版本与迁移)

`graphcode/storage/db.py` 用 `PRAGMA user_version` 标记已提交的业务表版本。
`_open_database()` 先打开业务连接,只设置连接级选项,再调用 `migrate_database()`。
如果库版本高于 `SCHEMA_VERSION`,直接拒绝启动。迁移成功后才切换 WAL、调用
`SqliteSaver.setup()`、恢复会话状态,最后清理 checkpoint 和回收空间。顺序很重要:
过去在检查版本前就建表并提交了状态恢复,即使最终报错,旧程序也把新库里的 running 改成了 stopped。

**新库和旧库共用 v1 基线**。未版本化且没有业务表的库直接创建四张业务表和会话索引,
与版本号一起提交。旧库的 v1 迁移会先补齐缺失的表和索引,再按需补 sessions 的 provider 和
code_mode。今后保留 v1 定义,新增版本只递增 `SCHEMA_VERSION` 并在 `MIGRATIONS` 注册
对应步骤。新库从 v1 继续执行相同的增量迁移,避免维护两份不同的最新结构。

**每步事务独立**。每次先 `BEGIN IMMEDIATE` 取得写锁,再读版本判断下一步。另一个进程
可能在两步之间完成升级,沿用锁外读取的旧版本会导致重复执行甚至写低版本号。调用方已有
事务时拒绝迁移,由调用方自行决定提交或回滚。迁移函数使用单条 `execute` 执行 DDL,
不能自行提交或使用可能隐式提交的 `executescript`。迁移、写版本号和 COMMIT 都在异常
处理范围内,即使延迟约束到提交时才失败,也会回滚仍然打开的事务并中止启动。

**恢复与备份**。升级失败只回滚当前步骤,之前成功提交的步骤保留,重启从最后提交的版本
继续。事务不能代替备份,但用户的库可能达到 5GB,自动复制会占用额外时间和磁盘空间。
需要时先停掉共用该库的进程,按 README 用 SQLite 的 `.backup` 备份并检查完整性。
迁移锁只协调升级步骤,不保证不同版本的应用可以长期同时读写同一个库。

**验证**。`tests/test_db_migrations.py` 用子进程验证导入时的真实启动顺序,用两个连接
验证首次和后续步骤抢锁时的版本检查,并覆盖新库建表、旧数据保留、幂等、拒绝接管外部事务、
提交失败回滚及跨版本续迁。

## 可观测性(日志)

**为什么要有**:用户报「这轮怎么没回」「工具怎么卡住」「为什么忽然压了上下文」时,进程里
谁也不说话 —— 终端关掉、服务重启,现场就没了。以前只有三处 `logger.warning`(skills /
capture / worker 提示图片失败),没有 handler 配置,等于把线索扔进虚空。现在统一落到
`<DATA_DIR>/logs/graphcode.log`(默认 `~/.graphcode/logs/graphcode.log`),一个文件就能按
`[会话/run]` 把一轮里的模型调用、工具执行、压缩、审批串起来。

**配置只在入口**(`common/logging_setup.py: setup_logging`):`launch.serve`、`cli.main`、
`api/app.py` 的 lifespan(`uvicorn graphcode.api.app:app` 直起也走这里)。库代码只
`logging.getLogger(__name__)`,不配 handler —— 否则同一进程里重复配置会每行打多遍。
`setup_logging` 幂等:摘掉自己上次加的 handler(close 掉句柄)再装新的,返回日志文件路径
(启动时打进终端)。

**格式与级别**:

```
2027-01-01 17:54:51,685 INFO    [sess-abc/9f3a2b] graphcode.agent.llm: 模型回复 1.2s: 输入 12000 / 缓存命中 9000 / 输出 850, 工具 read, grep
```

- `[会话/run]` 来自 `runtime.log_context()`:`session` 是 worker 线程里 `set_session_id` 设的
  会话 id;`run` 是 `_run_round` 每轮新生成的 6 位 run id(一次图执行一个)。两者都是
  ContextVar,**在写日志那一刻求值**(handler 上的 filter),取不到就写 `-` —— HTTP 请求
  线程没有会话,不能把 `current_session_id()` 的默认值 `cli` 当成真会话记进去(所以
  `_session_id` 的默认值从 `"cli"` 改成了空串,`current_session_id()` 对外行为不变)。
- 文件收 `INFO` 及以上(handler 自己不限,由 logger 级别过滤);**终端只收 WARNING 及以上**
  —— 终端是给用户看回答的,每条模型调用/工具都往上打会盖住结果。`GRAPHCODE_LOG_LEVEL=debug`
  让两边都放开(含 `logger.debug` 的清理失败、脚本错误细节)。
- 轮转 `LOG_MAX_BYTES`(2MB)× `LOG_BACKUPS`(3 份):正常一周使用不到几百 KB,轮转只为
  防某个循环刷日志把磁盘写满。`log_file()` 跟着 `config.DATA_DIR` 走(测试指到临时目录)。

多个 Web 和 CLI 进程共用文件。单进程的轮转锁无法协调其他进程,实测轮转后另一个进程
仍向 `graphcode.log.1` 追加。现在每条记录都先锁定同目录的 `graphcode.log.lock`,再打开
当前文件、检查大小、按需轮转并写入,关文件后释放锁。锁文件始终保留,避免轮转改名时锁住
不同文件。启动时建目录或打开文件失败会提示并降级到终端,不影响启动。

CLI 每条输入(含手动压缩)分配独立 run id。普通工具按约定的错误和取消回执区分结果,
Shell 和脚本内命令记录真实退出码,避免把命令打印的文本当成状态。HTTP 中间件在 ASGI
最后一块响应体发送成功后计时,中途断流单独记录,避免响应头刚发出就记录成功。

**记什么**(全在 `graphcode.*` logger 下,中文消息):

| 位置 | 事件 | 为什么值得记 |
|---|---|---|
| `api/worker.py` | `worker 启动: 审批/思考/工作区/模型服务/code_mode`、`本轮开始(新消息/恢复/压缩)`、`本轮结束 … 耗时 / 挂起原因`、`本轮执行出错`(带异常类型和调用位置)、`worker 出错`、`排队/插队消息入队` | 一次用户消息到哪去了、卡在哪个挂起点、耗时多少,这几行就够 |
| `agent/llm.py` | `模型回复 耗时: 输入 / 缓存命中 / 输出, 工具 名字…`;备用服务接管时 `首选 X 临时故障…切换到备用 Y` | 判断「为什么慢、为什么压缩」「是不是一直在烧未命中缓存」;fallback 用户不一定盯着界面提示 |
| `agent/retry.py` | `临时故障,第 N/M 次重试: 异常类型、HTTP 状态码` | 卡顿到底是限流、断网还是超时;重试默认静默 |
| `agent/graph.py` | `工具 <name> <ms> 完成/失败/取消`、`工具 <name> 抛错`、`审批通过/被拒绝/未决: <tool> rule=tool|path target=…` | 工具耗时;审批是审计记录(谁被什么规则放行/拒绝) |
| `agent/codemode.py` | `脚本内调用 <name> <ms> 完成/失败`、`脚本被拒绝(未执行)`、`脚本执行失败`、脚本内审批结论 | 脚本是黑盒,出问题时按这行对齐步骤边界 |
| `agent/compact.py` | `压缩完成(手动/自动, fork=是/否): 前→后 tokens, 摘要 N 条, 保留 M 条`、`压缩跳过`、`压缩失败: 摘要为空(诊断)` | 压缩换掉整个前缀(缓存必冷),压了多少必须留痕 |
| `api/app.py` 中间件 | `POST /api/... → 200 12ms`(写操作与 ≥400 的响应用 INFO,其余 GET 用 DEBUG);未捕获异常 `请求出错` + 异常类型、调用位置 | 前端每 1.5s 轮询一次状态/历史,全记会把有用的行埋掉;FastAPI 默认 500 不留日志 |
| `storage/*`、`jobs/*`、`notices.py`、`shell.py` | 以前 `except Exception: pass` 的地方:关键路径(收尾写状态、写界面流水、启动清理、清会话目录、停止后台任务失败)给 WARNING;预期内的清理/统计失败给 DEBUG(`exc_info=True`) | 静默吞掉的问题以前只能靠猜 |

**不记什么**(日志文件是明文躺在 `~/.graphcode` 下的,`config.json` 的 Key 权限 600,日志不能倒过来泄露):

- API Key、`Authorization` 头、配置值;
- 用户消息正文、提示词、思考内容、工具参数与结果原文 —— 只记长度 / 计数 / 工具名 / 路径 / 规则。
- 异常正文、异常链与源码。Pydantic 报错会回显参数,Monty 异常可能包含脚本内容。
  日志过滤器在格式化之前仅保留异常类型、数字状态码和调用栈文件名与行号。
  重试、备用服务和脚本拒绝也不拼接异常原文,避免脱敏前就把原文写进消息。)

**边界**:日志只在本地文件,不经网络上报;没有日志面板/接口(要看就 `tail -F` 或 `grep
'\[sess-abc/'`)。不引入第三方日志库(structlog / OpenTelemetry),标准库够用且零依赖。

**怎么用**:用户手上报问题时按顺序看 —— ① 终端提示的日志路径或 `~/.graphcode/logs/graphcode.log`;
② `grep '\[<session_id>/'` 拿到那一轮的 本轮开始/结束、模型回复、工具、审批、压缩;
③ 需要更多细节时 `GRAPHCODE_LOG_LEVEL=debug` 重启再看。

**验证**(`tests/test_observability.py`,24 个用例):日志落盘路径与格式、`[会话/run]` 前缀、
幂等 setup 不重复输出、handler 级别与轮转参数、`GRAPHCODE_LOG_LEVEL=debug` 放开、默认
INFO 看不到 debug;假模型 + 真图跑一遍,断言 `模型回复` / `工具 write` / `审批通过` /
`审批被拒绝` 都在文件里;压缩日志带前后 token;`_run_round` 的 本轮开始/结束 行共用同一个
run id;TestClient 打两个请求验证中间件(404 走 INFO、200 GET 只在 DEBUG、lifespan 记
`服务就绪`);另测双进程轮转、终端降级、异常脱敏、工具状态、断流和 CLI 分轮。ruff / ty(graphcode + tests)/ pytest 全部通过。

## 界面模式(精简 / 详细)

顶栏右侧的「精简 / 详细」按钮控制消息区怎么显示,**默认精简**;选择存在 `localStorage`
(`graphcode.ui.compact`),刷新后保持:

- **精简(默认)**:每条用户提问下只显示**最终答案**;思考链、工具调用、以及模型边干活边
  说的「我先看一下」都收进一个折叠块里。折叠块标题行有:
  - **标题**:运行中按阶段显示「**思考中** / **工具调用中** / **回复中**」(刚发出、或工具刚返回
    在等模型时也算「思考中」),结束后显示「**生成过程**」(文案在 `frontend/src/constants.ts`
    的 `PHASE_LABELS` / `PROCESS_LABEL_DONE`);
  - **呼吸灯**:运行中是蓝色小点缓慢呼吸,等待审批时变黄、节奏放慢,结束后是灰色暗点;
  - **步数指示器**:这一轮里工具调用的次数(如「3 步」);
  - **状态文案**:正在跑的工具名(等宽 + 主题色)/ `等待人工审批` / `已暂停,可继续运行` / `已取消`;
  - **实时预览**(运行中 / 待审批):固定 3 行高、左侧一条竖线,一次只放一类内容——
    最近几次工具调用(图标 + 工具名 + 参数 + 状态),或当前**正文**的末尾;
    **思考内容不出现在这里**,在思考阶段只显示「三个跳动的点 + 思考 N 字」;
  - **小结**(结束后):每个工具一张小胶囊(`$ bash ×42`、`✄ edit ×13`…,按次数从多到少)
    + `思考 N 字` + `说明 N 字`(都只是统计,不含内容);
  - 点标题、预览或小结展开:里面是思考块(**默认折叠**,点开才看到思维链)与工具卡片
  - 思考内容在 `groupExchanges` 之后仍然留在 `process` 里(点开能看),
    但 `livePreview` / `processSummary` 都不会把它当正文输出——预览里最多只有字数
- **详细**:原来的展示方式,思考块、每张工具卡、每段中间文字都平铺出来

> 布局注意:`.chat` 是纵向 flex 滚动容器,`.process` 有 `overflow: hidden`,若不给它
> `flex: 0 0 auto`,flex 收缩会把它压成只剩边框的 2px 细线(看起来像「完全没有这个样式」)。

### 最终答案怎么判定

一次提问后面可能跟着很多个 assistant 回合(每次模型调用一条,带思考 / 工具 / 文字)。
精简模式把**整个提问里最后一段非空正文**当成最终答案,而且它必须出现在**最后一次工具调用
之后**。运行中无法判断一段正文是不是最终答案(模型说完「我先看一下」才发起工具调用),所以
**运行结束前所有正文都只在折叠块里显示**,结束后最终答案才出现在框外。代价是精简模式下
最终答案不在框外逐字输出。

- 分组的纯函数在 `frontend/src/utils/exchanges.ts`(`groupExchanges` / `livePreview` /
  `processTitle` / `processStateText` / `processSummary`):输入 turns + 是否 live,输出
  `Exchange { user, process, answer, steps, runningTool, status, phase }`;
  `livePreview` 返回 `text` / `tools` / `thinking`(只有字数)三者之一,
  `processSummary` 返回 `{ tools: [{name,count}], reasoningChars, narrationChars }`;
- 窗口从中间开始时(分页只加载了后半段)前面的 assistant 回合归成一组(`user: null`);
- 流式期间每次 token 提交都会重新分组,`reuseExchanges` 按内容比较复用没变的组对象,
  只有正在变化的那一组重渲染(`ExchangeView` 是 `memo` 的);
- 判断都是纯函数、不依赖 React:10 组用例覆盖纯问答 / 思考 / 多回合 / 流式中 / 暂停 /
  待审批 / 取消 / 中间开头 / 并行工具 / 中断无答案。

## 摘要面板

`frontend/src/components/SummaryPanel.tsx` + `frontend/src/utils/summary.ts`。

原来摘要直接 `<pre>{summary}</pre>` 摊原文:模型写的 `## SESSION INTENT`、`**粗体**`、
`` `文件路径` `` 全都原样带出来,长摘要(几千字)读起来很累。现在做了两件事:

- **排版**:解析 Markdown 子集(不引第三方库)——`##` / `###` 标题、`- ` / `1. ` 列表、
  段落,行内 `` `code` `` 与 `**粗体**`。解析不出来的一律当普通文字显示,**绝不丢内容**。
  - 标题:`##` 是蓝色大写小标题(左侧竖线),`###` 是深色小标题;
  - 列表:无序用 `•`(`li::before`),有序保留**原文序号**(模型写 `5.` 就从 5 开始,
    不重新从 1 数);
  - `code` 用等宽小色块(`0.9em`,浅灰底 + 细边框),长路径 `word-break: break-all`;
  - 粗体里**还能嵌一层代码**:模型确实会写 `` **`cmd`** ``、`` **…`DEEPSEEK_API_KEY`** ``,
    所以行内解析是递归的(`bold` 节点里放 `parts`)—— 不递归的话那两个反引号会原样露出来。
- **头部**:压缩信息做成小胶囊(`自动压缩` / `776 条 → 摘要` / `400K → 238K`)再加
  「几节几行」,右侧「复制」把摘要原文(Markdown)写进剪贴板,「×」关闭。

面板宽 `min(680px, 88vw)`、高 `min(60vh, 560px)`,超了内部滚动;右对齐到「摘要 / 压缩」
按钮那一组(`.summary-panel.up { right: 0 }`),往左展开不会冲出窗口右边。
(曾经写的是 `left: 0`,面板会从按钮位置往右伸出 680px 跑到窗口外面。)

## Markdown 渲染:代码高亮与复制

助手回复走 `react-markdown` + `remark-gfm`,代码高亮用 **highlight.js**(Markdown 里经
`rehype-highlight`,底层是 lowlight 的同一套语言包),主题是 highlight.js 自带的
`styles/github.css`(和界面的 GitHub 浅色色板是同一套颜色)。主题在 `styles/markdown.css`
顶部 `@import` 进来而不是在组件里 import:同权重靠后的赢,放在样式表里位置确定,
不用赌打包顺序。

- **围栏代码块**:`components/CodeBlock.tsx: MarkdownPre` 覆盖 react-markdown 的 `pre`,
  包成 `.code-block` 外壳——上面一条工具条(左边语言名、右边「复制」),下面才是
  `<pre><code class="hljs language-xxx">`。高亮的 span 是 rehype-highlight 在 hast 上切好的;
  复制按钮要的**原始源码**是把 span 树的文本递归拼回去(高亮只是把源码切开,文本没变),
  再抹掉围栏自带的那一个结尾换行。
  - github.css 给 `code.hljs` 塞了 `padding: 1em` 和白底,要和这里的浅灰底打架,用
    `.markdown .code-block pre code.hljs`(权重 0,3,2)盖掉 `pre code.hljs`(0,1,2);
    内边距统一由 `pre` 出,否则高亮过的块会比没高亮的块多缩进一层(12px + 12px)。
- **没有语言标记的代码块不猜语言**(`detect` 保持关):实测开 `detect: true`,一段
  `npm install foo` 被判成 arduino、JSON 被判成 CSS、一行中文被判成 SCSS,颜色全是错的,
  比不高亮更干扰阅读。
- **工具卡里的脚本源码**(`code_mode` 的 Python 脚本,见「Code Mode(脚本模式)」)是纯文本,
  走 `utils/highlight.ts: highlight`(`highlight.js/lib/common` 加 dockerfile / dos /
  powershell,同一份语言表也交给 rehype-highlight)。返回的 HTML 已把源码里的 `<` `&` 转义过,
  直接塞进 innerHTML;用 `common` 子包而不是全量包,是为了不把上百个用不到的语言打进来。
  highlight 抛异常时退回转义后的原文,不让一张卡片把整页搞崩。
- **工具结果与参数的代码视图**(`components/ToolOutput.tsx`):以前 `read` 的输出是带 `N: `
  前缀的纯文本,看代码没有任何高亮。现在 `utils/toolOutput.ts` 把状态头和行号拆掉,按扩展名
  选语言(认不出就不上色,仍给行号);`grep` 的 content 模式按文件分组;`write` 显示写入内容,
  `edit` 掐掉 old/new 相同的头尾后显示删增行。审批弹窗用同一套高亮。
  - 任何一行对不上约定格式(报错、中段截断、其他输出模式)就退回原文,不能为了好看丢内容;
    `files.py` 改了输出格式时这里要跟着改。
  - `read` 整段高亮后再按行切开(跨行的 span 逐行重开),逐行单独高亮会让多行字符串丢颜色。
    从文件中段读时 highlight.js 看不到前文,起始处若在字符串或注释里颜色可能不对。
    `grep` 的命中行不连续,只能逐行高亮。
  - 行号放在 `::before`,选中和复制都不带行号。github.css 给 `code.hljs` 设的
    `overflow-x: auto` 必须盖掉,否则行号在横向滚动时会跟着滚走。
  - 折叠块展开时才渲染内容,超过 10 万字符不上色:打开会话不该为没展开的卡片付高亮开销。
- **复制**:`components/CopyButton.tsx` + `hooks/useCopy.ts`,写剪贴板在
  `utils/clipboard.ts`(先用 `navigator.clipboard.writeText`,失败退回隐藏 textarea +
  `execCommand`,从摘要面板里提出来给三处共用)。
  - **用户提问**:气泡左侧的图标按钮,复制 `parts` 里各段文本拼起来的原文(含开头的
    `/skill` 命令);按钮在气泡外、底部对齐,气泡不会被挤走。
  - **助手回复**:`Markdown` 底部一行图标加文字的「复制」,图标和正文左缘对齐,复制的是 **Markdown 原文**(不是渲染后的
    纯文本),粘回编辑器还能保住代码块、列表和行内代码。只有每次提问的**最终回复**带这个按钮
    (`utils/exchanges.ts: answerPart`,最后一次工具调用之后的那段正文),精简和详细模式一致:
    过程中穿插的说明没有复制的必要,一段一个按钮还会在工具卡之间撑出空行;这一轮还在
    运行时整轮都不带,免得复制到半截答案。
  - **代码块**:工具条右侧的「复制」,只要代码。
  - 按钮位置常占(`.msg-copy` 平时 `opacity: 0`),鼠标移进这条消息(`:hover`)或键盘
    聚焦(`:focus-visible`)才显形,`@media (hover: none)` 的触屏常显;点完显示「已复制」
    1.4 秒(`COPIED_MS`)。位置常占是为了不让按钮出现时把消息顶得跳一下。
    例外是最新一条回复(`:has` 判断后面没有别的助手回合):它的按钮常显,这是最常复制的
    一条,全藏起来看不出有这个功能。

## 输入区与焦点

`frontend/src/components/Composer.tsx`。

- **卡片式**:`.composer-box` 包住文本框和底部那一行按钮,文本框自己无边框;聚焦时整张卡片
  描蓝边 + 3px 微光(`:focus-within`),运行中(`.busy`)底色变灰提示现在不能输入;
- **自动增高**:`rows={1}` + effect 里每次内容变化先 `height:auto` 再量 `scrollHeight`,
  取 `min(scrollHeight, 220px)`(先归零才能跟着缩短回去),实测 1 行 26px → 5 行 112px → 清空 26px;
- **底部一行**:左回形针图标(透明按钮,悬停才浮出来)、中间提示文字(`Enter 发送 · Shift+Enter 换行`,
  生成中显示「生成中…」)、右「发送 / ■ 停止」(高 28px、圆角 8px,禁用时不会整块变淡而看不清字);
- **焦点归还**:一轮回答结束时(`busy = streaming || remoteRunning` 由 true 变 false)自动
  `textarea.focus()`,直接打下一句;页面首次打开也自动聚焦。
  - 只在「当前没人拿着焦点(`document.activeElement` 是 body)」或「焦点本来就在输入框上」时才抢;
    用户正在别处打字(比如侧栏配置输入框)就不打断他。
  - 这样发消息 / 停止 / 审批 / 继续运行 / 后台运行结束(轮询到 status != running)全都统一覆盖,
    不用在每个 action 里各写一遍 `focus()`。

## 后台任务(服务)

`bash` 工具要等命令结束且有 `BASH_TIMEOUT`(30s)超时,跑不了 `npm run dev` / `uv run uvicorn ...`
这类常驻服务。`graphcode/jobs/` 提供了一套后台任务机制:

| 工具 | 作用 |
|---|---|
| `job_start(cmd, name="")` | 在后台启动进程,立刻返回 job id / pid / 猜到的端口 / 首批日志(等约 1.2s 观察是否秒退) |
| `job_list()` | 列出本会话的 job(状态、pid、端口、运行时长、命令) |
| `job_logs(job_id, lines=50)` | 读最近输出 |
| `job_stop(job_id)` | 停止整棵进程树 |

实现要点:

- 普通命令、CodeMode 的 bash 和后台 job 共用 `jobs/process.py`。Windows 下用系统目录中的 `cmd.exe /d /s /c`，按 UTF-8 读输出。启动时先挂起，加入独立的 Job Object 再恢复，避免启动很快的子进程漏管。绑定失败时终止挂起进程，向调用方报错。
- Windows 主动停止使用 `TerminateJobObject`。另起线程等根进程退出，关闭带 `KILL_ON_JOB_CLOSE` 的最后一个任务句柄，防止后代占住输出管道导致日志线程无法读到 EOF。停止失败时保留任务，避免重启出第二份服务。Linux 和 Windows CI 用真实子进程持有临时库写锁来检查回收效果。
- POSIX 上每个 job 用 `start_new_session=True` 独立成进程组,所以 `npm run dev` 派生的 `node`/`vite` 子进程能一起收掉(SIGTERM → 等 `STOP_TIMEOUT`=3s → SIGKILL;以前注释里写 5s,实际代码里是 `min(timeout, 3.0)` 的硬编码,对不上);
- POSIX 上 `terminate_process` 判断的是**整个进程组**是否还活着(`killpg(pgid, 0)`),不是只看组长
  `proc.poll()`:组长 shell 退出后,`&` 留下的后台子进程还在同组里占着 stdout/stderr 管道,
  以前组长一退就直接 return,这些子孙永远收不掉(见下面 `bash` 的死锁);
- stdout+stderr 合并后由读线程持续收进**有界环形缓冲**(`jobs.MAX_LOG_CHARS`,默认 200K 字符),
  读管道按字符上限分段,超长单行只留尾部。旧实现按整行读取,只有一行时即使超过上限也不会淘汰。
  读取末尾日志从队尾取所需行数。遇到非法编码用替代字符,保留后面的输出;
- 启动观察只由管理器执行一次,等待日志线程最多 1.2 秒。这样秒退时能一起拿到退出码和最后一行日志。
  之前工具层又等一次,常驻服务要等约 2.4 秒。改后用 `sleep` 子进程实测约 1.21 秒;
- 端口是**启发式猜测**(`--port N`、`-p N`、`PORT=N`、`host:N`、`http.server N`),猜不到就不给链接;
- 登记表只有内存一份,进程退出时 `atexit` 统一终止所有 job(不留孤儿);重启服务后列表是空的;
- 删除会话会连带停掉该会话的 job;后台任务、工具输出落盘和研究用量共用 `current_session_id()`,所以不同会话互相看不到对方的 job;
- `job_start` 在 `settings.APPROVAL_TOOLS` 里:打开人工审批开关后,启动服务前也要用户点头(和 `bash` 一致)。

### 后台状态通知与中途指令

`common/notices.py` 给每个会话保留最多 32 条待消费状态,先缓存、再尽力推当前活流。
日志线程用 Python 3.14 的 `Thread(context=Context())` 显式隔离,避免常驻进程长期持有对话队列。
worker 按 session_id 订阅,所有后台状态只通过 `publish(job.session_id, ...)` 推送一次。
之前同时直发当前流,会导致重复通知。断流后队列丢弃事件,worker 退出时解绑订阅,待消费事实不丢。自然完成、非零退出、
手动停止分别通知,手动停止不会再追加一条「失败退出」。启动探针存活 + 猜到端口时
通知「可能就绪」,**不等于 HTTP 健康检查已通过**。

下一次 `llm_call` 把通知变成带 `graphcode_notice` 的 SystemMessage:不是用户发言,
不进入 user_input FIFO。失败只带最多 12 行 / 4000 字符末尾日志,完整日志仍按需
`job_logs`。模型失败或取消导致节点 update 丢弃时归还通知;成功写 checkpoint 后不重复
消费。界面历史新增只追加 `notice` 记录,回放为独立 system 回合,实时事件按同一 id
去重;精简模式的问答分组跳过系统回合。

**不会为通知自动另起模型请求**:避免服务反复退出造成无人值守 token 消耗。正在运行的
Agent 在下一次模型调用前感知;空闲会话在用户下一次提问/继续时感知。用户自己的中途
指令仍走已实现的「插队 / 稍后处理」FIFO,不另造通知队列。每轮退出时整体离开独立的 Context,无需手动逐个还原变量。

验证(临时 DB + 真实 job + 假模型):成功/失败/手动停止/可能就绪、跨线程实时事件、
日志摘要、会话隔离去重、主图工具循环注入、notice 历史幂等回放、取消归还均通过;
ty/tsc/build 通过。

Web 端(顶栏「服务」按钮 + 右侧抽屉,Esc 关闭):

| 接口 | 说明 |
|---|---|
| `GET /api/jobs?session_id=` | 列表(空 `session_id` = 全部) |
| `POST /api/jobs` | 手动启动 `{"session_id","cmd","name"}`,工作区取该会话的工作区 |
| `POST /api/jobs/{id}/stop` / `restart` | 停止 / 按原 cmd+cwd 重启(`restarts` 计数) |
| `GET /api/jobs/{id}/logs?lines=` | 最近输出 |
| `DELETE /api/jobs/{id}` | 从列表移除(在跑的会先停掉) |

抽屉里还能看到:运行状态圆点(运行中/已退出/已停止 + 退出码)、pid、运行时长、端口与可点的
`http://127.0.0.1:<port> ↗` 链接、展开的日志(1s 轮询,新日志自动滚到底),以及自己手动启动
服务的输入框。顶栏按钮上的角标显示「运行中/总数」。

## 模型与只读网络调用的重试

`agent/retry.py` 给主模型、摘要、研究子代理共用一套流式重试策略。只把连接/读写超时、
408、429、500、502、503、504 当临时故障;400 参数错误、权限错误、用户取消不试。
`MODEL_RETRIES=2` 是**额外**两次,指数退避 + jitter,模型和联网工具共用可重试的 HTTP 状态码集合,退避时直接等待停止事件,省去定时轮询。

关键边界是**只在任何 chunk 交付前重试**:首片 token/tool_call 已交给调用方后断流,
必须原样抛错,不能重开流再生成一遍,否则界面出现重复文本、工具副作用也可能重复。
工具侧不统一套自动重试:write/edit/delete/bash/jobs 有副作用,web_search/web_fetch
已有取消感知的 HTTP 状态码退避,再套一层会放大真实请求数。

验证(假流 + 真实 llm_call):首片前 ConnectError 第二次恢复、429/5xx 可试、400 不试、
首片后不重复、最多 1+2 次、用户取消不试,均通过;`uv run ty check graphcode` 通过。

## Provider fallback(显式备用服务)

配置弹窗可设 `fallback_provider` + `fallback_enabled`,默认关闭。备用不能选新会话默认那家
(接口直接拒绝,以前回「已保存」、读配置时又悄悄丢掉);把备用那家设为默认时一并清掉,免得
换回默认后备用自己又生效。首选流的重试耗尽、
且尚未交付任何 chunk 时,`llm.stream_model_with_fallback` 才用 ContextVar 临时绑定
备用 provider 重开;不会修改全局默认或 sessions 表里的永久 provider,下一轮仍从
用户首选开始。切换通过 worker 的 runtime 事件队列发 `provider_fallback`,前端在
对话里保留「A → 备用 B(模型名)」提示,不能静默跨模型。

只在临时连接/超时/429/5xx 时切换;参数/认证错误、取消、首片后断流都不换。备用缺
Key 明确报错。主图与研究子代理共用模型流策略;摘要属于辅助压缩调用,失败保留
原有取消/降级路径,不在这里偷偷换前缀。

验证(隔离 config/db + 假模型):显式开关、首选耗尽后切换、事件、永久配置不变、
首片后禁切换、备用缺 Key 报错、API 非法服务/未选择服务均通过;ty/tsc/build 通过。

## 虚拟文件路由(workspace / artifacts / memories)

借鉴 DeepAgents `CompositeBackend` 的前缀路由,但**仍只有一个本地后端**。所有文件工具
和 `agent/permissions.py` 本来就共用 `common.paths.target_path`,虚拟根只在这里加一次:

| 虚拟根 | 实际目录 | 会话边界 |
|---|---|---|
| `/workspace` | `runtime.workspace()` | 当前会话工作区 |
| `/artifacts` | `artifacts.session_dir(current_session_id())` | 每个会话隔离 |
| `/memories` | `config.DATA_DIR/memories` | 用户级长期笔记 |

虚拟根下的 `..` / `~` 直接拒绝,防止「看着在根内、实际越界」;真实符号链接仍由
`outside_workspace().resolve()` 与原有审批处理。`/artifacts` 和 `/memories` 加入免审批
根,**不代表整个 ~/.graphcode 都可写**(配置、数据库不在豁免里)。grep/glob 回显虚拟
路径,支持 `glob("/memories/*.md")`,模型下次能用同一路径读取。

这不是允许模型自由写长期记忆:系统提示词明确只存用户认可的持久事实,不存密钥或临时
任务。没有自动记忆检索、向量库或每轮自动更新。

验证(临时 DATA_DIR/工作区 + 真实文件工具/审批):三种根读写、grep/glob、虚拟回显、
A/B 会话 artifacts 隔离、越界拒绝、审批一致、普通相对/绝对/~ 路径回归均通过;ty 通过。

## 轻量任务清单(P2)

`agent/tasks.py` + `agent/tools/tasks.py` 提供 `task_write` / `task_clear`:最多 12 项,
每项 id/content/status/note,状态只有 pending / in_progress / done,最多一个进行中,
正文与备注各最多 160 字符。只记录当前用户请求的执行状态,不做项目看板、依赖图、
自动排期或每轮强制更新。

为什么放 checkpoint 而非 messages 表:清单是**当前快照**,不是聊天发言;压缩后仍需
知道剩余步骤,流水只追加也不能用「更新旧清单消息」伪造当前状态。工具返回结构化
快照,由 tool_node 原子写入 `state.task_list` 并发 `task_list` 事件;非法整体替换
保留旧态。已有清单时 llm_call 注入一条固定 id 的内部 SystemMessage(原位替换),
不写界面流水。详情/轮询 API 与实时事件共用同一快照,SessionTools 以折叠面板只读
展示,完成或放弃必须 task_clear。

界面:输入区工具条右端一个「清单 n/m」按钮,点开是向上弹的只读浮层(`.task-list-panel`)。

**踩过的坑(面板是透明的)**:浮层原本 `background: var(--surface)`,而 `--surface` 这个 CSS
变量从头到尾**没在 `:root` 里定义过** —— `var()` 找不到变量时整条声明在计算值阶段失效、
退回 `transparent`,所以面板没有底色:背后的聊天正文、「稍后处理」按钮直接透上来叠在清单
文字上(用户截图一见即知)。同一个坑还坑了选中的导航项(`.config-nav-item.active`)和
配置页卡片(`.settings-card` 的 `--surface-raised`),它们也一直是透明的。
现在 `:root` 里定义了两个「面」色(`--surface` / `--surface-raised`,浅色主题都是 #ffffff:
浮在带底色区域之上的纯白面;卡片本身必须白,它里面的 `.config-meta` 才看得出是灰底),
三处一起修好。以后加 UI 配色**先在 `:root` 定义再 `var()`,并且给必要的 fallback**
(`--amber` 那样写 `var(--amber, #d29922)` 就不会静默失效)。

验证(临时 DB + 真实主图/工具节点 + 假模型):创建/更新、一个进行中约束、重复 id
保留旧态、压缩恢复、提示注入、明确清空、详情与轮询快照均通过;ty/tsc/build 通过。
透明问题用 Chromium 实测确认:修前 `var(--surface)` 解析成 `rgba(0, 0, 0, 0)`,
修后 `.task-list-panel` / `.settings-card` / `.config-nav-item.active` 的背景都是
`rgb(255, 255, 255)`。

## 工具

`graphcode/agent/tools/`:

| 工具 | 作用 | 关键参数 |
|---|---|---|
| `research_task(task)` | 只读研究子代理 | 独立上下文,只返回报告与证据;不写主会话 checkpoint |
| `bash(cmd, timeout=30)` | 执行 shell 命令 | `timeout` 默认 30s、上限 600s;输出超 `MAX_OUTPUT` 落盘 |
| `ls(path=".")` | 列目录(目录名带 `/`) | |
| `read(path, offset=1, limit=2000)` | 读文本文件 | 第一行是状态头 `@@ lines A-B of TOTAL \| next offset N @@`;一页还受 `MAX_OUTPUT` 字符预算限制 |
| `write(path, content)` | 写/覆盖整份文件 | 不需要先读 |
| `edit(path, old_text, new_text, replace_all=False)` | 精确替换 | `old_text` 必须是原文(别带行号/状态头) |
| `delete(path)` | 删文件或目录(递归) | 不可恢复,在 `APPROVAL_TOOLS` 里 |
| `grep(pattern, path=".", include="*", output_mode="content", max_count=200, ignore_case=False)` | 正则搜索 | 三种输出模式;`max_count` 默认 200 |
| `glob(pattern, path=".")` | 按名字找文件(按 mtime 倒序) | 不含 `/` 的模式匹配**任意深度**;支持 `{a,b}` |
| `web_search` / `web_fetch` | 见下文「联网工具」 | |
| `job_start` / `job_list` / `job_logs` / `job_stop` | 见下文「后台任务(服务)」 | |
| `code_mode(code)` | 脚本模式下代替文件与 shell 工具 | 见「Code Mode(脚本模式)」 |

### 只读研究子代理(research_task)

借鉴 DeepAgents「子图作为工具 / 上下文隔离」,但**不替换主图**。`agent/research.py`
编一个不带 checkpointer 的小图,主 Agent 通过普通工具调用启动它;子图只拿
`ls/read/grep/glob/web_search/web_fetch` 白名单,拿不到 write/edit/delete/bash/jobs,
也不能审批或修改文件。子代理只返回紧凑报告(代码给路径行号、外部资料给 URL),
其全部搜索/读取原文不进主会话历史或界面流水;报告超过 `RESEARCH_MAX_OUTPUT`
仍走 artifacts 落盘。预览直接使用研究上限,避免通用的 30K 阈值覆盖 12K 的研究阈值。
实测 15,000 字符报告落盘完整,主图只收到首尾各 6,000 字符及说明。

`ResearchState` 显式声明 `llm_calls`。基础 `MessagesState` 只保留消息,导致每轮读到
的计数都是零。用持续请求只读工具的假模型把预算设为 2,修复前调用 4 次才撞上递归限制,
修复后调用 2 次就停止,不会再执行最后一次请求的工具。

为什么不用 `create_deep_agent`:主图已有 FIFO 队列、审批、路径守卫、流式事件、
缓存灯等业务逻辑,整体替换的回归面大于收益。子图模型用量通过
`common.runtime.current_session_id()` 记回主会话 `session_usage`,但 thread_id 使用
`<session>:research:<uuid>` 隔离,避免污染 checkpoint。`tool_node` 现在把
RunnableConfig 传给工具,便于后续运行时上下文扩展;worker 设置/恢复 session ContextVar。

验证(临时 SQLite + 假模型):只读白名单、真实子图工具循环、主图调用 research_task、
主上下文只有报告、子图无 checkpoint、模型 usage 累计均通过;`uv run ty check graphcode`
通过。

几个刻意的设计(用真实会话的数据定下来的):

- **read 的状态头**:给 `next offset` 模型不用自己算下一页从第几行开始;状态头之前的任何说明都
  不属于文件内容 —— `edit` 的 `old_text` 不能带行号前缀也不能带状态头(docstring 写清楚了)。
- **read 的一页受字符预算约束,而且状态头不能撒谎**(`read_window`):一页同时受 `limit`(行数)和
  `MAX_OUTPUT`(字符数)限制,按行累加、放不下就在**完整行边界**停,头里报真实的 `end` 与
  `next offset`,末尾补一句「stopped at line N … output size limit」。以前是先取 `limit` 行再交给
  `truncate_output`,中段被挖掉后头里还写着「lines 1-1200」(假的),而且那份内容还白写一份
  artifact(内容是带行号文本,再 `read` 回来会叠行号)。单行本身就超预算时只给它开头一段,
  头里写 `truncated mid-line | N of M chars` —— 没有任何 offset 能取到剩下的部分。
- **read 的边界反馈**:空文件 / `offset` 越界 / `limit < 1` 各给明确报错(以前一律 `(empty)`,
  分不清是空文件还是越界)。
- **grep 三种输出模式**:`content`(默认,`path:line: 文本`)、`files_with_matches`、`count`;
  `max_count` 超了在末尾明说 `... stopped after N results`。实测无上限的 grep 一次能吃掉几万
  token(还会把自动压缩提前触发)。
- **glob 的深度语义**:`*.py` 匹配**任意深度** —— 模型写 glob 时想的是递归,pathlib 的
  `root.glob("*.py")` 只匹配顶层,模型只好再补一次 `**/*.py` 白跑一轮。含 `/` 的模式相对
  `path` 匹配;支持 `{a,b}`(用 `wcmatch`)。
- **bash 的 `timeout`**:以前 30s 写死,45 秒的测试会被直接杀掉、只能改 `job_start`;
  现在按次传,上限 600s(仍建议常驻进程用 `job_start`)。
- **bash 退出时清理整个进程组,且不在读线程活着时 close 管道**:模型常写
  `chrome ... & sleep 4; curl ...` 这种「后台起进程再查一下」的命令。组长 shell 跑完就退了,
  但 `&` 的子 shell/Chrome 还留在同组里占着 stdout/stderr 管道 —— 读线程等不到 EOF,
  主线程 `pipe.close()` 又去等读线程持有的缓冲锁(`_io_TextIOWrapper_close →
  _enter_buffered_busy`),worker 线程永久死锁,前端一直转圈、点「停止」也只显示「正在停止…」。
  现在不管命令怎么结束(正常/超时/取消)都 `terminate_process` 清掉整组子孙,`close()` 只在
  读线程已退出时调用。实测修复后:带后台残留的命令 0.27s 返回、取消 0.33s 返回、`timeout=1`
  1.01s 返回,且都不留 `sleep` 孤儿进程。
- **`ls` / `delete`**:以前只能 `bash ls` / `bash rm`。`delete` 在 `APPROVAL_TOOLS` 里,
  开了人工审批要用户点头(弹窗额外写一句「删除后无法恢复」)。

## 联网工具

两个工具都调用 DeepSeek 工具 API,key / 地址取的是**搜索服务**那份 —— 也就是 DeepSeek
模型服务的 key / 地址(`config.search_api_key()` / `search_base_url()`,见「搜索服务」一节;
环境变量还是 `DEEPSEEK_API_KEY` / `DEEPSEEK_API_BASE`)。模型切到本地 omlx 或 Kimi Code
时联网工具照样能用(搜索跟模型服务无关);**没开联网(没 key,或用户显式关掉)时这两个工具
不绑给模型**(见 `active_tools`)。Kimi Code 端点自带联网搜索,但那个走 Responses API 的
内置工具(Codex 那边填 `web_search = "live"`),我们没接,所以选了 kimi 又没配 DeepSeek
key 时就没有联网工具。

| 工具 | 接口 | 参数 |
|---|---|---|
| `web_search` | `POST /v1/tools/search` | `query`(支持 `site:` / `-site:` / `lang:` / `after:` / `before:` / `"精确短语"` 等语法)、`count` 1–50、`need_content` 是否带网页正文、`ori_question` |
| `web_fetch` | `POST /v1/tools/fetch` | `url`(HTTP/HTTPS,≤8192 字符) |

- `web_search` 返回每条结果的标题、URL、站点、发布时间、权威性、排序分、`snippet`(短摘要)与 `summary`(长摘要,给模型阅读);`need_content=true` 时附带正文,输出量明显变大。
- `web_fetch` 返回 `title` + Markdown 正文(超过 `settings.MAX_OUTPUT` 时截断,完整内容落盘,见「工具输出落盘与旧结果替身」)。
- 图片搜索(`text_to_image` / `image_to_image`)未暴露给模型。
- 搜索和抓取先检查响应结构。即使 HTTP 200 也可能返回数组或错误字段类型,不能让一次异常响应导致整页结果渲染失败。
- 请求在后台线程执行,主线程轮询停止信号:点停止可立即返回(不必等请求超时);后台请求随超时/进程结束收尾。
- 按文档建议对 HTTP 408 / 429 / 5xx 退避重试(`settings.WEB_RETRIES`,默认 2 次,仅只读请求重试);402 余额不足直接报错。
- 费用:Search 与 Fetch 均按成功请求计费(每 1,000 次 5 元),限速 Search 100 QPS、Fetch 25 QPS(账号级)。

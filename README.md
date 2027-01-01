# graphcode

跑在自己电脑上的极简编码 Agent：在浏览器里跟它说话，它就能读你的代码、改文件、执行命令、查网页。

会话与历史都存在本机（`~/.graphcode/`），只有对话内容发给模型。

## 能做什么

- **会干活**：执行 shell 命令、列目录、读/写/改/删文件、正则搜索、glob 找文件；联网搜索与抓网页；起/看日志/停后台服务（`npm run dev`、`uvicorn` 这类）。
- **能看图**：粘贴或拖拽图片（JPEG / PNG / GIF / WebP，一条消息最多 6 张）。
- **会思考**：思考强度可选「关 / 低 / 高 / 最高」，思维链以可折叠块展示。
- **精简界面**（默认）：只显示提问与最终答案，调工具的过程收进折叠块；顶栏可切「详细」。
- **多会话并行**：几个会话可以同时跑，切走不会停掉上一个，回来接着看实时进度。
- **人工审批**：可要求执行命令 / 写文件前先问你；工作区之外的写、改、删**始终**要你批准。
- **项目说明书**：工作区里的 `AGENTS.md` 自动塞进系统提示词，按项目调教它。
- **技能（Skills）**：按 [Agent Skills](https://agentskills.io) 标准写的 `SKILL.md` 放进 `.agents/skills/` 或 `.graphcode/skills/`，模型按描述自己决定要不要读完整指令。
- **上下文管理**：用量条实时显示占用并自动压缩旧历史（到 40%），也能手动压缩；界面上翻不到的旧对话不会丢。
- **AI 辅助**：自动给会话起标题、输入框补全（灰字），都能在「配置」里关掉。
- **可暂停、可续跑**：停止会真的中止当前命令并保留现场，点「继续运行」接着来；重启服务后也还在。

## 安装

需要 [uv](https://docs.astral.sh/uv/)（Python ≥ 3.11）和一个模型服务的 API Key（DeepSeek，或 Kimi Code，或本地跑的模型服务）。

```bash
uv tool install graphcode-cli   # 从 PyPI 安装
graphcode                       # 启动:随机空闲端口 + 自动打开浏览器
```

> PyPI 上的分发名是 **`graphcode-cli`**（`graphcode` 已被占用），装完后的命令仍然是 `graphcode`。

常用参数：

| 命令 | 说明 |
|---|---|
| `graphcode` | 起本地 Web 界面（默认），自动开浏览器 |
| `graphcode --port 8001` | 指定端口（被占用会直接报错退出） |
| `graphcode --host 0.0.0.0` | 对外监听（局域网 / 容器里用） |
| `graphcode --no-browser` | 不自动开浏览器（也可 `GRAPHCODE_NO_BROWSER=1`） |
| `graphcode chat` | 在终端里交互（`/q` 退出、`/c` 新会话、`/compact [重点]` 压缩） |

## 配置模型服务与搜索

点左下角「⚙ 配置」打开配置弹窗，左栏分两组：

- **模型**：选聊天用哪家（DeepSeek / 本地模型 / Kimi Code），填 API Key、接口地址、模型；
  这里改的是**全局设置**（每家一份凭据 + 「新会话默认」用哪家），单个会话用哪家在对话下方的工具条里切；
- **搜索**：**启用联网** 的勾选框（`web_search` / `web_fetch` 要不要暴露给模型）+ API Key。

**凭据是一套**：搜索用的就是 DeepSeek 那份 API Key —— 在「模型」或「搜索」哪边填都行，
一边填好另一边就不用再填（清 Key 也是两边一起清）。模型切到本地也能用 DeepSeek 的搜索。
**只要填了 DeepSeek API Key，联网就默认是开的**；把「启用联网」的勾去掉，`web_search` /
`web_fetch` 就不再暴露给模型（模型根本看不到这两个工具）。

两种方式，**弹窗里保存的优先**：

1. 弹窗里粘贴 Key →「保存」（会先校验，无效会被拒绝）。存在 `~/.graphcode/config.json`（目录 700、文件 600）。
2. 环境变量：`export DEEPSEEK_API_KEY=sk-...`（弹窗里 Key 输入框下面那行会显示当前用的是哪儿的 key）。

| 服务 | 默认接口 | 默认模型 |
|---|---|---|
| DeepSeek | `https://api.deepseek.com` | `deepseek-flash` |
| 本地模型 | `http://127.0.0.1:8000` | `Qwen4-35B-A3B-UD-Q4_K_XL`（本地 OpenAI 兼容服务，omlx / llama.cpp / vLLM 都行） |
| Kimi Code | `https://api.kimi.com/coding` | `k3.2-flash`（会员订阅制编程套餐；海外接口把域名换成 `api.kimi.ai`） |

**模型**那一栏：打开弹窗时会自动从服务商的 `/v1/models` 拉列表，拉到了就是下拉框，选项后面
标着这个模型的上下文窗口（如 `export · 32.8K`）；拉不到（服务没起、没填 key）就手打模型名。
选中哪个模型，上下文用量条和自动压缩阈值就按它自己的窗口算（不会一律按 1M）。

本地模型用 `LOCAL_API_KEY` / `LOCAL_API_BASE` / `LOCAL_MODEL` 环境变量，Kimi Code 用
`KIMI_API_KEY` / `KIMI_API_BASE` / `KIMI_MODEL`。在弹窗里点「设为新会话默认」，之后新开的
会话就用那家（下一轮生效）。

**每条会话可以各用各的模型服务**：对话下方工具条的「模型」下拉切的是**当前会话**用哪家
（只影响这一条，下一轮生效）；换家以后模型名和上下文窗口（用量条、自动压缩阈值）一起跟过去。
配置弹窗里设的只是**新会话的默认值**。

Kimi Code 的 key 在 [Kimi Code 控制台](https://www.kimi.com/code/console) 里建（最多 5 个，
只在创建时显示一次）；用什么模型取决于会员档位，弹窗里的下拉会把当前 key 能用的模型都列出来。
接入第三方工具时官方要求保持工具的真实身份标识，别去改 `User-Agent`。

## 使用

界面左边是会话，右边是对话。

### 左侧栏

- 顶部**工作区 + 新会话**：显示当前工作区（点开选目录），下面是「＋ 新会话」。
- 中间是会话列表，**按工作区归拢**。每张卡片：标题 + 时间；圆点表示状态（蓝色脉动 = 正在运行，黄色 = 有挂起任务可以继续）；后台会话在等人工审批时会显示「待审批」。悬停在卡片上才出现 `×` 删除。
- 底部「⚙ 配置」：打开配置弹窗 —— 模型服务（DeepSeek / 本地模型 / Kimi Code）的 Key / 地址 / 模型、搜索（联网开关 + 共用的 DeepSeek Key），以及两个 AI 辅助开关。

### 输入区

- `Enter` 发送、`Shift+Enter` 换行；`📎` 或粘贴 / 拖拽加图片。
- **运行中也能发消息**：`Enter`（或「稍后处理」按钮）= 排队，等当前回复完成再处理；
  `⌘/Ctrl+Enter`（或「优先处理」按钮）= 插队，请求当前步骤尽快收尾。消息始终按
  **发送顺序**处理，插队只让等待批次提前开始，不会越过更早的排队消息；连续插队也
  不会反复中断。等待中的每条消息显示处理顺序，并可单独点「撤销」；开始交接后不能
  撤回。撤销插队只取消加速请求，不会取消你另外点的「停止」。轮到消息时，占位原位
  换成正式消息。发送后平滑跟随到新气泡；正在向上阅读历史时不打断当前滚动位置。
- 打 `/` 弹出**技能菜单**（见下面「技能（Skills）」）：`↑` `↓` 选、`Enter` / `Tab` 确认、`Esc` 关闭；选中后输入框变成 `/技能名 `，接着写要问的话即可。
- 打字停顿后会冒出**灰色补全**：`Tab` 或光标在末尾时按 `→` 接受，`Esc` 忽略。
- 一轮回答结束后焦点自动回到输入框，可以直接打下一句。
- 输入框下方的工具条是**会话级设置**：人工审批开关、**模型服务**（这条会话用哪家）、思考强度、`📝 摘要`、`🗜 压缩上下文`。

### 它有哪些工具

工具由模型自己决定用哪个，不用你点名：

| 工具 | 作用 |
|---|---|
| `research_task` | 把独立调研交给只读子代理，返回紧凑报告与代码/网页证据，不继承大量搜索原文 |
| `bash` | 执行 shell 命令（默认 30s 超时，可传更长，上限 600s） |
| `ls` / `glob` / `grep` | 列目录 / 按名字找文件 / 用正则搜内容 |
| `read` | 读文本文件（分页，第一行给出当前行范围与下一页的 offset） |
| `write` / `edit` / `delete` | 写整份文件 / 精确替换 / 删文件或目录 |
| `web_search` / `web_fetch` | 联网搜索 / 抓网页正文（只在「配置 → 搜索」开了联网时才有） |
| `job_start` / `job_list` / `job_logs` / `job_stop` | 起后台常驻进程、看列表、看日志、停止 |

输出过长的工具结果会截断显示，完整内容落盘在 `~/.graphcode/artifacts/<会话>/`，结果里会给路径让它自己去读。

### 技能（Skills）

按 [Agent Skills](https://agentskills.io) 标准写的目录就是技能：一个目录 + 一份 `SKILL.md`（YAML 头写 `name` / `description`，正文写怎么干这件事）。

```
~/.agents/skills/web-research/      ← 用户级（对所有工作区生效）
├── SKILL.md
└── helper.py
<工作区>/.agents/skills/pdf/         ← 项目级（同名时覆盖用户级）
└── SKILL.md
```

可用的位置（按优先级从低到高）：`~/.agents/skills/` → `~/.graphcode/skills/` → `<工作区>/.agents/skills/` → `<工作区>/.graphcode/skills/`。

系统提示词里**只列名字和描述**，正文由模型自己用 `read` 去读 —— 所以装一堆技能也不会把上下文撑爆；`SKILL.md` 旁边的脚本和参考文档，技能正文里写相对路径就行。`name` 不合规范只会告警仍然加载，缺 `description` 的技能会被跳过（模型没有别的依据知道什么时候该用它）。

#### 斜杠命令

明确知道要用哪个技能时，不用等模型自己发起 `read` —— 在输入框里打 `/`：

- 弹出当前工作区可用的技能菜单，按名字和**描述**一起搜（`/翻译` 能翻出描述里写了翻译的技能；`/research` 命中 `web-research`）；
- 选中后输入框变成 `/技能名 `，后面接着写你要说的话，例如 `/web-research 帮我调研上海的天气`；也可以只发这一条命令；
- 发送时该技能的 `SKILL.md` 正文会被自动带进这条消息，模型直接照着做；
- 聊天记录里这条消息开头的 `/技能名` 会显示成蓝色芯片（正文不显示，只展开给模型看）；会话标题取你真正说的那句话；
- 名字对不上任何技能的 `/xxx`（比如 `/usr/bin/python 报错了`）按普通消息原样发出。

### 人工审批

默认**关**。打开后，`bash` / `write` / `edit` / `delete` / `job_start` 每次执行前都会弹出确认窗口，点「允许执行」才真的跑，点「拒绝」则告诉模型换个做法（开关本身不受影响，只针对这一次）。

另外有一条**始终生效**的守卫：写 / 改 / 删的目标落在工作区之外时一定要你确认（与上面的开关无关；临时目录除外）。弹窗里会写清目标和当前工作区两条路径。

### 工作区

每个会话可以有自己的工作目录，在左侧栏顶部切换，**下一轮生效**。侧栏按工作区把会话分组，所以换项目只要换工作区。

### 模型服务（会话级）

输入区工具条的「模型」下拉：这条会话用哪家（DeepSeek / 本地模型 / Kimi Code），**只影响当前会话、下一轮生效**。换家以后模型名和上下文窗口（顶栏用量条、自动压缩阈值）一起换。新会话用配置弹窗里的「设为新会话默认」那家。

### 思考强度

输入区工具条的「思考」下拉：关 / 低 / 高 / 最高（默认「高」）。简单问题选「关」最快；复杂任务开高。「关」是真的不思考（不产生思维链）。

### 精简 / 详细（界面模式）

顶栏右侧切换，默认「精简」：每条提问下只显示最终答案，思考和工具调用收进一个折叠块——折叠块标题会显示当前阶段（思考中 / 工具调用中 / 回复中）、用了几个工具、以及几行实时预览。切到「详细」就是把思考链、每张工具卡、每段中间文字全部平铺。选择会被记住。

### 后台服务

顶栏「▶ 服务」打开右侧抽屉：Agent 用 `job_start` 起的常驻进程（`npm run dev`、`uvicorn` 之类）都在这里——运行状态、pid、运行时长、可点的 `http://127.0.0.1:<port>` 链接、日志（新日志自动滚到底）、停止 / 重启；也可以自己手动起一个。

### 数据存在哪

| 路径 | 内容 |
|---|---|
| `~/.graphcode/graphcode.db` | 会话、聊天历史、模型上下文与中断点、用量统计 |
| `~/.graphcode/config.json` | API Key（权限 600） |
| `~/.graphcode/artifacts/<会话>/` | 超大工具输出的落盘文件、压缩前的历史全文 |
| `~/.graphcode/AGENTS.md` | 全局项目说明书（可选，对所有工作区生效） |
| `~/.graphcode/skills/` | 全局技能（可选，也可以放 `~/.agents/skills/`） |

数据在用户目录里，跟项目目录无关：换工作区、重装、重新 clone 都不会丢。删除会话会连带清掉它的落盘文件和后台服务。

## 开发者:下载源码并本地启动

```bash
git clone git@github.com:kirineko/nanocode-web.git
cd nanocode
uv sync             # 装 Python 依赖
uv run graphcode    # 直接跑起来(随机端口 + 开浏览器)
```

开发模式（前端热更新）：

```bash
# 终端 1:后端
uv run uvicorn graphcode.api.app:app --host 127.0.0.1 --port 8001
# 终端 2:前端(vite 把 /api 代理到 8001)
cd frontend && npm install && npm run dev
```

检查与构建：

```bash
uv run ty check graphcode          # Python 静态检查
cd frontend && npx tsc --noEmit    # 前端只查类型(比 build 快)
cd frontend && npm run build       # 前端类型检查 + 构建
```

发布（分发名 `graphcode-cli`,**发布前必须先构建前端**,产物会打进 wheel）:

```bash
cd frontend && npm run build && cd ..
uv build                           # dist/ 下生成 sdist + wheel
uv publish                         # 需要 UV_PUBLISH_TOKEN
```

代码结构、以及每个设计「为什么这么做」，见 [DESIGN.md](DESIGN.md)；仓库里的 [AGENTS.md](AGENTS.md) 是给编码 Agent 看的开发约定。

## 环境变量

| 变量 | 作用 |
|---|---|
| `DEEPSEEK_API_KEY` | DeepSeek 的 API Key（弹窗里没保存时用它；联网搜索也用它） |
| `DEEPSEEK_API_BASE` | 换 DeepSeek 接口根地址（默认 `https://api.deepseek.com`） |
| `LOCAL_API_KEY` | 本地模型服务的 API Key（弹窗里没保存时用它） |
| `LOCAL_API_BASE` | 本地模型接口根地址（默认 `http://127.0.0.1:8000`） |
| `LOCAL_MODEL` | 本地模型名（默认 `Qwen4-35B-A3B-UD-Q4_K_XL`） |
| `KIMI_API_KEY` | Kimi Code 的 API Key（弹窗里没保存时用它） |
| `KIMI_API_BASE` | Kimi Code 接口根地址（默认 `https://api.kimi.com/coding`，海外 `https://api.kimi.ai/coding`） |
| `KIMI_MODEL` | Kimi Code 模型名（默认 `k3.2-flash`） |
| `GRAPHCODE_DB` | 数据库路径（默认 `~/.graphcode/graphcode.db`） |
| `GRAPHCODE_CONFIG` | 配置文件路径（默认 `~/.graphcode/config.json`） |
| `GRAPHCODE_NO_BROWSER=1` | 启动时不自动开浏览器 |

## 安全提示

graphcode 会按你的指令执行 Shell 命令、改文件。请只在本地受信任的环境里用，**不要把它直接暴露到公网**，也不要把真实密钥提交到仓库。需要把把关时，把「人工审批」开关打开。

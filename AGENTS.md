# AGENTS.md — graphcode 开发约定

极简编码 Agent:LangGraph Agent Loop(`graphcode/agent/`)+ FastAPI 流式服务(`graphcode/api/`)
+ Vite/React 前端(`frontend/`)+ SQLite 持久化(`graphcode/storage/`)。每个设计「为什么这么
做」看 `DESIGN.md`(代码注释里也写);面向用户的安装/使用手册是 `README.md`。

## 常用命令

```bash
uv sync                                          # 装 Python 依赖(含 dev 组:ruff / pytest)
uv run uvicorn graphcode.api.app:app --port 8001 # 后端(开发用,带 reload 请加 --reload)
cd frontend && npm run dev                       # 前端(vite 把 /api 代理到 8001)
cd frontend && npm run build                     # 前端类型检查(tsgo --noEmit)+ 构建
uv run ruff check                                # Python lint(改完必跑;加 --fix 自动改)
uv run ty check graphcode                        # Python 静态检查(改完必跑)
uv run pytest                                    # 测试(tests/,配置在 pyproject 的 tool.pytest)
cd frontend && npm run typecheck                 # 只查类型,不构建(tsgo,比 build 快)
```

CI 在 `.github/workflows/ci.yml`,跑的就是上面这几条(ruff → ty → pytest,前端 npm ci →
build),推 `main` 或开 PR 时自动触发;**本地跑过再推**,别指望 CI 帮你发现问题。
本地没网/不想等 CI 时按同样顺序手跑一遍即可,两边命令一致。

发版走 `./release.sh`,它不进版本库(在 `.git/info/exclude` 里),别手动改它。

## 代码约定

- **注释与 docstring 一律中文**;变量名、函数名英文。注释要写「**为什么**」,尤其是
  常量与阈值:写清实测数字(如「实测 4 个会话 356 次越界有 355 次是 /tmp」)。光写
  「做什么」的注释没价值。
- **可调参数集中在 `graphcode/settings.py`**,并在旁边注释它的含义与取舍。别把魔法数字
  散在函数里。
- 路径解析用 `graphcode/common/paths.py: target_path(path)`(先展开 `~`,再决定拼不拼
  工作区);工具和路径级审批必须用同一套,否则一边判在里面、一边真写到外面。
- 改系统提示词只改 `agent/llm.py: build_system_prompt` 一处:`llm_call`、分叉摘要
  (`compact.summarize`)、用量估算(`usage.context_usage`)都调它,三处自动一致。
- 上下文压缩会动 checkpoint 里的消息,**界面历史流水(`messages` 表)只追加、不要删**。
- 改数据库表结构:别在 `CREATE TABLE` 后面补「探一圈缺列就 ALTER」,而是把
  `storage/db.py: SCHEMA_VERSION` 加 1、在 `MIGRATIONS` 里登记同名函数(幂等、可重入,
  一步一个事务,由框架统一加锁和提交,迁移函数禁止自行提交或使用 `executescript`);`migrate_database`
  在启动时自动跑,**不做整库备份**(真实库可到 5GB)。迁移测试写进
  `tests/test_db_migrations.py`。
- 日志走 `logging.getLogger(__name__)`,**不要 `print`**;handler 只在入口配
  (`common/logging_setup.py: setup_logging`,已被 `launch.serve` / `cli.main` / app 的
  lifespan 调用)。**不把 API Key、用户消息正文、提示词、工具参数/结果原文写进日志**
  (明文文件),只写长度、计数、工具名、路径与审批规则;`except Exception` 吞异常前先想
  该记 WARNING 还是 DEBUG(见 `logging_setup.py` 的纪律)。
- API 都要过 `api/security.py: SecurityMiddleware`(Origin/Host 校验 + 进程 token)。新增
  接口别绕开它(挂在 FastAPI app 上即可);前端统一用 `api.ts: apiFetch()`(需要时自动带
  `X-Graphcode-Token`,仅本机回环连接配合本机 Host 可免凭据)。token 不进日志、不写盘;`GRAPHCODE_INSECURE_API=1`
  是给隔离环境自动化用的逃生门,默认开防护。
- lint 规则集中在 `pyproject.toml` 的 `[tool.ruff]` / `[tool.ruff.lint]`:加规则要么先把
  存量改完再开,要么进 `ignore` 并写明为什么不开(实测数量、取舍)。别用 `# noqa` 悄悄绕过,
  被忽略的规则会记在 `RUF100` 里还要再删一遍。`**/__init__.py` 的 `F401` 已放开:那些包
  只做统一出口(见各文件 docstring),import 是故意「不用」的。

## 测试与验证

验证靠四件套,全部在 `pyproject.toml` 与 `.github/workflows/ci.yml` 里固定下来:

1. `uv run ruff check` —— lint,必须通过;
2. `uv run ty check graphcode` —— 静态类型检查,必须通过;
3. `uv run pytest` —— `tests/` 下的单元测试(用临时库/临时工作区,见 `tests/conftest.py`
   的 fixture,绝不碰真实 `~/.graphcode/`);
4. 前端改动:`cd frontend && npm run typecheck`(tsgo,TypeScript 原生编译器)+ 下面的构建。

测试覆盖不到的东西(真实图跑一遍、真实进程、界面行为)再按老办法用临时脚本验(见下),
验完的临时文件照样要删。

**前端交付前必须构建(硬要求)**:只要动了 `frontend/`,除了 `typecheck`,还必须跑
`cd frontend && npm run build`,并确认退出码为 0。不能只报「类型检查通过」就交付:
后端生产页面直接托管 `frontend/dist`,不是 dev server 里的源码,漏构建会让用户重启后
仍看不到新界面。改了后端时也要重启服务;最后打开真实页面(强制刷新,避免旧 JS 缓存)
验证用户可见的改动。`dist/` 是生成物,构建后仍不要提交。

写验证脚本的规矩:

- 能沉淀成单元测试的(`tests/` 里跑得快、不碰真实环境)就写测试,别留一次性脚本;
  脚本只留给真实图/真实进程/界面这类测试覆盖不到的东西;
- 放 `/tmp/`(如 `/tmp/verify_xxx.py`),因为 `/tmp` 在路径级审批的豁免根里
  (见 `agent/permissions.py`),写文件不会弹审批;
- 涉及数据库的脚本,第一行就设 `GRAPHCODE_DB` 指向临时文件
  (`os.environ["GRAPHCODE_DB"] = tempfile.mktemp(suffix=".db")`),**绝不能碰真实的
  `~/.graphcode/graphcode.db`**(里面是用户的会话历史);**例外**:排查问题和演示用的
  probe 脚本可以访问真实库——有些现象只有真实会话里的数据能说明;
- 工具落盘会往 `~/.graphcode/artifacts/<session>/` 写东西(见 `common/artifacts.py`),
  测试里的临时会话 id 也要清掉;
- 想验证模型行为就伪造 ChatModel(`stream()` 里 yield `AIMessageChunk`)并替掉
  `graphcode.agent.llm.model_for_effort`,像 `build_graph().compile()` 那样组一遍图来跑,
  别真调接口(费钱);
- 跑长命令/服务用 `job_*` 工具(见系统提示词),别让 `bash` 卡到超时。

## 测试完成后必须删掉临时文件(硬要求)

**一次性临时文件一律在测完的同一轮里删掉**,不要留到下一轮、不要留在仓库里:

| 产生的东西 | 清理方式 |
|---|---|
| `/tmp/verify_*.py`、`/tmp/probe_*.py` 等验证脚本 | `rm -f /tmp/verify_*.py` |
| 脚本建的临时目录(`tempfile.mkdtemp()`) | 脚本里 `shutil.rmtree(..., ignore_errors=True)`,或事后 `rm -rf` |
| `~/.graphcode/artifacts/<临时会话 id>/`(工具输出落盘、压缩历史) | `rm -rf` 该会话目录 |
| 临时 SQLite 文件(`/tmp/*.db` 及 `-wal` / `-shm`) | `rm -f` |

收尾动作(每次动完代码都走一遍):

```bash
rm -f /tmp/verify_*.py /tmp/probe_*.py /tmp/*.db /tmp/*.db-wal /tmp/*.db-shm
rm -rf ~/.graphcode/artifacts/<临时会话 id>
git status --short          # 除了你打算提交的改动,应该没有别的东西
```

- **不要**为了「留着以后再看」而不删:`/tmp` 里攒下的脚本和 1GB 级 db 副本是这项目
  反复踩过的坑(见提交历史里的清理记录)。
- 空目录也别留(`rmdir` 掉自己新建的目录)。
- 验收标准:`git status --short` 里只剩你要提交的改动。

## 提交

- 提交信息**中文**,首行 `类型: 一句话`,类型用 `feat:` / `fix:` / `refactor:` /
  `docs:` / `chore:` / `perf:`;正文分条列出改了什么、**为什么**,能放实测数字就放;
- 代码与文档(`DESIGN.md` / `README.md`)分两个提交;一个主题一个提交,别把无关改动混进来;
- **不要 `git push`**,除非用户明确要求;也不要用 `git commit --amend` 改已推送的提交;
- 推之前本地把 CI 那几条跑一遍(`ruff check` / `ty check` / `pytest` / 前端 `build`),
  CI(`.github/workflows/ci.yml`)红了先修再继续,别把红的分支往上堆提交;
- 别提交临时文件(见上)、`dist/`、`.venv/`、数据库文件。

## 改动要同步文档

两份文档各管一件事,别混:

- **`DESIGN.md`** —— 设计文档:每加入一条设计(新工具、新机制、新阈值),就在对应小节补一段
  「它做什么、为什么这么做、踩过什么坑」,能放实测数字就放。写人话,别写营销文案。
- **`README.md`** —— 面向用户的手册:安装、配置、界面怎么用。**只在用户可见的行为变了**
  (新按钮、新快捷键、新参数、新的工具或开关)才动它;实现细节不要往这里塞。

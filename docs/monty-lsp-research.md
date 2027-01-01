# Graphcode 的 Monty 与 LSP 接入调研

调研基线为 `98d6c6c`。以下保留第一轮候选设计和测试数据。建议先做按需诊断，再做批量编辑后的自动反馈。Monty 可独立试用，等有一批需要处理大量中间数据的任务，再评估是否默认提供。

### 后续验证与最终选型

微软已将 [tsgo 原生实现](https://github.com/microsoft/typescript-go) 并入 [TypeScript 7](https://devblogs.microsoft.com/typescript/announcing-typescript-7-0/)。正式版原生程序名为 `tsc`。使用 7.1.2 的 `tsc --lsp --stdio` 在同一进程打开本仓库 api.ts 和 main.tsx，两份内存副本各加入一个类型错误，约 38 ms 收到两条 2322。另启进程检查原文约 37 ms 返回两个空列表。这是 macOS ARM64 上的单次协议测试，不含下载和缓存校验。

现已采用原生 TS 和 ty 的主动拉取方案，替代下文的 Node 语言服务器。安装和启用方式见 [README](../README.md#lsp-检查与自动修复)，实现取舍见 [DESIGN](../DESIGN.md#文件诊断和修复循环)。

## 一、Monty 适合处理哪些任务

[Monty](https://github.com/pydantic/monty) 可以通过 Python 包在本机启动 Rust 沙箱进程。它适合模型写几行程序来聚合结构化结果，例如按文件和错误码统计诊断、对长日志去重、比较两份 JSON。它运行的 [Python 子集](https://pydantic.dev/docs/monty/limitations/) 与项目虚拟环境彼此独立。运行测试、导入项目、构建前端仍用现有 bash 或 job 工具。

在 macOS、CPython 3.14.9 下临时安装 `pydantic-monty==1.7.0`。用 `--target` 安装时，单独设置了 `MONTY_BIN` 指向临时目录的 `bin/monty`。部署检查应包含实际启动 worker，单测 import 会漏掉可执行文件缺失的问题。

| 同一进程池，每例重新 checkout | 实测 |
|---|---|
| 输入两条记录，按 n 字段求和 | 2 + 3 得到 5 |
| 导入 json 并序列化 | 成功 |
| 导入 langgraph | ModuleNotFoundError |
| 无挂载读取 pyproject.toml | PermissionError |
| 死循环，单次上限 100 ms | 约 100 ms 后 TimeoutError |
| 超时后重新 checkout，求和 range(5) | 得到 10 |

最小调用示意，限制值只用于复现实验。

```python
from pydantic_monty import Monty

with Monty(max_processes=1) as pool:
    with pool.checkout(limits={"max_feed_duration_secs": 0.1, "max_memory": 8_000_000}) as session:
        result = session.feed_run(
            'sum(x["n"] for x in rows)',
            inputs={"rows": [{"n": 2}, {"n": 3}]},
        )
```

### 后续实测：把计算放在工具结果进入模型之前

建议先试两种共用同一执行器的入口。最值得做的是在长输出返回模型前就完成聚合。先接已有产物可以低成本验证隔离、错误处理和模型编写代码的质量。

| 任务 | 逐页 read 的次数和估算返回 token | Monty 代码 / 结果估算 token | bash 调用宿主 Python 的命令 / 结果估算 token |
|---|---:|---:|---:|
| 3,800 行合成日志，按错误码统计不同请求数 | 8 次，66,642 | 60 / 33 | 120 / 33 |
| 本仓库 frontend/package-lock.json，统计出现次数最多的五种许可证标记 | 5 次，43,477 | 72 / 26 | 120 / 26 |

测试基线为 `123bba8`，使用 Monty 1.7.0、实际文件工具和 `common/text.py` 的估算函数。逐页读取指完整翻阅，不代表完成任务的最少调用次数。表中未计工具 schema、消息封装、输入引用、推理和已有的输出预览，未调用付费模型。Monty 和 bash 都只需一次聚合调用，结果与独立统计一致。简单计数时直接用现有 grep 的 count 模式，一次就能得到 1,267 条错误行。

**首选场景**。比如一次测试已经运行完毕，需要按错误码去重、按模块分组、保留第一条失败样例。188,341 字节的模拟日志经现有 `truncate_output` 返回的头尾预览约 9,260 token。把原文传给 Monty，聚合结果加产物引用约 43 token。只有在返回预览之前处理，才能省下这次预览。这个数字来自接入前的本地拼接实验，没有扣除生成脚本的开销。前两种入口已实现，见 [使用说明](../README.md#用-monty-分析长输出)。

1. **已有输出**。按需加载 `analyze_artifact(artifact_id, code)`，由宿主提供字符串 `data`，取最后一个表达式的结果。模型只传引用和代码。只允许本会话已登记的工具产物，拒绝任意绝对路径、目录穿越、链接、其他会话和压缩历史。现有 `target_path` 支持绝对路径，不能单独作为授权依据。
2. **新输出**。在 `bash` 上试验可选的 `result_code`。命令仍走原审批，执行一次，先保存原文，随后处理完整输出，返回退出码、聚合结果、原文引用。脚本失败时返回错误和有界预览，让模型换脚本读同一产物。取消或恢复不能重放命令，需要把已完成的命令回执和产物引用先写入 checkpoint。未传参数保持原行为。
3. **后续扩展**。确有跨文件统计需求时再提供显式列举的工作区只读输入，仍由宿主校验、限量读取。不要把 grep 的结果条数上限、job_logs 的尾部窗口或 LSP 的展示条数误当完整数据。需要全量统计时要在对应工具丢弃数据之前获取原始记录。

示例脚本按合成日志中的 `序号 ERROR code=… request=… file=…` 格式统计，同一请求重复报错只算一次。

```python
counts = {}
for line in data.splitlines():
    if " ERROR " in line:
        key = line.split()[2]
        counts.setdefault(key, set()).add(line.split()[3])
{k: len(v) for k, v in counts.items()}
```

**隔离和失败处理**。不挂载宿主目录，不向沙箱传工具注册表、密钥或网络回调。复用进程池，每次新建 checkout。实测除零、100 ms 死循环和直接打开仓库文件均报错，之后换新会话仍能读取宿主注入的同一份日志。只验证了切换会话后同名虚拟路径不可见，实际接入另测了数据库登记、链接拒绝和摘要校验。对输入、打印、返回值、排队时间和并发分别设限，禁止失败时自动转用宿主 Python。参见 [安全模型](https://pydantic.dev/docs/monty/concepts/security/architecture/) 和 [资源限制](https://pydantic.dev/docs/monty/concepts/resource-limits/)。

**是否默认开启**。先用相同任务比较现有 grep、bash 脚本和 Monty 的正确率、模型总输入输出 token、审批次数、失败重试及端到端耗时。若现成命令能直接给出摘要，优先用它。Monty 承担自由组合的只读计算，项目测试、构建和文件修改保留原工具。

## 二、Python 与 TypeScript 诊断

选择 [ty server](https://docs.astral.sh/ty/editors/) 和 [typescript-language-server --stdio](https://github.com/typescript-language-server/typescript-language-server)。项目已使用 ty 和 TypeScript 5.9.3。ty 仅在开发依赖组，前端构建产物也不包含 Node 和语言服务器。安装 graphcode 的用户可能两者都没有。按语言独立探测，缺失时显示安装指引，避免运行时静默下载。

### 本仓库验证

通过 stdio 发送 JSON-RPC，初始化时声明支持拉取和推送。用 didOpen 提交真实源码加一条错误赋值，再用 didChange 恢复原文，最后 didClose、shutdown、exit。全程只改内存。每行使用独立的新进程，首次包含启动耗时，修复复用该进程。下表是本机单次观察，不能据此设定超时或承诺性能。

| 文件 | 首次诊断 | 恢复后收到空结果 | 传输 |
|---|---|---|---|
| graphcode/agent/graph.py | 67 ms，invalid-assignment | 3 ms | ty 1.5.0，拉取 |
| frontend/src/api.ts | 640 ms，2322 | 375 ms | TS 语言服务器 6.1.0，推送 |
| frontend/src/main.tsx | 711 ms，2322 | 379 ms | 同上 |

Python 项目根为仓库根，ty 日志识别出 3.14。无版本声明的临时项目被识别成 3.13，不能用 Agent 自身版本推断目标项目。TS 根为 frontend，Node 24.15.0，临时安装的服务器 6.1.0 声明 Node >=22.22.2。另测首次直接打开无错误的 main.tsx，663 ms 收到空数组。

### 一期接口与正确性

1. 先提供 `lsp_check(paths)`，覆盖 .py、.pyi、.ts、.tsx。按工作区内最近的 pyproject.toml、ty.toml 或 tsconfig.json 等确定根，无配置时明确标注推断模式。只向模型返回所请求文件的错误和警告、路径、行列、来源、错误码、检查范围及截断数。协议位置从零开始，按协商编码换算为一基行列，默认 UTF-16，测试中文和 emoji。
2. 用 `target_path(path).resolve()` 校验文件在当前工作区内。仅启动可信来源的固定命令，禁用 shell 拼接。语言服务器可读取依赖和项目配置，TS 还可能执行工作区提供的 tsserver.js 或插件。启动前应确认工作区可信，使用受控环境和可信 SDK，校验实际选中的 TS 来源。参见 [TS 配置](https://github.com/typescript-language-server/typescript-language-server/blob/master/docs/configuration.md)。路径检查不能隔离子进程。
3. 首版每次按项目和语言分组，每组启动一个短生命周期进程，批量 didOpen 同一批文件。实现 Content-Length 字节分帧、请求 ID 匹配、服务端请求响应、stderr 消费、超时和进程树回收。按 initialize 的 diagnosticProvider 决定是否发送 textDocument/diagnostic，ty 可用 [openFilesOnly](https://docs.astral.sh/ty/reference/editor-settings/#diagnosticmode)。
4. TS 本次即使声明 versionSupport 也未返回版本号。按 URI 接收 [publishDiagnostics](https://github.com/microsoft/language-server-protocol/blob/gh-pages/_specifications/lsp/3.17/language/publishDiagnostics.md)，新列表覆盖旧列表，空数组清除错误。关闭文档后也观察到空数组，因此只接受当前打开期间的通知。无通知、进程退出、文件内容已变均返回未确认，不能报告零错误。推送可能分批，短暂合并更新后仍应标明是文件诊断快照。
5. 先以显式调用验证收益。自动模式在一批工具完成、回到模型前检查成功写入的文件，去重后检查一次。删除文件要失效相关结果。诊断超时或取消保留已完成的写入回执，避免恢复时重复编辑。没有编辑前基线时只说当前错误。跨文件回归仍需项目级检查，本仓库用 `uv run ty check graphcode` 和在 frontend 执行 `npx tsc --noEmit`。
6. 如有性能需求，再按会话、项目根、语言和 SDK 复用进程。同步 didChange、didClose 和外部变更，处理 bash、后台任务及用户手改造成的失效。本次 ty 明确警告缺少文件监听可能读到旧结果。无法确认推送归属时重启，对空闲、切换工作区、删除会话和应用退出做回收。

## 三、与现有图的衔接

| 位置 | 建议改动 |
|---|---|
| graphcode/agent/tools/__init__.py | 新增独立可选组 lsp 和 sandbox，登记全集，避免增加每次核心 schema |
| graphcode/agent/tool_selection.py、tools/discovery.py、llm.py 的 build_system_prompt | 增加触发词、发现别名和各自的不可用原因，去掉发现失败时写死的 web 提示 |
| graphcode/agent/graph.py 的 tool_node、permissions.py | 执行前检查功能开关和权限，保留审批及取消语义。当前通过工具全集查找，隐藏 schema 无法阻止执行 |
| graphcode/agent/tools/files.py、graph.py 的 after_tool_node | 自动模式需结构化返回成功状态和变更路径，避免解析英文成功文案。路由函数保持纯判定，实际检查放独立节点，结果配对现有调用或另设上下文，不伪造工具调用 |
| graphcode/settings.py | 集中管理超时、并发、文件与输出上限。进程句柄不能放入 checkpoint |

上线前还要覆盖多会话并发、符号链接越界、缺依赖、取消恢复、僵尸进程、旧诊断乱序、项目配置变化和跨文件依赖。以上实测仅验证本机沙箱及语言服务器协议，未运行完整 Agent 集成。

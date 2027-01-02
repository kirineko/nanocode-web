"""全局常量:模型名、各种上限与阈值。想调行为先看这里。"""

import os
from importlib.metadata import PackageNotFoundError, version

MODEL = "deepseek-flash"


# 出站 HTTP 统一带这个 User-Agent。
# 为什么:`httpx` 默认是 `python-httpx/0.28.x`、`openai` SDK 默认是 `OpenAI/Python 3.x`,
# 都不带我们自己的身份。不少网关/WAF 会按 UA 拦不像正常客户端的请求(排除 python-httpx),
# 出问题时对方日志里也看不出是谁在调。版本号取安装元数据(与 pyproject 的 version 一致);
# 从源码直接跑、没装进环境时给 dev。别伪装成官方客户端(服务方明令禁止篡改 UA)。
def _user_agent() -> str:
    try:
        return f"graphcode/{version('graphcode-cli')}"
    except PackageNotFoundError:
        return "graphcode/dev"


USER_AGENT = _user_agent()

# 思考强度(reasoning_effort):none 关闭思考,low/high/max 打开思考并控制力度
REASONING_EFFORTS = ("none", "low", "high", "max")
DEFAULT_REASONING_EFFORT = "high"  # 与 DeepSeek 的默认一致

# ------------------------------------------------------------- 日志(见 common/logging_setup.py)
# 为什么落文件:用户报「这轮怎么没回」「工具怎么卡住」时,终端关掉、服务重启,现场就没了。
# 一个文件按会话 id / run id 能把一轮的模型调用、工具、压缩、审批串起来。
# 2MB × 3 份:实测一周正常使用不到几百 KB,够回溯又不白占磁盘。
LOG_FILE = "graphcode.log"
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUPS = 3
LOG_DEFAULT_LEVEL = "INFO"  # 文件收 INFO 及以上;终端只收 WARNING 及以上(别盖住回答)
LOG_LEVEL_ENV = "GRAPHCODE_LOG_LEVEL"  # 设成 debug:终端也带 INFO/DEBUG,排查用

# urlsplit 已去掉 IPv6 方括号。通配监听地址不能代表请求来自本机。
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# 开发页面和 API 端口不同,来源检查与 CORS 必须使用同一份名单。
VITE_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")

# 工作区与工具输出约束
DEFAULT_CWD = os.getcwd()  # 默认工作区:进程启动目录;web 端可按会话指定别的目录
MAX_OUTPUT = 30_000  # 工具输出最大字符数,防止撑爆上下文
BASH_TIMEOUT = 30  # bash 命令默认超时(秒)
BASH_TIMEOUT_MAX = 600  # bash 的 timeout 参数上限(秒)
GREP_MAX_MATCHES = 200  # grep 默认最多返回多少条命中(超了会提示缩小范围)
GREP_MAX_MATCHES_LIMIT = 1000  # grep 的 max_count 参数上限
GLOB_MAX_RESULTS = 2000  # glob 最多返回多少个路径
IGNORE_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build"}

# ------------------------------------------------------------- 对话里的图片
# 收集本轮产生的图片给界面看(common/capture.py),不进模型上下文,也不进 checkpoint。
# 单张上限:浏览器全页截图通常远小于它,超过的多半不是给人看的图,计入「未显示」。
IMAGE_MAX_BYTES = 10 * 1024 * 1024
# 一个工具边界最多展示几张(超出保留最新的);失败的视觉回归测试能一次写出几百张差异图。
IMAGE_MAX_PER_SWEEP = 20
# 能间接产生图片的工具。只有本轮用过它们才扫描,纯问答不会收进别的程序写的图。
IMAGE_CAPTURE_TOOLS = {"bash", "code_mode", "job_start", "job_list", "job_logs", "job_stop"}
# 扫描范围:工作区、/tmp、$TMPDIR,外加下面这些固定输出位置(agent-browser 默认截图目录)。
IMAGE_EXTRA_ROOTS = ("~/.agent-browser/tmp/screenshots",)
# 实测本机仓库工作区和 /tmp(549 个条目)不到 2ms,$TMPDIR(1807 个条目)5~30ms,一次边界
# 收集约 5ms。条目上限防止把工作区开在家目录之类的大目录时,每个工具边界都全量遍历。
IMAGE_SCAN_ENTRY_LIMIT = 20_000
IMAGE_SCAN_DEPTH = 6
# 隐藏目录默认跳过(缓存里的图很多),这些是工具的截图输出目录。
IMAGE_SCAN_HIDDEN_DIRS = {".playwright-cli"}
# 依赖包自带的图,以及 macOS 截屏的中转目录;IGNORE_DIRS 和 com.apple.* 同样跳过。
IMAGE_SKIP_DIRS = {"site-packages", "TemporaryItems"}
# 文件时间戳用的是内核粗粒度时钟,可能比 time.time_ns() 稍早(Linux 约 10ms)。
IMAGE_MTIME_SLACK_SECONDS = 0.05

# 历史里旧工具结果的「替身」:整段摘要代价大(要调模型 + 换掉整个前缀),
# 先用廉价办法把较早的超大工具结果换成头尾预览(完整内容落盘,给路径)。
# 预算带滞后:总工具结果超过 EVICT_TOOL_RESULT_TOKENS 才动手,一动就把总量砍到
# EVICT_TOOL_RESULT_KEEP_TOKENS 以下 —— 一次替换一整批,避免每轮都改前缀
# (改前缀会让 DeepSeek 的前缀缓存整个冷掉)。
EVICT_TOOL_RESULT_TOKENS = 80_000
EVICT_TOOL_RESULT_KEEP_TOKENS = 40_000
EVICT_PREVIEW_CHARS = 1_500  # 替身保留的头尾各多少字符

# 旧工具调用的**参数**也要截:write 的 content、edit 的 old_text/new_text 都在 AIMessage 的
# tool_calls 里,压缩前一直全量留在上下文中。实测三个真实会话的当前上下文:工具参数占
# 21% / 44% / 26%(最大头是 write.content,一个会话累计 12 万 token),比工具结果还猛。
# 同样带滞后预算;只截「已经有 ToolMessage 结果的调用」—— 待执行的调用截了参数就废了。
EVICT_TOOL_ARG_TOKENS = 60_000
EVICT_TOOL_ARG_KEEP_TOKENS = 20_000
EVICT_ARG_MAX_CHARS = 2_000  # 单个字符串参数最多保留多少字符

# 界面历史分页。两种单位:
#   - 按记录条数(详细模式):一次读 HISTORY_PAGE_MESSAGES 条(一条 AI 消息 + 它的工具结果
#     算一组,实际条数会向上取到组边界);
#   - 按「提问」(精简模式):一次读 HISTORY_PAGE_TURNS 个用户提问连同它们的全部内容 ——
#     精简模式显示的单位是一问一答,按条数容易翻出一页却没多出任何提问。
#     一个提问可能有很多条记录(工具调用循环),所以再用 HISTORY_MAX_MESSAGES 兜底。
HISTORY_PAGE_MESSAGES = 80
HISTORY_PAGE_TURNS = 3
HISTORY_MAX_MESSAGES = 500  # 单次请求最多返回多少条(防止前端传入过大值)

# 上下文管理:自动压缩阈值、压缩策略
# 窗口大小不在这里写死:各家/各模型不一样(DeepSeek 1M、本机 Qwen4-35B 128K、export 32K),
# 现在由 config.context_window() 决定(选模型时从 /v1/models 带回来的值,兜底见 providers.py)。
# 全局默认 40%,网页端可即时调整为 40~90%;只提供整十档位,避免 UI 与磁盘配置各算一套精度。
AUTO_COMPACT_PERCENT_OPTIONS = tuple(range(40, 91, 10))
AUTO_COMPACT_RATIO = AUTO_COMPACT_PERCENT_OPTIONS[0] / 100
KEEP_RECENT_MESSAGES = 10  # 自动压缩后原样保留的最近消息条数(按完整分组切)
# 压缩后原样保留的近期上下文 token 下限。
# 这个值同时决定「压缩后第一次请求要重读多少 token」——压缩换掉了整个前缀,
# DeepSeek 的前缀缓存必然冷掉,冷启动的代价就是保留段这么大。实测(真实会话):
# 保留 150K 时压缩后第一次请求 160~240K token 全部按未命中价计费(是未命中价 1 元/M
# 对命中价 0.02 元/M 的 50 倍差),占整个会话未命中 token 的 1/3。压到 40K 后
# 冷启动只重读约 40K,其余靠摘要。想更保守(宁可多留原文)可以往上调大,
# 代价就是每次压缩后多付这么多未命中 token。
KEEP_RECENT_TOKENS = 40_000
# 保留段最多占窗口的多少:小窗口模型(本机 export 只有 32K)不能按 40K 保留 ——
# 那比整个窗口还大,split_history 会把全部历史都当成保留段、返回空的可压缩部分,
# 自动压缩就变成「一直触发、每次都被跳过」。按窗口的 1/4 截断后:32K → 8K,
# 128K → 32K,DeepSeek 1M → 仍是 40K(KEEP_RECENT_TOKENS 生效)。
KEEP_RECENT_WINDOW_RATIO = 0.25
# 保留段尽量从「一条用户消息」开始(别把某一轮劈开),但为此多留的 token 超过这个数
# 就不干了 —— 一个长 agent loop 的用户回合可能有十几万 token,一路往前找用户消息
# 会让保留段失控(同样撑大冷启动)。小窗口时再被 keep_tokens 压一次(见 history.py)。
KEEP_RECENT_TURN_EXTRA_TOKENS = 20_000
KEEP_RECENT_MANUAL_MESSAGES = 4  # 手动压缩保留得更少,否则刚聊几轮点压缩等于没压
KEEP_RECENT_MANUAL_TOKENS = 0  # 手动压缩不看 token 下限:点了就压,能压多少压多少
# 摘要本身的最大输出。**这份预算里含思考** —— Kimi / DeepSeek 这类模型把思维链和正文
# 算在同一份额度里,thinking 开着时给太小就等于什么都没写出来。
# 实测「LangChain 调研」会话(1398 条待压缩消息,渲染成 24 万字符)用 Kimi Code
# (k3.1-pro-highspeed,思考 high,输出 24000 以内服务端都收,已实测 12K/24K 都 OK):
#   - 4000:output_tokens=4000 **全是 reasoning**(思维链写到 18686 字符还没想完)、
#     finish_reason=length、正文空串 → 压缩直接报「模型返回空内容」;
#   - 12000:正常完成,output_tokens=8497(其中思考 3922),正文 10254 字符,
#     finish_reason=stop,还留约 3.5K 余量(同一输入两次分别 8497 / 5312+987 tokens,
#     思考长度波动不小,所以余量要留)。
# 结论:按「思考 + 正文」两份来给,不能再按纯正文估。
SUMMARY_MAX_TOKENS = 12_000
# 被 length 截断(思考把预算吃光,或者摘要本来就长)时的补救重试:上限再放大一档,
# 同时关掉思考 —— 总结这种活儿关思考质量损失有限,却能把整份预算留给正文。
# 24000 是上面那次实测(去掉思考后正文约 4.5K token)之上留的大余量;
# 已实测 DeepSeek / Kimi 都接受 max_tokens=24000(不会 400)。
SUMMARY_RETRY_MAX_TOKENS = 24_000
SUMMARY_MSG_MAX_CHARS = 8_000  # 送进摘要的单条消息最大字符数(头尾保留)
SUMMARY_INPUT_MAX_CHARS = 240_000  # 降级路径(不能复用前缀时)送进摘要的总字符上限
# 「分叉摘要」的门槛:上一次模型调用的缓存命中率达到这个比例,才认为前缀还热、
# 值得把整段历史原样发回去复用缓存;否则退回截断渲染(冷缓存时更省)。
CACHE_WARM_RATIO = 0.5

# 联网工具(DeepSeek 工具 API):只读接口,与模型共用同一个 API Key
WEB_TIMEOUT = 60  # 单次请求超时(秒)
# 模型和只读搜索共用临时错误列表,避免对鉴权、余额或参数错误反复请求。
RETRYABLE_HTTP_STATUS = frozenset({408, 429, 500, 502, 503, 504})
WEB_RETRIES = 2  # 408/429/5xx 的重试次数
WEB_RETRY_BACKOFF = 1.5  # 重试退避基数(秒),第 n 次等 BACKOFF * 2**n
# 模型流的临时故障:最多额外重试 2 次;首个 chunk 之后绝不重开流,避免重复 token/工具调用。
MODEL_RETRIES = 2
MODEL_RETRY_BACKOFF = 0.5
MODEL_RETRY_JITTER = 0.2  # 随机抖动上限(秒),避免多会话同时撞 429/服务恢复
MAX_LOG_CHARS = 200_000  # 每个 job 保留的日志字符上限(环形缓冲,超出丢最旧的)
MAX_JOBS = 32  # 登记表上限,超出时先淘汰最老的已结束 job
STOP_TIMEOUT = 3.0  # SIGTERM 后等多久再 SIGKILL(秒);太长会让点「停止」的人干等
STARTUP_PROBE_SECONDS = 1.2  # 启动后观察这么久,用来捕获「秒退」并抓首批日志
STARTUP_LOG_LINES = 20  # 启动时回给模型的首批日志行数

# 后台事件只缓存状态摘要,不缓存完整日志;空闲会话最多保留 32 条,失败摘要最多 4000 字符。
# 不自动另起模型请求:下次 llm_call 消费,避免一个服务反复退出导致无人值守的 token 消耗。
MAX_NOTICES_PER_SESSION = 32
JOB_NOTICE_LOG_LINES = 12
JOB_NOTICE_LOG_CHARS = 4_000
# 轻量任务清单只保留当前执行状态,不承担项目管理:12 项、每项正文/备注各 160 字符,
# 防止模型把整份计划书和验证日志复制进 checkpoint,反而加重上下文与状态漂移。
TASK_LIST_MAX_ITEMS = 12
TASK_LIST_TEXT_MAX = 160

# Agent loop:每段最多 200 次 LLM 调用;到顶在工具执行前 interrupt,用户可续期或停止。
# 不把数值直接调大:预算用于防失控/控成本,recursion_limit 只兜路由死循环。
MAX_LLM_CALLS = 200
# 一次显式授权最多 10 段,按每段 200 次限制无人值守期间的主模型调用。
TASK_SEGMENT_OPTIONS = (3, 5, 10)
MAX_TASK_SEGMENTS = max(TASK_SEGMENT_OPTIONS)
# 只读研究子代理的独立预算:比主 Agent 小,避免大量网页/代码原文反向灌进主上下文。
RESEARCH_MAX_LLM_CALLS = 12
RESEARCH_TIMEOUT = 120  # 单次子代理模型调用上限(秒);总体还受主会话停止信号控制
RESEARCH_MAX_OUTPUT = 12_000  # 报告再长就落 artifacts,主上下文只留头尾与路径

# 人工审批:这些工具会改文件或执行命令,可以要求用户批准后才执行
APPROVAL_TOOLS = {"bash", "write", "edit", "delete", "job_start"}

# 路径级审批(见 agent/permissions.py):这些写操作的目标解析后落在工作区之外时,
# **始终**要人工批准 —— 不看上面的会话开关(它守的就是开关关着的时候)。
# 允许的根 = 工作区 + 系统临时目录 + 本应用的输出落盘目录,再加这里的额外根。
# 不想要这条守卫就把 PATH_GUARD 改成 False(没有 UI,只在代码里改)。
PATH_GUARD = True
PATH_GUARD_TOOLS = {"write", "edit", "delete"}
PATH_GUARD_EXTRA_ROOTS: tuple[str, ...] = ()

# ---- AI 辅助调用(见 agent/llm.py: aux_model)----
# 标题命名、输入框补全这类小调用一律:不绑工具、关思考、独立 max_tokens + timeout。
# 为什么关思考:实测同一句「17*23=?」,思考开着 prompt_tokens=43 / completion_tokens=20
# (其中 reasoning_tokens=18),关掉后是 17 / 1 —— 关思考连接进来的提示词都变短了
# (思考模式会额外塞一段格式说明)。所以这些调用也**不计入** session_usage。
AUX_REASONING_EFFORT = "none"

# 自动命名会话标题(前端有开关,默认开):建会话时先按首条消息截断出一个标题(立刻有字),
# 第一轮跑起来后再用模型压成短标题替换。只在标题还等于那个截断标题时才覆盖 ——
# 用户手动改过名、或已经命名过的会话都不动。
AUTO_TITLE = True
AUTO_TITLE_MAX_TOKENS = 24  # 标题只有十几个字,不需要更多输出
AUTO_TITLE_MAX_CHARS = 20  # 侧栏宽 260px,再长也只会被截断
AUTO_TITLE_JOIN_TIMEOUT = 2.0  # 收尾最多等命名线程多久(实测一次调用 ≈0.4~0.9s)

# 输入框幽灵补全(POST /api/suggest;前端按开关决定要不要请求)
SUGGEST_MAX_TOKENS = 40  # 补全最多几十个字,再多就是模型开始编答案了
SUGGEST_MAX_CHARS = 60  # 返回前再截一次(模型偶尔不听 max_tokens 的劝)
SUGGEST_MIN_DRAFT = 3  # 草稿太短不补:一两个字猜不准,还白发一次请求
SUGGEST_CONTEXT_TURNS = 3  # 带最近几个提问当上下文(用提问数而不是条数:工具调用占大头)
SUGGEST_CONTEXT_CHARS = 800  # 上下文里每条消息最多送多少字符
SUGGEST_TIMEOUT = 6.0  # 补全最多等多久:超时当作没有,不能拖累输入框

# 项目说明书(见 common/instructions.py):工作区根目录的 AGENTS.md + 全局的
# ~/.graphcode/AGENTS.md,注入 system 提示词。这名字跟 agents.md 规范一致。
AGENTS_FILE = "AGENTS.md"
AGENTS_MAX_CHARS = 8_000  # 注入的说明书最多多少字符(超了截断并说明)

# Agent Skills(agentskills.io 标准,见 common/skills.py):每个 skill 是一个目录,里面
# 必须有 SKILL.md(YAML frontmatter 的 name/description + markdown 正文)。
# system 提示词里**只列 name + description + 路径**,正文让模型自己 read 去取
# (渐进披露):一份 SKILL.md 动辄几千字,全塞进提示词就是每轮都为没用上的 skill 付 token。
SKILL_FILE = "SKILL.md"
SKILLS_DIR = "skills"  # skills 目录名,拼在下面两个根下面
SKILLS_STANDARD_ROOT = ".agents"  # 跨客户端约定:<scope>/.agents/skills/
SKILLS_NATIVE_ROOT = ".graphcode"  # graphcode 自己的:<scope>/.graphcode/skills/
SKILL_NAME_MAX = 64  # 规范:name 1-64 字符,小写字母/数字/连字符
SKILL_DESCRIPTION_MAX = 1024  # 规范:description 1-1024 字符
SKILL_FILE_MAX_BYTES = 1_000_000  # SKILL.md 超过 1MB 就不读了(正常一份几 KB)
# 斜杠命令展开时,SKILL.md 正文最多塞多少字符进消息。正常一份 skill 几 KB;超过这个数
# 多半是有人把整个文档库塞进了 SKILL.md,那会一轮就吃掉几万 token。截断时留一句
# 「后面还有,自己去 read 那个文件」—— 正文里本来就写着它自己的路径。
SKILL_BODY_MAX_CHARS = 30_000
SKILLS_MAX_CHARS = 12_000  # 提示词里那段 skill 列表最多多少字符(超了截断并说明)。
# 实测本机 14 个真 skill 未截断是 5970 字符(约 2000 token):说 4000 会把后一半 skill
# 直接截掉。12K 字符 ≈ 4000 token,占 1M 窗口的 0.4%,留到 50 个 skill 也还够用。

# ------------------------------------------------------------- 输入框 @ 文件
# 实测本仓库 169 个源文件与文档:字符数中位 5K、p95 21K,只有 4 个超过 30K。超出的截断后让模型
# 用 read 接着读。总量 60K 字符(代码约 1.5 万 token),本地 32K 窗口的模型也装得下。
MENTION_FILE_CHARS = 30_000
MENTION_TOTAL_CHARS = 60_000
MENTION_MAX_PATHS = 10  # 超过的只列路径
MENTION_DIR_ENTRIES = 200  # @ 目录只列一层,最多这么多项

# 工具结果里的固定文案(前后端都按它们判断取消/拒绝/中断)
CANCELLED_TOOL_RESULT = "error: cancelled by user"
REJECTED_TOOL_RESULT = "error: tool call rejected by user (未通过人工审批)"
INTERRUPTED_TOOL_RESULT = "error: tool call was interrupted before returning a result"
# 模型吐出来的工具调用 arguments 不是合法 JSON(解析失败的那条):它没法执行,但同样必须
# 有一条配对的 ToolMessage,否则下一轮请求会因为「assistant 的 tool_calls 后面没有 tool 消息」
# 直接 400(_convert_message_to_dict 会把 invalid 调用混在 tool_calls 里发出去)
MALFORMED_TOOL_RESULT = "error: tool call could not be executed — arguments were malformed or truncated"

# 模型回了「空正文」时的占位文案(assistant 消息的 content)。
# 起因:模型偶尔只写思考、正文和 tool_calls 都是空的(实测 Kimi Code k3.1-pro-highspeed:思考里
# 混进了它自己聊天模板的工具调用标记 `<|open|>tools<|sep|><|open|>call tool="edit"…`,API 按
# 纯文本 reasoning_content 返回,content 是空串)。这条空 assistant 消息一旦进 checkpoint 就是
# 历史里的毒:下一次请求 Kimi 直接 400「the message at position N with role 'assistant' must
# not be empty」,会话永久卡死(点「继续运行」只会再报一次同样的 400)。DeepSeek 容忍空 content,
# 所以这个坑只在 Kimi 上炸。
# 占位而不是丢弃:① 空 content 本身非法,必须给点文字;② 保留这条 turn 才看得出「模型这轮
# 什么都没说」,也保住 user/assistant 交替;③ 发给模型时它读得出自己上一轮没有输出。
EMPTY_REPLY_PLACEHOLDER = "(上一轮模型没有输出正文:只返回了思考内容,没有文本也没有工具调用)"

# DeepSeek thinking 模式要求「当前 turn 里带 tool_calls 的 assistant」把 reasoning_content
# 原样回传,缺一条整请求就 400(`The reasoning_content in the thinking mode must be passed
# back to the API`)。我们的 checkpoint 为了省空间把思考内容剥掉了(storage/db.py),从别家
# (Kimi)切过来的历史更是从来没有 DeepSeek 的思考 —— 这时用这句占位把它补上。
# 实测(openai SDK 直连 api.deepseek.com):空串、占位文本都认;只有「上一轮(最后一条 user
# 之前)」的 assistant 不受约束。占位只是满足协议,别让模型误以为是自己想过的东西。
REASONING_PLACEHOLDER = "(本轮思考内容未随历史保留)"

# 原生服务器由应用管理,不执行项目里的 Node 插件。未设置时默认启用,显式空值表示禁用。
LSP_ROOTS = (
    tuple(filter(None, os.environ["GRAPHCODE_LSP_ROOTS"].split(os.pathsep)))
    if "GRAPHCODE_LSP_ROOTS" in os.environ else None
)
# 六个官方归档实测 10.2–11.7 MB。首次下载独立计时,不给正常诊断增加等待预算。
TSGO_DOWNLOAD_BYTES = 16 * 1024 * 1024
TSGO_DOWNLOAD_TIMEOUT = 60.0
TSGO_CONNECT_TIMEOUT = 10.0  # 网络不通时不必等满下载超时
# 实测连不上时每批 TS 改动都卡 60s,失败后这段时间内直接报「未确认」。
TSGO_RETRY_COOLDOWN = 300.0
LSP_MAX_FILES = 12  # 控制一次打开的文档数量,超出时提示分批
LSP_FILE_BYTES = 512 * 1024  # 大型生成文件序列化和诊断代价高
LSP_FRAME_BYTES = 8 * 1024 * 1024  # 防止异常协议帧无限分配内存
LSP_TIMEOUT = 12.0  # 整批共用秒数,避免多个子项目叠加拖住对话
LSP_POLL = 0.05  # 等待语言服务器时也要及时响应暂停
LSP_MAX_ITEMS = 8  # 每个文件优先保留错误,防止一个文件挤掉其他诊断
LSP_MESSAGE_CHARS = 240  # 类型展开可能很长,保留位置与错误码方便复查

# ------------------------------------------------------------- 代码查看器(网页端)
CODE_FILE_BYTES = 2 * 1024 * 1024  # 超过不打开:整份内容要进浏览器,还要交给语言服务器
CODE_IMAGE_BYTES = 10 * 1024 * 1024  # 预览图片的上限:整张要进浏览器内存,和对话里的图片一致
CODE_LIST_MAX = 20_000  # 快速打开与改动扫描最多看这么多文件(广度优先,丢的是深层文件)
# 目录树与清单里不显示的缓存和系统文件,和 IGNORE_DIRS 叠加
CODE_HIDDEN_NAMES = {".DS_Store", ".ruff_cache", ".pytest_cache", ".mypy_cache"}
CODE_FORMAT_TIMEOUT = 10.0  # 单次 ruff 秒数;本仓库实测一个源文件约 5ms,2MB 约 82ms
CODE_TY_SERVERS = 2  # 常驻语言服务器个数(一个工作区一个),超出关掉最久没用的
CODE_TY_DOCS = 32  # 单个服务器保持打开的文档数
CODE_TY_TIMEOUT = 10.0  # 单次查询秒数;本仓库实测跳转/悬停 <10ms,首次语义着色约 120ms
CODE_TY_FRAME_BYTES = 32 * 1024 * 1024  # 大文件的语义着色比诊断回包大得多
CODE_SYNC_INTERVAL = 1.0  # 两次磁盘改动扫描的最短间隔,连续悬停不重复扫

# ---- 终端(代码查看器底部,见 terminal/pty.py)
TERMINAL_MAX = 8  # 同时存在的终端数,防止页面出错时无限起 shell
TERMINAL_STOP_TIMEOUT = 1.0  # 关闭时发 SIGHUP 后等多久再 SIGKILL;交互 shell 正常几十毫秒就退出
# 发给页面还没渲染完的字节数超过 HIGH 就暂停读取(程序写满终端缓冲后自然阻塞),降到 LOW 再继续。
# 不限的话 `yes` 这类输出会让浏览器内存暴涨,Ctrl+C 也要等积压渲染完才生效。
TERMINAL_OUTPUT_HIGH = 512 * 1024
TERMINAL_OUTPUT_LOW = 128 * 1024
TERMINAL_INPUT_MAX = 4 * 1024 * 1024  # 程序不读输入时最多积压这么多,超出丢弃(正常粘贴远小于它)
# 激活命令要等 shell 的启动脚本跑完再发:有过输出且安静 QUIET 秒算就绪,最多等 TIMEOUT 秒。
# 本机登录 zsh 约 1.1s 出现提示符。
TERMINAL_READY_QUIET = 0.3
TERMINAL_READY_TIMEOUT = 5.0
# 补全每敲一个字请求一次。实测 ty 的自动导入一次回 178 项 80KB,大头是文档
CODE_COMPLETION_MAX = 300
CODE_COMPLETION_DOC_CHARS = 2000
CODE_DIAGNOSTICS_MAX = 500  # 单个文件最多标这么多处问题
# 行内类型提示:长泛型能占满一整行,截短到这个长度(完整类型仍可悬停看)
CODE_INLAY_LABEL_CHARS = 60
# 全项目符号搜索最多返回这么多:再多靠继续输入缩小范围
CODE_SYMBOLS_MAX = 200

# ---- 代码查看器的灰字补全(DeepSeek FIM,见 viewer/fim.py)
# 实测 deepseek-flash 首字 0.2~0.4s、整条约 0.4~0.6s;v4-pro 输入未命中价是它的 4.4 倍
FIM_MODEL = "deepseek-flash"
FIM_PREFIX_CHARS = 12_000  # 光标前最多带这么多,约 3~4K token
FIM_PREFIX_STEP = 3_000  # 窗口起点按整步移动:缓存按前缀匹配,起点每挪一行实测命中归零
FIM_SUFFIX_CHARS = 3_000
FIM_CONTEXT_CHARS = 4_000  # 同项目被导入模块的签名
FIM_CONTEXT_FILES = 6  # 包括跟进再导出的文件,避免导入多时逐个解析
FIM_CONTEXT_FILE_BYTES = 256 * 1024  # 只为提取签名,跳过大模块,限制每次停顿的解析成本
FIM_IMPORT_CHARS = 1_000  # 窗口外的导入另给少量空间,避免大段导入挤掉光标附近代码
FIM_LINE_TOKENS = 64  # 光标在行中间时只补这一行
FIM_BLOCK_TOKENS = 192
FIM_AUTO_LINES = 3  # 日常续写偏好两三行,遇到未闭合的语句时允许多等几行
FIM_MAX_LINES = 12  # 手动补全和等待语句闭合时的硬上限,避免长灰字挡住后文
FIM_TIMEOUT = 8.0
# 这些文件里常是密钥,不发给云端;小写后用 fnmatch 匹配文件名
FIM_SECRET_NAMES = (
    ".env", ".env.*", "*.env", ".envrc", ".netrc", ".npmrc", ".pypirc", "*.pem", "*.key", "*.p12", "*.pfx",
    "id_rsa*", "id_ed25519*", "*.secret", "*secrets*", "*credentials*",
)

# ---- Python 环境发现(见 graphcode/envs)
# 六个平台的 ms-python.python VSIX 实测 8.6~10.8 MiB,pet 解出来 4.8~16 MB。
PET_DOWNLOAD_BYTES = 16 * 1024 * 1024
PET_DOWNLOAD_TIMEOUT = 60.0
PET_CONNECT_TIMEOUT = 10.0
PET_RETRY_COOLDOWN = 300.0  # 下载失败后这段时间内不再重试,免得每条命令都卡一次
PET_TIMEOUT = 15.0  # 实测本机 15 个环境 100~130ms;留给冷缓存时逐个起解释器问版本
# 按名字找 conda 环境要用 pet 的清单,bash 和查看器每秒都可能问一次,不能每次重扫。
ENV_LIST_TTL = 30.0
# 问全局解释器的 sys.prefix;正常几十毫秒,超时只为挡住挂住的占位脚本。
ENV_PROBE_TIMEOUT = 5.0

# Monty 仅处理一份已落盘的文本。实测 188 KB 日志去重约 2 ms,给复杂分组留余量,
# 同时限制错误脚本让暂停等待的时长。宿主收集的打印和结果不计入沙箱堆,分别限长。
MONTY_INPUT_BYTES = 2 * 1024 * 1024
MONTY_CODE_CHARS = 8_000
MONTY_MEMORY_BYTES = 64 * 1024 * 1024
MONTY_SECONDS = 1.0
MONTY_MAX_WORKERS = 2  # 会话共享进程池,限制同时运行的沙箱总内存
MONTY_QUEUE_SECONDS = 2.0  # 繁忙时尽快让模型拿到原文引用
MONTY_REQUEST_SECONDS = 3.0  # 宿主兜底,覆盖沙箱超时和进程间传输
MONTY_OUTPUT_CHARS = 4_000  # 聚合结果应显著短于普通工具的 30,000 字符预览
MONTY_ERROR_CHARS = 600  # 失败时仅显示简短错误和原文头尾,可用同一产物重试

# ---- Code Mode(见 agent/codemode.py)
# 沙箱单段执行时间,宿主执行工具的等待不计入(实测)。快照里也带着这个限制,换进程恢复仍生效。
CODE_MODE_SECONDS = 2.0
CODE_MODE_CODE_CHARS = 20_000
# 实测 74 个脚本平均 4.7 次嵌套调用,「逐个检查几十个文件」可到四十多次;200 只防失控循环。
# 沙箱自己的 max_suspensions 不跨快照累计(实测),总数必须由宿主数。
CODE_MODE_MAX_CALLS = 200
# 每个写入/命令调用单独占一个图步骤,同时参与 RECURSION_LIMIT 的推导。
CODE_MODE_MAX_EFFECTS = 30
CODE_MODE_PARALLEL = 8  # 同一批只读调用的并发线程数
CODE_MODE_LIST_LIMIT = 5_000  # grep/glob 返回给脚本的条数上限,超了报错而不是悄悄截断
CODE_MODE_OUTPUT_CHARS = 12_000  # 回给模型的上限,超出部分落盘(直接工具是 30,000)
CODE_MODE_PRINT_BYTES = 1024 * 1024  # 打印超过它,沙箱内抛 MemoryError
CODE_MODE_FIELD_CHARS = 200_000  # 单条命令输出/网页正文进沙箱的上限,全文另存产物
CODE_MODE_SNAPSHOT_BYTES = 4 * 1024 * 1024  # 写入前要持久化的快照上限;大小约等于脚本持有的数据

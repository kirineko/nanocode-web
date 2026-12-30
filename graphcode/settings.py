"""全局常量:模型名、各种上限与阈值。想调行为先看这里。"""

import os

MODEL = "deepseek-flash"

# 思考强度(DeepSeek reasoning_effort):none 关闭思考,low/high/max 打开思考并控制力度
REASONING_EFFORTS = ("none", "low", "high", "max")
DEFAULT_REASONING_EFFORT = "high"  # 与 DeepSeek 的默认一致

# 工作区与工具输出约束
DEFAULT_CWD = os.getcwd()  # 默认工作区:进程启动目录;web 端可按会话指定别的目录
MAX_OUTPUT = 30_000  # 工具输出最大字符数,防止撑爆上下文
BASH_TIMEOUT = 30  # bash 命令超时(秒)
IGNORE_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build"}

# 界面历史分页。两种单位:
#   - 按记录条数(详细模式):一次读 HISTORY_PAGE_MESSAGES 条(一条 AI 消息 + 它的工具结果
#     算一组,实际条数会向上取到组边界);
#   - 按「提问」(精简模式):一次读 HISTORY_PAGE_TURNS 个用户提问连同它们的全部内容 ——
#     精简模式显示的单位是一问一答,按条数容易翻出一页却没多出任何提问。
#     一个提问可能有很多条记录(工具调用循环),所以再用 HISTORY_MAX_MESSAGES 兜底。
HISTORY_PAGE_MESSAGES = 80
HISTORY_PAGE_TURNS = 3
HISTORY_MAX_MESSAGES = 500  # 单次请求最多返回多少条(防止前端传入过大值)

# 上下文管理:窗口大小、自动压缩阈值、压缩策略
CONTEXT_WINDOW = 1_000_000  # deepseek-flash 上下文窗口(官方文档 1M tokens)
AUTO_COMPACT_RATIO = 0.4  # 用到窗口的 40% 时自动压缩历史
KEEP_RECENT_MESSAGES = 10  # 自动压缩后原样保留的最近消息条数(按完整分组切)
KEEP_RECENT_TOKENS = 150_000  # 自动压缩后保留的近期上下文 token 下限
KEEP_RECENT_MANUAL_MESSAGES = 4  # 手动压缩保留得更少,否则刚聊几轮点压缩等于没压
KEEP_RECENT_MANUAL_TOKENS = 0  # 手动压缩不看 token 下限:点了就压,能压多少压多少
SUMMARY_MAX_TOKENS = 4000  # 摘要本身的最大输出
SUMMARY_MSG_MAX_CHARS = 8_000  # 送进摘要的单条消息最大字符数(头尾保留)
SUMMARY_INPUT_MAX_CHARS = 240_000  # 送进摘要的消息总字符上限

# 联网工具(DeepSeek 工具 API):只读接口,与模型共用同一个 API Key
WEB_TIMEOUT = 60  # 单次请求超时(秒)
WEB_RETRIES = 2  # 408/429/5xx 的重试次数
WEB_RETRY_BACKOFF = 1.5  # 重试退避基数(秒),第 n 次等 BACKOFF * 2**n

# Agent loop:工具循环步数上限(按 LLM 调用次数计,不用 LangGraph 的 recursion_limit 兜底)
MAX_LLM_CALLS = 200

# 人工审批:这些工具会改文件或执行命令,可以要求用户批准后才执行
APPROVAL_TOOLS = {"bash", "write", "edit", "job_start"}

# 工具结果里的固定文案(前后端都按它们判断取消/拒绝/中断)
CANCELLED_TOOL_RESULT = "error: cancelled by user"
REJECTED_TOOL_RESULT = "error: tool call rejected by user (未通过人工审批)"
INTERRUPTED_TOOL_RESULT = "error: tool call was interrupted before returning a result"

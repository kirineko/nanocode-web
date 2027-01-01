"""Agent 可调用的工具集。

  analysis.py    analyze_artifact(只读产物分析)
  codemode.py    code_mode(脚本里调用文件/命令/联网函数,开关打开时代替直接工具)
  files.py       ls / read / grep / glob(只读)与 write / edit / delete
  diagnostics.py lsp_check (Python / TS / TSX 文件诊断)
  shell.py       bash(默认 30s 超时,timeout 可按次指定,适合一次性命令)
  web.py         web_search / web_fetch(走 DeepSeek 工具 API)
  background.py  job_start / job_list / job_logs / job_stop(常驻进程)
"""

from graphcode import config
from graphcode.agent.research import research_task
from graphcode.agent.tools.analysis import analyze_artifact
from graphcode.agent.tools.background import job_list, job_logs, job_start, job_stop
from graphcode.agent.tools.codemode import CODE_MODE, CODE_MODE_WEB
from graphcode.agent.tools.diagnostics import lsp_check
from graphcode.agent.tools.discovery import tool_search
from graphcode.agent.tools.files import delete, edit, glob, grep, ls, read, write
from graphcode.agent.tools.images import show_image
from graphcode.agent.tools.shell import bash
from graphcode.agent.tools.tasks import task_clear, task_write
from graphcode.agent.tools.web import web_fetch, web_search
from graphcode.common.runtime import active_skill_tools, code_mode_enabled, loaded_tool_groups

# 联网工具:要靠 DeepSeek 的搜索接口(付费、要 key),所以**不是总有** —— 见 active_tools
WEB_TOOLS = [web_search, web_fetch]
# skill 的 tools 声明只能选这里登记的组,不能借 SKILL.md 注册任意 Python 可调用对象。
# 基础文件/shell 工具始终保留:不声明的旧 skill 按原方式工作,声明也不减少审批保护。
TOOL_GROUPS = {
    "artifacts": [analyze_artifact],
    "lsp": [lsp_check],
    "web": WEB_TOOLS,
    "jobs": [job_start, job_list, job_logs, job_stop],
    "research": [research_task],
}

tools = [
    tool_search,
    CODE_MODE,
    analyze_artifact,
    lsp_check,
    task_write,
    task_clear,
    research_task,
    bash,
    ls,
    read,
    write,
    edit,
    delete,
    grep,
    glob,
    show_image,
    web_search,
    web_fetch,
    job_start,
    job_list,
    job_logs,
    job_stop,
]
# 名字表是**全集**:checkpoint 里的老会话可能还留着 web_search 的调用,执行时要能找到它
tools_by_name = {each.name: each for each in tools}


CORE_TOOLS = [
    tool_search, task_write, task_clear, bash, ls, read, write, edit, delete, grep, glob, show_image,
]
# code_mode 打开时由脚本内函数代替的直接工具;delete 保留直接调用,始终单独可见、可审批。
CODE_MODE_REPLACES = frozenset({"bash", "ls", "read", "write", "edit", "grep", "glob", "show_image"})


def active_tools(code_mode: bool | None = None) -> list:
    """基础工具 + 本次连续任务已加载的可选组,按全集顺序稳定输出。

    可选组默认不放进 schema;显式 /skill 或正文命中任务意图时才加载,已加载组在
    本轮保持稳定,避免每轮增删工具让前缀缓存反复冷掉。工具全集仍用于执行老调用。
    """
    return tools_for_groups((*loaded_tool_groups(), *active_skill_tools()), code_mode)


def enabled_group_tools(group: str) -> list:
    """工具组声明 ≠ 无条件开启:web 仍受配置与 Key 控制。"""
    if group == "web" and not config.search_enabled():
        return []
    return list(TOOL_GROUPS.get(group, []))


def tools_for_groups(groups: tuple[str, ...] | list[str], code_mode: bool | None = None) -> list:
    """供图状态记录的工具组生成稳定 schema;压缩与主请求共用同一函数。"""
    scripted = code_mode_enabled() if code_mode is None else code_mode
    selected = {tool.name for tool in CORE_TOOLS}
    if scripted:
        selected = (selected - CODE_MODE_REPLACES) | {CODE_MODE.name}
    for group in dict.fromkeys(groups):
        selected.update(tool.name for tool in enabled_group_tools(group))
    chosen = [tool for tool in tools if tool.name in selected]
    if scripted and config.search_enabled():
        chosen = [CODE_MODE_WEB if tool.name == CODE_MODE.name else tool for tool in chosen]
    return chosen

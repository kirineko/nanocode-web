"""Agent 可调用的工具集。

  files.py       ls / read / grep / glob(只读)与 write / edit / delete
  shell.py       bash(默认 30s 超时,timeout 可按次指定,适合一次性命令)
  web.py         web_search / web_fetch(走 DeepSeek 工具 API)
  background.py  job_start / job_list / job_logs / job_stop(常驻进程)
"""

from graphcode import config
from graphcode.agent.research import research_task
from graphcode.agent.tools.background import job_list, job_logs, job_start, job_stop
from graphcode.agent.tools.discovery import tool_search
from graphcode.agent.tools.files import delete, edit, glob, grep, ls, read, write
from graphcode.agent.tools.shell import bash
from graphcode.agent.tools.tasks import task_clear, task_write
from graphcode.agent.tools.web import web_fetch, web_search
from graphcode.common.runtime import active_skill_tools, loaded_tool_groups

# 联网工具:要靠 DeepSeek 的搜索接口(付费、要 key),所以**不是总有** —— 见 active_tools
WEB_TOOLS = [web_search, web_fetch]
# skill 的 tools 声明只能选这里登记的组,不能借 SKILL.md 注册任意 Python 可调用对象。
# 基础文件/shell 工具始终保留:不声明的旧 skill 按原方式工作,声明也不减少审批保护。
TOOL_GROUPS = {
    "web": WEB_TOOLS,
    "jobs": [job_start, job_list, job_logs, job_stop],
    "research": [research_task],
}

tools = [
    tool_search,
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
    web_search,
    web_fetch,
    job_start,
    job_list,
    job_logs,
    job_stop,
]
# 名字表是**全集**:checkpoint 里的老会话可能还留着 web_search 的调用,执行时要能找到它
tools_by_name = {each.name: each for each in tools}


CORE_TOOLS = [tool_search, task_write, task_clear, bash, ls, read, write, edit, delete, grep, glob]


def active_tools() -> list:
    """基础工具 + 本次连续任务已加载的可选组,按全集顺序稳定输出。

    可选组默认不放进 schema;显式 /skill 或正文命中任务意图时才加载,已加载组在
    本轮保持稳定,避免每轮增删工具让前缀缓存反复冷掉。工具全集仍用于执行老调用。
    """
    selected = {tool.name: tool for tool in active_tools_base()}
    for group in (*loaded_tool_groups(), *active_skill_tools()):
        for tool in enabled_group_tools(group):
            selected.setdefault(tool.name, tool)
    return [tool for tool in tools if tool.name in selected]


def active_tools_base() -> list:
    """只含基础工具;可选组由调用方按任务显式加载。"""
    return list(CORE_TOOLS)


def enabled_group_tools(group: str) -> list:
    """工具组声明 ≠ 无条件开启:web 仍受配置与 Key 控制。"""
    if group == "web" and not config.search_enabled():
        return []
    return list(TOOL_GROUPS.get(group, []))


def tools_for_groups(groups: tuple[str, ...] | list[str]) -> list:
    """供图状态记录的工具组生成稳定 schema;压缩与主请求共用同一函数。"""
    selected = {tool.name: tool for tool in CORE_TOOLS}
    for group in groups:
        for tool in enabled_group_tools(group):
            selected.setdefault(tool.name, tool)
    return [tool for tool in tools if tool.name in selected]

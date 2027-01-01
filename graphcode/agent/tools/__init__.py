"""Agent 可调用的工具集。

  files.py       ls / read / grep / glob(只读)与 write / edit / delete
  shell.py       bash(默认 30s 超时,timeout 可按次指定,适合一次性命令)
  web.py         web_search / web_fetch(走 DeepSeek 工具 API)
  background.py  job_start / job_list / job_logs / job_stop(常驻进程)
"""

from graphcode import config
from graphcode.agent.research import research_task
from graphcode.agent.tools.background import job_list, job_logs, job_start, job_stop
from graphcode.agent.tools.files import delete, edit, glob, grep, ls, read, write
from graphcode.agent.tools.shell import bash
from graphcode.agent.tools.web import web_fetch, web_search

# 联网工具:要靠 DeepSeek 的搜索接口(付费、要 key),所以**不是总有** —— 见 active_tools
WEB_TOOLS = [web_search, web_fetch]

tools = [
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


def active_tools() -> list:
    """这次请求真的暴露给模型的工具:没开联网就没有 web_search / web_fetch。

    为什么按请求现算而不是启动时定死:用户在配置弹窗里开关「DeepSeek Search」之后,
    下一轮对话就该生效,不用重启服务(跟换模型 / 换 key 一样)。

    没配 DeepSeek API key 时默认不算开启(调了也是 401,不如别让模型看见);
    开了之后用户显式关掉就不再暴露 —— 规则都在 `config.search_enabled()`。
    """
    if config.search_enabled():
        return list(tools)
    return [each for each in tools if each.name not in {t.name for t in WEB_TOOLS}]

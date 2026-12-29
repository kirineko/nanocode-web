"""Agent 可调用的工具集。

  files.py       read / grep / glob(只读)与 write / edit
  shell.py       bash(有 30s 超时,适合一次性命令)
  web.py         web_search / web_fetch(走 DeepSeek 工具 API)
  background.py  job_start / job_list / job_logs / job_stop(常驻进程)
"""

from graphcode.agent.tools.background import job_list, job_logs, job_start, job_stop
from graphcode.agent.tools.files import edit, glob, grep, read, write
from graphcode.agent.tools.shell import bash
from graphcode.agent.tools.web import web_fetch, web_search

tools = [
    bash,
    read,
    write,
    edit,
    grep,
    glob,
    web_search,
    web_fetch,
    job_start,
    job_list,
    job_logs,
    job_stop,
]
tools_by_name = {each.name: each for each in tools}

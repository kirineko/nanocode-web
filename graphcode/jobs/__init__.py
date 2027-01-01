"""后台任务(服务)管理:Agent 用 job_* 工具启动,Web 端在抽屉里管理。

和 bash 的差别:bash 有 BASH_TIMEOUT(30s)且要等命令结束才返回,跑不了常驻服务。
这里的 job 各自管理一棵命令树:

  job.py       Job 数据模型(日志环形缓冲)、端口探测、输出读线程
  process.py   启动和停止命令树(Windows 走 windows.py)
  manager.py   JobManager(启动/查日志/停止/重启/移除)+ 单例 JOBS + 共享运行上下文

启动立即返回,进程在后台继续跑;stdout+stderr 合并后收进有界环形缓冲(只保留最近
MAX_LOG_CHARS 个字符),既不会塞爆上下文,也不会因为没人读管道而被写满阻塞。
"""

import atexit

from graphcode.common.runtime import (
    current_session_id as current_session,
    reset_session_id as reset_session,
    set_session_id as set_session,
)
from graphcode.jobs.job import (
    Job,
    default_name,
    detect_port,
)
from graphcode.jobs.manager import JobManager
from graphcode.jobs.process import start_process, terminate_process
from graphcode.settings import MAX_JOBS, MAX_LOG_CHARS, STARTUP_LOG_LINES, STARTUP_PROBE_SECONDS, STOP_TIMEOUT

# 进程级单例:Agent 的 job_* 工具与 /api/jobs 共用同一份
JOBS = JobManager()
atexit.register(JOBS.shutdown)

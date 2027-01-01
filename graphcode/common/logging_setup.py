"""日志配置:把 graphcode 的日志写到 `<DATA_DIR>/logs/graphcode.log` 与终端。

为什么要有:用户遇到「这轮怎么没回」「工具怎么卡住」时,进程里谁也不说话 —— 终端关了、
服务重启、换台机器,现场就没了。落成文件后,按 `[会话/run]` 前缀就能把一轮里的模型
调用、工具执行、上下文压缩、人工审批串起来。

纪律:

- **库代码只 `logging.getLogger(__name__)`,不配置 handler**;配置只发生在入口
  (`launch.serve` / `cli.main` / `api.app` 的 lifespan),否则同一进程里重复配置会
  每行打多遍(测试里尤其明显)。
- **不写敏感内容**:API Key 不出现;用户消息、提示词、工具输出原文不写(只写长度 /
  计数 / 工具名 / 路径),日志文件是明文躺在 ~/.graphcode 下的。
- 终端只收 WARNING 及以上(终端是给用户看结果的);文件收 INFO 及以上。排查时
  `GRAPHCODE_LOG_LEVEL=debug` 让两边都放开(只限 graphcode)。

格式 `2027-01-01 17:40:00,123 INFO [session/run] graphcode.api.worker: 消息`:
方括号里是 `runtime.log_context()` 给的会话 id 与 run id,取不到就是 `-`。
"""

import logging
import os
import sys
import traceback
from logging.handlers import RotatingFileHandler
from typing import override

from graphcode import config
from graphcode.common import runtime
from graphcode.settings import (
    LOG_BACKUPS,
    LOG_DEFAULT_LEVEL,
    LOG_FILE,
    LOG_LEVEL_ENV,
    LOG_MAX_BYTES,
)

_FORMAT = "%(asctime)s %(levelname)-7s [%(session)s/%(run)s] %(name)s: %(message)s"

# 本模块加过的 handler:再次 setup 时先摘掉旧的并 close(否则句柄泄漏 + 每行重复输出)。
_handlers: list[logging.Handler] = []


def log_file() -> str:
    """日志文件路径(跟随 config.DATA_DIR:测试里换成临时目录,不碰真实 ~/.graphcode)。"""
    return os.path.join(config.DATA_DIR, "logs", LOG_FILE)


def error_summary(err: BaseException) -> str:
    """异常正文和异常链可能带请求体、密钥或脚本,只取类型和数字状态码。"""
    status = getattr(err, "status_code", None)
    if status is None:
        status = getattr(getattr(err, "response", None), "status_code", None)
    code = f" HTTP {status}" if type(status) is int else ""
    return f"{type(err).__name__}{code}"


class _SharedFileHandler(RotatingFileHandler):
    """多个 Web/CLI 进程共享同一个文件,检查大小、轮转和追加必须在同一把锁内。"""

    @override
    def emit(self, record: logging.LogRecord) -> None:
        try:
            # 日志本身会改名,单独的锁文件才有稳定的身份。关闭文件也会释放系统锁。
            with open(self.baseFilename + ".lock", "a+b") as lock:
                if sys.platform == "win32":
                    import msvcrt

                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock, fcntl.LOCK_EX)
                # 每次持锁后才打开,避免其他进程轮转后仍向旧文件写,也避免阻止 Windows 改名。
                try:
                    super().emit(record)
                finally:
                    if self.stream is not None:
                        self.stream.close()
                        self.stream = None
        except OSError:
            self.handleError(record)


class _ContextFilter(logging.Filter):
    """给每条记录补上会话 id 与 run id —— 日志是一个全局文件,几十个会话的条目混在一起,
    没有这两个字段,排查时只能靠时间戳猜哪几行属于同一轮。

    值来自 ContextVar(worker 线程 / `_run_round` 里设置的),所以 filter 必须在记录
    真正写出时求值,而不是配置时求值。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        # 在格式化之前去掉原异常,防止默认 formatter 把异常链和源码附到两份日志。
        if record.exc_info:
            _, err, tb = record.exc_info
            if err is not None:
                frames = " ← ".join(
                    f"{os.path.basename(frame.f_code.co_filename)}:{line}"
                    for frame, line in traceback.walk_tb(tb)
                )
                record.exc_text = f"{error_summary(err)} {frames}"
            record.exc_info = None
        session, run = runtime.log_context()
        record.session = session
        record.run = run
        return True


def _resolve_level(level: str | None) -> int:
    raw = (level or os.environ.get(LOG_LEVEL_ENV) or LOG_DEFAULT_LEVEL).strip().upper()
    return logging.getLevelNamesMapping().get(raw, logging.INFO)


def setup_logging(level: str | None = None) -> str | None:
    """配置 `graphcode` 日志(幂等),文件不可用时只写终端并返回 None。

    只动 `graphcode.*` 这一棵树:uvicorn 自己管 `uvicorn.*`,根 logger 不碰(别人环境里
    可能已有自己的 handler)。文件按 `LOG_MAX_BYTES` 轮转、留 `LOG_BACKUPS` 份 —— 正常
    使用一周不到几百 KB,轮转只为防止某个循环刷日志把磁盘写满。
    """
    logger = logging.getLogger("graphcode")
    resolved = _resolve_level(level)
    logger.setLevel(resolved)
    reset_logging()

    path = log_file()
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setLevel(logging.DEBUG if resolved <= logging.DEBUG else logging.WARNING)
    _handlers.append(stream_handler)
    failure = None
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        # 提前检查两份文件,避免 delay=True 把初始化错误推迟到第一次记录时。
        for name in (path + ".lock", path):
            with open(name, "ab"):
                pass
        file_handler = _SharedFileHandler(
            path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8", delay=True
        )
        file_handler.setLevel(logging.DEBUG)
        _handlers.append(file_handler)
    except OSError as err:
        failure = error_summary(err)
        stream_handler.setLevel(resolved)
    for handler in _handlers:
        handler.setFormatter(logging.Formatter(_FORMAT))
        handler.addFilter(_ContextFilter())
        logger.addHandler(handler)
    if failure:
        logger.warning("日志文件不可用(%s),仅写终端: %s", failure, path)
        return None
    return path


def reset_logging() -> None:
    """摘掉本模块加的 handler(测试用:每个用例的 DATA_DIR 不同,别把日志写到上一个目录)。"""
    logger = logging.getLogger("graphcode")
    for handler in _handlers:
        logger.removeHandler(handler)
        handler.close()
    _handlers.clear()

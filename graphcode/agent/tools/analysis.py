"""只把当前会话的产物正文注入 Monty。独立 checkout 让暂停、重试和跨会话复用没有共享变量。"""

import atexit
import json
import os
import sysconfig
import threading
from contextlib import ExitStack
from pathlib import Path

from langchain.tools import tool
from pydantic_monty import CollectString, Monty

from graphcode.common.artifacts import load_output
from graphcode.common.runtime import current_session_id, is_cancelled
from graphcode.common.text import middle_truncate
from graphcode.settings import (
    CANCELLED_TOOL_RESULT,
    MONTY_CODE_CHARS,
    MONTY_ERROR_CHARS,
    MONTY_MAX_WORKERS,
    MONTY_MEMORY_BYTES,
    MONTY_OUTPUT_CHARS,
    MONTY_QUEUE_SECONDS,
    MONTY_REQUEST_SECONDS,
    MONTY_SECONDS,
)

_pool: Monty | None = None
_lock = threading.Lock()
_resources = ExitStack()
atexit.register(_resources.close)


def worker_pool() -> Monty:
    """首次分析才启动进程池,不从工作区或 PATH 执行同名程序。"""
    global _pool
    with _lock:
        if _pool is None:
            binary = Path(sysconfig.get_path("scripts")) / (
                "monty.exe" if os.name == "nt" else "monty"
            )
            _pool = _resources.enter_context(
                Monty(
                    binary_path=binary,
                    max_processes=MONTY_MAX_WORKERS,
                    checkout_timeout=MONTY_QUEUE_SECONDS,
                    request_timeout=MONTY_REQUEST_SECONDS,
                )
            )
        return _pool


def render_result(printed: str, value: object) -> str:
    """分块编码,避免先把重复引用的大列表完整展开到宿主内存。"""
    output = printed
    if value is not None:
        encoder = json.JSONEncoder(
            ensure_ascii=False,
            default=lambda obj: list(obj) if isinstance(obj, set) else str(obj),
        )
        parts = (value,) if isinstance(value, str) else encoder.iterencode(value)
        for part in parts:
            if len(output) + len(part) > MONTY_OUTPUT_CHARS:
                return (
                    output
                    + part[: MONTY_OUTPUT_CHARS - len(output)]
                    + "\n[结果已截断，请缩小统计范围]"
                )
            output += part
    return output.strip() or "(无输出，请将结果作为最后一个表达式)"


def analyze(artifact_id: str, code: str) -> str:
    """手动分析和 bash 后处理共用入口,失败时保留引用,不回退到宿主 Python。"""
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    data = ""
    try:
        if not code.strip() or len(code) > MONTY_CODE_CHARS:
            raise ValueError(f"脚本必须为 1 至 {MONTY_CODE_CHARS} 个字符")
        data = load_output(artifact_id, current_session_id())
        printed = CollectString(max_bytes=MONTY_OUTPUT_CHARS)
        # 不挂载目录、不传宿主函数。禁止 sleep 和回调,避免在执行时间预算外等待。
        with worker_pool().checkout(
            limits={
                "max_feed_duration_secs": MONTY_SECONDS,
                "max_memory": MONTY_MEMORY_BYTES,
                "max_total_sleep_secs": 0,
                "max_suspensions": 0,
            }
        ) as session:
            if is_cancelled():
                return CANCELLED_TOOL_RESULT
            result = session.feed_run(
                code, inputs={"data": data}, print_callback=printed
            )
        return render_result(printed.output, result)
    except Exception as exc:
        error = middle_truncate(f"{type(exc).__name__}: {exc}", MONTY_ERROR_CHARS)
        preview = (
            f"\n原文预览（仅供分析）:\n{middle_truncate(data, MONTY_ERROR_CHARS)}"
            if data
            else ""
        )
        return f"error: Monty 分析失败，{error}{preview}\n请用 analyze_artifact 复用已保存的原文，不要重新执行命令。"


@tool
def analyze_artifact(artifact_id: str, code: str) -> str:
    """在 Monty 沙箱分析本会话的工具产物。artifact_id 为工具返回的文件名或 /artifacts/ 引用。
    code 为 Python 子集脚本，变量 data 是原文字符串，最后一个表达式作为结果。
    可用 json 和字符串操作，无法读写文件、联网或导入项目。重试时复用原引用。
    """
    result = analyze(artifact_id, code)
    return CANCELLED_TOOL_RESULT if is_cancelled() else result

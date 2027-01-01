"""bash 工具:执行 shell 命令并返回合并后的输出。"""

import logging
import subprocess
import threading
import time

from langchain.tools import tool
from langchain_core.runnables import RunnableConfig

from graphcode.agent.tools.analysis import analyze
from graphcode.common import artifacts
from graphcode.common.runtime import current_session_id, is_cancelled, workspace
from graphcode.common.text import middle_truncate, truncate_output
from graphcode.jobs import terminate_process
from graphcode.settings import (
    BASH_TIMEOUT,
    BASH_TIMEOUT_MAX,
    CANCELLED_TOOL_RESULT,
    MONTY_ERROR_CHARS,
)

logger = logging.getLogger(__name__)


def finish_analysis(receipt: dict) -> str:
    """退出码属于原命令,不能让处理脚本覆盖或伪造。"""
    result = analyze(receipt["artifact_id"], receipt["code"])
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    return f"{receipt['header']}\nMonty 输出（仅供分析）:\n{result}"


def run_command(cmd: str, limit: int) -> tuple[int, str] | None:
    """在工作区跑一条命令,返回(退出码, 合并输出);被用户停止返回 None,超时抛 TimeoutError。"""
    try:
        # start_new_session:让命令及子进程处于独立进程组,停止时可以整组杀掉
        proc = subprocess.Popen(
            cmd,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",  # 单个非法字节不能让整路输出丢失
            cwd=workspace(),
            start_new_session=True,
        )
    except Exception as err:
        raise OSError(str(err)) from err

    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def drain(pipe, chunks: list[str]) -> None:
        try:
            data = pipe.read() if pipe is not None else ""
            if data:
                chunks.append(data)
        except Exception:
            # 进程被杀后读管道会抛错:这一段输出读不到了,模型会看到空输出,日志里留痕
            logger.debug("读取命令输出失败", exc_info=True)

    out_thread = threading.Thread(
        target=drain, args=(proc.stdout, out_chunks), daemon=True
    )
    err_thread = threading.Thread(
        target=drain, args=(proc.stderr, err_chunks), daemon=True
    )
    out_thread.start()
    err_thread.start()

    deadline = time.monotonic() + limit
    cancelled = False
    timed_out = False
    while proc.poll() is None:
        if is_cancelled():
            cancelled = True
            break
        if time.monotonic() >= deadline:
            timed_out = True
            break
        time.sleep(0.05)

    # 不管怎么结束(命令自己跑完 / 超时 / 取消)都清理整个进程组:
    # shell 用 `&` 留下的后台子进程还在组里占着 stdout/stderr 管道,不杀它们,
    # 下面的读线程永远等不到 EOF。
    terminate_process(proc, timeout=0.5)
    out_thread.join(timeout=1.0)
    err_thread.join(timeout=1.0)
    # 读线程还卡在 read() 里时 close() 会等它持有的缓冲锁而永久死锁(CPython 实测:
    # _io_TextIOWrapper_close → _enter_buffered_busy);只在线程结束后才关,
    # 极少数逃出进程组的子孙导致线程残留时留给进程退出回收。
    for pipe, thread in ((proc.stdout, out_thread), (proc.stderr, err_thread)):
        if pipe is not None and not thread.is_alive():
            try:
                pipe.close()
            except Exception:
                pass

    if cancelled:
        return None
    if timed_out:
        raise TimeoutError(
            f"command timed out after {limit}s"
            f" (use a larger timeout, or job_start for long-running commands)"
        )
    return proc.returncode, "".join(out_chunks) + "".join(err_chunks)


@tool
def bash(
    cmd: str, config: RunnableConfig, timeout: int = BASH_TIMEOUT, result_code: str = ""
) -> str | dict:
    """在工作区执行一次 Shell 命令，合并 stdout 和 stderr，保留退出码。常驻进程请用 job_start。

    Args:
        cmd: 要执行的命令
        timeout: 超时秒数，默认 30，最多 600
        result_code: 可选 Monty Python 脚本。data 是已保存的完整输出字符串，最后一个表达式为结果。
            适合过滤长日志或汇总 JSON，不可访问文件或网络。留空则按原样返回，超长时保留头尾。
    """
    started = time.monotonic()

    def log_result(status: str, code: int | None = None) -> None:
        suffix = f" exit_code={code}" if code is not None else ""
        logger.info("工具 bash %.0fms %s%s", (time.monotonic() - started) * 1000, status, suffix)

    if is_cancelled():
        log_result("取消")
        return CANCELLED_TOOL_RESULT
    try:
        limit = int(timeout)
    except TypeError, ValueError:
        limit = BASH_TIMEOUT
    limit = max(1, min(limit, BASH_TIMEOUT_MAX))
    try:
        finished = run_command(cmd, limit)
    except OSError as err:  # TimeoutError 也是 OSError
        log_result("失败(超时)" if isinstance(err, TimeoutError) else "失败")
        return f"error: {err}"
    if finished is None:
        log_result("取消")
        return CANCELLED_TOOL_RESULT
    returncode, output = finished
    log_result("失败" if returncode else "完成", returncode)

    if result_code.strip():
        header = f"[exit code {returncode}]"
        try:
            artifact_id = artifacts.save_ref(output, "bash", current_session_id())
        except Exception as exc:
            logger.warning("命令原文保存失败", exc_info=True)
            return (
                f"{header} 命令已执行，原文保存失败，未运行 Monty: {exc}\n"
                + middle_truncate(output, MONTY_ERROR_CHARS)
            )
        receipt = {
            "header": f"{header} artifact_id={artifact_id}",
            "artifact_id": artifact_id,
            "code": result_code,
        }
        # 图里必须先写 checkpoint。直接调用工具时没有图节点,在这里完成处理。
        if config.get("configurable", {}).get("defer_bash_analysis"):
            return receipt
        return finish_analysis(receipt)
    if returncode != 0:
        output = f"[exit code {returncode}]\n{output}"
    return truncate_output(output.strip() or "(empty)", "bash")

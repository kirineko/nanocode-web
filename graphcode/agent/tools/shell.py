"""bash 工具:执行 shell 命令并返回合并后的输出。"""

import subprocess
import threading
import time

from langchain.tools import tool

from graphcode.common.runtime import is_cancelled, workspace
from graphcode.common.text import truncate_output
from graphcode.jobs import terminate_process
from graphcode.settings import (
    BASH_TIMEOUT,
    BASH_TIMEOUT_MAX,
    CANCELLED_TOOL_RESULT,
)


@tool
def bash(cmd: str, timeout: int = BASH_TIMEOUT) -> str:
    """Run a shell command and return its combined stdout/stderr with the exit code.

    Usage:
    - The parameter name is `cmd` (a single shell command string).
    - The working directory is already the workspace; avoid `cd` (chain with
      `&&` instead) so the directory stays stable.
    - `timeout` defaults to 30s (max 600s). For anything long-running — dev
      servers, watchers, `tail -f` — use `job_start` instead: bash waits for the
      command to finish and kills it at the timeout.
    - Output over ~30K chars is truncated in the middle; the full output is
      saved to a file and its path is given in the result (read it or grep it).

    Args:
        cmd: The shell command to execute
        timeout: Seconds before the command is killed (default 30, max 600)
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    try:
        limit = int(timeout)
    except (TypeError, ValueError):
        limit = BASH_TIMEOUT
    limit = max(1, min(limit, BASH_TIMEOUT_MAX))
    try:
        # start_new_session:让命令及子进程处于独立进程组,停止时可以整组杀掉
        proc = subprocess.Popen(
            cmd,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=workspace(),
            start_new_session=True,
        )
    except Exception as err:
        return f"error: {err}"

    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def drain(pipe, chunks: list[str]) -> None:
        try:
            data = pipe.read() if pipe is not None else ""
            if data:
                chunks.append(data)
        except Exception:
            pass

    out_thread = threading.Thread(target=drain, args=(proc.stdout, out_chunks), daemon=True)
    err_thread = threading.Thread(target=drain, args=(proc.stderr, err_chunks), daemon=True)
    out_thread.start()
    err_thread.start()

    deadline = time.monotonic() + limit
    cancelled = False
    timed_out = False
    while proc.poll() is None:
        if is_cancelled():
            cancelled = True
            terminate_process(proc, timeout=0.5)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            terminate_process(proc, timeout=0.5)
            break
        time.sleep(0.05)

    out_thread.join(timeout=1.0)
    err_thread.join(timeout=1.0)
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass

    if cancelled:
        return CANCELLED_TOOL_RESULT
    if timed_out:
        return (
            f"error: command timed out after {limit}s"
            f" (use a larger timeout, or job_start for long-running commands)"
        )

    output = "".join(out_chunks) + "".join(err_chunks)
    if proc.returncode != 0:
        output = f"[exit code {proc.returncode}]\n{output}"
    return truncate_output(output.strip() or "(empty)", "bash")

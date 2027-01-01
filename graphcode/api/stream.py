"""NDJSON 流式响应:meta 首行 + 队列里的事件;以及几种固定错误流。"""

import json
import queue

from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, StreamingResponse

from graphcode import config
from graphcode.api.runtime import SHUTDOWN, EventQueue, session_provider, session_workspace
from graphcode.settings import DEFAULT_CWD


def stream_response(
    session_id: str, events: EventQueue, workspace: str | None = None
) -> StreamingResponse:
    """把队列里的事件按 NDJSON 逐行推给前端(首行固定是 meta)。"""

    def build_meta():
        # 请求线程不在 worker 的 ContextVar 里,模型名要按会话绑定的
        # 那家算,得现绑一下 provider
        with config.bound_provider(session_provider(session_id)):
            return {
                "type": "meta",
                "session_id": session_id,
                "provider": config.current_provider().name,
                "model": config.model_name(),
                # 该会话实际使用的工作区(空值回落默认工作区)
                "cwd": workspace if workspace is not None else session_workspace(session_id),
            }

    async def stream():
        try:
            meta = await run_in_threadpool(build_meta)
            yield json.dumps(meta, ensure_ascii=False) + "\n"
            # 每次超时回到异步迭代器,即使模型迟迟不出字,断流也能触发清理。
            while not SHUTDOWN.is_set():
                try:
                    event = await run_in_threadpool(events.get, timeout=0.2)
                except queue.Empty:
                    continue
                if event is None:
                    break
                yield json.dumps(event, ensure_ascii=False) + "\n"
        finally:
            # 走到这里有两种情况:worker 收尾发了 None(此时队列已经没用了),
            # 或者前端断开被生成器关闭(切会话 / 关标签页)。两种都该停止堆积事件:
            # 断开时 worker 还在跑,不收手队列会一直涨。见 runtime.EventQueue。
            events.abandoned = True

    return StreamingResponse(stream(), media_type="application/x-ndjson")


def error_stream(message: str) -> StreamingResponse:
    """不跑 worker,直接回一条 error 事件(校验失败时用)。"""
    return StreamingResponse(
        iter(
            [
                json.dumps({"type": "error", "content": message}, ensure_ascii=False) + "\n",
                '{"type":"done"}\n',
            ]
        ),
        media_type="application/x-ndjson",
    )


def conflict_response() -> JSONResponse:
    """同一个会话已经有一个 worker 在跑。"""
    return JSONResponse(
        status_code=409,
        content={"error": "该会话正在后台运行，请先停止或等待完成"},
    )


def workspace_or_default(stored: str) -> str:
    """库里存的 workspace 为空时回落到默认工作区。"""
    return stored or DEFAULT_CWD

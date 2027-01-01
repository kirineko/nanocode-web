"""临时故障的有限重试:模型流与只读工具共用,不把重试扩散到有副作用的操作。"""

import random
import time
from collections.abc import Callable, Iterator
from typing import Any, TypeVar

import httpx
import openai

from graphcode.common.runtime import is_cancelled
from graphcode.settings import MODEL_RETRY_BACKOFF, MODEL_RETRY_JITTER, MODEL_RETRIES

T = TypeVar("T")


def retryable_error(err: BaseException) -> bool:
    """只对临时故障重试;4xx 参数/权限/结构化输出错误不在此列。"""
    if isinstance(err, (openai.APIConnectionError, openai.APITimeoutError, openai.RateLimitError)):
        return True
    if isinstance(err, openai.APIStatusError):
        return err.status_code in (408, 429, 500, 502, 503, 504)
    if isinstance(err, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout)):
        return True
    if isinstance(err, httpx.HTTPStatusError):
        return err.response.status_code in (408, 429, 500, 502, 503, 504)
    return False


def wait_before_retry(attempt: int) -> bool:
    """等待第 attempt 次重试;用户取消时立即返回 False,不睡满退避时间。"""
    delay = MODEL_RETRY_BACKOFF * (2 ** max(0, attempt - 1))
    if MODEL_RETRY_JITTER:
        delay += random.uniform(0, MODEL_RETRY_JITTER)
    deadline = time.monotonic() + delay
    while time.monotonic() < deadline:
        if is_cancelled():
            return False
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    return not is_cancelled()


def stream_with_retry(factory: Callable[[], Iterator[T]]) -> Iterator[T]:
    """延迟创建并消费流;**只在任何 chunk 交付前**允许重试。

    一旦吐过 token/tool_call 分片,后续网络错误必须原样抛出:重新生成会把同一段
    内容重复发给界面,也可能重复工具副作用。 factory 在每次尝试时才调用,避免第一次
    失败发生在创建生成器时漏过重试。
    """
    attempt = 0
    while True:
        try:
            stream = factory()
            try:
                for chunk in stream:
                    yield chunk
                    # 一旦有内容交给调用方,这个生成器就不能再重开。
                    attempt = -1
            finally:
                close = getattr(stream, "close", None)
                if close:
                    close()
            return
        except Exception as err:
            # attempt=-1 = 已经交付过 chunk;取消时也不再重试。
            if attempt < 0 or attempt >= MODEL_RETRIES or is_cancelled() or not retryable_error(err):
                raise
            attempt += 1
            if not wait_before_retry(attempt):
                raise


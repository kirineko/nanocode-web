"""文本与消息 content 的通用处理:截断、路径过滤、content-block 解析、token 估算。"""

import json
import re
from pathlib import Path
from typing import Any

from langchain.messages import AIMessage, AnyMessage

from graphcode.settings import IGNORE_DIRS, MAX_OUTPUT

# 实测 deepseek-flash 的分词比(每 1k 字符的 token 数):中文 523、英文 156、代码 253、
# JSON 344、纯数字 454。这里按字符类别取偏保守(偏高)的权重——宁可早一点触发压缩。
_CJK_RE = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]")
_DIGIT_RE = re.compile(r"[0-9]")
IMAGE_TOKEN_ESTIMATE = 1100  # 一张图片的粗略 token 估计(真实值由 API 的 usage 给出)




def middle_truncate(text: str, limit: int) -> str:
    """截断到 limit 字符以内,保留头尾关键信息"""
    if len(text) <= limit:
        return text
    head = text[: limit // 2]
    tail = text[-(limit - limit // 2) :]
    return f"{head}\n... [truncated {len(text) - limit} chars] ...\n{tail}"


def truncate(text: str) -> str:
    """截断过长的输出,保留头尾"""
    return middle_truncate(text, MAX_OUTPUT)


def truncate_output(text: str, label: str = "output") -> str:
    """工具输出超过 MAX_OUTPUT 时:完整内容落盘,只返回头尾预览 + 文件路径。

    中段截断是**永久丢弃**的:模型想看被省略的那段只能重跑命令(有副作用的命令甚至不能重跑)。
    落盘后模型可以用 `read(path, offset, limit)` 或 `grep` 把整份输出翻出来,完整内容也不占
    上下文(跟 deepagents 的 `tool_token_limit_before_evict` 一个思路)。
    落盘失败(磁盘满/权限)时退回原来的中段截断,不让工具因此报错。
    """
    if len(text) <= MAX_OUTPUT:
        return text
    try:
        from graphcode.common import artifacts
        from graphcode.jobs import current_session

        path = artifacts.save(text, label, current_session())
    except Exception:
        return middle_truncate(text, MAX_OUTPUT)
    head_len = MAX_OUTPUT // 2
    tail_len = MAX_OUTPUT - head_len
    omitted = len(text) - MAX_OUTPUT
    return (
        f"{text[:head_len]}\n"
        f"... [output truncated: {len(text)} chars total, {omitted} chars omitted; "
        f"full output saved to {path} — use read('{path}', offset, limit) "
        f"or grep to inspect the rest] ...\n"
        f"{text[-tail_len:]}"
    )


def should_ignore(parts) -> bool:
    """路径各段中是否包含应忽略的目录"""
    return any(part in IGNORE_DIRS for part in parts)


def rel_path(path: Path, root: str) -> str:
    """相对工作区的路径;路径在工作区之外(模型给了绝对路径)时原样返回。"""
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def message_text(content: Any) -> str:
    """提取消息 content 里的文本(LangChain content 可能是 str 或 content-block 列表)"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "") for block in content if isinstance(block, dict)
        )
    return ""


def image_blocks(content: Any) -> list[dict]:
    """取出 content 里的图片块(image_url / image 类型)。"""
    if not isinstance(content, list):
        return []
    return [
        block
        for block in content
        if isinstance(block, dict) and block.get("type") in ("image_url", "image")
    ]


def image_urls(content: Any) -> list[str]:
    """取出 content 里图片的 URL/data URL(发给模型的就是这个字符串)。"""
    urls: list[str] = []
    for block in image_blocks(content):
        if block.get("type") == "image_url":
            value = block.get("image_url")
            url = value.get("url") if isinstance(value, dict) else value
        else:  # {"type": "image", "url": ...}
            url = block.get("url")
        if isinstance(url, str) and url:
            urls.append(url)
    return urls


def user_content(text: str, images: list[str] | None = None) -> Any:
    """把用户文本 + 图片 data URL 组装成 HumanMessage 的 content。

    没有图片时仍然是纯字符串(历史里绝大多数消息都是这样);有图片时用
    OpenAI 兼容的 content-block 数组,DeepSeek 的图片输入就是这个格式。
    """
    urls = [url for url in (images or []) if url]
    if not urls:
        return text
    blocks: list[dict] = []
    if text:
        blocks.append({"type": "text", "text": text})
    for url in urls:
        blocks.append({"type": "image_url", "image_url": {"url": url}})
    return blocks


def estimate_text_tokens(text: str) -> int:
    """估算一段文本的 token 数(拿不到真实 usage 时的兜底)"""
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    digits = len(_DIGIT_RE.findall(text))
    other = max(len(text) - cjk - digits, 0)
    return int(cjk * 0.55 + digits * 0.45 + other * 0.28) + 1


def estimate_message_tokens(msg: AnyMessage) -> int:
    """估算单条消息占用的 token(含工具调用参数/工具结果/图片/角色开销)"""
    text = message_text(msg.content)
    if isinstance(msg, AIMessage) and msg.tool_calls:
        text += json.dumps(
            [{"name": call["name"], "args": call["args"]} for call in msg.tool_calls],
            ensure_ascii=False,
        )
    # 图片按每张一个粗略常数估(真实值以模型返回的 usage 为准,那才是锚点)
    images = len(image_blocks(msg.content))
    return estimate_text_tokens(text) + IMAGE_TOKEN_ESTIMATE * images + 4

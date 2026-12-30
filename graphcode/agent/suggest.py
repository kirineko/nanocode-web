"""输入框幽灵补全:看最近几轮对话,猜用户接下来要打的字(非思考的小调用)。

请求形状是刻意排的 —— **稳定前缀在前,每次变化的草稿在最后**:

    [SystemMessage: 固定指令 + 最近几轮对话]  ← 同一轮里每次都一样(能命中前缀缓存)
    [HumanMessage: 用户已经打的字 + 一句「接着写」]  ← 每次都不一样(按未命中价)

DeepSeek 的缓存按前缀匹配(从第 0 个 token 起完全一致才算命中,见 DESIGN.md「前缀缓存」
一节),所以把上下文放 system 里、草稿放最后一条,连打几个停顿只付「草稿那一小段」
的未命中价(实测上下文 ≈415 tokens、草稿 ≈10 tokens,命中后每次约 0.00013 元;
最坏全未命中约 0.00055 元)。

任何异常/超时都返回空串:补全只是锦上添花,不能让输入框等它。
"""

from langchain.messages import HumanMessage, SystemMessage

from graphcode import storage
from graphcode.agent.llm import aux_model
from graphcode.common.text import message_text
from graphcode.settings import (
    SUGGEST_CONTEXT_CHARS,
    SUGGEST_CONTEXT_TURNS,
    SUGGEST_MAX_CHARS,
    SUGGEST_MAX_TOKENS,
    SUGGEST_MIN_DRAFT,
    SUGGEST_TIMEOUT,
)

SUGGEST_PROMPT = (
    "You autocomplete the chat input of a coding agent. "
    "Below are the most recent turns of this conversation; then the user starts typing a "
    "new message. Continue ONLY what should come next.\n"
    "Rules:\n"
    "- Output only the continuation text: no quotes, no explanation, no newline.\n"
    f"- At most {SUGGEST_MAX_CHARS} characters.\n"
    "- Never repeat the text the user has already typed.\n"
    "- Match the language and tone of the user's own messages.\n"
    "- Output an empty message if you cannot continue confidently.\n"
    "\n## Recent conversation\n\n{context}\n"
)


def context_text(session_id: str) -> str:
    """最近几轮对话的纯文本(只取 human/ai 的正文,工具结果不送)。

    为什么用 `history.page(turns=...)` 而不是读 checkpoint:流水表是按提问分页的,
    一次查询就拿到「最近 N 个提问」;checkpoint 里那边是完整状态,又大又得自己筛。
    工具结果不送:一个 grep 的结果几千 token,对「用户下一句想说什么」毫无帮助。
    """
    try:
        rows = storage.history.page(session_id, turns=SUGGEST_CONTEXT_TURNS, limit=200)
    except Exception:
        return ""
    lines: list[str] = []
    for row in rows:
        kind = row.get("kind")
        if kind not in ("human", "ai"):
            continue
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        prefix = "用户" if kind == "human" else "助手"
        lines.append(f"{prefix}: {text[:SUGGEST_CONTEXT_CHARS]}")
    return "\n".join(lines)


def suggest(session_id: str, draft: str) -> str:
    """给已经打出来的草稿草拟一段续写;没得补 / 失败 / 超时都返回空串。"""
    if len(draft.strip()) < SUGGEST_MIN_DRAFT:
        return ""
    if not storage.get_session(session_id):
        return ""  # 会话不存在(或草稿会话还没建库):没有上下文,也就不猜
    context = context_text(session_id)
    messages = [
        SystemMessage(content=SUGGEST_PROMPT.format(context=context or "(还没聊过)")),
        HumanMessage(
            content=(
                "The user has typed so far:\n"
                f"{draft}\n\n"
                "Continue from exactly this point (do not repeat it)."
            )
        ),
    ]
    try:
        reply = aux_model(max_tokens=SUGGEST_MAX_TOKENS, timeout=SUGGEST_TIMEOUT).invoke(
            messages
        )
    except Exception:
        return ""  # 超时、断网、没配 key:当作没有补全
    return clean_suggestion(draft, message_text(getattr(reply, "content", "")))


def clean_suggestion(draft: str, raw: str) -> str:
    """把模型输出收拾成「紧接在草稿后面」的一段文字。

    - 只要第一行:一到换行就不像「续写」了(而且镜像层会顶到第二行去);
    - 去掉引号;
    - 模型经常把草稿复述一遍再接着写(`draft + 续写`),那样会显示成重复两遍,得剥掉。
    """
    text = raw.strip()
    if not text:
        return ""
    text = text.splitlines()[0].strip().strip("\"'“”‘’「」")
    for typed in (draft, draft.rstrip()):
        if typed and text.startswith(typed):
            text = text[len(typed) :].lstrip()
            break
    if len(text) > SUGGEST_MAX_CHARS:
        text = text[:SUGGEST_MAX_CHARS]
    return text

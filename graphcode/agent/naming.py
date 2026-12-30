"""用模型给会话起一个短标题(非思考的小调用,见 llm.aux_model)。

建会话时先按首条用户消息截断出一个标题(`storage.derive_title`),列表里立刻有字;
第一轮跑起来后这里再调一次模型压成短标题替换掉。取名失败/超时都不影响对话,
调用方保留那个截断标题就行。
"""

from langchain.messages import HumanMessage, SystemMessage

from graphcode.agent.llm import aux_model
from graphcode.common.text import message_text
from graphcode.settings import AUTO_TITLE_MAX_CHARS, AUTO_TITLE_MAX_TOKENS

TITLE_PROMPT = (
    "You name chat sessions. Given the user's first message to a coding agent, "
    "output ONE short title for the session.\n"
    "Rules:\n"
    "- Same language as the user's message.\n"
    f"- At most {AUTO_TITLE_MAX_CHARS} characters (a CJK character counts as one).\n"
    "- Output the title only: no quotes, no prefix like 'Title:' or '标题:', "
    "no trailing punctuation, no explanation, no newline."
)


def generate_title(first_message: str) -> str:
    """首条用户消息 → 短标题;没有消息或模型没给出东西时返回空串。"""
    text = " ".join(first_message.split())
    if not text:
        return ""
    reply = aux_model(max_tokens=AUTO_TITLE_MAX_TOKENS).invoke(
        [
            SystemMessage(content=TITLE_PROMPT),
            # 只要首条消息(前 2000 字符足够看出在做什么;真粘了个大文件也不必全送)
            HumanMessage(content=text[:2000]),
        ]
    )
    return clean_title(message_text(getattr(reply, "content", "")))


def clean_title(raw: str) -> str:
    """把模型吐出来的东西收拾成一行标题:去引号/前缀/换行,超长截断。"""
    text = raw.strip()
    if not text:
        return ""
    # 只取第一行:模型偶尔「标题\n解释」这样多给一行
    for line in text.splitlines():
        if line.strip():
            text = line.strip()
            break
    text = text.strip("\"'“”‘’「」『』《》【】").strip()
    for prefix in ("标题:", "标题：", "Title:", "title:", "名称:", "名称："):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
            break
    text = " ".join(text.split())  # 中间的空格压成一个
    if len(text) > AUTO_TITLE_MAX_CHARS:
        text = text[:AUTO_TITLE_MAX_CHARS] + "…"
    return text

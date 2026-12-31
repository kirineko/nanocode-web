"""AI 辅助接口:输入框的幽灵补全(非思考的小调用)。

前端有开关(配置面板里的「AI 辅助」),关掉时前端根本不请求这里。
"""

from fastapi import APIRouter

from graphcode import config
from graphcode.agent import suggest as suggest_agent
from graphcode.api.runtime import session_provider
from graphcode.api.schemas import SuggestRequest
from graphcode.providers import MODEL_PROVIDERS

router = APIRouter()


@router.post("/api/suggest")
def suggest(req: SuggestRequest):
    """用户在输入框里打了一半 → 一段续写(失败/超时/没得补都返回空串,不报错)。

    刻意不拿 `session.lock`、也不写任何东西:这只是打字停顿时的一个建议,
    不该挡住正在跑的那一轮,失败也不该弹错。会话正在运行时前端不会来问。
    用哪家模型:请求带的(草稿会话还没建库) > 会话绑定的那家(见 session_provider)。
    """
    session_id = req.session_id.strip()
    provider = req.provider if req.provider in MODEL_PROVIDERS else ""
    provider = provider or (session_provider(session_id) if session_id else "")
    with config.bound_provider(provider):
        return {"suggestion": suggest_agent.suggest(session_id, req.draft)}

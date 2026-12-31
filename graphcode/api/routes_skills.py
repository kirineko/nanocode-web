"""技能(skills)列表接口:给输入框的斜杠命令菜单做补全。

只读目录、不碰会话锁、不写任何东西 —— 输入框里一敲 `/` 就会来问一次,它不该被正在跑的
那一轮挡住,也不该因为失败弹错(前端拿不到列表就当没有技能)。

返回的只有 name + description(跟 system 提示词里列的是同一份数据):菜单位置有限,
正文几万字没法往下拉框里塞,也用不上 —— 选中之后是后端按名字把正文展开进消息的
(见 common/skills.py: expand_command)。
"""

from fastapi import APIRouter

from graphcode.api.runtime import session_workspace
from graphcode.common.runtime import resolve_workspace
from graphcode.common.skills import load_skills

router = APIRouter()


@router.get("/api/skills")
def skills_list(workspace: str = "", session_id: str = ""):
    """列出某个工作区能用的 skill(工作区跟会话一样先看显式传的、再看会话存的)。"""
    if workspace:
        workspace_dir, error = resolve_workspace(workspace)
    elif session_id.strip():
        workspace_dir, error = session_workspace(session_id.strip()), ""
    else:
        workspace_dir, error = "", ""
    if error:
        return {"skills": [], "error": error}
    # 空串 = 用默认工作区(load_skills 会回落到 runtime.workspace())
    skills = load_skills(workspace_dir or None)
    return {
        "skills": [
            {"name": skill.name, "description": skill.description, "source": skill.source}
            for skill in skills
        ]
    }

"""人工审批的两条规则:工具名级开关 + 路径级守卫。

`agent/graph.py` 的 `tool_node` 只有**一个** `interrupt()` 调用点,LangGraph 按调用顺序把
resume 的值配给 interrupt() —— 所以「弹不弹」必须在这里**一次判定完**,不能写两个 interrupt。
`approval_request()` 就是这个唯一的判定:返回 None = 直接执行,返回 dict = 挂起等用户批准。

两条规则:

1. **工具名级**(`APPROVAL_TOOLS` + 会话开关 `is_approval_required()`):打开开关时
   bash / write / edit / delete / job_start 都要批准。这是用户主动打开的「谨慎模式」。
2. **路径级**(`PATH_GUARD_TOOLS`,默认 write / edit / delete):目标解析后落在允许的根之外
   就**始终**要批准 —— 不看会话开关,因为它守的正是开关关着的时候。允许的根:工作区、
   系统临时目录(实测 4 个会话里 355/356 次越界都是模型自己往 /tmp 写分析脚本,不豁免的话
   每次都要弹)、本应用自己的输出落盘目录;`PATH_GUARD_EXTRA_ROOTS` 可再加。

为什么只守写操作:读/搜索(ls/read/grep/glob)的越界在真实数据里几乎不存在(豁免 /tmp 后
只有 1 次),而它们的「搜索范围可能碰到规则子树」判定是另一套麻烦得多的东西(glob 的绝对
pattern 和 `..` 都会无视工作区 —— 实测 `glob("/etc/*")` 直接列出 /etc)。等真的需要再说。

限制:这条规则只看 `path` 参数,**挡不住 bash** —— bash 没有路径参数,可以 `cat`/`rm` 任何
文件。它守的是「模型用 write/edit/delete 悄悄改工作区外的文件」,不构成沙箱。
"""

import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from graphcode import config
from graphcode.common import artifacts
from graphcode.common.paths import target_path
from graphcode.common.runtime import forced_approval, is_approval_required, workspace
from graphcode.settings import (
    APPROVAL_TOOLS,
    PATH_GUARD,
    PATH_GUARD_EXTRA_ROOTS,
    PATH_GUARD_TOOLS,
)


def allowed_roots() -> list[Path]:
    """可以不经批准就写入的根(全部 resolve 成真实路径再比较)。"""
    raw = [
        workspace(),
        *_temp_roots(),
        artifacts.ARTIFACT_DIR,  # 本应用自己的输出落盘目录
        config.DATA_DIR + "/memories",  # /memories 是显式持久化根,不是任意 ~/.graphcode 文件
        *PATH_GUARD_EXTRA_ROOTS,
    ]
    roots: list[Path] = []
    for item in raw:
        if not item:
            continue
        try:
            resolved = Path(item).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _temp_roots() -> list[str]:
    """Windows 只豁免系统临时目录,避免额外放行当前盘的 tmp 目录。"""
    roots = ["/tmp"] if os.name == "posix" else []
    try:
        roots.append(tempfile.gettempdir())
    except OSError:
        pass
    return roots


def outside_workspace(path: str) -> str:
    """`path` 解析后是否落在允许的根之外;是 → 返回解析后的绝对路径,否则空串。

    resolve() 必须做:否则 `../x`、`ws/link/x`(ws 里指向外面的符号链接)都能绕过比较。
    工作区自己也可能是个符号链接,所以两侧都 resolve 后再比。
    """
    if not isinstance(path, str) or not path:
        return ""
    try:
        target = target_path(path).resolve()
    except (OSError, RuntimeError, ValueError):
        return ""  # 解析不了就别拦,工具自己会报错
    for root in allowed_roots():
        if target.is_relative_to(root):
            return ""
    return str(target)


def approval_request(name: str, args: Mapping[str, Any], tool_call_id: str = "") -> dict[str, str] | None:
    """这次工具调用要不要人工批准;要 → 返回附加信息(rule / target),不要 → None。

    `rule` 说明是哪条规则触发的(前端/终端据此给出原因):
      - "path":路径级守卫(write/edit/delete 的目标在工作区外);
      - "tool":工具名级开关。
    两条都命中时取 "path" —— 它给的信息更有用,而且它本来就要批准。

    第三条规则**不另立名目**:`tool_call_id` 是那条**正在等审批**的调用时,即使开关关着
    也照样拦(原因沿用当初那条请求的 rule)。恢复挂起时 LangGraph 会重跑整个 tool_node,
    闸门必须再成立一次才能消费掉 resume 值 —— 但只对**这一个** id 成立:以前的实现是
    「有挂起就把开关整个强制打开」,批完一次之后这条会话所有工具调用都要审批(踩过的坑)。
    """
    if PATH_GUARD and name in PATH_GUARD_TOOLS:
        target = outside_workspace(str(args.get("path") or ""))
        if target:
            return {"rule": "path", "target": target}
    if name in APPROVAL_TOOLS and is_approval_required():
        return {"rule": "tool"}
    pending = forced_approval(tool_call_id)
    if pending is not None and name in APPROVAL_TOOLS:
        gate = {"rule": str(pending.get("rule") or "tool")}
        target = str(pending.get("target") or "")
        if target:
            gate["target"] = target
        return gate
    return None

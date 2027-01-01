"""可选工具发现:用一个小 schema 代替每轮携带所有可选工具。"""

from langchain.tools import tool

from graphcode.common.runtime import loaded_tool_groups


@tool
def tool_search(query: str) -> dict[str, object]:
    """Find and load optional tool groups needed for the current task.

    Use when the user asks for research, web access, background processes, or a
    capability not present in the current tool list. Loaded tools appear on the
    next model call, not in the same response. Core file and shell tools are
    always available and do not need discovery.

    Args:
        query: Capability to find, e.g. "web search", "research", or "background jobs"
    """
    # 注册表导入本模块时还未完成 TOOL_GROUPS 初始化,必须延迟到实际调用。
    from graphcode.agent.tools import TOOL_GROUPS, enabled_group_tools

    text = query.lower()
    aliases = {
        "artifacts": ("artifact", "monty", "产物", "日志分析", "分析日志", "输出分析", "分析输出"),
        "lsp": ("lsp", "diagnostic", "type check", "typecheck", "类型检查", "诊断", "语法检查"),
        "web": ("web", "联网", "网页", "搜索", "search", "fetch", "http"),
        "research": ("research", "调研", "研究", "investigate", "资料"),
        "jobs": ("job", "后台", "服务", "进程", "server", "process", "watch"),
    }
    matched = [group for group, words in aliases.items() if any(word in text for word in words)]
    if not matched:
        return {
            "content": (
                "error: no optional tool group matched. Available groups: "
                + ", ".join(sorted(TOOL_GROUPS))
                + ". Try a capability such as artifacts, lsp, web, research, or jobs."
            ),
            "tool_groups": list(loaded_tool_groups()),
        }
    current = list(loaded_tool_groups())
    loaded: list[str] = []
    unavailable: list[str] = []
    for group in matched:
        if group not in current:
            current.append(group)
        if enabled_group_tools(group):
            loaded.append(group)
        else:
            unavailable.append(group)
    lines = [
        "已加载可选工具组(下一次模型调用生效): " + ", ".join(loaded)
        if loaded
        else "没有新的工具组可加载。"
    ]
    if unavailable:
        lines.append("未启用: " + ", ".join(unavailable) + " (web 需要在配置中开启搜索并配置 Key)")
    for group in loaded:
        names = ", ".join(tool.name for tool in enabled_group_tools(group))
        lines.append(f"{group}: {names}")
    lines.append("请在下一次模型调用中使用这些工具;它们仍受正常审批与权限规则约束。")
    # StructuredTool.invoke 会隔离并恢复 ContextVar:把选择结果随结构化 ToolMessage
    # 返回,由外层 tool_node 显式写回图状态,不能依赖工具内部 set ContextVar 泄漏。
    return {"content": "\n".join(lines), "tool_groups": current}

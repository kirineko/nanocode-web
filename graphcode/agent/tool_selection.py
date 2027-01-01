"""可选工具组的轻量选择:只分析用户最新指令,不分析不可信的 skill/网页正文。

当用户没有明确说出工具名时,模型可用 tool_search 发现并按需加载可选组;这比
把所有工具 schema 永远放进请求更稳,也比强行每次多一次搜索往返更少约束。

这是 schema 体积优化,不是权限系统。选错最多是多带/少带一组工具声明;工具本身
仍经过配置开关、路径守卫与人工审批。基础文件/shell 工具不经过选择器。
"""

from graphcode.agent.tools import TOOL_GROUPS
from graphcode.common.runtime import active_skill_tools, loaded_tool_groups

# 用较具体的动词/名词,不拿「任务」「搜索文件」这类常用词误开 jobs/web。
_INTENT_WORDS = {
    "artifacts": ("artifact", "monty", "分析产物", "日志分析", "分析日志", "输出分析", "分析输出"),
    "lsp": ("lsp", "类型检查", "类型错误", "语法检查", "代码诊断", "type check", "typecheck", "diagnostics"),
    "research": (
        "research_task", "调研", "深入研究", "资料核实", "外部资料", "最新文档",
        "deep research", "investigate", "研究子代理", "深入调研", "查证",
    ),
    "web": (
        "web_search", "web_fetch", "联网搜索", "搜索网页", "抓取网页", "网页正文",
        "查最新", "最新版本", "官方网站", "官方文档", "search the web", "fetch url",
    ),
    "jobs": (
        "job_start", "job_list", "job_logs", "job_stop", "后台任务", "常驻进程",
        "开发服务器", "启动服务", "停止服务", "后台服务", "dev server", "uvicorn",
        "npm run dev", "vite", "watchdog",
    ),
}


def select_tool_groups(user_text: str = "") -> tuple[str, ...]:
    """返回本轮稳定工具组:已加载 ∪ 显式 skill ∪ 最新用户明确意图。

    只扫描 user_text 的最后一段用户消息;skill 正文由 worker 展开,不能靠其中的
    「请使用 jobs」提升能力。斜杠 skill 声明是唯一可信的 skill 激活来源。
    """
    groups = [group for group in loaded_tool_groups() if group in TOOL_GROUPS]
    for group in active_skill_tools():
        if group in TOOL_GROUPS and group not in groups:
            groups.append(group)
    text = user_text.lower()
    for group, words in _INTENT_WORDS.items():
        if group not in groups and any(word in text for word in words):
            groups.append(group)
    return tuple(groups)

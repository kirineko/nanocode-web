"""Agent 模块:LangGraph 图、模型客户端、历史处理、上下文压缩、工具。

  graph.py     状态定义、系统提示词、tool_node/limit_node、条件路由、组图并编译
  llm.py       模型客户端(按当前 API Key 懒加载)与 llm_call 节点
  history.py      历史切分/修复(压缩边界、工具配对、挂起调用)
  permissions.py  人工审批的两条规则(工具名级开关 + 路径级守卫),tool_node 只判一次
  usage.py        上下文占用计量(锚点 + 估算)
  compact.py      上下文压缩(摘要提示词 + 调模型写摘要 + compact_node)
  tools/          14 个工具(联网那 2 个只在开了 DeepSeek Search 时才绑给模型),见 tools/__init__.py
"""

from graphcode.agent.graph import RECURSION_LIMIT, MessagesState, agent, build_graph
from graphcode.agent.tools import tools, tools_by_name
from graphcode.agent.usage import context_usage

__all__ = [
    "MessagesState",
    "RECURSION_LIMIT",
    "agent",
    "build_graph",
    "context_usage",
    "tools",
    "tools_by_name",
]

"""工具组选择与上下文用量估算。"""

from langchain.messages import AIMessage, AnyMessage, HumanMessage

from graphcode import config
from graphcode.agent.tool_selection import select_tool_groups
from graphcode.agent.tools import active_tools, enabled_group_tools, tools_for_groups
from graphcode.agent.usage import context_usage
from graphcode.common.runtime import code_mode_enabled, set_code_mode, set_loaded_tool_groups


def tool_names(tools) -> set[str]:
    return {tool.name for tool in tools}


# ---------------------------------------------------------------- 工具组选择
def test_no_intent_selects_nothing():
    assert select_tool_groups("帮我看看这个函数") == ()
    # 「任务」「搜索文件」这类常用词不能误开 jobs / web
    assert select_tool_groups("搜索文件里的任务") == ()


def test_intent_words_select_groups():
    assert "jobs" in select_tool_groups("帮我起一个后台服务")
    assert "web" in select_tool_groups("查最新版本的官方文档")
    assert "lsp" in select_tool_groups("跑一下类型检查")


def test_loaded_groups_are_sticky():
    set_loaded_tool_groups(("jobs",))
    assert select_tool_groups("无关的话") == ("jobs",)
    set_loaded_tool_groups(())


def test_unknown_loaded_groups_are_ignored():
    set_loaded_tool_groups(("bogus",))
    assert select_tool_groups("无关的话") == ()


def test_selection_is_stable_order_no_duplicates():
    set_loaded_tool_groups(("jobs",))
    groups = select_tool_groups("启动服务并且做类型检查")
    assert len(groups) == len(set(groups))
    assert groups[0] == "jobs"  # 已加载的在前


# ---------------------------------------------------------------- 工具 schema 组成
def test_core_tools_always_present():
    names = tool_names(tools_for_groups((), code_mode=False))
    for required in ("bash", "ls", "read", "write", "edit", "delete", "grep", "glob", "tool_search"):
        assert required in names
    # 可选组默认不出现
    assert "job_start" not in names
    assert "lsp_check" not in names


def test_optional_group_only_when_selected():
    names = tool_names(tools_for_groups(("jobs",), code_mode=False))
    assert {"job_start", "job_list", "job_logs", "job_stop"} <= names
    assert "lsp_check" not in names


def test_code_mode_replaces_direct_tools():
    names = tool_names(tools_for_groups((), code_mode=True))
    assert "code_mode" in names
    for replaced in ("bash", "ls", "read", "write", "edit", "grep", "glob", "show_image"):
        assert replaced not in names
    # delete 保留直接调用(始终单独可见、可审批)
    assert "delete" in names


def test_code_mode_uses_runtime_flag_when_not_given():
    set_code_mode(True)
    try:
        assert code_mode_enabled() is True
        assert "code_mode" in tool_names(tools_for_groups(()))
    finally:
        set_code_mode(False)
    assert "bash" in tool_names(tools_for_groups(()))


def test_web_group_requires_search_enabled():
    assert enabled_group_tools("web") == []  # 没配 key 时不暴露
    config.set_fields("deepseek", api_key="sk-x")
    assert tool_names(tools_for_groups(("web",), code_mode=False)) >= {"web_search", "web_fetch"}


def test_unknown_group_is_ignored():
    assert tool_names(tools_for_groups(("ghost",), code_mode=False)) == tool_names(
        tools_for_groups((), code_mode=False)
    )


def test_active_tools_uses_loaded_and_skill_groups():
    from graphcode.common.runtime import set_skill_tools

    set_loaded_tool_groups(("jobs",))
    set_skill_tools(("lsp",))
    try:
        names = tool_names(active_tools(code_mode=False))
        assert "job_start" in names and "lsp_check" in names
    finally:
        set_loaded_tool_groups(())
        set_skill_tools(())


# ---------------------------------------------------------------- 上下文用量
def test_context_usage_without_anchor_estimates():
    msgs: list[AnyMessage] = [HumanMessage(content="你好"), AIMessage(content="你好呀")]
    usage = context_usage(msgs, summary="", compaction=None)
    assert usage["exact"] is False
    assert usage["tokens"] > 0
    assert usage["messages"] == 2
    assert usage["has_summary"] is False
    assert usage["output_tokens"] == 0
    assert usage["percent"] == round(usage["tokens"] / usage["window"] * 100, 1)
    assert usage["window"] == config.context_window()
    assert usage["auto_compact_percent"] == config.auto_compact_percent()


def test_context_usage_uses_latest_usage_anchor():
    anchor = AIMessage(
        content="reply",
        usage_metadata={
            "input_tokens": 1000,
            "output_tokens": 50,
            "total_tokens": 1050,
            "input_token_details": {"cache_read": 800},
        },
    )
    after = HumanMessage(content="next question")
    usage = context_usage([HumanMessage(content="q"), anchor, after])
    assert usage["exact"] is True
    assert usage["input_tokens"] == 1000
    assert usage["output_tokens"] == 50
    assert usage["cache_read"] == 800
    # tokens = input + output + 之后新增消息的估算
    assert usage["tokens"] > 1050


def test_context_usage_anchor_before_compaction_boundary_ignored():
    old_anchor = AIMessage(
        content="old",
        usage_metadata={"input_tokens": 9999, "output_tokens": 1, "total_tokens": 10000},
    )
    msgs: list[AnyMessage] = [HumanMessage(content="q"), old_anchor, HumanMessage(content="new")]
    usage = context_usage(msgs, compaction={"messages_after": 2})
    assert usage["exact"] is False
    assert usage["tokens"] < 9999


def test_context_usage_has_summary_and_history_path_flag():
    usage = context_usage([HumanMessage(content="q")], summary="先前摘要")
    assert usage["has_summary"] is True
    with_history = context_usage(
        [HumanMessage(content="q")], summary="s", compaction={"history_path": "/artifacts/x.md"}
    )
    assert with_history["tokens"] > usage["tokens"]  # 提示词多了一段路径说明


def test_context_usage_respects_auto_compact_percent_setting():
    config.set_auto_compact_percent(70)
    usage = context_usage([HumanMessage(content="q")])
    assert usage["auto_compact_percent"] == 70

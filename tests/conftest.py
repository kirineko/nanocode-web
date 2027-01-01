"""测试公共夹具:隔离数据目录、重置运行时 ContextVar、提供假模型。

为什么在模块顶层就设环境变量:`graphcode.storage.db` 在 import 时按 GRAPHCODE_DB
建库开连接,`graphcode.config.CONFIG_PATH` 也是 import 时算出来的 —— fixture 里再
改已经晚了。所以测试用的 db / 配置文件在 conftest 导入最早处就定好。
"""

import json
import os
import shutil
import tempfile
import uuid

_TEST_ROOT = tempfile.mkdtemp(prefix="graphcode-tests-")
os.environ["GRAPHCODE_DB"] = os.path.join(_TEST_ROOT, "graphcode.db")
os.environ["GRAPHCODE_CONFIG"] = os.path.join(_TEST_ROOT, "config.json")
os.environ["GRAPHCODE_LSP_ROOTS"] = ""  # 关 LSP:测试里不探测/下载语言服务器

import pytest  # noqa: E402
from langchain.messages import AIMessageChunk  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402

from graphcode import config  # noqa: E402
from graphcode.agent import llm  # noqa: E402
from graphcode.common import artifacts, logging_setup, notices, runtime  # noqa: E402
from graphcode.common.runtime import ApprovalSwitch  # noqa: E402
from graphcode.envs import pet  # noqa: E402


def pytest_sessionfinish(session, exitstatus):
    """整个测试会话跑完删掉临时根目录(不留在 /tmp)。"""
    # Windows 不允许删除仍被 SQLite 打开的文件。
    from graphcode.storage import db

    logging_setup.reset_logging()
    db.checkpointer.conn.close()
    db._conn.close()
    shutil.rmtree(_TEST_ROOT)


class FakeChatModel:
    """按脚本吐 chunk 的假模型;每次 stream 消耗一份脚本。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.prompts: list = []

    def stream(self, prompt):
        self.prompts.append(prompt)
        if not self.responses:
            raise AssertionError("假模型脚本已用完:测试里模型被多调了一次")
        yield from self.responses.pop(0)


def text_chunks(text: str):
    """一条纯文本回复的 chunk 列表。"""
    return [AIMessageChunk(content=text)]


def tool_chunks(name: str, args: dict, call_id: str = "call_1"):
    """一条带工具调用的回复的 chunk 列表。"""
    return [
        AIMessageChunk(
            content="",
            tool_call_chunks=[
                {
                    "name": name,
                    "args": json.dumps(args, ensure_ascii=False),
                    "id": call_id,
                    "index": 0,
                }
            ],
        )
    ]


def _offline(key):
    raise OSError("测试里不联网")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """每个测试:HOME/数据目录/配置/运行时上下文全部指到临时目录。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))  # Windows 展开 ~ 时优先使用 USERPROFILE
    monkeypatch.setenv("HOME", str(home))  # skills/instructions 的 ~ 路径隔离
    # 清掉真实 API Key/地址,免得测试读到你本机的凭据、或真去调接口
    for name in (
        "DEEPSEEK_API_KEY", "DEEPSEEK_API_BASE",
        "LOCAL_API_KEY", "LOCAL_API_BASE", "LOCAL_MODEL",
        "KIMI_API_KEY", "KIMI_API_BASE", "KIMI_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(config, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(artifacts, "ARTIFACT_DIR", str(data / "artifacts"))
    # 环境发现组件首次使用会联网下载:测试里一律当下载失败,要测发现结果就替换 pet.find
    monkeypatch.setattr(pet, "_download", _offline)
    monkeypatch.setattr(pet, "_last_failure", None)
    ws = tmp_path / "ws"
    ws.mkdir()
    runtime.set_workspace(str(ws))
    runtime.set_session_id("test-session")
    runtime.set_approval_switch(ApprovalSwitch(False))
    runtime.set_code_mode(False)
    runtime.set_loaded_tool_groups(())
    runtime.set_skill_tools(())
    runtime.set_provider("")
    runtime.set_reasoning_effort(None)
    runtime.set_stop_event(None)
    runtime.set_forced_approval(None)
    runtime.set_abandon_box(None)
    runtime.set_event_queue(None)
    runtime.set_image_capture(None)
    runtime.set_run_id(None)
    # 上个用例若 setup_logging 过,handler 还指着它自己的临时目录:先摘掉,别把日志写过去
    logging_setup.reset_logging()
    notices.clear("test-session")
    return {"workspace": ws, "data": data, "home": home, "tmp": tmp_path}


@pytest.fixture
def sid():
    """每个测试独立的会话 id(共享同一个临时 SQLite,不能撞号)。"""
    return f"t-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def use_model(monkeypatch):
    """装一个脚本化的假模型:return 的假模型对象能查 `prompts`。"""

    def install(*responses):
        model = FakeChatModel(responses)
        monkeypatch.setattr(llm, "model_for_effort", lambda effort, groups=None: model)
        return model

    return install


@pytest.fixture
def make_graph():
    """组一份真图(内存 checkpointer),返回 (graph, RunnableConfig)。"""
    from graphcode.agent.graph import build_graph

    def factory(thread: str | None = None):
        graph = build_graph().compile(checkpointer=InMemorySaver())
        conf = {
            "configurable": {"thread_id": thread or uuid.uuid4().hex[:12]},
            "recursion_limit": 50,
        }
        return graph, conf

    return factory

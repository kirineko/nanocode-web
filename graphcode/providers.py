"""模型服务(provider)表:把「请求打到哪儿、用什么模型、怎么验 key」集中在一处。

一个 provider = 一份配置模板。用户在「配置」面板里选中哪个,`agent/llm.py` 就按哪个
构造模型客户端。现在有两个:

  deepseek  官方 API(deepseek-flash),联网工具(web_search/web_fetch)也走它;
  local     本机的 OpenAI 兼容服务(omlx / llama.cpp / vLLM),默认 127.0.0.1:8000。

**为什么本地模型也用 `model_provider="deepseek"`(即 ChatDeepSeek 适配器)**:
本机的 omlx 在 OpenAI 兼容响应里带 `reasoning_content`(思维链),而 langchain 的
ChatOpenAI 会把它整个丢掉 —— 实测同一台服务、同一句"17*23=?":
ChatDeepSeek 拿到 56 字思维链,ChatOpenAI 是 0 字(见 DESIGN.md)。ChatDeepSeek 就是
「DeepSeek 风格的 OpenAI 兼容客户端」,随便给个模型名都能用,它发的 `reasoning_effort`
本地服务也认(none 关思考,low/high/max 开)。所以两家共用同一个适配器,区别只在
base_url / 模型名 / 有没有联网工具。

**`web_tools`**:DeepSeek 有 `/v1/tools/search`、`/v1/tools/fetch` 两个工具接口,本地
服务没有(请求会 404)。联网工具按这个开关决定要不要真发请求 —— 见 agent/tools/web.py。
"""

from dataclasses import dataclass

from graphcode.settings import MODEL


@dataclass(frozen=True)
class Provider:
    """一个模型服务。字段名前后端共用(接口直接吐这些字段)。"""

    name: str  # 存 config.json 里的键,也是接口里的标识
    label: str  # 「配置」面板显示的名字
    description: str  # 一句话说明(面板里的副标题)
    # init_chat_model 的 model_provider。两家都用 deepseek:ChatDeepSeek 才拿得到
    # reasoning_content(见模块 docstring)。
    model_provider: str
    default_base: str  # 接口根地址,不带末尾 /v1(统一由调用方拼)
    default_model: str
    env_key: str  # 环境变量名(本地保存的 key 优先,其次它)
    env_base: str
    env_model: str
    web_tools: bool  # 有没有 DeepSeek 那套 /v1/tools/* 联网工具接口


PROVIDERS: dict[str, Provider] = {
    provider.name: provider
    for provider in (
        Provider(
            name="deepseek",
            label="DeepSeek",
            description="官方 API。联网搜索(web_search / web_fetch)目前也走它。",
            model_provider="deepseek",
            default_base="https://api.deepseek.com",
            default_model=MODEL,
            env_key="DEEPSEEK_API_KEY",
            env_base="DEEPSEEK_API_BASE",
            env_model="DEEPSEEK_MODEL",
            web_tools=True,
        ),
        Provider(
            name="local",
            label="本地模型",
            description="本机的 OpenAI 兼容服务(omlx / llama.cpp / vLLM),默认 127.0.0.1:8000。",
            model_provider="deepseek",
            # 实测本机 omlx 上有三个模型:Qwen4-35B-A3B-UD-Q4_K_XL(带思考,1M 上下文,
            # 默认用它)、export(纯文本)、Qwen4-35B-A3B-DFlash2(这个加载失败,别选)。
            default_base="http://127.0.0.1:8000",
            default_model="Qwen4-35B-A3B-UD-Q4_K_XL",
            env_key="LOCAL_API_KEY",
            env_base="LOCAL_API_BASE",
            env_model="LOCAL_MODEL",
            web_tools=False,
        ),
    )
}

DEFAULT_PROVIDER = "deepseek"


def get(name: str) -> Provider:
    """按名字取 provider;不认识的名字回落到默认(配置被手改坏时不至于起不来)。"""
    return PROVIDERS.get(name) or PROVIDERS[DEFAULT_PROVIDER]

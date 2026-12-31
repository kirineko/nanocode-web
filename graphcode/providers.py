"""服务表:模型服务(provider)与搜索服务(search provider)—— 「请求打到哪儿、怎么验 key」
集中在一处。

一个 provider = 一份配置模板。用户在「配置」面板里选中哪个,`agent/llm.py` 就按哪个
构造模型客户端。模型服务三家:

  deepseek  DeepSeek 官方 API(deepseek-flash);
  local     本机的 OpenAI 兼容服务(omlx / llama.cpp / vLLM),默认 127.0.0.1:8000;
  kimi      Kimi Code(会员订阅制的编程套餐,OpenAI 兼容,默认 k3.2-flash)。

三家都用 `model_provider="deepseek"`(ChatDeepSeek 适配器):它能把 OpenAI 兼容响应里的
`reasoning_content` 读成思维链(ChatOpenAI 会丢掉),发的 `reasoning_effort` 三家都认,
usage 里的缓存命中也能读到(实测见 DESIGN.md)。区别只在 base_url / 模型名。

**模型列表**:三家都有 `GET /v1/models`,配置弹窗据此给「模型」下拉(见
`config.fetch_models`)。上下文窗口的字段名各家不同(DeepSeek `context_window`,
omlx / vLLM `max_model_len`,Kimi Code `context_length`),统一成 `context_window` 回给
前端;选中哪个模型就把它的窗口值一起存下来(`config.context_window()`),自动压缩阈值
与用量条都按它算。

**搜索服务**是另一张表(`SearchProvider`):web_search / web_fetch 打的是它,不是模型
服务。现在只有 DeepSeek 一家,key 与地址跟同名模型服务是同一份(一个 API Key 就是一套,
在「模型」或「搜索」哪边填都行);搜索段里只多存一个「开不开」(`enabled`,见
`config.search_enabled` 与 `agent/tools/__init__.py: active_tools`)。
"""

from dataclasses import dataclass

from graphcode.settings import MODEL


@dataclass(frozen=True)
class Provider:
    """一个模型服务。字段名前后端共用(接口直接吐这些字段)。"""

    name: str  # 存 config.json 里的键,也是接口里的标识
    label: str  # 「配置」面板显示的名字
    hint: str  # 配置面板里名字下面那行一句话说明
    model_provider: str  # init_chat_model 的 model_provider(三家都是 deepseek)
    default_base: str  # 接口根地址,不带末尾 /v1(统一由调用方拼)
    default_model: str
    # 兜底的上下文窗口(模型列表里查不到 / 用户手打模型名时才用);真值来自 /v1/models
    default_context_window: int
    env_key: str  # 环境变量名(本地保存的 key 优先,其次它)
    env_base: str
    env_model: str


MODEL_PROVIDERS: dict[str, Provider] = {
    provider.name: provider
    for provider in (
        Provider(
            name="deepseek",
            label="DeepSeek",
            hint="DeepSeek 官方 API",
            model_provider="deepseek",
            default_base="https://api.deepseek.com",
            default_model=MODEL,
            default_context_window=1_000_000,  # deepseek-flash 官方 1M
            env_key="DEEPSEEK_API_KEY",
            env_base="DEEPSEEK_API_BASE",
            env_model="DEEPSEEK_MODEL",
        ),
        Provider(
            name="local",
            label="本地模型",
            hint="本机 OpenAI 兼容服务（omlx / llama.cpp / vLLM）",
            model_provider="deepseek",
            # 本机 omlx 的 /v1/models:Qwen4-35B-A3B-UD-Q4_K_XL 报 128000、export 32768;
            # 这里只是查不到时的兜底(选模型时按它自己报的值存)。
            default_base="http://127.0.0.1:8000",
            default_model="Qwen4-35B-A3B-UD-Q4_K_XL",
            default_context_window=128_000,
            env_key="LOCAL_API_KEY",
            env_base="LOCAL_API_BASE",
            env_model="LOCAL_MODEL",
        ),
        Provider(
            name="kimi",
            label="Kimi Code",
            hint="Kimi Code 会员订阅（OpenAI 兼容）",
            model_provider="deepseek",
            # base 带 /coding:OpenAI 兼容端是 https://api.kimi.com/coding/v1
            # (海外把域名换成 api.kimi.ai)。
            default_base="https://api.kimi.com/coding",
            default_model="k3.2-flash",
            default_context_window=1_048_576,  # /v1/models 报的 context_length
            env_key="KIMI_API_KEY",  # 与官方接入文档同名
            env_base="KIMI_API_BASE",
            env_model="KIMI_MODEL",
        ),
    )
}

DEFAULT_MODEL_PROVIDER = "deepseek"


@dataclass(frozen=True)
class SearchProvider:
    """一个搜索服务(web_search / web_fetch 的后端)。

    没有 key / 地址字段:凭据就用 `model_provider` 那家模型服务的(现在的 DeepSeek
    Search 就是 DeepSeek 的 API,同一个 key、同一个 base;环境变量还是 DEEPSEEK_API_KEY
    / DEEPSEEK_API_BASE)。配置里只存开不开(见 config.search_enabled)。
    将来接一家不是 DeepSeek 的搜索服务,再给它加一套自己的凭据/校验即可。
    """

    name: str  # 存 config.json 里的键,也是接口里的标识
    label: str
    model_provider: str  # 用哪家模型服务的 key / 地址(本质是同一份凭据)


SEARCH_PROVIDERS: dict[str, SearchProvider] = {
    provider.name: provider
    for provider in (
        SearchProvider(name="deepseek", label="DeepSeek Search", model_provider="deepseek"),
    )
}

DEFAULT_SEARCH_PROVIDER = "deepseek"


def get_model(name: str) -> Provider:
    """按名字取模型服务;不认识的名字回落到默认(配置被手改坏时不至于起不来)。"""
    return MODEL_PROVIDERS.get(name) or MODEL_PROVIDERS[DEFAULT_MODEL_PROVIDER]


def get_search(name: str) -> SearchProvider:
    """按名字取搜索服务;不认识的名字回落到默认。"""
    return SEARCH_PROVIDERS.get(name) or SEARCH_PROVIDERS[DEFAULT_SEARCH_PROVIDER]

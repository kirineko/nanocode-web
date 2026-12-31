"""服务表:模型服务(provider)与搜索服务(search provider)—— 「请求打到哪儿、怎么验 key」
集中在一处。

一个 provider = 一份配置模板。用户在「配置」面板里选中哪个,`agent/llm.py` 就按哪个
构造模型客户端。模型服务现在有两个:

  deepseek  官方 API(deepseek-flash);
  local     本机的 OpenAI 兼容服务(omlx / llama.cpp / vLLM),默认 127.0.0.1:8000。

**为什么本地模型也用 `model_provider="deepseek"`(即 ChatDeepSeek 适配器)**:
本机的 omlx 在 OpenAI 兼容响应里带 `reasoning_content`(思维链),而 langchain 的
ChatOpenAI 会把它整个丢掉 —— 实测同一台服务、同一句"17*23=?":
ChatDeepSeek 拿到 56 字思维链,ChatOpenAI 是 0 字(见 DESIGN.md)。ChatDeepSeek 就是
「DeepSeek 风格的 OpenAI 兼容客户端」,随便给个模型名都能用,它发的 `reasoning_effort`
本地服务也认(none 关思考,low/high/max 开)。所以两家共用同一个适配器,区别只在
base_url / 模型名。

**模型列表**:两家都有 `GET /v1/models`,配置弹窗据此给「模型」下拉(见
`config.fetch_models`)。两份响应都带上下文窗口 —— DeepSeek 叫 `context_window`,
omlx / vLLM 叫 `max_model_len`,统一成一个 `context_window` 字段回给前端;选中哪个
模型就把它的窗口值一起存下来(`config.context_window()`),自动压缩阈值与用量条都按它算
(不再写死 1M)。

**搜索服务**是另一张表(`SearchProvider`):web_search / web_fetch 打的是它,不是模型
服务。现在只有 DeepSeek 一家(它把 `/v1/tools/search`、`/v1/tools/fetch` 挂在自家 API
上)。**为什么单列一张表**:聊天模型用哪家跟联网用哪家是两件事 —— 模型切到本机 omlx
之后照样能用 DeepSeek 的搜索;反过来也行。搜索配置没单独填 key 时沿用同名模型服务的
key(见 `config.search_api_key`),所以老用户不用重填。
"""

from dataclasses import dataclass

from graphcode.settings import MODEL


@dataclass(frozen=True)
class Provider:
    """一个模型服务。字段名前后端共用(接口直接吐这些字段)。"""

    name: str  # 存 config.json 里的键,也是接口里的标识
    label: str  # 「配置」面板显示的名字
    # init_chat_model 的 model_provider。两家都用 deepseek:ChatDeepSeek 才拿得到
    # reasoning_content(见模块 docstring)。
    model_provider: str
    default_base: str  # 接口根地址,不带末尾 /v1(统一由调用方拼)
    default_model: str
    # 兜底的上下文窗口(只有「模型列表里查不到 / 用户手打模型名」时才用)。
    # 真值来自各家的 GET /v1/models:DeepSeek 给 `context_window`,omlx/vLLM 给
    # `max_model_len` —— 用户从下拉里选模型时会把那个数一起存进 config。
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
            model_provider="deepseek",
            # 实测本机 omlx 的 /v1/models:Qwen4-35B-A3B-UD-Q4_K_XL max_model_len=128000、
            # export=32768、Qwen4-35B-A3B-DFlash2=1048576(这个加载失败,别选)。
            # 这里的 128K 只是查不到时的兜底 —— 选模型时按它自己报的值存。
            default_base="http://127.0.0.1:8000",
            default_model="Qwen4-35B-A3B-UD-Q4_K_XL",
            default_context_window=128_000,
            env_key="LOCAL_API_KEY",
            env_base="LOCAL_API_BASE",
            env_model="LOCAL_MODEL",
        ),
    )
}

DEFAULT_MODEL_PROVIDER = "deepseek"


@dataclass(frozen=True)
class SearchProvider:
    """一个搜索服务(web_search / web_fetch 的后端)。

    比 `Provider` 少几个字段:搜索没有「模型名」与「上下文窗口」这回事,配置里只有
    api_key / base_url 两项。key 的校验目前复用 `config.verify_api_key`
    (`GET {base}/v1/models`)—— 因为现存的搜索服务就是 DeepSeek 自家的 API;将来接一家
    不是 OpenAI 兼容的服务,在这里加个校验函数即可。
    """

    name: str  # 存 config.json 里的键,也是接口里的标识
    label: str
    default_base: str  # 接口根地址,不带末尾 /v1
    env_key: str
    env_base: str


SEARCH_PROVIDERS: dict[str, SearchProvider] = {
    provider.name: provider
    for provider in (
        SearchProvider(
            name="deepseek",
            label="DeepSeek Search",
            default_base="https://api.deepseek.com",
            env_key="DEEPSEEK_SEARCH_API_KEY",
            env_base="DEEPSEEK_SEARCH_API_BASE",
        ),
    )
}

DEFAULT_SEARCH_PROVIDER = "deepseek"


def get_model(name: str) -> Provider:
    """按名字取模型服务;不认识的名字回落到默认(配置被手改坏时不至于起不来)。"""
    return MODEL_PROVIDERS.get(name) or MODEL_PROVIDERS[DEFAULT_MODEL_PROVIDER]


def get_search(name: str) -> SearchProvider:
    """按名字取搜索服务;不认识的名字回落到默认。"""
    return SEARCH_PROVIDERS.get(name) or SEARCH_PROVIDERS[DEFAULT_SEARCH_PROVIDER]

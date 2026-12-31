"""服务表:模型服务(provider)与搜索服务(search provider)—— 「请求打到哪儿、怎么验 key」
集中在一处。

一个 provider = 一份配置模板。用户在「配置」面板里选中哪个,`agent/llm.py` 就按哪个
构造模型客户端。模型服务现在有三个:

  deepseek  官方 API(deepseek-flash);
  local     本机的 OpenAI 兼容服务(omlx / llama.cpp / vLLM),默认 127.0.0.1:8000;
  kimi      Kimi Code(会员订阅制的编程套餐,OpenAI 兼容,默认 k3.2-flash)。

**为什么三家都用 `model_provider="deepseek"`(即 ChatDeepSeek 适配器)**:
本机的 omlx 和 Kimi Code 在 OpenAI 兼容响应里都带 `reasoning_content`(思维链),而
langchain 的 ChatOpenAI 会把它整个丢掉 —— 实测 omlx 同一句"17*23=?":ChatDeepSeek 拿到
56 字思维链,ChatOpenAI 是 0 字(见 DESIGN.md)。ChatDeepSeek 就是「DeepSeek 风格的
OpenAI 兼容客户端」,随便给个模型名都能用:它发的 `reasoning_effort` 三家都认(omlx 与
Kimi: none 关思考、low/high/max 开),usage 里的缓存命中也都映射到
`input_token_details.cache_read`(实测 Kimi 回 `prompt_tokens_details.cached_tokens`,
ChatDeepSeek 读成 cache_read=98)。所以三家共用同一个适配器,区别只在 base_url / 模型名。

**模型列表**:三家都有 `GET /v1/models`,配置弹窗据此给「模型」下拉(见
`config.fetch_models`)。响应里上下文窗口的字段名各不相同 —— DeepSeek 叫
`context_window`,omlx / vLLM 叫 `max_model_len`,Kimi Code 叫 `context_length`(还有
`limit.context`)—— 统一成一个 `context_window` 字段回给前端;选中哪个模型就把它的窗口
值一起存下来(`config.context_window()`),自动压缩阈值与用量条都按它算(不再写死 1M)。

**Kimi Code 的几个坑(实测)**:
- 地址要带 `/coding`:OpenAI 兼容端是 `https://api.kimi.com/coding/v1`(海外
  `api.kimi.ai/coding/v1`),所以 `default_base` 是 `https://api.kimi.com/coding`
  (`base_url()` 不带末尾 /v1,`chat_model` 统一拼);校验 key 打 `/coding/v1/models` 通。
- 文档说 K3.2 Flash / K3.1 Pro 系列「仅支持思考模式,`none` / `disabled` 会被 400 拒绝」,
  但实测 OpenAI 兼容端对 `reasoning_effort: "none"` 仍然 200 且思维链为 0(关思考真的
  生效:prompt_tokens 98 → 26)—— 真正会 400 的是 `thinking: {"type": "disabled"}`。
  所以 `aux_model`(标题 / 补全绑 none)与「思考:关」都能用;万一以后收紧,这两条路失败
  是静默兜底(补全返回空串、标题回落到截断版),不影响主对话。
- 会员档位决定能用哪个模型 / 能不能解锁 1M 上下文;`/v1/models` 不看档位都报
  `context_length`(k3.2-flash 1048576、k3-256k 262144)。
- 官方要求「保持工具的真实身份标识,篡改客户端标识(User-Agent)视为违规」—— 我们本来
  就发 `graphcode/<版本>`(settings.USER_AGENT),别改成装 Kimi 自家客户端。
- Kimi Code 端点自带联网搜索,但走的是 Responses API 的内置工具;我们的
  web_search / web_fetch 还是打 DeepSeek 的 `/v1/tools/*`(搜索服务),跟这里无关。

**搜索服务**是另一张表(`SearchProvider`):web_search / web_fetch 打的是它,不是模型
服务。现在只有 DeepSeek 一家(它把 `/v1/tools/search`、`/v1/tools/fetch` 挂在自家 API
上),**key 与地址跟同名模型服务是同一份**(`model_provider="deepseek"`)—— DeepSeek 的
API Key 本质就是一套,在「模型」里填了「搜索」就不用再填,反之亦然;环境变量也还是
`DEEPSEEK_API_KEY` / `DEEPSEEK_API_BASE`,没有另起一套。搜索段里只多存一个「开不开」
(`enabled`):开了才把联网工具绑给模型(见 `config.search_enabled` 与
`agent/tools/__init__.py: active_tools`),没配 key 时它默认就是开的。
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
    # 真值来自各家的 GET /v1/models:DeepSeek 给 `context_window`、omlx/vLLM 给
    # `max_model_len`、Kimi Code 给 `context_length` —— 用户从下拉里选模型时会把那个数
    # 一起存进 config。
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
        Provider(
            name="kimi",
            label="Kimi Code",
            model_provider="deepseek",
            # base 要带 /coding:OpenAI 兼容端是 https://api.kimi.com/coding/v1
            # (海外 api.kimi.ai/coding/v1,想换在面板里改接口地址)。
            # 实测 /v1/models 有 7 个模型:k3.2-flash(1M、图片/视频、默认 high 档,推荐)、
            # k3.1-pro(-highspeed)、k3 / k3-256k(即将下线)、kimi-for-coding(1M)、
            # kimi-for-coding-highspeed(262144)。默认挑最新的 k3.2-flash。
            default_base="https://api.kimi.com/coding",
            default_model="k3.2-flash",
            default_context_window=1_048_576,  # /v1/models 报的 context_length
            env_key="KIMI_API_KEY",  # 名字跟官方 Codex 接入文档一致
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

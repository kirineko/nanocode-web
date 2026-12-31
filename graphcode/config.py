"""运行期配置:模型服务(provider)与搜索服务(search provider)—— 各自的选择、key、地址,
模型还多两项:模型名与上下文窗口。

取值优先级(每一项都是):**本地保存的值(网页端「配置」面板写入) > 环境变量 > provider 的默认值**。
每家服务各存一份,另记「当前用哪个」:

    {
      "provider": "deepseek",                      ← 当前生效的模型服务
      "providers": {
        "deepseek": {"api_key": "sk-…"},
        "local":    {"api_key": "sk-…", "base_url": "http://127.0.0.1:8000",
                     "model": "export", "context_window": 32768}
      },
      "search": {                                  ← 联网工具(web_search / web_fetch)用哪家
        "provider": "deepseek",
        "providers": {"deepseek": {"api_key": "sk-…", "base_url": "…"}}
      }
    }

`context_window` 是从各家 `/v1/models` 带回来的整数(用户在模型下拉里选中哪个就存哪个),
不存就用 provider 的兜底值 —— 见 `context_window()` 与 `fetch_models()`。

搜索那段是后加的:老配置里没有它,这时搜索 key 回落到**同名模型服务**的 key
(`search_api_key`),所以之前用 DeepSeek 模型 key 联网的人升级后不用重填。

向后兼容:旧版只有顶层 `"api_key"` 一个字段,读到时自动当作 deepseek 的 key(写回时
换成新格式)。不知道名字的 provider 段直接忽略(配置被手改坏时不至于起不来)。

存储位置:`~/.graphcode/config.json`(可用 `GRAPHCODE_CONFIG` 环境变量指定别的路径),
跟项目目录无关,所以同一台机器上的多个工作区共用一份。文件里是密钥,写入时把权限
收紧到 600(只有当前用户可读)。
"""

import json
import os
import threading

import httpx

from graphcode.providers import (
    DEFAULT_MODEL_PROVIDER,
    DEFAULT_SEARCH_PROVIDER,
    MODEL_PROVIDERS,
    SEARCH_PROVIDERS,
    Provider,
    SearchProvider,
    get_model,
    get_search,
)
from graphcode.settings import USER_AGENT

# 用户数据目录(配置 + 会话数据库都在这里):跟项目目录解耦,换个工作区/重新 clone 也能接着用
DATA_DIR = os.path.join(os.path.expanduser("~"), ".graphcode")
CONFIG_PATH = (
    os.environ.get("GRAPHCODE_CONFIG") or ""
).strip() or os.path.join(DATA_DIR, "config.json")

_lock = threading.Lock()

# 每个 provider 可保存的字段;其余键一律不认(避免把脏数据写进文件)
# context_window 是从模型列表里带回来的整数(选中模型时存,见 fetch_models)
FIELDS = ("api_key", "base_url", "model", "context_window")
# 搜索服务只有两项:它没有「模型名」「上下文窗口」这回事
SEARCH_FIELDS = ("api_key", "base_url")


def _normalize(raw: object) -> dict:
    """读出来的原始 JSON → 规范形状(迁移旧格式 + 丢掉不认识的 provider/字段)。"""
    if not isinstance(raw, dict):
        return {
            "provider": DEFAULT_MODEL_PROVIDER,
            "providers": {},
            "search": {"provider": DEFAULT_SEARCH_PROVIDER, "providers": {}},
        }

    providers: dict[str, dict] = {}
    source = raw.get("providers")
    if isinstance(source, dict):
        for name, fields in source.items():
            if name not in MODEL_PROVIDERS or not isinstance(fields, dict):
                continue
            kept = {}
            for key in FIELDS:
                value = fields.get(key)
                if not value:
                    continue
                if key == "context_window":
                    try:
                        number = int(value)
                    except (TypeError, ValueError):
                        continue  # 脏数据:当没有
                    if number > 0:
                        kept[key] = number
                else:
                    kept[key] = str(value)
            if kept:
                providers[name] = kept

    # 旧格式:顶层只有一个 api_key(当年只有 DeepSeek 一家)
    legacy_key = str(raw.get("api_key") or "").strip()
    if legacy_key and not providers.get(DEFAULT_MODEL_PROVIDER, {}).get("api_key"):
        providers.setdefault(DEFAULT_MODEL_PROVIDER, {})["api_key"] = legacy_key

    active = str(raw.get("provider") or DEFAULT_MODEL_PROVIDER)
    if active not in MODEL_PROVIDERS:
        active = DEFAULT_MODEL_PROVIDER
    return {
        "provider": active,
        "providers": providers,
        "search": _normalize_search(raw.get("search")),
    }


def _normalize_search(raw: object) -> dict:
    """搜索配置段 → 规范形状(跟模型段同构:`provider` + 每家一份)。

    这一段是后加的:老配置里没有它,读出来就是空的一家企业都没有 —— 这时候搜索 key
    回落到同名模型服务的 key(见 search_api_key),老用户不用重填。
    """
    if not isinstance(raw, dict):
        return {"provider": DEFAULT_SEARCH_PROVIDER, "providers": {}}
    providers: dict[str, dict] = {}
    source = raw.get("providers")
    if isinstance(source, dict):
        for name, fields in source.items():
            if name not in SEARCH_PROVIDERS or not isinstance(fields, dict):
                continue
            kept = {key: str(fields[key]) for key in SEARCH_FIELDS if fields.get(key)}
            if kept:
                providers[name] = kept
    active = str(raw.get("provider") or DEFAULT_SEARCH_PROVIDER)
    if active not in SEARCH_PROVIDERS:
        active = DEFAULT_SEARCH_PROVIDER
    return {"provider": active, "providers": providers}


def _load() -> dict:
    try:
        with open(CONFIG_PATH, encoding="utf-8") as file:
            return _normalize(json.load(file))
    except (OSError, ValueError):
        return _normalize({})  # 文件不存在或损坏:当作空配置


def _save(data: dict) -> None:
    directory = os.path.dirname(CONFIG_PATH) or "."
    os.makedirs(directory, exist_ok=True)
    try:
        os.chmod(directory, 0o700)  # 目录里是密钥,只给当前用户
    except OSError:
        pass
    tmp = f"{CONFIG_PATH}.tmp"
    with open(tmp, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)  # 里面是密钥
    except OSError:
        pass
    os.replace(tmp, CONFIG_PATH)


# ------------------------------------------------------------------ provider 选择

def active_name() -> str:
    """当前生效的模型服务名(配置里写的,永远是认识的名字)。"""
    return str(_load().get("provider") or DEFAULT_MODEL_PROVIDER)


def active_provider() -> Provider:
    return get_model(active_name())


def set_active(name: str) -> None:
    """切换当前生效的模型服务(不认识的名字抛 ValueError,由接口层转成 400)。"""
    if name not in MODEL_PROVIDERS:
        raise ValueError(f"未知的模型服务:{name}")
    with _lock:
        data = _load()
        data["provider"] = name
        _save(data)


# ------------------------------------------------------------------ 三个字段的取值

def _saved(name: str, field: str) -> str:
    """本地保存的值(可能为空串)。"""
    return str(_load().get("providers", {}).get(name, {}).get(field) or "").strip()


def _env(provider: Provider, field: str) -> str:
    env_name = {"api_key": provider.env_key, "base_url": provider.env_base, "model": provider.env_model}[field]
    return (os.environ.get(env_name) or "").strip()


def _default(provider: Provider, field: str) -> str:
    return {
        "api_key": "",
        "base_url": provider.default_base,
        "model": provider.default_model,
    }[field]


def _field(name: str | None, field: str) -> str:
    provider = get_model(name or active_name())
    return _saved(provider.name, field) or _env(provider, field) or _default(provider, field)


def api_key(name: str | None = None) -> str:
    """当前(或指定)provider 生效的 API Key。"""
    return _field(name, "api_key")


def base_url(name: str | None = None) -> str:
    """接口根地址,**不含末尾 /v1**(调用方统一拼 /v1,别两处各处理一遍)。"""
    base = _field(name, "base_url").rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    return base


def model_name(name: str | None = None) -> str:
    """这个 provider 用哪个模型。"""
    return _field(name, "model")


def api_key_source(name: str | None = None) -> str:
    """key 来自哪里:`saved` / `env` / `none`。"""
    provider = get_model(name or active_name())
    if _saved(provider.name, "api_key"):
        return "saved"
    if _env(provider, "api_key"):
        return "env"
    return "none"


def env_api_key(name: str | None = None) -> str:
    """环境变量里的 key(不看本地保存的)。"""
    return _env(get_model(name or active_name()), "api_key")


def saved_api_key(name: str | None = None) -> str:
    """本地保存的 key(不看环境变量)。"""
    return _saved(get_model(name or active_name()).name, "api_key")


def context_window(name: str | None = None) -> int:
    """生效的上下文窗口(tokens):模型列表带回来的值 > provider 兜底值。

    为什么不能写死 1M(以前 settings.CONTEXT_WINDOW 就是 1M):本机 omlx 里
    Qwen4-35B-A3B-UD-Q4_K_XL 报的 max_model_len 是 128000、export 只有 32768,
    按 1M 算自动压缩阈值(40%)会拖到 400K —— 早就报「context length exceeded」了。
    DeepSeek 的 /v1/models 自己给 context_window=1048576,所以两家都从列表拿。
    """
    provider = get_model(name or active_name())
    saved = _load().get("providers", {}).get(provider.name, {}).get("context_window")
    if isinstance(saved, int) and saved > 0:
        return saved
    return provider.default_context_window


# ------------------------------------------------------------------ 写入

def set_fields(
    name: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    context_window: int | str | None = None,
) -> None:
    """保存某个 provider 的字段。None = 不改这一项;空串 = 清掉(回落到环境变量/默认值)。

    context_window 传空串 / 0 / 非法值 = 清掉(回落到 provider 的兜底窗口)。
    """
    if name not in MODEL_PROVIDERS:
        raise ValueError(f"未知的模型服务:{name}")
    patch: dict[str, object] = {
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
    }
    if context_window is not None:
        try:
            number = int(str(context_window).strip())
        except (TypeError, ValueError):
            number = 0
        patch["context_window"] = number if number > 0 else ""
    with _lock:
        data = _load()
        fields = data.setdefault("providers", {}).setdefault(name, {})
        for field, value in patch.items():
            if value is None:
                continue
            if isinstance(value, int):  # 只有 context_window 走这里
                fields[field] = value
                continue
            text = str(value).strip()
            if text:
                fields[field] = text
            else:
                fields.pop(field, None)
        if not fields:
            data["providers"].pop(name, None)
        _save(data)


def clear_api_key(name: str | None = None) -> None:
    """清除某个 provider 保存的 key(环境变量里的不受影响)。"""
    set_fields(name or active_name(), api_key="")


def mask_api_key(key: str) -> str:
    """脱敏显示:sk-xxxx…abcd(只留前缀与末 4 位)"""
    key = key.strip()
    if not key:
        return ""
    if len(key) <= 8:
        return "…" + key[-2:]
    prefix = "sk-" if key.startswith("sk-") else ""
    return f"{prefix}…{key[-4:]}"


# ------------------------------------------------------------------ 搜索服务(web_search / web_fetch 的后端)
#
# 这是独立于模型服务的一份配置(config.json 里的 "search" 段):
#   - 模型用哪家跟联网用哪家是两件事,模型切到本机 omlx 也能继续用 DeepSeek 的搜索;
#   - 搜索 key 的取值链是「自己保存的 > 自己的环境变量 > 同名模型服务的 key」——
#     最后这一档是为了兼容:拆配置之前 web 工具用的就是 deepseek 模型服务的 key,
#     老用户不该因为升级就突然没网可联。

def search_active_name() -> str:
    """当前生效的搜索服务名(只有一家时就是它;配置里写坏时回落默认)。"""
    return str(_load().get("search", {}).get("provider") or DEFAULT_SEARCH_PROVIDER)


def search_active_provider() -> SearchProvider:
    return get_search(search_active_name())


def _search_saved(name: str, field: str) -> str:
    """搜索配置里本地保存的值(可能为空串)。"""
    return str(_load().get("search", {}).get("providers", {}).get(name, {}).get(field) or "").strip()


def _search_env(provider: SearchProvider, field: str) -> str:
    env_name = {"api_key": provider.env_key, "base_url": provider.env_base}[field]
    return (os.environ.get(env_name) or "").strip()


def _model_key_for_search(name: str) -> str:
    """同名模型服务的 key(搜索没单独填 key 时沿用它的;没有同名模型服务就是空串)。"""
    return api_key(name) if name in MODEL_PROVIDERS else ""


def search_api_key(name: str | None = None) -> str:
    """搜索服务生效的 key:自己保存的 > 自己的环境变量 > 同名模型服务的 key。"""
    provider = get_search(name or search_active_name())
    return (
        _search_saved(provider.name, "api_key")
        or _search_env(provider, "api_key")
        or _model_key_for_search(provider.name)
    )


def search_key_source(name: str | None = None) -> str:
    """搜索 key 来自哪里:`saved` / `env` / `model`(沿用同名模型服务)/ `none`。"""
    provider = get_search(name or search_active_name())
    if _search_saved(provider.name, "api_key"):
        return "saved"
    if _search_env(provider, "api_key"):
        return "env"
    if _model_key_for_search(provider.name):
        return "model"
    return "none"


def search_base_url(name: str | None = None) -> str:
    """搜索接口根地址,**不含末尾 /v1**:保存的 > 自己的环境变量 > 同名模型服务的地址 > 默认。

    中间那一档(`DEEPSEEK_SEARCH_API_BASE` 没设时用 `DEEPSEEK_API_BASE` / 模型配置里的
    地址)同样是为了兼容老行为 —— 以前 web 工具直接读模型配置的那份地址(走代理的人
    不用再配一遍)。
    """
    provider = get_search(name or search_active_name())
    base = _search_saved(provider.name, "base_url") or _search_env(provider, "base_url")
    if not base and provider.name in MODEL_PROVIDERS:
        base = base_url(provider.name)
    base = (base or provider.default_base).rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    return base


def search_saved_api_key(name: str | None = None) -> str:
    """搜索配置里本地保存的 key(不看环境变量/模型服务)。"""
    return _search_saved(get_search(name or search_active_name()).name, "api_key")


def search_env_api_key(name: str | None = None) -> str:
    """搜索服务自己的环境变量 key(不看本地保存/模型服务)。"""
    return _search_env(get_search(name or search_active_name()), "api_key")


def search_model_api_key(name: str | None = None) -> str:
    """同名模型服务的 key(兜底那一档;给界面显示「沿用谁的 key」用)。"""
    return _model_key_for_search(get_search(name or search_active_name()).name)


def search_set_fields(
    name: str, *, api_key: str | None = None, base_url: str | None = None
) -> None:
    """保存某个搜索服务的字段。None = 不改这一项;空串 = 清掉(回落环境变量/模型/默认值)。"""
    if name not in SEARCH_PROVIDERS:
        raise ValueError(f"未知的搜索服务:{name}")
    patch = {"api_key": api_key, "base_url": base_url}
    with _lock:
        data = _load()
        fields = data.setdefault("search", {}).setdefault("providers", {}).setdefault(name, {})
        for field, value in patch.items():
            if value is None:
                continue
            text = value.strip()
            if text:
                fields[field] = text
            else:
                fields.pop(field, None)
        if not fields:
            data["search"]["providers"].pop(name, None)
        _save(data)


def search_clear_api_key(name: str | None = None) -> None:
    """清除某个搜索服务保存的 key(环境变量里的、同名模型服务的都不受影响)。"""
    search_set_fields(name or search_active_name(), api_key="")


# ------------------------------------------------------------------ 校验 key

def verify_api_key(
    key: str, base: str | None = None, timeout: float = 15.0
) -> tuple[bool | None, str]:
    """用 `GET {base}/v1/models` 校验 key 是否可用。

    返回 (结果, 说明):True = 有效, False = 明确无效(401/403),
    None = 无法判断(网络错误/其他状态码),说明文字用于提示用户。

    路径带 /v1:本机服务(omlx)只有 /v1/models,/models 是 404;DeepSeek 两个都通
    (实测 200),统一用 /v1 这一条(与 llm.py 拼的 base_url 一致)。
    """
    key = key.strip()
    if not key:
        return False, "API Key 不能为空"
    root = (base or base_url()).rstrip("/")
    if root.endswith("/v1"):
        root = root[: -len("/v1")]
    try:
        response = httpx.get(
            f"{root}/v1/models",
            # 出站请求统一带 User-Agent(见 settings.USER_AGENT);不写就是 python-httpx/…
            headers={"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT},
            timeout=timeout,
        )
    except Exception as err:  # 断网、超时等:不能据此判定 key 无效
        return None, f"无法连接校验密钥的服务: {err}"
    if response.status_code == 200:
        return True, "校验通过"
    if response.status_code in (401, 403):
        return False, f"API Key 无效(HTTP {response.status_code})"
    if response.status_code == 402:
        return True, "密钥有效,但账户余额不足(HTTP 402)"
    return None, f"校验未完成(HTTP {response.status_code})"


# ------------------------------------------------------------------ 模型列表

def fetch_models(
    name: str, base: str | None = None, timeout: float = 15.0
) -> tuple[list[dict], str]:
    """拉某家的模型列表(`GET {base}/v1/models`),返回 (列表, 错误说明)。

    每项 `{"id", "context_window", "type"}`。窗口字段两家叫法不同 —— DeepSeek 是
    `context_window`,omlx / vLLM 是 `max_model_len`,这里统一成 context_window
    (拿不到就 0,前端显示成「窗口未知」)。错误说明为空串表示成功。

    base 可以覆盖(用户在输入框里刚改了地址还没保存,下拉也得按新地址拉);
    key 用这家的生效值(本地保存 > 环境变量),没有就不带 Authorization 头。
    """
    root = (base or base_url(name)).rstrip("/")
    if root.endswith("/v1"):
        root = root[: -len("/v1")]
    headers = {"User-Agent": USER_AGENT}
    key = api_key(name)
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        response = httpx.get(f"{root}/v1/models", headers=headers, timeout=timeout)
    except Exception as err:  # 服务没起、地址写错、超时
        return [], f"无法连接: {err}"
    if response.status_code != 200:
        return [], f"获取模型列表失败(HTTP {response.status_code})"
    try:
        payload = response.json()
    except ValueError:
        return [], "模型列表不是合法 JSON"
    items = payload.get("data") if isinstance(payload, dict) else None
    models: list[dict] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id:
            continue
        raw_window = item.get("context_window") or item.get("max_model_len") or 0
        try:
            window = int(raw_window)
        except (TypeError, ValueError):
            window = 0
        models.append(
            {
                "id": model_id,
                "context_window": window if window > 0 else 0,
                "type": str(item.get("model_type") or ""),
            }
        )
    return models, ""

"""运行期配置:模型服务(provider)与搜索服务(search provider)—— 各自的选择、key、地址,
模型还多两项:模型名与上下文窗口。

取值优先级(每一项都是):**本地保存的值(网页端「配置」面板写入) > 环境变量 > provider 的默认值**。
每家服务各存一份,另记「全局默认用哪个」(新会话照它建;已有会话各自绑定自己的那家,
见 sessions 表的 provider 列与下面的 `bound_provider`):

    {
      "provider": "deepseek",                      ← 全局默认的模型服务(新会话用它)
      "auto_compact_percent": 40,                  ← 所有会话共用的自动压缩阈值(40~90 整十)
      "providers": {
        "deepseek": {"api_key": "sk-…"},
        "local":    {"api_key": "sk-…", "base_url": "http://127.0.0.1:8000",
                     "model": "export", "context_window": 32768}
      },
      "search": {                                  ← 联网工具(web_search / web_fetch)的开关
        "providers": {"deepseek": {"enabled": true}}
      },
      "completion": {"enabled": true}              ← 代码查看器的灰字补全(DeepSeek FIM)开关
    }

**不传名字时用哪一家**:本次运行绑定的(`common.runtime.current_provider()`,worker 按会话设置)
> 全局默认(`active_name()`)。所以 `api_key()` / `model_name()` / `context_window()` 这些
不带名字的调用,在会话里跑就是那个会话绑定的那家;CLI 没绑,走全局默认。

`context_window` 是从各家 `/v1/models` 带回来的整数(用户在模型下拉里选中哪个就存哪个),
不存就用 provider 的兜底值 —— 见 `context_window()` 与 `fetch_models()`。
搜索那段只存开关:key / 地址跟同名模型服务共用(见 `search_api_key`)。
不知道名字的 provider 段直接忽略(配置被手改坏时不至于起不来)。

存储位置:`~/.graphcode/config.json`(可用 `GRAPHCODE_CONFIG` 环境变量指定别的路径),
跟项目目录无关,所以同一台机器上的多个工作区共用一份。文件里是密钥,写入时把权限
收紧到 600(只有当前用户可读)。
"""

import json
import os
import threading
from contextvars import Token

import httpx

from graphcode.common import runtime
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
from graphcode.settings import AUTO_COMPACT_PERCENT_OPTIONS, AUTO_COMPACT_RATIO, USER_AGENT

# 用户数据目录(配置 + 会话数据库都在这里):跟项目目录解耦,换个工作区/重新 clone 也能接着用
DATA_DIR = os.path.join(os.path.expanduser("~"), ".graphcode")
CONFIG_PATH = (
    os.environ.get("GRAPHCODE_CONFIG") or ""
).strip() or os.path.join(DATA_DIR, "config.json")

_lock = threading.Lock()

# 每个 provider 可保存的字段;其余键一律不认(避免把脏数据写进文件)
# context_window 是从模型列表里带回来的整数(选中模型时存,见 fetch_models)
FIELDS = ("api_key", "base_url", "model", "context_window")


def _default_auto_compact_percent() -> int:
    return round(AUTO_COMPACT_RATIO * 100)


def _normalize_auto_compact_percent(raw: object) -> int:
    """只接受配置页提供的整十档位;手改出的脏值回落到默认 40%。"""
    if isinstance(raw, dict):
        value = raw.get("auto_compact_percent")
        if type(value) is int and value in AUTO_COMPACT_PERCENT_OPTIONS:
            return value
    return _default_auto_compact_percent()


def _normalize(raw: object) -> dict:
    """读出来的原始 JSON → 规范形状(丢掉不认识的服务/字段、类型不对的值)。"""
    if not isinstance(raw, dict):
        return {
            "provider": DEFAULT_MODEL_PROVIDER,
            "fallback_provider": "",
            "fallback_enabled": False,
            "auto_compact_percent": _default_auto_compact_percent(),
            "providers": {},
            "search": {"providers": {}},
            "completion": {},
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

    active = str(raw.get("provider") or DEFAULT_MODEL_PROVIDER)
    if active not in MODEL_PROVIDERS:
        active = DEFAULT_MODEL_PROVIDER
    fallback = str(raw.get("fallback_provider") or "")
    if fallback not in MODEL_PROVIDERS or fallback == active:
        fallback = ""
    return {
        "provider": active,
        "fallback_provider": fallback,
        "fallback_enabled": raw.get("fallback_enabled") is True and bool(fallback),
        "auto_compact_percent": _normalize_auto_compact_percent(raw),
        "providers": providers,
        "search": _normalize_search(raw.get("search")),
        "completion": _normalize_completion(raw.get("completion")),
    }


def _normalize_completion(raw: object) -> dict:
    enabled = raw.get("enabled") if isinstance(raw, dict) else None
    return {"enabled": enabled} if isinstance(enabled, bool) else {}


def _normalize_search(raw: object) -> dict:
    """搜索配置段 → 规范形状:每家只有 `{"enabled": bool}` 一项。

    搜索的 key / 地址跟同名模型服务共用(见 search_api_key),这一段不存凭据。
    """
    out: dict[str, dict] = {}
    source = raw.get("providers") if isinstance(raw, dict) else None
    if not isinstance(source, dict):
        return {"providers": {}}
    for name, fields in source.items():
        if name not in SEARCH_PROVIDERS or not isinstance(fields, dict):
            continue
        if isinstance(fields.get("enabled"), bool):
            out[name] = {"enabled": fields["enabled"]}
    return {"providers": out}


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
    """全局默认的模型服务名(配置里写的,永远是认识的名字);新会话照它建。"""
    return str(_load().get("provider") or DEFAULT_MODEL_PROVIDER)


def _name(name: str | None) -> str:
    """不带名字时用哪一家:显式给的 > 本次运行绑定的(会话自己的) > 全局默认。"""
    return name or runtime.current_provider() or active_name()


def bound_provider(name: str | None) -> Token[str]:
    """临时把「默认 provider」绑到某一家。

    给在 worker 线程外读某会话数据的调用用(快照算上下文窗口、AI 补全):它们不在
    会话的运行上下文里,ContextVar 得现设。空值 = 不绑(回落到全局默认)。
    """
    return runtime.set_provider(name)


def active_provider() -> Provider:
    return get_model(active_name())


def current_provider() -> Provider:
    """当前生效的那家:会话绑定的(worker 设的 ContextVar) > 全局默认。"""
    return get_model(_name(None))


def fallback_name() -> str:
    """用户显式选定的备用 provider;未启用、与当前相同则返回空串。"""
    data = _load()
    fallback = str(data.get("fallback_provider") or "")
    if not data.get("fallback_enabled") or fallback == _name(None):
        return ""
    return fallback if fallback in MODEL_PROVIDERS else ""


def set_fallback(name: str = "", enabled: bool = False) -> None:
    """显式配置临时故障备用 provider;不改全局默认,也不改会话永久绑定。"""
    if name and name not in MODEL_PROVIDERS:
        raise ValueError(f"未知的备用模型服务:{name}")
    if enabled and not name:
        raise ValueError("启用备用服务前请先选择一家模型服务")
    with _lock:
        data = _load()
        # 读配置时同名备用会被丢弃(见 _normalize),收下它等于回了「已保存」却没生效
        if enabled and name == data["provider"]:
            raise ValueError("备用服务不能和新会话默认服务相同")
        data["fallback_provider"] = name
        data["fallback_enabled"] = enabled
        _save(data)


def set_active(name: str) -> None:
    """切换全局默认的模型服务(不认识的名字抛 ValueError,由接口层转成 400)。"""
    if name not in MODEL_PROVIDERS:
        raise ValueError(f"未知的模型服务:{name}")
    with _lock:
        data = _load()
        data["provider"] = name
        # 备用与默认同名时读取会忽略它,但留在文件里的话,默认服务一换回去备用又悄悄生效
        if data["fallback_provider"] == name:
            data["fallback_provider"] = ""
            data["fallback_enabled"] = False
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
    provider = get_model(_name(name))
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
    provider = get_model(_name(name))
    if _saved(provider.name, "api_key"):
        return "saved"
    if _env(provider, "api_key"):
        return "env"
    return "none"


def env_api_key(name: str | None = None) -> str:
    """环境变量里的 key(不看本地保存的)。"""
    return _env(get_model(_name(name)), "api_key")


def saved_api_key(name: str | None = None) -> str:
    """本地保存的 key(不看环境变量)。"""
    return _saved(get_model(_name(name)).name, "api_key")


def context_window(name: str | None = None) -> int:
    """生效的上下文窗口(tokens):模型列表带回来的值 > provider 兜底值。

    为什么不能写死 1M(以前 settings.CONTEXT_WINDOW 就是 1M):本机 omlx 里
    Qwen4-35B-A3B-UD-Q4_K_XL 报的 max_model_len 是 128000、export 只有 32768,
    按 1M 算自动压缩阈值(40%)会拖到 400K —— 早就报「context length exceeded」了。
    DeepSeek 的 /v1/models 自己给 context_window=1048576,所以两家都从列表拿。
    """
    provider = get_model(_name(name))
    saved = _load().get("providers", {}).get(provider.name, {}).get("context_window")
    if isinstance(saved, int) and saved > 0:
        return saved
    return provider.default_context_window


# ------------------------------------------------------------------ 自动压缩(所有会话共用)

def auto_compact_percent() -> int:
    """当前全局自动压缩阈值(40~90 的整十数),每次读取以便修改后即时生效。"""
    return _load()["auto_compact_percent"]


def auto_compact_ratio() -> float:
    return auto_compact_percent() / 100


def set_auto_compact_percent(percent: int) -> None:
    """保存全局比例;所有会话共用,不能存成单个 provider 或会话的私有值。"""
    if type(percent) is not int or percent not in AUTO_COMPACT_PERCENT_OPTIONS:
        options = " / ".join(f"{each}%" for each in AUTO_COMPACT_PERCENT_OPTIONS)
        raise ValueError(f"自动压缩比例只支持:{options}")
    with _lock:
        data = _load()
        data["auto_compact_percent"] = percent
        _save(data)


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
    set_fields(_name(name), api_key="")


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
# 搜索(目前只有 DeepSeek Search)跟同名模型服务**共用同一份凭据**:key 就是
# config.api_key("deepseek")(保存的 > DEEPSEEK_API_KEY),地址就是 base_url("deepseek")。
# DeepSeek 的 API Key 本质是一套 —— 在「模型」里填了「搜索」就不用再填,反过来也一样,
# 环境变量也还是 DEEPSEEK_API_KEY / DEEPSEEK_API_BASE,没有另起一套。
#
# config.json 的 search 段只存一件事:开不开(联网工具要不要暴露给模型)。
# 没存过就是「默认」,默认值看有没有 key:配了 DeepSeek API key 就默认开(见 search_enabled)。

def search_active_name() -> str:
    """当前生效的搜索服务名(只有一家,先写死;将来有第二家再存进配置)。"""
    return DEFAULT_SEARCH_PROVIDER


def search_active_provider() -> SearchProvider:
    return get_search(search_active_name())


def _search_flag(provider: SearchProvider) -> bool | None:
    """搜索配置里存的开/关;没存过(或配的是脏数据)返回 None(表示「用默认」)。"""
    value = _load().get("search", {}).get("providers", {}).get(provider.name, {}).get("enabled")
    return value if isinstance(value, bool) else None


def search_api_key(name: str | None = None) -> str:
    """搜索用的 key —— 就是同名模型服务那份 DeepSeek API Key(本质是一套)。"""
    provider = get_search(name or search_active_name())
    return api_key(provider.model_provider)


def search_base_url(name: str | None = None) -> str:
    """搜索接口根地址(不含末尾 /v1)—— 跟同名模型服务同一个地址。"""
    provider = get_search(name or search_active_name())
    return base_url(provider.model_provider)


def search_key_source(name: str | None = None) -> str:
    """搜索 key 来自哪里:`saved` / `env` / `none`(跟同名模型服务同一份)。"""
    provider = get_search(name or search_active_name())
    return api_key_source(provider.model_provider)


def search_enabled(name: str | None = None) -> bool:
    """联网工具(web_search / web_fetch)要不要暴露给模型。

    规则:**配了 DeepSeek API key 就默认开启联网**;用户显式关掉过就不开;
    没配 key 时开了也没用(请求会 401),所以没 key 一律不算开启。
    只有开了才会把这两个工具绑给模型(`agent/tools/__init__.py: active_tools`)——
    没开的时候模型根本看不到它们。
    """
    provider = get_search(name or search_active_name())
    if not search_api_key(provider.name):
        return False
    return _search_flag(provider) is not False


def search_enabled_saved(name: str | None = None) -> bool | None:
    """用户显式存过的开关;None = 没存过(界面按「有 key 就开」显示)。"""
    return _search_flag(get_search(name or search_active_name()))


def search_set_enabled(name: str, enabled: bool | None) -> None:
    """设置搜索的开/关(True/False);传 None = 清掉显式值,回到「有 key 就开」的默认。"""
    if name not in SEARCH_PROVIDERS:
        raise ValueError(f"未知的搜索服务:{name}")
    with _lock:
        data = _load()
        providers = data.setdefault("search", {}).setdefault("providers", {})
        fields = providers.setdefault(name, {})
        if enabled is None:
            fields.pop("enabled", None)
        else:
            fields["enabled"] = bool(enabled)
        if not fields:
            providers.pop(name, None)
        _save(data)


# ------------------------------------------------------------------ 代码补全(DeepSeek FIM,见 viewer/fim.py)
#
# 代码会自动发往云端,已有聊天或搜索凭据不能代替用户开启代码补全。

def fim_enabled() -> bool:
    return fim_enabled_saved() is True and bool(api_key("deepseek"))


def fim_enabled_saved() -> bool | None:
    return _load()["completion"].get("enabled")


def fim_set_enabled(enabled: bool) -> None:
    with _lock:
        data = _load()
        data["completion"] = {"enabled": bool(enabled)}
        _save(data)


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

    每项 `{"id", "context_window", "type"}`。上下文窗口各家叫法不同
    (`context_window` / `max_model_len` / `context_length`),这里统一成 context_window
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
        raw_window = (
            item.get("context_window")
            or item.get("max_model_len")
            or item.get("context_length")
            or (item.get("limit") or {}).get("context")
            or 0
        )
        try:
            window = int(raw_window)
        except (TypeError, ValueError):
            window = 0
        # 按 id 去重:实测本地 omlx 同一模型报两次、窗口不同(128K / 256K),
        # 前端下拉同名只能选中第一项、选了也保存不了;窗口不一致时取大的
        existing = next((m for m in models if m["id"] == model_id), None)
        if existing is None:
            models.append(
                {
                    "id": model_id,
                    "context_window": window if window > 0 else 0,
                    "type": str(item.get("model_type") or ""),
                }
            )
        elif window > existing["context_window"]:
            existing["context_window"] = window
    return models, ""

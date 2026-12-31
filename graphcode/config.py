"""运行期配置:模型服务(provider)的选择与各自的 API Key / 地址 / 模型名。

取值优先级(每一项都是):**本地保存的值(网页端「配置」面板写入) > 环境变量 > provider 的默认值**。
每个 provider 各存一份,另记「当前用哪个」:

    {
      "provider": "deepseek",                      ← 当前生效的 provider
      "providers": {
        "deepseek": {"api_key": "sk-…"},
        "local":    {"api_key": "sk-…", "base_url": "http://127.0.0.1:8000", "model": "…"}
      }
    }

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

from graphcode.providers import DEFAULT_PROVIDER, PROVIDERS, Provider, get
from graphcode.settings import USER_AGENT

# 用户数据目录(配置 + 会话数据库都在这里):跟项目目录解耦,换个工作区/重新 clone 也能接着用
DATA_DIR = os.path.join(os.path.expanduser("~"), ".graphcode")
CONFIG_PATH = (
    os.environ.get("GRAPHCODE_CONFIG") or ""
).strip() or os.path.join(DATA_DIR, "config.json")

_lock = threading.Lock()

# 每个 provider 可保存的三个字段;其余键一律不认(避免把脏数据写进文件)
FIELDS = ("api_key", "base_url", "model")


def _normalize(raw: object) -> dict:
    """读出来的原始 JSON → 规范形状(迁移旧格式 + 丢掉不认识的 provider/字段)。"""
    if not isinstance(raw, dict):
        return {"provider": DEFAULT_PROVIDER, "providers": {}}

    providers: dict[str, dict] = {}
    source = raw.get("providers")
    if isinstance(source, dict):
        for name, fields in source.items():
            if name not in PROVIDERS or not isinstance(fields, dict):
                continue
            kept = {key: str(fields[key]) for key in FIELDS if fields.get(key)}
            if kept:
                providers[name] = kept

    # 旧格式:顶层只有一个 api_key(当年只有 DeepSeek 一家)
    legacy_key = str(raw.get("api_key") or "").strip()
    if legacy_key and not providers.get(DEFAULT_PROVIDER, {}).get("api_key"):
        providers.setdefault(DEFAULT_PROVIDER, {})["api_key"] = legacy_key

    active = str(raw.get("provider") or DEFAULT_PROVIDER)
    if active not in PROVIDERS:
        active = DEFAULT_PROVIDER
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
    """当前生效的 provider 名(配置里写的,永远是认识的名字)。"""
    return str(_load().get("provider") or DEFAULT_PROVIDER)


def active_provider() -> Provider:
    return get(active_name())


def set_active(name: str) -> None:
    """切换当前生效的 provider(不认识的名字抛 ValueError,由接口层转成 400)。"""
    if name not in PROVIDERS:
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
    provider = get(name or active_name())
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
    provider = get(name or active_name())
    if _saved(provider.name, "api_key"):
        return "saved"
    if _env(provider, "api_key"):
        return "env"
    return "none"


def env_api_key(name: str | None = None) -> str:
    """环境变量里的 key(不看本地保存的)。"""
    return _env(get(name or active_name()), "api_key")


def saved_api_key(name: str | None = None) -> str:
    """本地保存的 key(不看环境变量)。"""
    return _saved(get(name or active_name()).name, "api_key")


# ------------------------------------------------------------------ 写入

def set_fields(
    name: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> None:
    """保存某个 provider 的字段。None = 不改这一项;空串 = 清掉(回落到环境变量/默认值)。"""
    if name not in PROVIDERS:
        raise ValueError(f"未知的模型服务:{name}")
    patch = {"api_key": api_key, "base_url": base_url, "model": model}
    with _lock:
        data = _load()
        fields = data.setdefault("providers", {}).setdefault(name, {})
        for field, value in patch.items():
            if value is None:
                continue
            text = value.strip()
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

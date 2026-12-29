"""运行期配置:DeepSeek API Key 等用户可改的设置。

取值优先级:**本地保存的值(网页端「配置」面板写入) > 环境变量 DEEPSEEK_API_KEY**。

存储位置:`~/.graphcode/config.json`(可用 `GRAPHCODE_CONFIG` 环境变量指定别的路径),
跟项目目录无关,所以同一台机器上的多个工作区共用一份 Key。文件里是密钥,
写入时把权限收紧到 600(只有当前用户可读)。

老版本的数据目录叫 `~/.graph_code`,这里保留读取兼容:新路径没有文件时会回退读旧路径,
下次保存就写到新位置。
"""

import json
import os
import threading

import httpx

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# 用户数据目录(配置 + 会话数据库都在这里):跟项目目录解耦,换个工作区/重新 clone 也能接着用
DATA_DIR = os.path.join(os.path.expanduser("~"), ".graphcode")
# 旧数据目录(品牌统一之前叫 graph_code):迁移后不再使用,只作为读取回退
LEGACY_DATA_DIR = os.path.join(os.path.expanduser("~"), ".graph_code")
CONFIG_PATH = (
    (os.environ.get("GRAPHCODE_CONFIG") or os.environ.get("NANOCODE_CONFIG") or "").strip()
    or os.path.join(DATA_DIR, "config.json")
)
# 旧位置(含更早的版本把配置写在项目内 .data/config.json):新路径没有文件时回退读它
_LEGACY_PATHS = (
    os.path.join(LEGACY_DATA_DIR, "config.json"),
    os.path.join(BASE_DIR, ".data", "config.json"),
)

ENV_KEY = "DEEPSEEK_API_KEY"  # 环境变量名(与 DeepSeek SDK 约定一致)
ENV_BASE = "DEEPSEEK_API_BASE"
DEFAULT_API_BASE = "https://api.deepseek.com"

_lock = threading.Lock()


def _load() -> dict:
    for path in (CONFIG_PATH, *_LEGACY_PATHS):
        try:
            with open(path, encoding="utf-8") as file:
                data = json.load(file)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            continue  # 文件不存在或损坏:试下一个位置
    return {}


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
    _cleanup_legacy()


def _cleanup_legacy() -> None:
    """迁到新位置后把旧的 config.json 删掉,顺便删空的旧目录(免得新旧两套都在)。"""
    if os.path.dirname(CONFIG_PATH) != DATA_DIR:
        return  # 配置被指到别处:不动旧文件
    for path in _LEGACY_PATHS:
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                continue
    try:
        if os.path.isdir(LEGACY_DATA_DIR) and not os.listdir(LEGACY_DATA_DIR):
            os.rmdir(LEGACY_DATA_DIR)
    except OSError:
        pass


# ------------------------------------------------------------------ API Key

def env_api_key() -> str:
    """环境变量里的 key(可能为空)。"""
    return (os.environ.get(ENV_KEY) or "").strip()


def saved_api_key() -> str:
    """网页端保存的 key(可能为空)。"""
    with _lock:
        return str(_load().get("api_key") or "").strip()


def effective_api_key() -> str:
    """当前生效的 key:保存值优先,其次环境变量。"""
    return saved_api_key() or env_api_key()


def api_key_source() -> str:
    """key 来自哪里:`saved` / `env` / `none`。"""
    if saved_api_key():
        return "saved"
    if env_api_key():
        return "env"
    return "none"


def set_api_key(key: str) -> None:
    """保存 key(空串等价于清除)。"""
    key = key.strip()
    with _lock:
        data = _load()
        if key:
            data["api_key"] = key
        else:
            data.pop("api_key", None)
        _save(data)


def clear_api_key() -> None:
    """清除已保存的 key(环境变量里的不受影响)。"""
    set_api_key("")


def mask_api_key(key: str) -> str:
    """脱敏显示:sk-xxxx…abcd(只留前缀与末 4 位)"""
    key = key.strip()
    if not key:
        return ""
    if len(key) <= 8:
        return "…" + key[-2:]
    prefix = "sk-" if key.startswith("sk-") else ""
    return f"{prefix}…{key[-4:]}"


# ------------------------------------------------------------------ API Base

def api_base() -> str:
    """DeepSeek API 根地址(不含末尾 /v1),可用 DEEPSEEK_API_BASE 覆盖。"""
    base = (os.environ.get(ENV_BASE) or DEFAULT_API_BASE).rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    return base


# ------------------------------------------------------------------ 校验 key

def verify_api_key(key: str, timeout: float = 15.0) -> tuple[bool | None, str]:
    """用 GET /models 校验 key 是否可用。

    返回 (结果, 说明):True = 有效, False = 明确无效(401/403),
    None = 无法判断(网络错误/其他状态码),说明文字用于提示用户。
    """
    key = key.strip()
    if not key:
        return False, "API Key 不能为空"
    try:
        response = httpx.get(
            f"{api_base()}/models",
            headers={"Authorization": f"Bearer {key}"},
            timeout=timeout,
        )
    except Exception as err:  # 断网、超时等:不能据此判定 key 无效
        return None, f"无法连接 DeepSeek 校验密钥: {err}"
    if response.status_code == 200:
        return True, "校验通过"
    if response.status_code in (401, 403):
        return False, f"API Key 无效(HTTP {response.status_code})"
    if response.status_code == 402:
        return True, "密钥有效,但账户余额不足(HTTP 402)"
    return None, f"校验未完成(HTTP {response.status_code})"

"""配置接口:健康检查与 DeepSeek API Key 的读取/保存/清除/检测。"""

from fastapi import APIRouter

from graphcode import config
from graphcode.api.schemas import ApiKeyRequest
from graphcode.settings import DEFAULT_CWD, MODEL

router = APIRouter()


def config_view() -> dict:
    """配置概览:key 是否就绪、来自哪里、脱敏后的样子(绝不返回明文)"""
    key = config.effective_api_key()
    return {
        "model": MODEL,
        "api_base": config.api_base(),
        "api_key_set": bool(key),
        "api_key_source": config.api_key_source(),  # saved / env / none
        "api_key_hint": config.mask_api_key(key),
        "env_key_set": bool(config.env_api_key()),
        "env_key_hint": config.mask_api_key(config.env_api_key()),
        "saved_key_set": bool(config.saved_api_key()),
        "saved_key_hint": config.mask_api_key(config.saved_api_key()),
        "config_path": config.CONFIG_PATH,
    }


@router.get("/api/health")
def health():
    return {
        "ok": True,
        "model": MODEL,
        "cwd": DEFAULT_CWD,
        # 网页端配置面板保存的 key 优先,其次环境变量 DEEPSEEK_API_KEY
        "has_api_key": bool(config.effective_api_key()),
        "api_key_source": config.api_key_source(),
    }


@router.get("/api/config")
def get_config():
    """读取当前配置(API Key 是否就绪 / 来源 / 脱敏提示)"""
    return config_view()


@router.post("/api/config/api-key")
def set_api_key(req: ApiKeyRequest):
    """保存用户输入的 API Key:先调 DeepSeek /models 校验,无效则拒绝保存。

    校验时网络不通(无法判断)则照样保存,但返回 warning 提示用户。
    """
    key = req.api_key.strip()
    if not key:
        return {"ok": False, "error": "API Key 不能为空"}
    verdict, message = config.verify_api_key(key)
    if verdict is False:
        return {"ok": False, "error": message}
    config.set_api_key(key)
    return {"ok": True, "config": config_view(), "warning": "" if verdict else message}


@router.delete("/api/config/api-key")
def delete_api_key():
    """清除网页端保存的 API Key(环境变量里的仍然生效)"""
    config.clear_api_key()
    return {"ok": True, "config": config_view()}


@router.post("/api/config/detect")
def detect_env_key():
    """检测环境变量 DEEPSEEK_API_KEY(返回是否检测到、脱敏提示、当前生效来源)"""
    env_key = config.env_api_key()
    return {
        "ok": True,
        "detected": bool(env_key),
        "hint": config.mask_api_key(env_key),
        "env_key_name": config.ENV_KEY,
        "config": config_view(),
    }

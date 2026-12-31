"""配置接口:健康检查,以及模型服务(provider)与搜索服务(search provider)的配置。

两类服务各存各的:
  - 模型服务:每个 provider 一份(api_key / base_url / model / context_window),
    另记一个「当前用哪个」,`agent/llm.py` 按它构造模型客户端;
  - 搜索服务:web_search / web_fetch 打它(`/v1/tools/*`),现在是 DeepSeek 一家;
    没单独填 key 时沿用同名模型服务的 key(见 config.search_api_key)。

接口里**绝不返回明文 key**(只回脱敏后的 hint)。
"""

from fastapi import APIRouter

from graphcode import config
from graphcode.api.schemas import (
    ProviderPatchRequest,
    ProviderRequest,
    SearchPatchRequest,
)
from graphcode.providers import (
    MODEL_PROVIDERS,
    SEARCH_PROVIDERS,
    Provider,
    SearchProvider,
)
from graphcode.settings import DEFAULT_CWD

router = APIRouter()


def provider_view(provider: Provider) -> dict:
    """一个模型服务的配置概览(脱敏)。"""
    key = config.api_key(provider.name)
    saved_key = config.saved_api_key(provider.name)
    return {
        "name": provider.name,
        "label": provider.label,
        "model": config.model_name(provider.name),
        "base_url": config.base_url(provider.name),
        "default_base": provider.default_base,
        "default_model": provider.default_model,
        "context_window": config.context_window(provider.name),
        "api_key_set": bool(key),
        "api_key_source": config.api_key_source(provider.name),  # saved / env / none
        "api_key_hint": config.mask_api_key(key),
        "env_key_name": provider.env_key,
        "env_key_set": bool(config.env_api_key(provider.name)),
        "env_key_hint": config.mask_api_key(config.env_api_key(provider.name)),
        "saved_key_set": bool(saved_key),
        "saved_key_hint": config.mask_api_key(saved_key),
    }


def search_view(provider: SearchProvider) -> dict:
    """一个搜索服务的配置概览(脱敏)。

    `api_key_source` 多一档 `model`:搜索没单独填 key,沿用同名模型服务的 key。
    界面要据此说明「沿用谁的 key、那个 key 是什么尾号」,所以把 model_* 一并带上。
    """
    key = config.search_api_key(provider.name)
    saved_key = config.search_saved_api_key(provider.name)
    env_key = config.search_env_api_key(provider.name)
    model_key = config.search_model_api_key(provider.name)
    model_label = (
        MODEL_PROVIDERS[provider.name].label if provider.name in MODEL_PROVIDERS else ""
    )
    return {
        "name": provider.name,
        "label": provider.label,
        "base_url": config.search_base_url(provider.name),
        "default_base": provider.default_base,
        "api_key_set": bool(key),
        # saved / env / model(沿用同名模型服务)/ none
        "api_key_source": config.search_key_source(provider.name),
        "api_key_hint": config.mask_api_key(key),
        "env_key_name": provider.env_key,
        "env_key_set": bool(env_key),
        "env_key_hint": config.mask_api_key(env_key),
        "saved_key_set": bool(saved_key),
        "saved_key_hint": config.mask_api_key(saved_key),
        "model_key_set": bool(model_key),
        "model_key_hint": config.mask_api_key(model_key),
        "model_label": model_label,
    }


def config_view() -> dict:
    """配置概览:模型服务与搜索服务各一份(脱敏)。"""
    active = config.active_provider()
    return {
        "provider": active.name,
        "providers": [provider_view(provider) for provider in MODEL_PROVIDERS.values()],
        "search": {
            "provider": config.search_active_name(),
            "providers": [
                search_view(provider) for provider in SEARCH_PROVIDERS.values()
            ],
        },
        "config_path": config.CONFIG_PATH,
        # 下面三个是「当前生效的」扁平快照(顶栏的「缺少 API Key」等老读者用)
        "model": config.model_name(),
        "api_base": config.base_url(),
        "api_key_set": bool(config.api_key()),
    }


def _unknown(name: str) -> dict:
    return {"ok": False, "error": f"未知的模型服务:{name}"}


def _unknown_search(name: str) -> dict:
    return {"ok": False, "error": f"未知的搜索服务:{name}"}


@router.get("/api/health")
def health():
    return {
        "ok": True,
        "provider": config.active_name(),
        "model": config.model_name(),
        "cwd": DEFAULT_CWD,
        # 当前生效 provider 的 key 是否就绪
        "has_api_key": bool(config.api_key()),
        "api_key_source": config.api_key_source(),
    }


@router.get("/api/config")
def get_config():
    """当前配置概览(每个 provider 一份,均不含明文 key)"""
    return config_view()


@router.post("/api/config/active")
def set_active_provider(req: ProviderRequest):
    """切换当前生效的模型服务(切完下一轮对话就用它)"""
    if req.provider not in MODEL_PROVIDERS:
        return _unknown(req.provider)
    config.set_active(req.provider)
    return {"ok": True, "config": config_view()}


@router.post("/api/config/providers/{name}")
def update_provider(name: str, req: ProviderPatchRequest):
    """保存某个模型服务的设置。给了 api_key 就先校验(无效则拒绝保存)。

    校验时网络不通(无法判断)照样保存,但返回 warning 提示用户。
    """
    if name not in MODEL_PROVIDERS:
        return _unknown(name)

    api_key = req.api_key.strip() if req.api_key is not None else None
    patch: dict[str, str | None] = {}
    if api_key:
        verdict, message = config.verify_api_key(
            api_key, req.base_url.strip() if req.base_url else None
        )
        if verdict is False:
            return {"ok": False, "error": message}
        if not verdict:
            warning = message
        else:
            warning = ""
        patch["api_key"] = api_key
    else:
        warning = ""
    if req.base_url is not None:
        patch["base_url"] = req.base_url.strip()
    if req.model is not None:
        patch["model"] = req.model.strip()
        # 换了模型,之前从模型列表里带回来的窗口值就不作数了:没带新值就清掉
        patch["context_window"] = (
            "" if req.context_window is None else str(req.context_window)
        )
    elif req.context_window is not None:
        patch["context_window"] = str(req.context_window)
    if not patch:
        return {"ok": False, "error": "没有要保存的内容"}

    config.set_fields(name, **patch)
    return {"ok": True, "config": config_view(), "warning": warning}


@router.delete("/api/config/providers/{name}/api-key")
def delete_provider_key(name: str):
    """清除某个模型服务保存的 key(环境变量里的仍然生效)"""
    if name not in MODEL_PROVIDERS:
        return _unknown(name)
    config.clear_api_key(name)
    return {"ok": True, "config": config_view()}


@router.get("/api/config/providers/{name}/models")
def list_provider_models(name: str, base_url: str = ""):
    """拉某家的模型列表(配置弹窗的「模型」下拉)。

    base_url 可覆盖(用户在输入框里刚改了地址、还没保存,下拉也得按新地址拉)。
    每项带 context_window —— 选中模型时前端把它一并存下来。
    """
    if name not in MODEL_PROVIDERS:
        return _unknown(name)
    models, error = config.fetch_models(name, base_url.strip() or None)
    if error:
        return {"ok": False, "error": error, "models": []}
    return {"ok": True, "models": models}


@router.post("/api/config/search/{name}")
def update_search_provider(name: str, req: SearchPatchRequest):
    """保存某个搜索服务的设置。给了 api_key 就先校验(无效则拒绝保存)。

    校验沿用 `config.verify_api_key`(`GET {base}/v1/models`):现存的搜索服务就是
    DeepSeek 自家的 API,那个路径能验 key。网络不通照样保存,但返回 warning。
    """
    if name not in SEARCH_PROVIDERS:
        return _unknown_search(name)

    api_key = req.api_key.strip() if req.api_key is not None else None
    patch: dict[str, str | None] = {}
    warning = ""
    if api_key:
        # 没带新地址时按**搜索**的地址验,不能按模型服务的:模型切到本机 omlx 时
        # 拿本地地址去验一个 DeepSeek key 会 401。
        verdict, message = config.verify_api_key(
            api_key,
            req.base_url.strip() if req.base_url else config.search_base_url(name),
        )
        if verdict is False:
            return {"ok": False, "error": message}
        if not verdict:
            warning = message
        patch["api_key"] = api_key
    if req.base_url is not None:
        patch["base_url"] = req.base_url.strip()
    if not patch:
        return {"ok": False, "error": "没有要保存的内容"}

    config.search_set_fields(name, **patch)
    return {"ok": True, "config": config_view(), "warning": warning}


@router.delete("/api/config/search/{name}/api-key")
def delete_search_key(name: str):
    """清除某个搜索服务保存的 key(环境变量里的、同名模型服务的都不受影响)"""
    if name not in SEARCH_PROVIDERS:
        return _unknown_search(name)
    config.search_clear_api_key(name)
    return {"ok": True, "config": config_view()}

"""配置接口:健康检查,以及模型服务(provider)与搜索服务(search provider)的配置。

两类服务各存各的:
  - 模型服务:每个 provider 一份(api_key / base_url / model / context_window),
    另记一个「全局默认用哪个」(新会话照它建;会话绑定的那家在 sessions 表里),
    `agent/llm.py` 按当前运行绑定的那家构造模型客户端;
  - 搜索服务:web_search / web_fetch 打它(`/v1/tools/*`),现在是 DeepSeek 一家;
    没单独填 key 时沿用同名模型服务的 key(见 config.search_api_key)。

接口里**绝不返回明文 key**(只回脱敏后的 hint)。
"""

from fastapi import APIRouter

from graphcode import config
from graphcode.api.schemas import (
    AutoCompactRequest,
    FallbackRequest,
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
from graphcode.settings import (
    AUTO_COMPACT_PERCENT_OPTIONS,
    DEFAULT_CWD,
    FIM_MODEL,
    MAX_LLM_CALLS,
    TASK_SEGMENT_OPTIONS,
)

router = APIRouter()


def provider_view(provider: Provider) -> dict:
    """一个模型服务的配置概览(脱敏)。"""
    key = config.api_key(provider.name)
    saved_key = config.saved_api_key(provider.name)
    return {
        "name": provider.name,
        "label": provider.label,
        "hint": provider.hint,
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

    搜索跟同名模型服务**共用一份凭据**(DeepSeek 的 API Key 本质是一套),所以这里的
    key 状态就是那家模型服务的:界面据此说明「用的是 DeepSeek 的 Key(sk-…d250)」,
    在「模型」或「搜索」哪边填都行。`enabled` 是生效值(有没有 key 才算开),
    `enabled_saved` 是用户显式存过的开关(None = 没动过,界面按「有 key 就开」显示)。
    """
    model = MODEL_PROVIDERS.get(provider.model_provider) or config.active_provider()
    key = config.api_key(model.name)
    return {
        "name": provider.name,
        "label": provider.label,
        "enabled": config.search_enabled(provider.name),
        "enabled_saved": config.search_enabled_saved(provider.name),
        # 凭据来自哪家模型服务(界面写「与「DeepSeek」共用同一个 Key」用)
        "key_provider": model.name,
        "key_provider_label": model.label,
        "base_url": config.search_base_url(provider.name),
        "api_key_set": bool(key),
        "api_key_source": config.api_key_source(model.name),
        "api_key_hint": config.mask_api_key(key),
        "env_key_name": model.env_key,
        "env_key_set": bool(config.env_api_key(model.name)),
        "env_key_hint": config.mask_api_key(config.env_api_key(model.name)),
        "saved_key_set": bool(config.saved_api_key(model.name)),
        "saved_key_hint": config.mask_api_key(config.saved_api_key(model.name)),
    }


def completion_view() -> dict:
    """代码补全(DeepSeek FIM)的配置概览;凭据就是 DeepSeek 模型服务那份。"""
    model = MODEL_PROVIDERS["deepseek"]
    key = config.api_key(model.name)
    return {
        "enabled": config.fim_enabled(),
        "enabled_saved": config.fim_enabled_saved(),
        "model": FIM_MODEL,
        "api_key_set": bool(key),
        "api_key_source": config.api_key_source(model.name),
        "api_key_hint": config.mask_api_key(key),
        "env_key_name": model.env_key,
        "env_key_hint": config.mask_api_key(config.env_api_key(model.name)),
        "saved_key_set": bool(config.saved_api_key(model.name)),
        "saved_key_hint": config.mask_api_key(config.saved_api_key(model.name)),
    }


def config_view() -> dict:
    """配置概览:模型服务与搜索服务各一份(脱敏)。"""
    active = config.active_provider()
    return {
        # 全局默认的模型服务(新会话照它建;每个会话可以在输入区单独绑别家)
        "provider": active.name,
        "segment_options": list(TASK_SEGMENT_OPTIONS),
        "calls_per_segment": MAX_LLM_CALLS,
        "fallback": {
            "enabled": bool(config._load().get("fallback_enabled")),
            "provider": str(config._load().get("fallback_provider") or ""),
        },
        "auto_compact_percent": config.auto_compact_percent(),
        "auto_compact_percent_options": list(AUTO_COMPACT_PERCENT_OPTIONS),
        "providers": [provider_view(provider) for provider in MODEL_PROVIDERS.values()],
        "search": {
            "providers": [
                search_view(provider) for provider in SEARCH_PROVIDERS.values()
            ],
        },
        "completion": completion_view(),
        "config_path": config.CONFIG_PATH,
        # 全局默认那家的 key 是否就绪(界面按当前会话绑定的那家算,见 HeaderBar)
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
        # 报的是全局默认那家;某个会话实际用哪家看会话自身的 provider
        "provider": config.active_name(),
        "model": config.model_name(),
        "cwd": DEFAULT_CWD,
        "has_api_key": bool(config.api_key()),
        "api_key_source": config.api_key_source(),
    }


@router.get("/api/config")
def get_config():
    """当前配置概览(每个 provider 一份,均不含明文 key)"""
    return config_view()


@router.post("/api/config/active")
def set_active_provider(req: ProviderRequest):
    """切换全局默认的模型服务 —— 新会话照它建;已有会话各自绑着自己的那家,不受影响"""
    if req.provider not in MODEL_PROVIDERS:
        return _unknown(req.provider)
    config.set_active(req.provider)
    return {"ok": True, "config": config_view()}


@router.post("/api/config/auto-compact")
def set_auto_compact(req: AutoCompactRequest):
    """所有会话共用的自动压缩阈值;新值即时作用于压缩判断与用量条。"""
    try:
        config.set_auto_compact_percent(req.percent)
    except ValueError as err:
        return {"ok": False, "error": str(err)}
    return {"ok": True, "config": config_view()}


@router.post("/api/config/fallback")
def set_fallback(req: FallbackRequest):
    """设置临时故障备用服务;必须是用户明确选择的已知 provider。"""
    try:
        config.set_fallback(req.provider.strip(), req.enabled)
    except ValueError as err:
        return {"ok": False, "error": str(err)}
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
        # 按这一家自己的地址验(没给地址就用它生效的 base,不能回落到 verify_api_key 的
        # 默认值 —— 那是当前 active 那家的地址)
        verdict, message = config.verify_api_key(
            api_key,
            req.base_url.strip() if req.base_url else config.base_url(name),
        )
        if verdict is False:
            return {"ok": False, "error": message}
        # verdict 为 None(网络不通,验不了)时照样保存,但要带一句 warning;明确 False 上面已拒绝
        warning = message if not verdict else ""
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
    """保存搜索设置:开不开(联网工具)、以及那套共用的 DeepSeek 凭据(key)。

    key 是**跟同名模型服务共用的那一份**(DeepSeek API Key 本质是一套),所以这里填
    会写到那家模型服务上 —— 在「模型」或「搜索」哪边填都行,一边填好另一边就不用填。
    给了 key 就先校验(无效拒绝保存);网络不通照样保存,但返回 warning。
    """
    provider = SEARCH_PROVIDERS.get(name)
    if provider is None:
        return _unknown_search(name)
    model = MODEL_PROVIDERS.get(provider.model_provider) or config.active_provider()

    api_key = req.api_key.strip() if req.api_key is not None else None
    warning = ""
    if api_key:
        # 按这家的地址验(不是按「当前模型的」:模型是 local 时拿 127.0.0.1:8000 验
        # 一个 DeepSeek key 会 401)
        verdict, message = config.verify_api_key(api_key, config.base_url(model.name))
        if verdict is False:
            return {"ok": False, "error": message}
        if not verdict:
            warning = message
        config.set_fields(model.name, api_key=api_key)
    if req.enabled is not None:
        config.search_set_enabled(name, req.enabled)
    if not api_key and req.enabled is None:
        return {"ok": False, "error": "没有要保存的内容"}
    return {"ok": True, "config": config_view(), "warning": warning}


@router.post("/api/config/completion")
def update_completion(req: SearchPatchRequest):
    """代码补全开关,以及那份共用的 DeepSeek key(校验规则同搜索)。"""
    api_key = req.api_key.strip() if req.api_key is not None else None
    warning = ""
    if api_key:
        verdict, message = config.verify_api_key(api_key, config.base_url("deepseek"))
        if verdict is False:
            return {"ok": False, "error": message}
        if not verdict:
            warning = message
        config.set_fields("deepseek", api_key=api_key)
    if req.enabled is not None:
        config.fim_set_enabled(req.enabled)
    if not api_key and req.enabled is None:
        return {"ok": False, "error": "没有要保存的内容"}
    return {"ok": True, "config": config_view(), "warning": warning}


@router.delete("/api/config/search/{name}/api-key")
def delete_search_key(name: str):
    """清除搜索用的 key —— 就是那家模型服务保存的 key,所以两边会一起没(本质是一套)。

    环境变量里的不受影响(清掉保存值后回落到它)。
    """
    provider = SEARCH_PROVIDERS.get(name)
    if provider is None:
        return _unknown_search(name)
    config.set_fields(provider.model_provider, api_key="")
    return {"ok": True, "config": config_view()}

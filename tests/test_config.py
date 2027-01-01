"""配置读写与模型服务选择(纯逻辑,不碰网络)。"""

import json
import os

import pytest

from graphcode import config
from graphcode.common import runtime


# ---------------------------------------------------------------- 归一化
def test_normalize_drops_unknown_provider_and_fields():
    data = config._normalize({
        "provider": "nope",
        "providers": {
            "deepseek": {"api_key": "sk-1", "bogus": "x", "context_window": "abc"},
            "ghost": {"api_key": "sk-2"},
        },
        "search": {"providers": {"deepseek": {"enabled": "yes"}}},
    })
    assert data["provider"] == config.DEFAULT_MODEL_PROVIDER
    assert "ghost" not in data["providers"]
    assert data["providers"]["deepseek"] == {"api_key": "sk-1"}
    assert data["search"] == {"providers": {}}


def test_normalize_context_window_kept_when_positive():
    data = config._normalize({"providers": {"local": {"context_window": 32768}}})
    assert data["providers"]["local"]["context_window"] == 32768


def test_normalize_auto_compact_percent_only_accepts_options():
    assert config._normalize({"auto_compact_percent": 60})["auto_compact_percent"] == 60
    # 脏值(不在整十档位上/类型不对)回落默认 40
    assert config._normalize({"auto_compact_percent": 55})["auto_compact_percent"] == 40
    assert config._normalize({"auto_compact_percent": "60"})["auto_compact_percent"] == 40


def test_normalize_non_dict_returns_defaults():
    data = config._normalize("garbage")
    assert data["provider"] == config.DEFAULT_MODEL_PROVIDER
    assert data["auto_compact_percent"] == 40
    assert data["providers"] == {}


def test_load_corrupt_file_falls_back_to_defaults(isolated):
    (isolated["tmp"] / "config.json").write_text("{not json", encoding="utf-8")
    assert config.active_name() == config.DEFAULT_MODEL_PROVIDER


# ---------------------------------------------------------------- provider 选择
def test_set_active_rejects_unknown():
    with pytest.raises(ValueError):
        config.set_active("ghost")


def test_set_active_switches_default_and_clears_same_fallback():
    config.set_fallback("local", enabled=True)
    config.set_active("local")
    # 备用与默认同名时会被忽略,留在文件里以后会悄悄生效:所以设默认时清掉
    assert config.fallback_name() == ""
    assert config.active_name() == "local"


def test_fallback_only_when_enabled_and_different():
    config.set_fallback("local", enabled=True)
    assert config.fallback_name() == "local"
    config.set_fallback("local", enabled=False)
    assert config.fallback_name() == ""
    # 备用与默认同名:保存时就拒绝(收下等于回了「已保存」却没生效)
    with pytest.raises(ValueError):
        config.set_fallback("deepseek", enabled=True)
    # 未知服务名同样拒绝
    with pytest.raises(ValueError):
        config.set_fallback("ghost", enabled=True)


# ---------------------------------------------------------------- 取值优先级
def test_api_key_precedence_saved_over_env(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env")
    assert config.api_key("deepseek") == "sk-env"
    assert config.api_key_source("deepseek") == "env"
    config.set_fields("deepseek", api_key="sk-saved")
    assert config.api_key("deepseek") == "sk-saved"
    assert config.api_key_source("deepseek") == "saved"
    config.clear_api_key("deepseek")
    assert config.api_key("deepseek") == "sk-env"
    assert config.api_key_source("deepseek") == "env"


def test_base_url_defaults_and_strips_trailing_v1():
    assert config.base_url("deepseek") == "https://api.deepseek.com"
    config.set_fields("deepseek", base_url="https://example.com/v1/")
    assert config.base_url("deepseek") == "https://example.com"


def test_set_fields_empty_string_clears_field():
    config.set_fields("deepseek", model="my-model")
    assert config.model_name("deepseek") == "my-model"
    config.set_fields("deepseek", model="")
    assert config.model_name("deepseek") == config.get_model("deepseek").default_model


def test_context_window_uses_saved_value_then_default():
    default = config.get_model("local").default_context_window
    assert config.context_window("local") == default
    config.set_fields("local", context_window=32768)
    assert config.context_window("local") == 32768
    config.set_fields("local", context_window="not-a-number")
    assert config.context_window("local") == default


def test_bound_provider_overrides_default_for_reads():
    config.set_fields("local", api_key="sk-local")
    config.set_fields("deepseek", api_key="sk-deep")
    token = config.bound_provider("local")
    try:
        assert config.current_provider().name == "local"
        assert config.api_key() == "sk-local"
    finally:
        runtime._provider.reset(token)
    assert config.current_provider().name == config.DEFAULT_MODEL_PROVIDER


def test_auto_compact_percent_validation_and_ratio():
    assert config.auto_compact_percent() == 40
    config.set_auto_compact_percent(70)
    assert config.auto_compact_percent() == 70
    assert config.auto_compact_ratio() == pytest.approx(0.7)
    for bad in (39, 55, 95):
        with pytest.raises(ValueError):
            config.set_auto_compact_percent(bad)
    # 手改出来的非 int 脏值也要拒绝
    with pytest.raises(ValueError):
        config.set_auto_compact_percent("60")  # ty: ignore[invalid-argument-type]


def test_mask_api_key():
    assert config.mask_api_key("") == ""
    assert config.mask_api_key("sk-1234567890abcd") == "sk-…abcd"
    assert config.mask_api_key("short") == "…rt"
    assert config.mask_api_key("12345678") == "…78"


# ---------------------------------------------------------------- 搜索开关
def test_search_disabled_without_key():
    assert config.search_enabled() is False


def test_search_default_on_when_key_present():
    config.set_fields("deepseek", api_key="sk-x")
    assert config.search_enabled() is True
    assert config.search_enabled_saved() is None


def test_search_explicit_off_overrides_default():
    config.set_fields("deepseek", api_key="sk-x")
    config.search_set_enabled("deepseek", False)
    assert config.search_enabled() is False
    assert config.search_enabled_saved() is False
    config.search_set_enabled("deepseek", None)
    assert config.search_enabled() is True


def test_search_set_enabled_rejects_unknown():
    with pytest.raises(ValueError):
        config.search_set_enabled("ghost", True)


# ---------------------------------------------------------------- 模型列表(假 httpx)
class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def test_fetch_models_unifies_context_window_and_dedupes(monkeypatch):
    payload = {
        "data": [
            {"id": "m1", "context_window": 128000, "model_type": "chat"},
            {"id": "m2", "max_model_len": 32768},
            {"id": "m3", "context_length": 8192},
            {"id": "m1", "context_window": 256000},  # 同一 id 报两次:取大的窗口
            {"id": ""},
            "junk",
        ]
    }
    monkeypatch.setattr(config.httpx, "get", lambda *a, **kw: FakeResponse(200, payload))
    models, error = config.fetch_models("local")
    assert error == ""
    by_id = {m["id"]: m for m in models}
    assert [m["id"] for m in models] == ["m1", "m2", "m3"]
    assert by_id["m1"]["context_window"] == 256000
    assert by_id["m2"]["context_window"] == 32768
    assert by_id["m3"]["context_window"] == 8192


def test_fetch_models_handles_connection_error(monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("refused")

    monkeypatch.setattr(config.httpx, "get", boom)
    models, error = config.fetch_models("local")
    assert models == []
    assert "无法连接" in error


def test_fetch_models_handles_non_200_and_bad_json(monkeypatch):
    monkeypatch.setattr(config.httpx, "get", lambda *a, **kw: FakeResponse(500))
    _, error = config.fetch_models("deepseek")
    assert "HTTP 500" in error
    monkeypatch.setattr(config.httpx, "get", lambda *a, **kw: FakeResponse(200, None))
    _, error = config.fetch_models("deepseek")
    assert "不是合法 JSON" in error


def test_fetch_models_strips_v1_from_base(monkeypatch):
    seen = {}

    def spy(url, **kwargs):
        seen["url"] = url
        seen["headers"] = kwargs["headers"]
        return FakeResponse(200, {"data": []})

    monkeypatch.setattr(config.httpx, "get", spy)
    config.set_fields("deepseek", api_key="sk-key")
    config.fetch_models("deepseek", base="https://example.com/v1")
    assert seen["url"] == "https://example.com/v1/models"
    assert seen["headers"]["Authorization"] == "Bearer sk-key"


def test_verify_api_key_status_mapping(monkeypatch):
    def fake(status):
        monkeypatch.setattr(config.httpx, "get", lambda *a, **kw: FakeResponse(status))
        return config.verify_api_key("sk-x")

    assert fake(200)[0] is True
    assert fake(401)[0] is False
    assert fake(403)[0] is False
    assert fake(402)[0] is True  # 余额不足:key 本身有效
    assert fake(500)[0] is None
    assert config.verify_api_key("")[0] is False


def test_config_file_written_with_restricted_permissions(isolated):
    config.set_fields("deepseek", api_key="sk-secret")
    path = isolated["tmp"] / "config.json"
    assert json.loads(path.read_text(encoding="utf-8"))["providers"]["deepseek"]["api_key"] == "sk-secret"
    if os.name == "posix":  # Windows 使用 ACL,没有 POSIX 权限位。
        assert oct(path.stat().st_mode & 0o777) == oct(0o600)

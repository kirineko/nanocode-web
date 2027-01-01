"""冒烟:测试环境本身是隔离的(数据库/配置/工作区都在临时目录)。"""

from graphcode import config, storage
from graphcode.common.runtime import workspace


def test_isolated_paths(isolated):
    assert str(isolated["data"]) == config.DATA_DIR
    assert workspace() == str(isolated["workspace"])
    # 数据库是整个测试会话共用的临时库,不碰 ~/.graphcode/graphcode.db
    assert "graphcode-tests-" in storage.DB_PATH
    assert ".graphcode" not in storage.DB_PATH


def test_config_file_isolated(isolated):
    config.set_fields("deepseek", api_key="sk-test-1234")
    assert (isolated["tmp"] / "config.json").is_file()
    assert config.api_key("deepseek") == "sk-test-1234"
    config.clear_api_key("deepseek")
    assert config.api_key("deepseek") == ""

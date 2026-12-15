"""settings：启动配置与环境变量（只读环境变量，不读任何密钥文件内容）。"""
from __future__ import annotations

from pathlib import Path

import pytest

from dmr_kernel import settings as s
from dmr_kernel.core.types import Environment


def load(env: dict[str, str] | None = None, root: Path | None = None) -> s.Settings:
    return s.load_settings(env or {}, webui_root=root or Path("/srv/webui"))


def test_defaults_are_standin_on_loopback():
    st = load()
    assert st.environment is Environment.STANDIN
    assert (st.kernel_host, st.kernel_port) == ("127.0.0.1", 18200)
    assert st.list_url == "http://127.0.0.1:18080/api/v1/onlycoin/live"
    assert st.standin_url == "http://127.0.0.1:18220"
    assert st.dev_tools_enabled and not st.is_live
    assert not st.legacy_mutex_enabled


def test_paths_derive_from_webui_root():
    st = load(root=Path("/srv/webui"))
    assert st.var_dir == Path("/srv/webui/var")
    assert st.db_path == Path("/srv/webui/var/kernel/ledger.sqlite")
    assert st.kernel_lock_path == Path("/srv/webui/var/kernel.lock")
    assert st.local_token_path == Path("/srv/webui/var/kernel/local.token")
    assert st.backup_dir == Path("/srv/webui/backup")
    assert st.standin_token_path == Path("/srv/webui/var/standin/kernel.token")
    assert st.dmr_root == Path("/srv")


def test_non_loopback_host_is_rejected():
    with pytest.raises(s.SettingsError):
        load({"DMR_KERNEL_HOST": "0.0.0.0"})


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:18080/api/v1/onlycoin/live?x=1",
    "http://127.0.0.1:18080/api/v1/onlycoin/sources/screener-y/status",
    "http://127.0.0.1:18080/api/v1/onlycoin/live/",
])
def test_list_url_must_be_the_read_only_live_endpoint(url):
    with pytest.raises(s.SettingsError):
        load({"DMR_LIST_URL": url})


def test_unknown_environment_is_rejected():
    with pytest.raises(s.SettingsError):
        load({"DMR_ENV": "prod"})


def test_mainnet_live_requires_live_switch():
    with pytest.raises(s.SettingsError):
        load({"DMR_ENV": "mainnet_live"})
    st = load({"DMR_ENV": "mainnet_live", "DMR_ALLOW_LIVE": "1"})
    assert st.is_live and st.legacy_mutex_enabled and not st.dev_tools_enabled


def test_testnet_has_no_dev_tools_and_no_legacy_mutex():
    st = load({"DMR_ENV": "testnet"})
    assert not st.dev_tools_enabled and not st.is_live and not st.legacy_mutex_enabled


def test_crashpoint_is_refused_in_live():
    with pytest.raises(s.SettingsError):
        load({"DMR_ENV": "mainnet_live", "DMR_ALLOW_LIVE": "1", "DMR_CRASHPOINT": "open_sent"})
    assert load({"DMR_CRASHPOINT": "open_sent"}).crashpoint == "open_sent"


def test_instance_id_is_short_alnum():
    assert load({"DMR_INSTANCE_ID": "B2"}).instance_id == "B2"
    for bad in ("", "toolong", "a-b"):
        with pytest.raises(s.SettingsError):
            load({"DMR_INSTANCE_ID": bad})


def test_model3_deploy_switch_defaults_off():
    assert load().model3_deploy_switch is False
    assert load({"DMR_MODEL3_DEPLOY_SWITCH": "1"}).model3_deploy_switch is True


def test_settings_never_expose_secret_values_in_repr():
    st = load({"DMR_ALERT_URLS": "tgram://secret-token/123"})
    assert "secret-token" not in repr(st)


# ---------------------------------------------------------------- 引擎模式（DMR_ENV=engine）与桥接目录


def test_engine_environment_is_a_fifth_mode():
    st = load({"DMR_ENV": "engine"})
    assert st.environment is Environment.ENGINE and Environment.ENGINE.value == "engine"
    assert st.engine_mode is True
    assert not st.is_live and not st.dev_tools_enabled and not st.legacy_mutex_enabled
    assert load().engine_mode is False  # 缺省仍是替身环境


def test_bridge_dir_defaults_next_to_the_webui_root_in_engine_mode():
    root = Path("/srv/dmr/webui")
    st = load({"DMR_ENV": "engine"}, root=root)
    assert st.bridge_dir == root.parent / "data" / "bit_multi"
    assert st.bridge_dir.is_absolute()
    assert load({"DMR_ENV": "engine", "DMR_BRIDGE_DIR": "  "}, root=root).bridge_dir == root.parent / "data" / "bit_multi"


def test_bridge_dir_is_taken_from_the_environment_in_engine_mode():
    st = load({"DMR_ENV": "engine", "DMR_BRIDGE_DIR": "/var/lib/dmr/bridge"})
    assert st.bridge_dir == Path("/var/lib/dmr/bridge")
    assert load({"DMR_ENV": "engine", "DMR_BRIDGE_DIR": " /var/lib/dmr/bridge "}).bridge_dir == Path("/var/lib/dmr/bridge")


@pytest.mark.parametrize("value", ["data/bit_multi", "./bridge", "../bridge", "bridge"])
def test_relative_bridge_dir_is_rejected_in_engine_mode(value):
    with pytest.raises(s.SettingsError) as caught:
        load({"DMR_ENV": "engine", "DMR_BRIDGE_DIR": value})
    assert str(caught.value) == "DMR_BRIDGE_DIR 必须是绝对路径"


@pytest.mark.parametrize("env", [
    {},
    {"DMR_ENV": "standin"},
    {"DMR_ENV": "testnet"},
    {"DMR_ENV": "mainnet_shadow"},
    {"DMR_ENV": "mainnet_live", "DMR_ALLOW_LIVE": "1"},
])
@pytest.mark.parametrize("value", [None, "relative/dir", "../x", "/abs/bridge", ""])
def test_bridge_dir_is_ignored_outside_engine_mode(env, value):
    """不是引擎模式时这个变量给什么都不报错，bridge_dir 恒为 None。"""
    full = dict(env) if value is None else {**env, "DMR_BRIDGE_DIR": value}
    st = load(full)
    assert st.bridge_dir is None and st.engine_mode is False


def test_bridge_dir_does_not_disturb_existing_fields():
    plain, engine = load(), load({"DMR_ENV": "engine", "DMR_BRIDGE_DIR": "/abs/bridge"})
    for name in ("var_dir", "db_path", "backup_dir", "kernel_host", "kernel_port", "instance_id", "list_url",
                 "standin_url", "standin_token_path", "alert_urls", "log_level"):
        assert getattr(plain, name) == getattr(engine, name), name
    assert s.Settings.__dataclass_fields__["bridge_dir"].default is None  # 带缺省值：现有构造 Settings 的代码不受影响
    assert list(s.Settings.__dataclass_fields__)[-2:] == ["alert_urls", "bridge_dir"]


# ---------------------------------------------------------------- P4 §4.2：引擎模式拒绝故障注入


def test_crashpoint_is_refused_in_engine_mode_and_the_live_refusal_keeps_its_text():
    with pytest.raises(s.SettingsError) as engine_refusal:
        load({"DMR_ENV": "engine", "DMR_CRASHPOINT": "open_sent"})
    assert str(engine_refusal.value) == "故障注入（崩溃点）在引擎模式下不可用"
    with pytest.raises(s.SettingsError) as live_refusal:
        load({"DMR_ENV": "mainnet_live", "DMR_ALLOW_LIVE": "1", "DMR_CRASHPOINT": "open_sent"})
    assert str(live_refusal.value) == "故障注入（崩溃点）在实盘环境下不可用"
    engine = load({"DMR_ENV": "engine", "DMR_CRASHPOINT": ""})          # 空值等于没给
    assert engine.crashpoint is None and engine.environment is Environment.ENGINE
    assert load({"DMR_ENV": "standin", "DMR_CRASHPOINT": "open_sent"}).crashpoint == "open_sent"


# ---------------------------------------------------------------- X1 §3.1：应急平仓通道开关（X1k 追加）

RESCUE_BAD = "DMR_ENGINE_RESCUE_UNIT 只能是 manual 或一个名字里带 rescue 的 .service 单元名"
RESCUE_BRIDGE = "通道单元只认引擎缺省的桥接目录；桥接目录另设时请把 DMR_ENGINE_RESCUE_UNIT 设成 manual"


def test_rescue_switch_unset_or_empty_is_none():
    assert load({"DMR_ENV": "engine"}).engine_rescue_unit is None
    assert load({"DMR_ENV": "engine", "DMR_ENGINE_RESCUE_UNIT": "  "}).engine_rescue_unit is None
    assert s.Settings.__dataclass_fields__["engine_rescue_unit"].default is None


def test_rescue_switch_manual_and_a_good_unit_name():
    assert load({"DMR_ENV": "engine", "DMR_ENGINE_RESCUE_UNIT": "manual"}).engine_rescue_unit == "manual"
    unit = load({"DMR_ENV": "engine", "DMR_ENGINE_RESCUE_UNIT": " dmr-engine-rescue.service "})
    assert unit.engine_rescue_unit == "dmr-engine-rescue.service"
    assert unit.bridge_dir == Path("/srv/data/bit_multi")


@pytest.mark.parametrize("value", ["dmr-engine.service", "dmr-engine-rescue", "rescue.service", "MANUAL",
                                   "dmr-engine-rescue.service --now", "../dmr-rescue.service", "a b rescue.service",
                                   "dmr-engine-rescue.service\nx"])
def test_rescue_switch_other_spellings_are_refused(value):
    with pytest.raises(s.SettingsError) as refused:
        load({"DMR_ENV": "engine", "DMR_ENGINE_RESCUE_UNIT": value})
    assert str(refused.value) == RESCUE_BAD


def test_rescue_unit_name_needs_the_default_bridge_dir_but_manual_does_not():
    with pytest.raises(s.SettingsError) as refused:
        load({"DMR_ENV": "engine", "DMR_ENGINE_RESCUE_UNIT": "dmr-engine-rescue.service",
              "DMR_BRIDGE_DIR": "/other/bridge"})
    assert str(refused.value) == RESCUE_BRIDGE
    same = load({"DMR_ENV": "engine", "DMR_ENGINE_RESCUE_UNIT": "dmr-engine-rescue.service",
                 "DMR_BRIDGE_DIR": "/srv/data/bit_multi/"})
    assert same.engine_rescue_unit == "dmr-engine-rescue.service"
    manual = load({"DMR_ENV": "engine", "DMR_ENGINE_RESCUE_UNIT": "manual", "DMR_BRIDGE_DIR": "/other/bridge"})
    assert (manual.engine_rescue_unit, manual.bridge_dir) == ("manual", Path("/other/bridge"))


@pytest.mark.parametrize("env", ["standin", "testnet", "mainnet_shadow"])
def test_rescue_switch_is_not_read_outside_engine_mode(env):
    for value in ("dmr-engine.service", "garbage", "manual"):
        assert load({"DMR_ENV": env, "DMR_ENGINE_RESCUE_UNIT": value}).engine_rescue_unit is None
    assert load({"DMR_ENV": "mainnet_live", "DMR_ALLOW_LIVE": "1",
                 "DMR_ENGINE_RESCUE_UNIT": "garbage"}).engine_rescue_unit is None


def test_rescue_unit_pattern_is_shared_from_the_settings_module():
    assert s.RESCUE_UNIT_RE.pattern == r"^[A-Za-z0-9][A-Za-z0-9@_.-]{0,60}rescue[A-Za-z0-9@_.-]{0,20}\.service$"

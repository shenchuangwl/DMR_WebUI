"""第二阶段 S2-T-70（约定 §2.7、K-1）：九个新配置项的定义、``symbol_amounts`` 类的校验、跨项规则、引擎模式的说明。

- ``symbol_amounts``：类型、合约代码写法（I-M1：要以 USDT 结尾、前半段是字母数字）、重复、6 到上限、最多 200 项；
  ``{"LTC": 20}``、``{"LTCUSDC": 20}``、``{"LTC-USDT": 20}`` 在 ``PUT /config`` 答 422，``{"币安人生USDT": 20}`` 接受。
- 跨项规则两种文字；三个期望值可空与范围；五个告警阈值的范围。
- 缺省模式看不到这些键；引擎 ``describe()`` 有 ``kind``，单币种表的 min 是 6、max 是单笔金额上限的现值。
测试不联网；``PUT /config`` 用引擎模式的真装配（假账本、假适配层、注入时钟）。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from dmr_kernel.core import configdefs as cd
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.config import ConfigStore
from dmr_kernel.core.events import EventBus
from dmr_kernel.core.scheduler import build_kernel
from dmr_kernel.core.types import Environment
from dmr_kernel.settings import load_settings
from tests.support.fake_adapter import FakeAdapter
from tests.support.ledger import temp_ledger
from tests.unit.bridge.bridge_kit import T0, make_engine
from tests.unit.listsync.listsync_world import make_instrument

D = Decimal
S2_KEYS = ["trade_notional_by_symbol", "engine_expected_leverage_max", "engine_expected_margin_mode",
           "engine_expected_multi_assets", "engine_alert_list_empty_min", "engine_alert_rules_stale_h",
           "engine_alert_cycle_overdue_min", "engine_alert_consecutive_cycles", "engine_alert_backfill_cycles"]
NOW = T0 + 60_000


def amounts(value):
    return cd.validate_engine_value("trade_notional_by_symbol", value)


def refused(key: str, value) -> str:
    with pytest.raises(cd.ConfigError) as caught:
        cd.validate_engine_value(key, value)
    return str(caught.value)


# ====================================================================== 定义表


def test_the_nine_definitions_follow_the_table():
    d = cd.DEFINITIONS
    assert list(d)[-9:] == S2_KEYS
    for key in S2_KEYS:
        defn = d[key]
        assert defn.engine_only is True and defn.engine_used is True and defn.apply == "immediate", key
    table = d["trade_notional_by_symbol"]
    assert (table.group, table.label, table.kind, table.default, table.min, table.max) == (
        "引擎", "单币种单笔金额", "symbol_amounts", {}, D("1"), D("10000"))
    assert table.editable_by == ("developer", "investor") and table.nullable is False
    assert table.engine_min == cd.ENGINE_NOTIONAL_MIN == D("6") and table.engine_apply == "engine_next_open"
    assert "不会自动提高金额" in table.note
    for key, kind in (("engine_expected_leverage_max", "int"), ("engine_expected_margin_mode", "choice"),
                      ("engine_expected_multi_assets", "bool")):
        defn = d[key]
        assert (defn.kind, defn.default, defn.nullable, defn.editable_by, defn.engine_apply) == (
            kind, None, True, ("developer",), "engine_next_cycle"), key
        assert "系统从不修改" in defn.note, key
    assert (d["engine_expected_leverage_max"].min, d["engine_expected_leverage_max"].max) == (1, 125)
    assert d["engine_expected_margin_mode"].choices == ("cross", "isolated")
    thresholds = {"engine_alert_list_empty_min": (180, 30, 1440), "engine_alert_rules_stale_h": (3, 1, 48),
                  "engine_alert_cycle_overdue_min": (2, 1, 60), "engine_alert_consecutive_cycles": (2, 1, 10),
                  "engine_alert_backfill_cycles": (4, 1, 48)}
    for key, (default, low, high) in thresholds.items():
        defn = d[key]
        assert (defn.group, defn.kind, defn.default, defn.min, defn.max) == ("告警", "int", default, low, high), key
        assert defn.engine_apply == "engine_alert" and defn.note == "只影响告警，不影响交易", key
        assert defn.editable_by == ("developer",) and defn.nullable is False, key
    assert cd.ENGINE_APPLY_MODES["engine_alert"] == "立即生效（只影响告警，不影响交易）"
    assert cd.SYMBOL_AMOUNTS_MAX_ENTRIES == 200
    assert cd.ENGINE_NOTES["max_symbols"].startswith("按本程序自己记录的持仓币计")


# ====================================================================== symbol_amounts


def test_symbol_amounts_accepts_a_mapping_and_returns_a_sorted_dict_of_decimals():
    out = amounts({"ZKUSDT": "12.5", "ltcusdt": 20, " EULUSDT ": D("6")})
    assert out == {"EULUSDT": D("6"), "LTCUSDT": D("20"), "ZKUSDT": D("12.5")}
    assert list(out) == ["EULUSDT", "LTCUSDT", "ZKUSDT"] and all(type(v) is D for v in out.values())
    assert amounts({}) == {}
    assert amounts({"币安人生USDT": 20}) == {"币安人生USDT": D("20")}


@pytest.mark.parametrize("value", ["LTCUSDT=20", ["LTCUSDT", 20], 20, True])
def test_symbol_amounts_needs_an_object(value):
    assert refused("trade_notional_by_symbol", value) == "单币种单笔金额 需要 {合约代码: 金额} 的对象"


@pytest.mark.parametrize("code", ["LTC", "LTCUSDC", "USDT"])
def test_codes_that_the_engine_would_not_accept_are_refused(code):
    assert refused("trade_notional_by_symbol", {code: 20}) == f"{code} 不是交易所合约代码（要以 USDT 结尾，例如 LTCUSDT）"


@pytest.mark.parametrize("code", ["LTC-USDT", "LTC/USDT", "X", ""])
def test_codes_with_a_bad_format_are_refused_like_the_symbols_kind(code):
    assert refused("trade_notional_by_symbol", {code: 20}).startswith("合约代码格式不对")


def test_duplicates_after_normalising_are_refused():
    assert refused("trade_notional_by_symbol", {"LTCUSDT": 20, "ltcusdt ": 21}) == "合约代码重复：LTCUSDT"


def test_amounts_between_six_and_the_definition_maximum_and_never_raised():
    assert amounts({"LTCUSDT": 6}) == {"LTCUSDT": D("6")}
    assert amounts({"LTCUSDT": 10000}) == {"LTCUSDT": D("10000")}
    assert refused("trade_notional_by_symbol", {"LTCUSDT": "5.99"}) == "LTCUSDT 的金额不能小于 6USDT"
    assert refused("trade_notional_by_symbol", {"LTCUSDT": 0}) == "LTCUSDT 的金额不能小于 1USDT"
    assert refused("trade_notional_by_symbol", {"LTCUSDT": "10000.01"}) == "LTCUSDT 的金额不能大于 10000USDT"
    assert refused("trade_notional_by_symbol", {"LTCUSDT": "abc"}).startswith("LTCUSDT 的金额无法解析为数值")
    assert refused("trade_notional_by_symbol", {"LTCUSDT": True}).startswith("LTCUSDT 的金额")
    assert refused("trade_notional_by_symbol", {"LTCUSDT": "NaN"}).startswith("LTCUSDT 的金额")


def test_at_most_two_hundred_entries():
    table = {f"C{i:03d}USDT": 10 for i in range(200)}
    assert len(amounts(table)) == 200
    table["C200USDT"] = 10
    assert refused("trade_notional_by_symbol", table) == "单币种单笔金额 最多 200 项"


def test_the_table_cannot_be_null_but_can_be_empty():
    assert refused("trade_notional_by_symbol", None) == "单币种单笔金额 不能为空"
    assert amounts({}) == {}


# ====================================================================== 跨项规则


def test_a_table_entry_above_the_limit_has_two_texts_and_names_the_largest_one():
    values = {**cd.initial_values(Environment.ENGINE), "trade_notional_max_usdt": D("30"),
              "trade_notional_by_symbol": {"AUSDT": D("40"), "BUSDT": D("50"), "CUSDT": D("20")}}
    assert cd.engine_problems(values, changed="trade_notional_by_symbol") == [
        "单币种金额 BUSDT 的 50 USDT 超过了单笔金额上限（30 USDT）"]
    assert cd.engine_problems(values, changed="trade_notional_max_usdt") == [
        "单笔金额上限不能小于单币种金额里最大的一项（BUSDT 是 50 USDT），请先调低这一项"]
    values["trade_notional_by_symbol"] = {"AUSDT": D("30")}
    assert cd.engine_problems(values) == []
    values["trade_notional_by_symbol"] = {}
    assert cd.engine_problems(values) == []


# ====================================================================== 期望值、告警阈值


def test_the_expected_values_are_nullable_and_checked_when_set():
    for key in ("engine_expected_leverage_max", "engine_expected_margin_mode", "engine_expected_multi_assets"):
        assert cd.validate_engine_value(key, None) is None
    assert cd.validate_engine_value("engine_expected_leverage_max", 1) == 1
    assert cd.validate_engine_value("engine_expected_leverage_max", "125") == 125
    assert refused("engine_expected_leverage_max", 0) == "期望的交易所杠杆上限 不能小于 1倍"
    assert refused("engine_expected_leverage_max", 126) == "期望的交易所杠杆上限 不能大于 125倍"
    assert refused("engine_expected_leverage_max", 2.5) == "期望的交易所杠杆上限 需要整数"
    assert cd.validate_engine_value("engine_expected_margin_mode", "isolated") == "isolated"
    assert refused("engine_expected_margin_mode", "both") == "期望的保证金模式 只能取 cross, isolated"
    assert cd.validate_engine_value("engine_expected_multi_assets", False) is False
    assert cd.validate_engine_value("engine_expected_multi_assets", "true") is True
    assert refused("engine_expected_multi_assets", "maybe") == "期望的联合保证金 需要是或否"


@pytest.mark.parametrize("key, low, high", [("engine_alert_list_empty_min", 30, 1440),
                                            ("engine_alert_rules_stale_h", 1, 48),
                                            ("engine_alert_cycle_overdue_min", 1, 60),
                                            ("engine_alert_consecutive_cycles", 1, 10),
                                            ("engine_alert_backfill_cycles", 1, 48)])
def test_alert_thresholds_have_their_ranges_and_cannot_be_null(key, low, high):
    assert cd.validate_engine_value(key, low) == low and cd.validate_engine_value(key, high) == high
    assert "不能小于" in refused(key, low - 1) and "不能大于" in refused(key, high + 1)
    assert refused(key, None).endswith("不能为空")


# ====================================================================== 缺省模式看不到；引擎 describe


def test_default_mode_does_not_see_the_nine_keys():
    for env in (Environment.STANDIN, Environment.TESTNET, Environment.MAINNET_SHADOW, Environment.MAINNET_LIVE):
        assert not set(cd.initial_values(env)) & set(S2_KEYS), env
    engine = cd.initial_values(Environment.ENGINE)
    assert engine["trade_notional_by_symbol"] == {} and engine["engine_alert_list_empty_min"] == 180
    first, second = cd.initial_values(Environment.ENGINE), cd.initial_values(Environment.ENGINE)
    assert first["trade_notional_by_symbol"] is not second["trade_notional_by_symbol"]       # 字典每次给副本


async def test_default_mode_store_hides_the_keys_and_engine_describe_has_kind(tmp_path):
    clock = ManualClock(NOW)
    with temp_ledger(tmp_path / "standin") as ledger:
        store = ConfigStore(ledger, EventBus(), clock, Environment.STANDIN, deploy_switch=False)
        await store.load()
        for key in S2_KEYS:
            with pytest.raises(KeyError):
                store.get(key)
            with pytest.raises(cd.ConfigError, match="未知的配置项"):
                await store.set(key, cd.DEFINITIONS[key].default or 10, operator="alice")
        assert not set(S2_KEYS) & {item["key"] for item in store.describe()}
        assert all("kind" not in item for item in store.describe())                 # 缺省模式每项仍是 14 个键
    with temp_ledger(tmp_path / "engine") as ledger:
        store = ConfigStore(ledger, EventBus(), clock, Environment.ENGINE, deploy_switch=False)
        await store.load()
        items = {item["key"]: item for item in store.describe()}
        assert all(list(item)[-1] == "kind" and len(item) == 20 for item in items.values())
        assert items["trade_notional_by_symbol"]["kind"] == "symbol_amounts"
        assert items["engine_expected_margin_mode"]["kind"] == "choice"
        assert (items["trade_notional_by_symbol"]["min"], items["trade_notional_by_symbol"]["max"]) == (D("6"), D("100"))
        await store.set("trade_notional_max_usdt", D("40"), operator="dev1")
        table = {item["key"]: item for item in store.describe()}["trade_notional_by_symbol"]
        assert (table["min"], table["max"]) == (D("6"), D("40"))                    # max 跟着单笔金额上限的现值
        change = await store.set("trade_notional_by_symbol", {"LTCUSDT": "20"}, operator="dev1")
        assert change.new == {"LTCUSDT": D("20")} and change.old == {}
        got = store.get("trade_notional_by_symbol")
        got["XUSDT"] = D("9")
        assert store.get("trade_notional_by_symbol") == {"LTCUSDT": D("20")}       # 取到的是副本
        with pytest.raises(cd.ConfigError, match="超过了单笔金额上限"):
            await store.set("trade_notional_by_symbol", {"LTCUSDT": "41"}, operator="dev1")
        with pytest.raises(cd.ConfigError, match="单笔金额上限不能小于单币种金额里最大的一项"):
            await store.set("trade_notional_max_usdt", D("19"), operator="dev1")


# ====================================================================== PUT /config（引擎模式的真装配）


@asynccontextmanager
async def engine_app(tmp_path: Path):
    clock = ManualClock(NOW)
    engine = make_engine(tmp_path / "bridge", heartbeat_ms=NOW)
    adapter = FakeAdapter()
    adapter.set_read("load_instruments", [make_instrument("EULUSDT")])
    settings = load_settings({"DMR_ENV": "engine", "DMR_VAR_DIR": str(tmp_path / "var"),
                              "DMR_BACKUP_DIR": str(tmp_path / "backup"), "DMR_BRIDGE_DIR": str(tmp_path / "bridge")},
                             webui_root=tmp_path / "webui")
    kernel = build_kernel(settings, clock=clock, adapter=adapter)
    try:
        await kernel.start(serve_http=False, run_jobs=False)
        headers = {"Authorization": f"Bearer {kernel.app.state.ctx.local_token}"}
        async with kernel.app.router.lifespan_context(kernel.app):
            transport = httpx.ASGITransport(app=kernel.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://kernel.test/api/v1",
                                         headers=headers) as client:
                yield kernel, client
    finally:
        await kernel.stop()
        engine.close()


@pytest.mark.parametrize("table, status, message", [
    ({"LTC": 20}, 422, "LTC 不是交易所合约代码（要以 USDT 结尾，例如 LTCUSDT）"),
    ({"LTCUSDC": 20}, 422, "LTCUSDC 不是交易所合约代码（要以 USDT 结尾，例如 LTCUSDT）"),
    ({"LTC-USDT": 20}, 422, None),
    ({"币安人生USDT": 20}, 200, None),
])
async def test_put_config_refuses_codes_the_engine_would_not_accept(tmp_path, table, status, message):
    async with engine_app(tmp_path) as (kernel, client):
        response = await client.put("/config/trade_notional_by_symbol", json={"op_id": "s2-70", "value": table})
        assert response.status_code == status, response.text
        if status == 422:
            assert response.json()["code"] == "invalid"
            if message is not None:
                assert response.json()["message"] == message
            assert kernel.config.get("trade_notional_by_symbol") == {}
        else:
            assert response.json()["new"] == {"币安人生USDT": "20"}
            assert kernel.config.get("trade_notional_by_symbol") == {"币安人生USDT": D("20")}

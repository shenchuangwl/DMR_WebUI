"""第二阶段 S2-T-72（约定 §2.1、K-2）：settings.json 的 17 个键与四个新键的写法、第二道防线、改表重写，以及合约代码规则的钉子。

- 17 个键、顺序固定；单币种表在文件里是对象（键排好序）、在 ``BridgeValues`` 里是二元组；三个期望值空就是 null。
- 不合格（类型、项数、代码、金额、期望值）→ 中文说明、闸强制 ``stopped``、用 ``last_good``（没有就用缺省）；读不到不当「未设」。
- 改单币种表触发重写、版本号加一；审计的 ``after`` == 文件内容去掉两个头键（单币种表同样是对象）。
- 钉子：一组代码样本上，``configdefs._engine_code_ok`` 与 ``bridge.to_engine_symbol(code) is not None`` 结论逐个相同。
"""
from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bridge_kit import make_bridge_dirs, read_json
from dmr_kernel import bridge
from dmr_kernel.bridge import writer as writer_module
from dmr_kernel.bridge.writer import BridgeValues, BridgeWriter, WatchlistSource, engine_values
from dmr_kernel.core import configdefs
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.events import ConfigChanged, EventBus
from dmr_kernel.core.modelstate import ModelStateSnapshot
from dmr_kernel.core.types import Gate
from dmr_kernel.ledger import repo_audit
from tests.support.ledger import temp_ledger
from tests.unit.listsync.listsync_world import FakeNotifier

D = Decimal
NOW = 1_796_241_600_000
BOOT_ID = "k" + "fe" * 16
RUNNING = ModelStateSnapshot(gate=Gate.RUNNING)
SETTINGS_KEYS = ["written_ms", "settings_version", "gate", "model", "trade_notional_usdt", "capital_usdt",
                 "timeframe_short", "timeframe_long", "max_symbols", "leverage_cap", "live_confirm", "long_program",
                 "kernel_boot_id", "trade_notional_by_symbol", "expected_leverage_max", "expected_margin_mode",
                 "expected_multi_assets"]


def config(**changes: Any) -> dict[str, Any]:
    base = {"trade_notional_usdt": D("10"), "timeframe_short": "30m", "timeframe_long": "2h", "max_symbols": 30,
            "engine_capital_usdt": None, "engine_leverage_cap": D("10"), "trade_notional_max_usdt": D("100"),
            "engine_live_confirm": False, "engine_long_program": False, "trade_notional_by_symbol": {},
            "engine_expected_leverage_max": None, "engine_expected_margin_mode": None,
            "engine_expected_multi_assets": None}
    base.update(changes)
    return base


def values_for(table: dict, last_good: BridgeValues | None = None) -> tuple[BridgeValues, list[str]]:
    return engine_values(snapshot=RUNNING, config_get=table.__getitem__, kernel_boot_id=BOOT_ID, last_good=last_good)


# ====================================================================== engine_values


def test_the_four_new_values_with_valid_configuration():
    values, problems = values_for(config(trade_notional_by_symbol={"ZKUSDT": D("12.5"), "LTCUSDT": D("20")},
                                         engine_expected_leverage_max=10, engine_expected_margin_mode="cross",
                                         engine_expected_multi_assets=False))
    assert problems == [] and values.gate == "running"
    assert values.trade_notional_by_symbol == (("LTCUSDT", 20.0), ("ZKUSDT", 12.5))      # 按代码排序的二元组
    assert all(type(amount) is float for _code, amount in values.trade_notional_by_symbol)
    assert (values.expected_leverage_max, values.expected_margin_mode, values.expected_multi_assets) == (
        10, "cross", False)
    hash(values)                                                                         # frozen：字段可哈希
    empty, problems = values_for(config(trade_notional_by_symbol=None))                 # 空当 {}
    assert problems == [] and empty.trade_notional_by_symbol == ()
    assert (empty.expected_leverage_max, empty.expected_margin_mode, empty.expected_multi_assets) == (None,) * 3


@pytest.mark.parametrize("table, problem", [
    ("LTCUSDT=20", "单币种金额的类型不对（str）"),
    ({f"C{i}USDT": 10 for i in range(201)}, "单币种金额超过 200 项"),
    ({"LTC": 10}, "单币种金额里 LTC 不合格（合约代码引擎不认，或金额不在 6 到 100 USDT 之间）"),
    ({"LTCUSDT": D("5.5")}, "单币种金额里 LTCUSDT 不合格（合约代码引擎不认，或金额不在 6 到 100 USDT 之间）"),
    ({"LTCUSDT": D("101")}, "单币种金额里 LTCUSDT 不合格（合约代码引擎不认，或金额不在 6 到 100 USDT 之间）"),
    ({"LTCUSDT": True}, "单币种金额里 LTCUSDT 不合格（合约代码引擎不认，或金额不在 6 到 100 USDT 之间）"),
    ({"AUSDT": D("NaN"), "B-USDT": 10, "CUSDT": 10},
     "单币种金额里 AUSDT、B-USDT 不合格（合约代码引擎不认，或金额不在 6 到 100 USDT 之间）"),
])
def test_a_bad_table_is_a_problem_stops_the_gate_and_falls_back(table, problem):
    good, _ = values_for(config(trade_notional_by_symbol={"EULUSDT": D("15")}))
    values, problems = values_for(config(trade_notional_by_symbol=table), last_good=good)
    assert problems == [problem] and values.gate == "stopped"
    assert values.trade_notional_by_symbol == (("EULUSDT", 15.0),)                         # 用 last_good 的
    values, problems = values_for(config(trade_notional_by_symbol=table))
    assert problems == [problem] and values.trade_notional_by_symbol == ()                 # 没有 last_good：空表


def test_more_than_ten_bad_codes_are_named_up_to_ten():
    table = {f"BAD{i:02d}": 10 for i in range(12)}
    _values, problems = values_for(config(trade_notional_by_symbol=table))
    named = problems[0].split("单币种金额里 ", 1)[1].split(" 不合格", 1)[0].split("、")
    assert len(named) == 10 and named[0] == "BAD00"


def test_the_table_is_checked_against_the_current_notional_limit():
    values, problems = values_for(config(trade_notional_max_usdt=D("30"), trade_notional_by_symbol={"LTCUSDT": 31}))
    assert problems == ["单币种金额里 LTCUSDT 不合格（合约代码引擎不认，或金额不在 6 到 30 USDT 之间）"]
    assert values.gate == "stopped"


@pytest.mark.parametrize("key, value, problem", [
    ("engine_expected_leverage_max", 0, "期望的交易所杠杆上限 0 不合格"),
    ("engine_expected_leverage_max", 126, "期望的交易所杠杆上限 126 不合格"),
    ("engine_expected_leverage_max", True, "期望的交易所杠杆上限 True 不合格"),
    ("engine_expected_leverage_max", "10", "期望的交易所杠杆上限 '10' 不合格"),
    ("engine_expected_margin_mode", "both", "期望的保证金模式 'both' 不合格"),
    ("engine_expected_multi_assets", "false", "期望的联合保证金 'false' 不合格"),
])
def test_bad_expected_values_are_problems_and_fall_back(key, value, problem):
    good, _ = values_for(config(engine_expected_leverage_max=20, engine_expected_margin_mode="isolated",
                                engine_expected_multi_assets=True))
    values, problems = values_for(config(**{key: value}), last_good=good)
    assert problems == [problem] and values.gate == "stopped"
    field = {"engine_expected_leverage_max": "expected_leverage_max",
             "engine_expected_margin_mode": "expected_margin_mode",
             "engine_expected_multi_assets": "expected_multi_assets"}[key]
    assert getattr(values, field) == getattr(good, field)


@pytest.mark.parametrize("key", ["trade_notional_by_symbol", "engine_expected_leverage_max",
                                 "engine_expected_margin_mode", "engine_expected_multi_assets"])
def test_an_unreadable_new_key_is_a_problem_not_an_unset_value(key):
    table = config(trade_notional_by_symbol={"LTCUSDT": D("20")})
    good, _ = values_for(table)
    del table[key]
    values, problems = values_for(table, last_good=good)
    assert problems == [f"读不到配置项 {key}（KeyError）"] and values.gate == "stopped"
    assert values.trade_notional_by_symbol == (("LTCUSDT", 20.0),)        # 读不到不退回全局金额，用上一次的合格值


# ====================================================================== 写文件


class StateBox:
    def __init__(self) -> None:
        self.snapshot = RUNNING

    def current(self) -> ModelStateSnapshot:
        return self.snapshot


class RulesBox:
    refreshed_ms = 123

    def all(self) -> list:
        return []


class World:
    def __init__(self, tmp_path: Path, ledger) -> None:
        self.clock = ManualClock(NOW)
        self.ledger = ledger
        self.bus = EventBus()
        self.notifier = FakeNotifier()
        self.config = config()
        self.layout = bridge.bridge_layout(make_bridge_dirs(tmp_path / "bridge"))
        self.rules = RulesBox()
        self.lists = WatchlistSource(list_view=lambda: None, rules=self.rules, clock=self.clock)
        self.writer = BridgeWriter(layout=self.layout, clock=self.clock, bus=self.bus, ledger=ledger,
                                   notifier=self.notifier, modelstate=StateBox(), config_get=self.config.__getitem__,
                                   watchlist=self.lists, kernel_boot_id=BOOT_ID)

    def settings(self) -> dict:
        return read_json(self.layout.settings)


@pytest.fixture
def world(tmp_path):
    with temp_ledger(tmp_path, ManualClock(NOW)) as ledger:
        yield World(tmp_path, ledger)


async def test_the_file_has_seventeen_keys_and_the_table_is_an_object(world):
    world.config["trade_notional_by_symbol"] = {"ZKUSDT": D("12.5"), "LTCUSDT": D("20")}
    world.config["engine_expected_margin_mode"] = "isolated"
    await world.writer.start()
    raw = world.settings()
    assert list(raw) == SETTINGS_KEYS and len(raw) == 17
    assert list(writer_module._SETTINGS_KEYS) == SETTINGS_KEYS
    assert raw["trade_notional_by_symbol"] == {"LTCUSDT": 20.0, "ZKUSDT": 12.5}
    assert list(raw["trade_notional_by_symbol"]) == ["LTCUSDT", "ZKUSDT"]                 # 按键排序
    assert (raw["expected_leverage_max"], raw["expected_margin_mode"], raw["expected_multi_assets"]) == (
        None, "isolated", None)
    text = world.layout.settings.read_text(encoding="utf-8")
    assert '"trade_notional_by_symbol": {"LTCUSDT": 20.0, "ZKUSDT": 12.5}' in text
    assert '"expected_leverage_max": null' in text
    assert world.writer.last_values.trade_notional_by_symbol == (("LTCUSDT", 20.0), ("ZKUSDT", 12.5))
    assert writer_module._document_values(world.writer.last_values) == {k: raw[k] for k in SETTINGS_KEYS[2:]}
    await world.writer.stop()


async def test_a_bad_table_in_the_file_keeps_the_last_good_one_and_stops_the_gate(world):
    world.config["trade_notional_by_symbol"] = {"LTCUSDT": D("20")}
    await world.writer.start()
    assert world.writer.status["settings_ok"] is True and world.settings()["gate"] == "running"
    world.config["trade_notional_by_symbol"] = {"LTCUSDT": D("500")}
    world.clock.advance(1000)
    await world.writer.write_now()
    raw = world.settings()
    assert raw["gate"] == "stopped" and raw["trade_notional_by_symbol"] == {"LTCUSDT": 20.0}
    assert world.writer.status["settings_ok"] is False
    assert "单币种金额里 LTCUSDT 不合格" in world.writer.status["settings_problem"]
    assert [a["kind"] for a in world.notifier.alerts] == ["bridge_settings_invalid"]
    await world.writer.stop()


async def test_changing_the_table_rewrites_the_file_and_bumps_the_version(world):
    await world.bus.start()
    await world.writer.start()
    first = world.settings()
    assert first["settings_version"] == 1 and first["trade_notional_by_symbol"] == {}
    world.config["trade_notional_by_symbol"] = {"EULUSDT": D("11")}
    world.clock.advance(1000)
    world.bus.publish(ConfigChanged(key="trade_notional_by_symbol", at_ms=world.clock.now_ms()))
    await world.bus.drain()
    for _ in range(200):
        if world.settings()["settings_version"] == 2:
            break
        await asyncio.sleep(0.01)
    second = world.settings()
    assert second["settings_version"] == 2 and second["trade_notional_by_symbol"] == {"EULUSDT": 11.0}
    for key in ("engine_expected_leverage_max", "engine_expected_margin_mode", "engine_expected_multi_assets"):
        assert key in writer_module.CONFIG_KEYS
    audits = list(reversed(await world.ledger.read(repo_audit.recent, action="bridge.settings")))
    assert [a.target for a in audits] == ["settings_version=1", "settings_version=2"]
    assert audits[1].after == {k: second[k] for k in SETTINGS_KEYS[2:]}                  # 审计里同样是对象
    assert audits[1].before["trade_notional_by_symbol"] == {}
    json.dumps(audits[1].after)
    await world.writer.stop()
    await world.bus.stop()


def test_watchlist_source_exposes_the_rules_it_was_given(world):
    assert world.lists.rules is world.rules and world.lists.rules.refreshed_ms == 123


# ====================================================================== 钉子：两处合约代码规则一致


@pytest.mark.parametrize("code", ["LTCUSDT", "LTC", "LTCUSDC", "LTC-USDT", "USDT", "币安人生USDT", "ltcusdt",
                                  "LTC USDT", " LTCUSDT", "LTCUSDT ", "1000PEPEUSDT", "BTC/USDT", "", "USDTUSDT"])
def test_the_core_rule_and_the_bridge_rule_agree_on_every_sample(code):
    assert configdefs._engine_code_ok(code) is (bridge.to_engine_symbol(code) is not None)


def test_the_core_rule_rejects_non_strings_like_the_bridge_rule():
    for value in (None, 5, b"LTCUSDT", ["LTCUSDT"]):
        assert configdefs._engine_code_ok(value) is False and bridge.to_engine_symbol(value) is None

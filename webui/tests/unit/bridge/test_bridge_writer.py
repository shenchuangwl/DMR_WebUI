"""bridge.writer：写给引擎的设置（13 个键）、名单是否有效的十条规则和「作废是粘的」、写入器的时机和语义、原子写。

名单用真的 ``ListSync``（假 HTTP、临时账本），桥接目录在 ``tmp_path`` 里。最后一组把写出的两个文件按引擎读取器的
规则再判一遍（规则抄自引擎的 ``control_reader.py:251-351``，测试不导入引擎的任何模块）。
环境变量 ``DMR_BRIDGE_DUMP_DIR`` 有值时，名字里带 ``dump`` 的那一条用例把写出的两个文件另存一份到那个目录下
（保持 ``control/`` 这一层），供主控用引擎自己的读取器做交叉核对；别的用例不另存。
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
import math
import os
import re
import shutil
import threading
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bridge_kit import make_bridge_dirs, read_json, write_json
from dmr_kernel import bridge
from dmr_kernel.bridge import writer as writer_module
from dmr_kernel.bridge.writer import (
    NOTIONAL_MAX,
    NOTIONAL_MIN,
    SAFE_DEFAULTS,
    TRANSIENT_REASON_PREFIXES,
    BridgeValues,
    BridgeWriter,
    WatchlistSource,
    atomic_write_json,
    engine_values,
    is_transient_reason,
    next_voided,
    watchlist_content,
)
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.events import ConfigChanged, EventBus
from dmr_kernel.core.modelstate import ModelStateService, ModelStateSnapshot
from dmr_kernel.core.types import AlertLevel, Gate, Model, OpLock, PositionSide, Suppression
from dmr_kernel.exchange.rules import InstrumentRules
from dmr_kernel.ledger import repo_audit
from dmr_kernel.listsync import ListFetchError, ListMember, ListSync, ListView
from dmr_kernel.listsync import sync as listsync_sync
from tests.support.ledger import temp_ledger
from tests.unit.listsync.listsync_world import (
    SAMPLE_NOW_MS,
    SAMPLE_SYMBOLS,
    URL,
    FakeHttp,
    FakeNotifier,
    iso_ms,
    make_instrument,
    member,
    payload,
    variant,
)

BOOT_ID = "k" + "0123456789abcdef" * 2
SETTINGS_KEYS = ["written_ms", "settings_version", "gate", "model", "trade_notional_usdt", "capital_usdt",
                 "timeframe_short", "timeframe_long", "max_symbols", "leverage_cap", "live_confirm", "long_program",
                 "kernel_boot_id",
                 "trade_notional_by_symbol", "expected_leverage_max", "expected_margin_mode",   # 第二阶段 §2.1：追加 4 个
                 "expected_multi_assets"]
WATCHLIST_KEYS = ["written_ms", "valid", "reason", "business_date", "valid_until_ms", "members"]
MEMBER_KEYS = ["symbol", "first_selected_ms", "direction", "score"]
STATUS_KEYS = {"settings_written_ms", "settings_version", "settings_written", "settings_ok", "settings_problem",
               "watchlist_written_ms", "watchlist_written", "watchlist_valid", "watchlist_reason", "watchlist_members"}
TODAY = "2026-10-16"                                    # 样例名单的业务日期，也是 SAMPLE_NOW_MS 所在的 UTC 日期
UNTIL_MS = iso_ms("2026-10-16T22:30:00Z")               # 样例名单的 valid_until_utc
RUNNING = ModelStateSnapshot(gate=Gate.RUNNING)
STOPPED = ModelStateSnapshot()


def good_config() -> dict[str, Any]:
    return {"trade_notional_usdt": Decimal("20"), "timeframe_short": "30m", "timeframe_long": "2h", "max_symbols": 30,
            "list_poll_s": 60, "list_member_ttl_h": 0, "list_max_new_per_poll": 40, "list_invalid_alert_min": 30,
            "engine_capital_usdt": None, "engine_leverage_cap": Decimal("10"),
            "trade_notional_max_usdt": Decimal("100"), "engine_live_confirm": False, "engine_long_program": False,
            # 第二阶段（§4.4「夹具补键」）：四个新配置项的缺省值
            "trade_notional_by_symbol": {}, "engine_expected_leverage_max": None, "engine_expected_margin_mode": None,
            "engine_expected_multi_assets": None}


class StateBox:
    """只有 ``current()`` 的模型状态替身：测试直接换快照。"""

    def __init__(self, snapshot: ModelStateSnapshot = STOPPED) -> None:
        self.snapshot = snapshot

    def current(self) -> ModelStateSnapshot:
        return self.snapshot


class RulesBox:
    """``all()`` 的返回值可以切换的合约清单替身。"""

    def __init__(self, loaded: bool = True) -> None:
        self.loaded = loaded

    def all(self) -> list:
        return ["something"] if self.loaded else []


class World:
    def __init__(self, tmp_path: Path, ledger) -> None:
        self.clock = ManualClock(SAMPLE_NOW_MS)
        self.ledger = ledger
        self.bus = EventBus()
        self.notifier = FakeNotifier()
        self.config = good_config()
        self.config_calls: list[str] = []
        self.rules = InstrumentRules(self.clock)
        self.rules._by_symbol = {s: make_instrument(s) for s in SAMPLE_SYMBOLS}   # 直接塞清单，不经适配层
        self.layout = bridge.bridge_layout(make_bridge_dirs(tmp_path / "bridge"))
        self.state: Any = StateBox()
        self.http = FakeHttp((200, payload()))
        self.sync = ListSync(url=URL, ledger=ledger, bus=self.bus, clock=self.clock, config_get=self.config_get,
                             rules=self.rules, notifier=self.notifier, http=self.http)
        self.source = WatchlistSource(list_view=self.sync.current, rules=self.rules, clock=self.clock)
        self.writer = self.make_writer()

    def config_get(self, key: str) -> Any:
        self.config_calls.append(key)
        return self.config[key]

    def make_writer(self, kernel_boot_id: str = BOOT_ID, *, state: Any = None) -> BridgeWriter:
        return BridgeWriter(layout=self.layout, clock=self.clock, bus=self.bus, ledger=self.ledger,
                            notifier=self.notifier, modelstate=state or self.state, config_get=self.config_get,
                            watchlist=self.source, kernel_boot_id=kernel_boot_id)

    async def poll(self, response: Any) -> ListView:
        """让名单同步拉取一次，结果是 ``response``（(状态码, 正文) 或要抛的异常）。"""
        self.http.responses = [response]
        return await self.sync.poll()

    def settings(self) -> dict:
        return read_json(self.layout.settings)

    def watchlist(self) -> dict:
        return read_json(self.layout.watchlist)

    def kinds(self) -> list[str]:
        return self.notifier.kinds()

    def alerts(self, kind: str) -> list[dict]:
        return [a for a in self.notifier.alerts if a["kind"] == kind]

    async def audits(self) -> list:
        rows = await self.ledger.read(repo_audit.recent, action="bridge.settings")
        return list(reversed(rows))


@pytest.fixture
def world(tmp_path):
    with temp_ledger(tmp_path, ManualClock(SAMPLE_NOW_MS)) as ledger:
        yield World(tmp_path, ledger)


async def eventually(check, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        assert asyncio.get_running_loop().time() < deadline, "等待的条件一直没有成立"
        await asyncio.sleep(0.01)


def two_members() -> list[dict]:
    return [member("TIAUSDT", "LONG", 70.0, first="2026-10-16T02:00:00Z"),
            member("APRUSDT", "SHORT", 60.0, first="2026-10-16T01:15:00Z")]


# ====================================================================== engine_values（纯函数）


def values_for(snapshot=STOPPED, config=None, last_good=None, boot_id=BOOT_ID):
    table = good_config() if config is None else config
    return engine_values(snapshot=snapshot, config_get=table.__getitem__, kernel_boot_id=boot_id, last_good=last_good)


def test_constants():
    assert (NOTIONAL_MIN, NOTIONAL_MAX) == (Decimal("6"), Decimal("100"))
    assert SAFE_DEFAULTS == {"trade_notional_usdt": 10.0, "timeframe_short": "30m", "timeframe_long": "2h",
                             "max_symbols": 1, "leverage_cap": 1.0}
    assert TRANSIENT_REASON_PREFIXES == ("接口不可达", "HTTP ")
    assert [f for f in BridgeValues.__dataclass_fields__] == SETTINGS_KEYS[2:]


def test_engine_values_with_everything_valid():
    values, problems = values_for(RUNNING)
    assert problems == []
    assert values == BridgeValues(gate="running", model="m1", trade_notional_usdt=20.0, capital_usdt=None,
                                  timeframe_short="30m", timeframe_long="2h", max_symbols=30, leverage_cap=10.0,
                                  live_confirm=False, long_program=False, kernel_boot_id=BOOT_ID)
    assert type(values.trade_notional_usdt) is float and type(values.leverage_cap) is float
    assert type(values.max_symbols) is int and values.live_confirm is False and values.long_program is False
    assert not values.kernel_boot_id.startswith("stub-")
    assert values_for(ModelStateSnapshot(active_model=Model.M2, gate=Gate.RUNNING))[0].model == "m2"


def test_live_confirm_is_true_only_when_configuration_is_exactly_true():
    """P4 §2.5（原来的用例断言「配置为真也写假」，按约定改写）：配置恰好是 True 才写真，其余任何值写假。
    另外三项（长周期程序、投入资金、总杠杆上限）也不再是写死的值，按配置写出。"""
    config = {**good_config(), "engine_live_confirm": True, "live_confirm": False, "engine_long_program": True,
              "engine_capital_usdt": Decimal("500"), "engine_leverage_cap": Decimal("4")}
    asked: list[str] = []

    def config_get(key: str) -> Any:
        asked.append(key)
        return config[key]

    values, problems = engine_values(snapshot=RUNNING, config_get=config_get, kernel_boot_id=BOOT_ID)
    assert problems == [] and values.live_confirm is True and values.gate == "running"
    assert values.long_program is True and values.capital_usdt == 500.0 and values.leverage_cap == 4.0
    assert type(values.capital_usdt) is float and type(values.leverage_cap) is float
    assert set(asked) == {"trade_notional_usdt", "timeframe_short", "timeframe_long", "max_symbols",
                          "engine_capital_usdt", "engine_leverage_cap", "trade_notional_max_usdt",
                          "engine_live_confirm", "engine_long_program",                # 只认 engine_ 开头的那个键
                          "trade_notional_by_symbol", "engine_expected_leverage_max",  # 第二阶段 §4.4 枚举钉子
                          "engine_expected_margin_mode", "engine_expected_multi_assets"}

    # 配置是「否」：写假，没有说明
    values, problems = values_for(RUNNING, {**good_config(), "engine_live_confirm": False, "live_confirm": True})
    assert problems == [] and values.live_confirm is False and values.gate == "running"
    # 不是布尔的任何写法（含看起来像「是」的）：写假，记一条说明，闸随之强制已停止
    for other in (1, "true", "True", "yes", "on", 1.0, Decimal("1"), [True], {"value": True}, None, 0, ""):
        values, problems = values_for(RUNNING, {**good_config(), "engine_live_confirm": other})
        assert values.live_confirm is False, other
        assert len(problems) == 1 and "真实模式确认" in problems[0], other
        assert values.gate == "stopped", other
    # 读不到：写假，记说明，闸已停止；上一次写成的合格值是真也不沿用
    confirmed = values_for(RUNNING, {**good_config(), "engine_live_confirm": True})[0]
    assert confirmed.live_confirm is True
    missing = {key: value for key, value in good_config().items() if key != "engine_live_confirm"}
    values, problems = values_for(RUNNING, missing, last_good=confirmed)
    assert values.live_confirm is False and values.gate == "stopped"
    assert problems == ["读不到配置项 engine_live_confirm（KeyError）"]
    values, problems = values_for(RUNNING, {**good_config(), "engine_live_confirm": "true"}, last_good=confirmed)
    assert values.live_confirm is False and values.gate == "stopped" and len(problems) == 1


@pytest.mark.parametrize("snapshot, gate", [
    (RUNNING, "running"),
    (STOPPED, "stopped"),
    (ModelStateSnapshot(gate=Gate.RUNNING, suppressions=frozenset({Suppression.RECONCILE_MISMATCH})), "stopped"),
    (ModelStateSnapshot(gate=Gate.RUNNING, op_locks=frozenset({OpLock.SWITCH_PREVIEW})), "stopped"),
    (ModelStateSnapshot(gate=Gate.RUNNING, op_locks=frozenset({OpLock.SWITCHING})), "stopped"),
    (ModelStateSnapshot(gate=Gate.RUNNING, op_locks=frozenset({OpLock.BULK_CLOSING})), "stopped"),
    (ModelStateSnapshot(active_model=Model.M2, gate=Gate.RUNNING), "running"),
])
def test_gate_follows_can_open(snapshot, gate):
    values, problems = values_for(snapshot)
    assert problems == [] and values.gate == gate
    assert (gate == "running") == snapshot.can_open(snapshot.active_model)[0]


def test_empty_notional_is_ten_and_the_bounds_are_inclusive():
    assert values_for(RUNNING, {**good_config(), "trade_notional_usdt": None})[0].trade_notional_usdt == 10.0
    for ok in (Decimal("6"), Decimal("100"), 6, 100, 6.0, Decimal("12.5")):
        values, problems = values_for(RUNNING, {**good_config(), "trade_notional_usdt": ok})
        assert problems == [] and values.trade_notional_usdt == float(ok) and values.gate == "running"


@pytest.mark.parametrize("bad", [Decimal("5"), Decimal("150"), Decimal("5.99"), Decimal("100.01"), 0, -10,
                                 Decimal("NaN"), Decimal("Infinity"), float("nan"), float("inf"), "20", True, [20]])
def test_notional_out_of_range_or_of_the_wrong_type(bad):
    last_good = values_for(RUNNING, {**good_config(), "trade_notional_usdt": Decimal("33")})[0]
    values, problems = values_for(RUNNING, {**good_config(), "trade_notional_usdt": bad}, last_good=last_good)
    assert len(problems) == 1 and "单笔金额" in problems[0]
    assert values.gate == "stopped"                               # 有不合格项：闸一律已停止
    assert values.trade_notional_usdt == 33.0                     # 用上一次写成的合格值
    assert (values.timeframe_short, values.timeframe_long, values.max_symbols) == ("30m", "2h", 30)   # 其余照现值
    values, problems = values_for(RUNNING, {**good_config(), "trade_notional_usdt": bad})
    assert values.trade_notional_usdt == SAFE_DEFAULTS["trade_notional_usdt"] == 10.0 and problems


@pytest.mark.parametrize("short, long_", [("7m", "2h"), ("30m", "3h"), ("2h", "30m"), ("1h", "1h"), (None, "2h"),
                                          ("30m", None), (30, "2h"), ("8h", "1d")])
def test_timeframes_are_a_pair_and_fall_back_together(short, long_):
    last_good = values_for(RUNNING, {**good_config(), "timeframe_short": "15m", "timeframe_long": "1h"})[0]
    config = {**good_config(), "timeframe_short": short, "timeframe_long": long_}
    values, problems = values_for(RUNNING, config, last_good=last_good)
    assert problems and values.gate == "stopped"
    assert (values.timeframe_short, values.timeframe_long) == ("15m", "1h")       # 两个都取回退值
    values, _ = values_for(RUNNING, config)
    assert (values.timeframe_short, values.timeframe_long) == ("30m", "2h")       # 没有合格值可用：SAFE_DEFAULTS
    assert values.trade_notional_usdt == 20.0 and values.max_symbols == 30


def test_every_kernel_timeframe_pair_in_order_is_accepted():
    for short, long_ in (("1m", "3m"), ("15m", "1h"), ("30m", "2h"), ("2h", "4h")):
        values, problems = values_for(RUNNING, {**good_config(), "timeframe_short": short, "timeframe_long": long_})
        assert problems == [] and (values.timeframe_short, values.timeframe_long) == (short, long_)


@pytest.mark.parametrize("bad", [0, 36, -1, "30", 30.0, True, None])
def test_max_symbols_out_of_range(bad):
    last_good = values_for(RUNNING, {**good_config(), "max_symbols": 12})[0]
    values, problems = values_for(RUNNING, {**good_config(), "max_symbols": bad}, last_good=last_good)
    assert len(problems) == 1 and values.gate == "stopped" and values.max_symbols == 12
    assert values_for(RUNNING, {**good_config(), "max_symbols": bad})[0].max_symbols == 1
    for ok in (1, 35):
        assert values_for(RUNNING, {**good_config(), "max_symbols": ok}) == (
            replace(values_for(RUNNING)[0], max_symbols=ok), [])


def test_model_three_is_not_writable():
    m3 = ModelStateSnapshot(active_model=Model.M3, gate=Gate.RUNNING)
    values, problems = values_for(m3)
    assert len(problems) == 1 and "m3" in problems[0] and values.model == "m1" and values.gate == "stopped"
    last_good = values_for(ModelStateSnapshot(active_model=Model.M2, gate=Gate.RUNNING))[0]
    assert values_for(m3, last_good=last_good)[0].model == "m2"


def test_engine_values_never_raises():
    def broken(key: str) -> Any:
        raise RuntimeError(f"no {key}")

    values, problems = engine_values(snapshot=RUNNING, config_get=broken, kernel_boot_id=BOOT_ID)
    assert len(problems) == 13 and values.gate == "stopped"       # 第二阶段：四个新配置项读不到也各记一条
    assert (values.trade_notional_usdt, values.timeframe_short, values.timeframe_long, values.max_symbols) == (
        10.0, "30m", "2h", 1)
    several = {**good_config(), "trade_notional_usdt": Decimal("150"), "max_symbols": 99, "timeframe_short": "x"}
    values, problems = values_for(RUNNING, several)
    assert len(problems) == 3 and values.gate == "stopped"


# ====================================================================== settings.json


async def test_first_write_has_thirteen_keys_with_the_right_types(world):
    await world.writer.start()
    raw = world.settings()
    assert list(raw) == SETTINGS_KEYS                                             # 恰好 13 个键，顺序固定
    assert raw == {"written_ms": SAMPLE_NOW_MS, "settings_version": 1, "gate": "stopped", "model": "m1",
                   "trade_notional_usdt": 20.0, "capital_usdt": None, "timeframe_short": "30m",
                   "timeframe_long": "2h", "max_symbols": 30, "leverage_cap": 10.0, "live_confirm": False,
                   "long_program": False, "kernel_boot_id": BOOT_ID,
                   "trade_notional_by_symbol": {}, "expected_leverage_max": None, "expected_margin_mode": None,
                   "expected_multi_assets": None}
    text = world.layout.settings.read_text(encoding="utf-8")
    assert '"trade_notional_usdt": 20.0' in text and '"leverage_cap": 10.0' in text    # 数字，不是字符串
    assert '"live_confirm": false' in text and '"capital_usdt": null' in text
    assert type(raw["written_ms"]) is int and type(raw["settings_version"]) is int and type(raw["max_symbols"]) is int
    assert not raw["kernel_boot_id"].startswith("stub-")
    assert world.writer.last_values == BridgeValues(**{
        k: (tuple(sorted(raw[k].items())) if k == "trade_notional_by_symbol" else raw[k]) for k in SETTINGS_KEYS[2:]})
    status = world.writer.status
    assert set(status) == STATUS_KEYS
    assert status["settings_written_ms"] == SAMPLE_NOW_MS and status["settings_version"] == 1
    assert status["settings_written"] is True and status["settings_ok"] is True and status["settings_problem"] is None
    assert world.kinds() == []
    await world.writer.stop()


def test_status_before_the_first_write(world):
    status = world.writer.status
    assert set(status) == STATUS_KEYS
    assert status["settings_written"] is False and status["settings_ok"] is False and status["settings_problem"]
    assert status["settings_written_ms"] is None and status["settings_version"] is None
    assert status["watchlist_written"] is False and status["watchlist_written_ms"] is None
    assert (status["watchlist_valid"], status["watchlist_reason"], status["watchlist_members"]) == (None, None, None)
    assert world.writer.last_values is None
    status["settings_ok"] = True                                                  # 拿到的是副本
    assert world.writer.status["settings_ok"] is False


async def test_live_confirm_in_the_file_is_true_only_when_configuration_is_exactly_true(world):
    """P4 §2.5（原来的用例断言「文件里恒为假」，按约定改写）：文件里的 live_confirm 跟着配置项 engine_live_confirm，
    只有它恰好是 True 才写真；不带 engine_ 前缀的同名键不看。"""
    world.config.update({"live_confirm": True})                    # 不认识的键：不读它
    world.state.snapshot = RUNNING
    assert await world.writer.write_now() is True
    assert world.settings()["live_confirm"] is False and world.settings()["gate"] == "running"
    assert "engine_live_confirm" in world.config_calls and "live_confirm" not in world.config_calls

    world.config["engine_live_confirm"] = True
    assert await world.writer.write_now() is True
    assert world.settings()["live_confirm"] is True and world.settings()["gate"] == "running"
    assert '"live_confirm": true' in world.layout.settings.read_text(encoding="utf-8")
    assert world.writer.status["settings_ok"] is True and world.kinds() == []

    world.config["engine_live_confirm"] = "true"                   # 不是布尔：写假，闸已停止，告警
    assert await world.writer.write_now() is True
    assert world.settings()["live_confirm"] is False and world.settings()["gate"] == "stopped"
    assert world.writer.status["settings_ok"] is False and "真实模式确认" in world.writer.status["settings_problem"]
    assert world.kinds() == ["bridge_settings_invalid"]

    world.config["engine_live_confirm"] = False
    assert await world.writer.write_now() is True
    assert world.settings()["live_confirm"] is False and world.settings()["gate"] == "running"


async def test_gate_in_the_file_follows_the_real_model_state(world):
    """真的模型状态服务：闸、抑制原因、操作锁一变，文件随 ModelStateChanged 立刻重写。"""
    state = ModelStateService(world.ledger, world.bus, world.clock)
    await state.load()
    writer = world.make_writer(state=state)
    await world.bus.start()
    await writer.start()
    assert world.settings()["gate"] == "stopped"

    await state.set_gate(Gate.RUNNING, reason="测试")
    await eventually(lambda: world.settings()["gate"] == "running")
    await state.add_suppression(Suppression.RECONCILE_UNKNOWN, reason="测试")
    await eventually(lambda: world.settings()["gate"] == "stopped")
    await state.remove_suppression(Suppression.RECONCILE_UNKNOWN, reason="测试")
    await eventually(lambda: world.settings()["gate"] == "running")
    await state.acquire_op_lock(OpLock.SWITCH_PREVIEW, owner="op-1")
    await eventually(lambda: world.settings()["gate"] == "stopped")               # 切换预览中：文件里是 stopped
    await state.release_op_lock(OpLock.SWITCH_PREVIEW)
    await eventually(lambda: world.settings()["gate"] == "running")
    await state.acquire_op_lock(OpLock.BULK_CLOSING, owner="op-2")
    await eventually(lambda: world.settings()["gate"] == "stopped")
    assert world.settings()["settings_version"] == 7                              # 七次变化，七个版本
    await state.release_op_lock(OpLock.BULK_CLOSING)
    await state.set_gate(Gate.STOPPED, reason="测试")
    await world.bus.drain()
    await eventually(lambda: not writer._tasks)                                   # 事件触发的写入都做完了
    assert world.settings()["gate"] == "stopped"
    assert world.settings()["model"] == state.current().active_model.value == "m1"

    await writer.stop()                                                           # 停了以后不再跟着写
    version = world.settings()["settings_version"]
    await state.set_gate(Gate.RUNNING, reason="测试")
    await world.bus.drain()
    await asyncio.sleep(0.05)
    assert world.settings()["gate"] == "stopped" and world.settings()["settings_version"] == version
    await world.bus.stop()


async def test_config_and_list_events_trigger_a_rewrite(world):
    await world.bus.start()
    await world.writer.start()
    assert world.settings()["trade_notional_usdt"] == 20.0 and world.watchlist()["valid"] is False

    world.config["trade_notional_usdt"] = Decimal("30")
    world.bus.publish(ConfigChanged(key="trade_notional_usdt", at_ms=SAMPLE_NOW_MS))
    await eventually(lambda: world.settings()["trade_notional_usdt"] == 30.0)

    world.config["max_symbols"] = 5
    world.bus.publish(ConfigChanged(key="heartbeat_s", at_ms=SAMPLE_NOW_MS))      # 不相干的配置项：不写
    await world.bus.drain()
    await asyncio.sleep(0.05)
    assert world.settings()["max_symbols"] == 30
    for key in ("max_symbols", "timeframe_short", "timeframe_long"):
        assert key in writer_module.CONFIG_KEYS
    world.bus.publish(ConfigChanged(key="max_symbols", at_ms=SAMPLE_NOW_MS))
    await eventually(lambda: world.settings()["max_symbols"] == 5)

    await world.poll((200, payload(two_members())))                               # 名单同步拉取了一次 → 事件 → 重写
    await eventually(lambda: world.watchlist()["valid"] is True)
    assert [m["symbol"] for m in world.watchlist()["members"]] == ["APRUSDT", "TIAUSDT"]
    await world.writer.stop()
    await world.bus.stop()


# ---------------------------------------------------------------- 取值不合格（文件照写）


@pytest.mark.parametrize("case", ["notional_5", "notional_150", "model_3"])
async def test_invalid_values_are_written_as_stopped_with_the_last_good_value(world, case):
    world.state.snapshot = RUNNING
    assert await world.writer.write_now() is True                                 # 先写成一份合格的（单笔金额 20）
    good = world.settings()
    assert good["gate"] == "running" and good["trade_notional_usdt"] == 20.0 and good["settings_version"] == 1

    world.clock.advance(1000)
    world.config["max_symbols"] = 12                                              # 同时改一项合格的：照现值写
    if case == "notional_5":
        world.config["trade_notional_usdt"] = Decimal("5")
    elif case == "notional_150":
        world.config["trade_notional_usdt"] = Decimal("150")
    else:
        world.state.snapshot = ModelStateSnapshot(active_model=Model.M3, gate=Gate.RUNNING)
    assert await world.writer.write_now() is True                                 # 文件照写
    raw = world.settings()
    assert list(raw) == SETTINGS_KEYS and raw["written_ms"] == SAMPLE_NOW_MS + 1000
    assert raw["gate"] == "stopped"
    assert raw["trade_notional_usdt"] == 20.0 and raw["model"] == "m1"            # 不合格的项 = 上一次写成的合格值
    assert raw["max_symbols"] == 12 and raw["settings_version"] == 2
    status = world.writer.status
    assert status["settings_written"] is True and status["settings_ok"] is False
    assert isinstance(status["settings_problem"], str) and status["settings_problem"]
    alerts = world.alerts("bridge_settings_invalid")
    assert alerts and alerts[0]["level"] is AlertLevel.CRITICAL and alerts[0]["dedupe_key"] == "bridge_settings_invalid"
    assert "不合格" in alerts[0]["message"] and "6 到 100" in alerts[0]["message"]
    assert world.watchlist()["written_ms"] == SAMPLE_NOW_MS + 1000                # 名单文件照写
    assert world.writer.last_values.gate == "stopped"
    assert "bridge_write_recovered" not in world.kinds()

    world.clock.advance(1000)                                                     # 改回合格值：恢复，恢复告警一条
    world.config["trade_notional_usdt"] = Decimal("25")
    world.state.snapshot = RUNNING
    assert await world.writer.write_now() is True
    raw = world.settings()
    assert raw["gate"] == "running" and raw["trade_notional_usdt"] == 25.0 and raw["settings_version"] == 3
    assert world.writer.status["settings_ok"] is True and world.writer.status["settings_problem"] is None
    recovered = world.alerts("bridge_write_recovered")
    assert len(recovered) == 1 and recovered[0]["level"] is AlertLevel.INFO
    await world.writer.write_now()
    assert len(world.alerts("bridge_write_recovered")) == 1                       # 只在恢复的那一次发


async def test_safe_defaults_are_used_when_nothing_good_was_ever_written(world):
    world.state.snapshot = RUNNING
    world.config.update({"trade_notional_usdt": Decimal("150"), "timeframe_short": "2h", "timeframe_long": "30m",
                         "max_symbols": 99})
    assert await world.writer.write_now() is True
    raw = world.settings()
    assert raw["gate"] == "stopped" and raw["trade_notional_usdt"] == 10.0 and raw["max_symbols"] == 1
    assert (raw["timeframe_short"], raw["timeframe_long"]) == ("30m", "2h")
    assert world.writer.status["settings_ok"] is False and world.writer.status["settings_written"] is True
    assert engine_accepts_settings(raw)                                           # 引擎照样读得进去


async def test_stop_reaches_the_engine_even_while_a_value_is_invalid(world):
    """关闸永远能立刻送到引擎：取值不合格期间文件照写，written_ms 是新的。"""
    world.state.snapshot = RUNNING
    await world.writer.write_now()
    world.config["trade_notional_usdt"] = Decimal("150")
    for step in range(1, 4):
        world.clock.advance(10_000)
        await world.writer.tick()
        raw = world.settings()
        assert raw["gate"] == "stopped" and raw["written_ms"] == SAMPLE_NOW_MS + step * 10_000
        assert raw["settings_version"] == 2                                       # 值没再变：版本号不动


# ---------------------------------------------------------------- 版本号和审计


async def test_version_bumps_only_on_change_and_each_bump_is_audited(world):
    await world.writer.start()
    assert world.settings()["settings_version"] == 1
    for _ in range(3):                                                            # 内容没变也写：时间是新的，版本号不动
        world.clock.advance(10_000)
        await world.writer.tick()
    assert world.settings()["settings_version"] == 1
    assert world.settings()["written_ms"] == SAMPLE_NOW_MS + 30_000
    assert world.writer.status["settings_written_ms"] == SAMPLE_NOW_MS + 30_000

    world.state.snapshot = RUNNING
    await world.writer.write_now()
    world.config["timeframe_short"] = "15m"
    await world.writer.write_now()
    await world.writer.write_now()
    assert world.settings()["settings_version"] == 3 and world.writer.status["settings_version"] == 3

    audits = await world.audits()
    assert [a.target for a in audits] == ["settings_version=1", "settings_version=2", "settings_version=3"]
    assert all(a.action == "bridge.settings" and a.operator == "system" for a in audits)
    assert audits[0].before is None                                               # 这个进程的第一次写：没有上一版
    first = {k: world.settings()[k] for k in SETTINGS_KEYS[2:]}
    assert audits[2].after == first and "written_ms" not in audits[2].after
    assert audits[1].before == audits[0].after and audits[2].before == audits[1].after
    assert audits[0].after["gate"] == "stopped" and audits[1].after["gate"] == "running"
    assert audits[1].after["timeframe_short"] == "30m" and audits[2].after["timeframe_short"] == "15m"
    assert audits[2].at_ms == SAMPLE_NOW_MS + 30_000
    await world.writer.stop()


async def test_version_continues_from_the_existing_file_and_a_new_kernel_bumps_it(world):
    write_json(world.layout.settings, {"settings_version": 41, "kernel_boot_id": "k-old", "written_ms": 5})
    await world.writer.start()
    assert world.settings()["settings_version"] == 42                             # 接着旧文件的号；新内核的编号不同：加一
    assert "bridge_foreign_writer" not in world.kinds()                           # 上一个内核留下的文件不算别的写入方
    await world.writer.stop()

    restarted = world.make_writer("k" + "f" * 32)
    await restarted.start()
    raw = world.settings()
    assert raw["settings_version"] == 43 and raw["kernel_boot_id"] == "k" + "f" * 32
    await restarted.stop()


@pytest.mark.parametrize("content", [None, "not json", ["a"], {"settings_version": "7"}, {"settings_version": True}])
async def test_version_starts_from_zero_without_a_usable_old_file(world, content):
    if content == "not json":
        world.layout.settings.write_text("{{{")
    elif content is not None:
        write_json(world.layout.settings, content)
    await world.writer.start()
    assert world.settings()["settings_version"] == 1
    await world.writer.stop()


# ---------------------------------------------------------------- write_now 的语义


async def test_write_now_returns_only_after_a_write_that_saw_the_new_state(world, monkeypatch):
    """第一次写入卡在落盘那一步时改模型状态并再调 write_now()：第二次返回后文件里是新状态（不并入正在写的那一次）。"""
    entered, release = threading.Event(), threading.Event()
    settings_writes: list[str] = []
    real = writer_module.atomic_write_json

    def slow(path, obj):
        if os.fspath(path) == os.fspath(world.layout.settings):
            settings_writes.append(obj["gate"])
            if len(settings_writes) == 1:
                entered.set()
                assert release.wait(10)
        real(path, obj)

    monkeypatch.setattr(writer_module, "atomic_write_json", slow)
    first = asyncio.ensure_future(world.writer.write_now())
    await eventually(entered.is_set)
    assert not world.layout.settings.exists()                                     # 第一次还卡在落盘之前

    world.state.snapshot = RUNNING                                                # 第一次已经读过状态了
    second = asyncio.ensure_future(world.writer.write_now())
    third = asyncio.ensure_future(world.writer.write_now())
    await asyncio.sleep(0.05)
    assert not first.done() and not second.done() and not third.done()
    release.set()
    assert await second is True
    assert world.settings()["gate"] == "running"                                  # 第二次返回时文件里是新状态
    assert await first is True and await third is True
    assert settings_writes == ["stopped", "running"]                              # 排队的两次合并成一次写入


async def test_writes_are_serialised_and_never_raise(world):
    results = await asyncio.gather(*(world.writer.write_now() for _ in range(10)))
    assert results == [True] * 10 and world.settings()["settings_version"] == 1
    assert await world.writer.tick() is None


# ---------------------------------------------------------------- 引擎启动编号的检查（boot_guard）


class Guard:
    def __init__(self, changed: bool = False) -> None:
        self.changed = changed
        self.calls = 0

    async def __call__(self) -> bool:
        self.calls += 1
        return self.changed


async def test_boot_guard_forces_stopped_until_the_watch_has_handled_the_restart(world):
    guard = Guard(True)
    world.writer.boot_guard = guard
    world.state.snapshot = RUNNING
    assert await world.writer.write_now() is True
    assert world.settings()["gate"] == "stopped" and guard.calls == 1             # 强制写成已停止
    status = world.writer.status
    assert status["settings_written"] is True and status["settings_ok"] is False
    assert status["settings_problem"] == "引擎重启了，等监视处理"

    guard.changed = False                                                         # 监视处理完了
    assert await world.writer.write_now() is True
    assert world.settings()["gate"] == "running" and world.writer.status["settings_ok"] is True
    assert world.writer.status["settings_problem"] is None
    assert world.kinds() == []                                                    # 从真变回假：不发恢复告警，也没有别的告警


async def test_recovery_alert_fires_exactly_once_after_invalid_then_boot_guard_then_normal(world):
    guard = Guard(False)
    world.writer.boot_guard = guard
    world.state.snapshot = RUNNING
    await world.writer.write_now()
    world.config["trade_notional_usdt"] = Decimal("150")                          # 取值不合格
    await world.writer.write_now()
    assert world.alerts("bridge_settings_invalid") and not world.alerts("bridge_write_recovered")

    world.config["trade_notional_usdt"] = Decimal("20")                           # 值改回来了，但引擎恰好重启
    guard.changed = True
    await world.writer.write_now()
    assert world.settings()["gate"] == "stopped" and world.writer.status["settings_ok"] is False
    assert not world.alerts("bridge_write_recovered")                             # 这一次不算恢复

    guard.changed = False                                                         # 恢复正常
    await world.writer.write_now()
    await world.writer.write_now()
    assert world.settings()["gate"] == "running" and world.writer.status["settings_ok"] is True
    assert len(world.alerts("bridge_write_recovered")) == 1                       # 恰好一条


async def test_boot_guard_absent_or_failing_does_not_block_the_write(world):
    """没有检查函数照常写；检查函数自己出错时文件照写，但闸按已停止写出（主控裁定 R23：查不了就不放行新开仓）。"""
    world.state.snapshot = RUNNING
    assert world.writer.boot_guard is None
    await world.writer.write_now()
    assert world.settings()["gate"] == "running"

    failing = True

    async def broken() -> bool:
        if failing:
            raise RuntimeError("boom")
        return False

    world.writer.boot_guard = broken
    assert await world.writer.write_now() is True and world.writer.status["settings_written"] is True
    assert world.settings()["gate"] == "stopped"
    status = world.writer.status
    assert status["settings_ok"] is False
    assert status["settings_problem"] == "检查引擎启动编号时出错，开仓闸对引擎按已停止写出"
    assert world.kinds() == ["bridge_boot_guard_failed"]

    failing = False                                                               # 检查恢复了
    assert await world.writer.write_now() is True
    assert world.settings()["gate"] == "running" and world.writer.status["settings_ok"] is True
    assert world.writer.status["settings_problem"] is None
    assert not world.alerts("bridge_write_recovered")                             # 不发恢复告警


async def test_a_cancelled_write_does_not_count_for_the_callers_queued_behind_it(world, monkeypatch):
    """替后面的调用者写的那一次被取消：排在它后面的调用者自己写一遍，不能拿上一次的结果直接返回（主控裁定 R22）。"""
    entered, release = threading.Event(), threading.Event()
    settings_writes: list[str] = []
    real = writer_module.atomic_write_json

    def slow(path, obj):
        if os.fspath(path) == os.fspath(world.layout.settings):
            settings_writes.append(obj["gate"])
            if len(settings_writes) == 1:
                entered.set()
                assert release.wait(10)
        real(path, obj)

    monkeypatch.setattr(writer_module, "atomic_write_json", slow)
    world.state.snapshot = RUNNING
    first = asyncio.ensure_future(world.writer.write_now())                       # A：正在写「运行中」
    await eventually(entered.is_set)

    world.state.snapshot = STOPPED                                                # 闸在内核里关了
    real_write_both = world.writer._write_both
    started = asyncio.Event()
    calls = 0

    async def write_both():
        nonlocal calls
        calls += 1
        if calls == 1:                                                            # B 的那一次：读状态之前被取消
            started.set()
            await asyncio.sleep(3600)
        return await real_write_both()

    second = asyncio.ensure_future(world.writer.write_now())                      # B
    third = asyncio.ensure_future(world.writer.write_now())                       # C
    await asyncio.sleep(0.05)
    monkeypatch.setattr(world.writer, "_write_both", write_both)
    release.set()
    assert await first is True
    await started.wait()
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    assert await third is True
    assert settings_writes == ["running", "stopped"]                              # C 真的写了一遍
    assert world.settings()["gate"] == "stopped"


# ---------------------------------------------------------------- 别的写入方


async def test_another_writer_in_the_same_directory_raises_a_critical_alert(world):
    await world.writer.write_now()
    assert "bridge_foreign_writer" not in world.kinds()
    await world.writer.write_now()                                                # 自己上一次写的：不告警
    assert "bridge_foreign_writer" not in world.kinds()

    stub = {**world.settings(), "kernel_boot_id": "stub-4242-1", "written_ms": SAMPLE_NOW_MS - 5}
    write_json(world.layout.settings, stub)                                       # 比自己上一次落盘还旧：不算
    await world.writer.write_now()
    assert "bridge_foreign_writer" not in world.kinds()

    write_json(world.layout.settings, {**stub, "written_ms": SAMPLE_NOW_MS + 3000, "gate": "running"})
    world.clock.advance(5000)
    assert await world.writer.write_now() is True
    alerts = world.alerts("bridge_foreign_writer")
    assert len(alerts) == 1 and alerts[0]["level"] is AlertLevel.CRITICAL
    assert alerts[0]["dedupe_key"] == "bridge_foreign_writer" and "control_stub" in alerts[0]["message"]
    raw = world.settings()                                                        # 自己的这一次照常写
    assert raw["kernel_boot_id"] == BOOT_ID and raw["gate"] == "stopped" and raw["written_ms"] == SAMPLE_NOW_MS + 5000


# ---------------------------------------------------------------- 写不成


async def test_unwritable_directory_does_not_raise_and_is_reported(world):
    world.state.snapshot = STOPPED
    assert await world.writer.write_now() is True
    os.chmod(world.layout.control, 0o500)
    try:
        world.state.snapshot = RUNNING                                            # 期间值变了
        world.clock.advance(1000)
        assert await world.writer.write_now() is False                            # 不抛，返回没有落盘
        await world.writer.tick()
        status = world.writer.status
        assert status["settings_written"] is False and status["settings_ok"] is False
        assert "PermissionError" in status["settings_problem"]
        assert os.fspath(world.layout.settings) in status["settings_problem"]
        assert status["settings_written_ms"] == SAMPLE_NOW_MS and status["settings_version"] == 1   # 还是上一次落盘的
        assert status["watchlist_written"] is False and status["watchlist_written_ms"] == SAMPLE_NOW_MS
        alerts = world.alerts("bridge_write_failed")
        assert alerts and all(a["level"] is AlertLevel.CRITICAL and a["dedupe_key"] == "bridge_write_failed"
                              for a in alerts)
        assert world.settings()["gate"] == "stopped"                              # 旧文件原样留着
        assert world.writer.last_values.gate == "stopped"
    finally:
        os.chmod(world.layout.control, 0o700)
    assert [n for n in os.listdir(world.layout.control) if n.endswith(".tmp")] == []
    assert not world.alerts("bridge_write_recovered")

    world.clock.advance(1000)
    assert await world.writer.write_now() is True                                 # 下一次触发照常重试
    raw = world.settings()
    assert raw["gate"] == "running" and raw["settings_version"] == 2              # 失败的那两次没有占用版本号
    assert world.writer.status["settings_ok"] is True and world.writer.status["watchlist_written"] is True
    assert len(world.alerts("bridge_write_recovered")) == 1
    assert [a.target for a in await world.audits()] == ["settings_version=1", "settings_version=2"]


async def test_watchlist_is_still_written_when_only_settings_fails(world, monkeypatch):
    real = writer_module.atomic_write_json

    def failing(path, obj):
        if os.fspath(path) == os.fspath(world.layout.settings):
            raise OSError(28, "No space left on device")
        real(path, obj)

    monkeypatch.setattr(writer_module, "atomic_write_json", failing)
    assert await world.writer.write_now() is False
    assert not world.layout.settings.exists() and world.layout.watchlist.exists()
    status = world.writer.status
    assert status["settings_written"] is False and status["watchlist_written"] is True
    assert status["watchlist_written_ms"] == SAMPLE_NOW_MS and "OSError" in status["settings_problem"]
    assert world.writer.last_values is None and "bridge_write_failed" in world.kinds()


async def test_settings_is_fine_when_only_the_watchlist_fails(world, monkeypatch):
    real = writer_module.atomic_write_json

    def failing(path, obj):
        if os.fspath(path) == os.fspath(world.layout.watchlist):
            raise OSError(5, "Input/output error")
        real(path, obj)

    monkeypatch.setattr(writer_module, "atomic_write_json", failing)
    assert await world.writer.write_now() is True
    status = world.writer.status
    assert status["settings_written"] is True and status["settings_ok"] is True
    assert status["watchlist_written"] is False and status["watchlist_written_ms"] is None
    assert "bridge_write_failed" in world.kinds() and "bridge_write_recovered" not in world.kinds()
    monkeypatch.undo()
    assert await world.writer.write_now() is True
    assert world.writer.status["watchlist_written"] is True and "bridge_write_recovered" not in world.kinds()


async def test_internal_errors_stay_inside_the_writer(world):
    class Broken:
        def current(self):
            raise RuntimeError("模型状态还没有加载")

    writer = world.make_writer(state=Broken())
    assert await writer.write_now() is False                                      # 不抛
    assert writer.status["settings_written"] is False and writer.status["settings_ok"] is False
    assert writer.status["watchlist_written"] is True                             # 名单文件照常尝试

    def raising(level, kind, message, *, dedupe_key=None):
        raise RuntimeError("告警器坏了")

    world.notifier.raise_alert = raising
    world.config["trade_notional_usdt"] = Decimal("150")
    assert await world.writer.write_now() is True                                 # 告警发不出去也不影响写文件
    assert world.settings()["gate"] == "stopped"


# ====================================================================== 原子写


def test_atomic_write_is_never_seen_half_written(tmp_path):
    """并发读的一方读不到半截内容（TV-22）。"""
    target = tmp_path / "control" / "settings.json"
    payloads = [{"tag": tag, "filler": [tag * 20] * 4000} for tag in ("a", "b")]
    atomic_write_json(target, payloads[0])
    failures: list[BaseException] = []

    def write_many() -> None:
        try:
            for index in range(300):
                atomic_write_json(target, payloads[index % 2])
        except BaseException as exc:  # noqa: BLE001
            failures.append(exc)

    thread = threading.Thread(target=write_many)
    thread.start()
    reads = 0
    while thread.is_alive() or reads < 50:
        loaded = json.loads(target.read_bytes().decode("utf-8"))                  # 读到半截会在这里抛
        assert loaded in payloads
        reads += 1
    thread.join()
    assert failures == [] and reads >= 50
    assert os.listdir(target.parent) == ["settings.json"]                         # 没有留下临时文件


def test_atomic_write_temp_name_cleanup_and_encoding(tmp_path, monkeypatch):
    target = tmp_path / "new-dir" / "watchlist.json"
    names: list[str] = []
    real_replace = os.replace

    def spying_replace(src, dst):
        names.append(os.path.basename(src))
        real_replace(src, dst)

    monkeypatch.setattr(writer_module.os, "replace", spying_replace)
    atomic_write_json(target, {"reason": "接口不可达：连接被拒"})                    # 目录不存在就建
    monkeypatch.undo()
    assert re.fullmatch(rf"\.watchlist\.json\.{os.getpid()}\.\d+\.tmp", names[0])   # 以 . 开头、不以 .json 结尾
    assert "接口不可达" in target.read_text(encoding="utf-8")                       # ensure_ascii=False

    with pytest.raises(TypeError):
        atomic_write_json(target, {"bad": object()})                              # 写到一半失败
    assert os.listdir(target.parent) == ["watchlist.json"]
    assert read_json(target) == {"reason": "接口不可达：连接被拒"}                   # 原文件原样

    blocker = tmp_path / "dir-in-the-way.json"
    blocker.mkdir()
    with pytest.raises(OSError):
        atomic_write_json(blocker, {"a": 1})                                      # 改名那一步失败
    assert sorted(os.listdir(tmp_path)) == ["dir-in-the-way.json", "new-dir"]
    assert os.listdir(blocker) == []


# ====================================================================== 名单规则（纯函数）


def lm(symbol: str, score: Any = "50", first: Any = 1000, direction: PositionSide = PositionSide.LONG) -> ListMember:
    return ListMember(symbol, direction, Decimal(score) if isinstance(score, str) else score, first, symbol)


def view_of(*, valid: bool = True, reason: str = "", snapshot_id: int | None = 7,
            valid_until_ms: int | None = UNTIL_MS, business_date: Any = TODAY, members: tuple = (),
            rejected: tuple = ()) -> ListView:
    return ListView(valid, reason, snapshot_id, SAMPLE_NOW_MS, valid_until_ms, business_date, "live", tuple(members),
                    tuple(rejected))


THREE = (lm("ZKUSDT", "65", 3000), lm("TIAUSDT", "70", 1000), lm("APRUSDT", "60", 1000, PositionSide.SHORT))
THREE_ITEMS = [
    {"symbol": "TIAUSDT", "first_selected_ms": 1000, "direction": "LONG", "score": 70.0},
    {"symbol": "APRUSDT", "first_selected_ms": 1000, "direction": "SHORT", "score": 60.0},
    {"symbol": "ZKUSDT", "first_selected_ms": 3000, "direction": "LONG", "score": 65.0},
]


def content_of(view, *, rules_loaded: bool = True, now_ms: int = SAMPLE_NOW_MS, voided=None) -> dict:
    content = watchlist_content(view, rules_loaded=rules_loaded, now_ms=now_ms, voided=voided)
    assert list(content) == ["valid", "reason", "business_date", "valid_until_ms", "members", "_malformed"]
    assert engine_accepts_watchlist({"written_ms": now_ms, **{k: v for k, v in content.items() if k != "_malformed"}})
    return content


def test_row_0_no_list_sync():
    assert content_of(None) == {"valid": False, "reason": "list_sync_unavailable", "business_date": None,
                                "valid_until_ms": 0, "members": [], "_malformed": []}


def test_row_1_nothing_adopted_yet():
    view = ListView(False, "尚未拉取名单", None, None, None, None, None, (), ())
    assert content_of(view) == {"valid": False, "reason": "尚未拉取名单", "business_date": None, "valid_until_ms": 0,
                                "members": [], "_malformed": []}
    failed = ListView(False, "接口不可达：连接被拒", None, SAMPLE_NOW_MS, None, None, None, (), ())
    assert content_of(failed)["valid"] is False and content_of(failed)["reason"] == "接口不可达：连接被拒"


def test_row_2_adopted_snapshot_has_expired():
    view = view_of(valid=False, reason="已过 valid_until_utc", members=THREE)
    late = content_of(view, now_ms=UNTIL_MS)                                      # 正好到点也算过期
    assert late["valid"] is False and late["reason"] == "已过 valid_until_utc" and late["members"] == []
    assert late["valid_until_ms"] == UNTIL_MS and late["business_date"] == TODAY
    assert content_of(view_of(members=THREE), now_ms=UNTIL_MS - 1)["valid"] is True
    no_until = content_of(view_of(valid_until_ms=None, members=THREE))
    assert no_until["valid"] is False and no_until["valid_until_ms"] == 0 and no_until["members"] == []


@pytest.mark.parametrize("date", ["2026/10/16", "20261016", "2026-10-16T00:00:00Z", "today", ""])
def test_row_3_business_date_is_malformed(date):
    content = content_of(view_of(business_date=date, members=THREE))
    assert content["valid"] is False and content["reason"] == "business_date_malformed"
    assert content["business_date"] is None                                       # 文件里写 null，引擎才不会判成损坏
    assert content["members"] == THREE_ITEMS                                      # 成员照写


@pytest.mark.parametrize("date", ["2026-10-15", "2026-10-17", None])
def test_row_4_business_date_is_not_today(date):
    content = content_of(view_of(business_date=date, members=THREE))
    assert content["valid"] is False and content["reason"] == "business_date_not_today"
    assert content["business_date"] == date and content["members"] == THREE_ITEMS
    # 第 3、4 行排在第 5、6 行之前：合约清单没读到、成员不合格时仍然报日期
    assert content_of(view_of(business_date=date, members=THREE), rules_loaded=False)["reason"] == \
        "business_date_not_today"


def test_row_4_follows_the_utc_date_of_now():
    view = view_of(business_date=TODAY, valid_until_ms=UNTIL_MS + 86_400_000, members=THREE)
    midnight = iso_ms("2026-10-17T00:00:00Z")
    assert content_of(view, now_ms=midnight - 1)["valid"] is True
    after = content_of(view, now_ms=midnight)                                     # UTC 换日：手里还是昨天的快照
    assert after["valid"] is False and after["reason"] == "business_date_not_today"


def test_row_5_instrument_rules_not_loaded():
    content = content_of(view_of(members=THREE), rules_loaded=False)
    assert content["valid"] is False and content["reason"] == "instrument_rules_unavailable"
    assert content["members"] == [] and content["business_date"] == TODAY and content["valid_until_ms"] == UNTIL_MS


def test_row_6_malformed_members_make_the_whole_list_invalid():
    members = THREE + (lm("PYTHUSDT", "55", None),                                # 缺首次入选时间
                       lm("BAD-USDT", "40", 2000),                                # 币种写法引擎不认
                       lm("LUMIAUSDT", Decimal("NaN"), 2000),                     # 分数不是有限数
                       lm("MUBARAKUSDT", "30", True))                             # 布尔值不算整数
    content = content_of(view_of(members=members))
    assert content["valid"] is False and content["reason"] == "member_malformed:4"
    assert content["members"] == THREE_ITEMS                                      # 只写合格的成员
    assert [code for code, _ in content["_malformed"]] == ["PYTHUSDT", "BAD-USDT", "LUMIAUSDT", "MUBARAKUSDT"]
    assert dict(content["_malformed"])["PYTHUSDT"] == "缺少首次入选时间"
    assert all(isinstance(reason, str) and reason for _, reason in content["_malformed"])
    # 即使最近一次拉取只是临时故障，也是无效
    transient = content_of(view_of(valid=False, reason="HTTP 503", members=members))
    assert transient["valid"] is False and transient["reason"] == "member_malformed:4"


def test_row_7_transient_failure_keeps_the_adopted_list_valid():
    for reason in ("接口不可达：连接被拒", "接口不可达：TimeoutError", "HTTP 503", "HTTP None"):
        content = content_of(view_of(valid=False, reason=reason, members=THREE))
        assert content["valid"] is True and content["reason"] == reason           # 名单还有效，但最近一次没拉到
        assert content["members"] == THREE_ITEMS and content["_malformed"] == []


def test_row_8_other_failures_and_voided_snapshots_are_invalid():
    for reason in ("接口返回 valid=false", "响应不是有效的 JSON 对象", "响应缺少有效的 valid_until_utc",
                   "已过 valid_until_utc", "单次新增 41 个币种，超过上限 40，整份名单被拒收", "别的什么原因"):
        content = content_of(view_of(valid=False, reason=reason, members=THREE))
        assert content["valid"] is False and content["reason"] == reason and content["members"] == THREE_ITEMS
    voided = (7, "接口返回 valid=false")
    later = content_of(view_of(valid=False, reason="接口不可达：连接被拒", members=THREE), voided=voided)
    assert later["valid"] is False and later["members"] == THREE_ITEMS
    assert later["reason"] == "接口返回 valid=false；最近一次：接口不可达：连接被拒"
    same = content_of(view_of(valid=False, reason="接口返回 valid=false", members=THREE), voided=voided)
    assert same["valid"] is False and same["reason"] == "接口返回 valid=false"


def test_row_9_adopted_list_is_valid_and_sorted():
    content = content_of(view_of(members=THREE))
    assert content == {"valid": True, "reason": None, "business_date": TODAY, "valid_until_ms": UNTIL_MS,
                       "members": THREE_ITEMS, "_malformed": []}
    assert all(list(m) == MEMBER_KEYS and type(m["score"]) is float and type(m["first_selected_ms"]) is int
               for m in content["members"])
    empty = content_of(view_of(members=()))                                       # 有效的空名单是正常状态
    assert empty["valid"] is True and empty["members"] == []


def test_is_transient_reason():
    assert is_transient_reason("接口不可达：x") and is_transient_reason("HTTP 502")
    assert not is_transient_reason("接口返回 valid=false") and not is_transient_reason("HTTPS") and \
        not is_transient_reason("")
    assert not is_transient_reason(None) and not is_transient_reason(503)


def test_next_voided_rows_a_to_e():
    old = (7, "接口返回 valid=false")
    rejected = view_of(valid=False, reason="接口返回 valid=false")
    # a：没有带编号的已采用快照
    assert next_voided(None, old) is None
    assert next_voided(view_of(valid=False, reason="尚未拉取名单", snapshot_id=None), old) is None
    # b：最近一次拉取被采用
    assert next_voided(view_of(valid=True), old) is None and next_voided(view_of(valid=True), None) is None
    # c：同一份快照：原样保留，原因不更新
    assert next_voided(view_of(valid=False, reason="接口不可达：超时"), old) is old
    assert next_voided(view_of(valid=False, reason="单次新增 9 个币种，超过上限 1，整份名单被拒收"), old) is old
    # c 的反面：voided 指的是另一个编号时不保留
    assert next_voided(view_of(valid=False, reason="接口不可达：超时", snapshot_id=8), old) is None       # 走到 d
    assert next_voided(view_of(valid=False, reason="接口返回 valid=false", snapshot_id=8), old) == (
        8, "接口返回 valid=false")                                                                       # 走到 e
    # d：临时故障不作废
    assert next_voided(view_of(valid=False, reason="HTTP 503"), None) is None
    assert next_voided(view_of(valid=False, reason="接口不可达：连接被拒"), None) is None
    # e：其余
    assert next_voided(rejected, None) == (7, "接口返回 valid=false")


# ====================================================================== 名单规则（真的 ListSync）


async def adopt(world, members=None) -> ListView:
    view = await world.poll((200, payload(two_members() if members is None else members)))
    assert view.valid is True and view.snapshot_id is not None
    assert world.source.observe()[0]["valid"] is True
    return view


async def test_transient_and_final_failures_are_told_apart_by_the_listsync_wording(world):
    """钉住 listsync/sync.py 的文字（行为）：接口不可达、HTTP 错误继续有效；valid=false、拒收立刻无效并作废。"""
    world.config["list_max_new_per_poll"] = 1
    s1 = await adopt(world)

    view = await world.poll(ListFetchError("连接被拒"))                             # (a)
    content, seen = world.source.observe()
    assert view.reason.startswith("接口不可达") and seen == view == world.sync.current()
    assert content["valid"] is True and content["reason"] == view.reason and world.source.voided is None

    view = await world.poll((503, None))                                          # (b)
    content, _ = world.source.observe()
    assert view.reason.startswith("HTTP ") and content["valid"] is True and world.source.voided is None

    view = await world.poll((200, variant(valid=False)))                          # (c)
    content, _ = world.source.observe()
    assert not view.reason.startswith(TRANSIENT_REASON_PREFIXES)
    assert content["valid"] is False and world.source.voided == (s1.snapshot_id, view.reason)
    assert [m["symbol"] for m in content["members"]] == ["APRUSDT", "TIAUSDT"]    # 成员照写（按首次入选时间）

    s2 = await adopt(world)                                                       # 重新采用：恢复
    assert world.source.voided is None and s2.snapshot_id != s1.snapshot_id

    more = two_members() + [member("ZKUSDT", "LONG", 65.0), member("PYTHUSDT", "LONG", 61.0)]
    view = await world.poll((200, payload(more)))                                 # (d) 新增 2 个，上限 1：整份拒收
    content, _ = world.source.observe()
    assert "拒收" in view.reason and not view.reason.startswith(TRANSIENT_REASON_PREFIXES)
    assert content["valid"] is False and world.source.voided == (s2.snapshot_id, view.reason)


def test_the_transient_wording_is_pinned_in_the_listsync_source():
    """钉住 listsync/sync.py 的文字（原文）：这两段开头一变，名单的临时故障判定就失效，这条测试必须先失败。"""
    source = inspect.getsource(listsync_sync)
    for literal in ('f"接口不可达：{exc}"', 'f"接口不可达：{type(exc).__name__}"', 'f"HTTP {status_code}"'):
        assert literal in source, literal
    lines: dict[str, set[int]] = {prefix: set() for prefix in TRANSIENT_REASON_PREFIXES}
    for node in ast.walk(ast.parse(source)):
        text = None
        if isinstance(node, ast.JoinedStr) and node.values and isinstance(node.values[0], ast.Constant):
            text = node.values[0].value
        elif isinstance(node, ast.Constant):
            text = node.value
        if isinstance(text, str):
            for prefix in TRANSIENT_REASON_PREFIXES:
                if text.startswith(prefix):
                    lines[prefix].add(node.lineno)                                # 按行号去重：JoinedStr 里的那段也会被走到
    assert len(lines["接口不可达"]) == 2, lines
    assert len(lines["HTTP "]) == 1, lines


async def test_voided_is_sticky_until_a_list_is_adopted_again(world):
    s1 = await adopt(world)
    rejected = await world.poll((200, variant(valid=False)))
    assert world.source.observe()[0]["valid"] is False

    await world.poll(ListFetchError("超时"))                                      # 平台说无效之后再超时：仍然无效
    content, view = world.source.observe()
    assert view.reason.startswith("接口不可达") and content["valid"] is False
    assert "valid=false" in content["reason"] and "最近一次：接口不可达" in content["reason"]
    assert world.source.voided == (s1.snapshot_id, rejected.reason)               # 原因留着第一次作废时的

    await world.poll(ListFetchError("超时"))                                      # 再来一次：仍然无效
    content, _ = world.source.observe()
    assert content["valid"] is False and world.source.voided == (s1.snapshot_id, rejected.reason)
    await world.poll((503, None))
    assert world.source.observe()[0]["valid"] is False

    view = await world.poll((200, payload(two_members())))                        # 成功采用 S2：恢复有效
    content, _ = world.source.observe()
    assert view.valid and content["valid"] is True and content["reason"] is None and world.source.voided is None


async def test_voided_after_a_rejected_list_then_http_error(world):
    world.config["list_max_new_per_poll"] = 1
    await adopt(world)
    more = two_members() + [member("ZKUSDT", "LONG", 65.0), member("PYTHUSDT", "LONG", 61.0)]
    await world.poll((200, payload(more)))                                        # 拒收
    assert world.source.observe()[0]["valid"] is False
    await world.poll((503, None))                                                 # 再来一个 HTTP 错误：仍然无效
    content, _ = world.source.observe()
    assert content["valid"] is False and "拒收" in content["reason"] and "最近一次：HTTP 503" in content["reason"]
    await world.poll((200, payload(two_members())))                               # 成功采用：有效
    content, _ = world.source.observe()
    assert content["valid"] is True and content["reason"] is None and world.source.voided is None


async def test_transient_failures_alone_never_void_the_list(world):
    await adopt(world)
    for response in (ListFetchError("连接被拒"), (503, None), ListFetchError("超时")):
        view = await world.poll(response)
        content, _ = world.source.observe()
        assert view.valid is False and content["valid"] is True and content["reason"] == view.reason
        assert world.source.voided is None


async def test_voiding_does_not_depend_on_which_row_matched_first(world):
    """合约清单还没读到时收到 valid=false（先命中第 5 行）→ 清单读到 → 超时：无效，走的是第 8 行。"""
    switch = RulesBox(loaded=True)
    source = WatchlistSource(list_view=world.sync.current, rules=switch, clock=world.clock)
    s1 = await world.poll((200, payload(two_members())))
    assert source.observe()[0]["valid"] is True

    switch.loaded = False
    rejected = await world.poll((200, variant(valid=False)))
    content, _ = source.observe()
    assert content["reason"] == "instrument_rules_unavailable" and content["members"] == []
    assert source.voided == (s1.snapshot_id, rejected.reason)                     # 没走到第 8 行，作废照样记下了

    switch.loaded = True
    await world.poll(ListFetchError("超时"))
    content, _ = source.observe()
    assert content["valid"] is False and "valid=false" in content["reason"]
    assert "最近一次：接口不可达" in content["reason"] and len(content["members"]) == 2


async def test_a_poll_nobody_observed_is_missed(world):
    """next_voided 只凭当前视图判断：中间那次 valid=false 没人看，之后的超时就被当成临时故障。
    （所以 L4 的名单作业每拉取一次就要调一次 observe()。）"""
    await adopt(world)
    await world.poll((200, variant(valid=False)))                                 # 不调 observe()
    await world.poll(ListFetchError("超时"))                                      # 不调 observe()
    content, _ = world.source.observe()
    assert content["valid"] is True and world.source.voided is None


async def test_observe_survives_a_failing_list_view(world, caplog):
    await adopt(world)
    await world.poll((200, variant(valid=False)))
    assert world.source.observe()[0]["valid"] is False
    voided = world.source.voided
    assert voided is not None

    def broken():
        raise RuntimeError("名单同步坏了")

    source = WatchlistSource(list_view=broken, rules=world.rules, clock=world.clock)
    source._voided = voided                                                       # 先让它有值再试
    content, view = source.observe()                                              # 不抛
    assert view is None and content["reason"] == "list_sync_unavailable" and content["valid"] is False
    assert source.voided == voided                                                # 保持调用之前的值
    assert WatchlistSource(list_view=lambda: None, rules=world.rules, clock=world.clock).observe() == (
        content, None)


async def test_member_without_first_selected_time_invalidates_the_list_and_alerts(world):
    members = two_members() + [member("ZKUSDT", "LONG", 65.0, first=None)]
    view = await world.poll((200, payload(members)))
    assert view.valid is True and len(view.members) == 3                          # 名单同步自己是接受的
    await world.writer.write_now()
    raw = world.watchlist()
    assert raw["valid"] is False and raw["reason"] == "member_malformed:1"
    assert [m["symbol"] for m in raw["members"]] == ["APRUSDT", "TIAUSDT"]        # 只写合格的成员
    assert engine_accepts_watchlist(raw)
    alerts = world.alerts("bridge_list_malformed")
    assert len(alerts) == 1 and alerts[0]["level"] is AlertLevel.WARNING
    assert alerts[0]["dedupe_key"] == "bridge_list_malformed"
    content, _ = world.source.observe()
    assert content["_malformed"] == [("ZKUSDT", "缺少首次入选时间")]
    assert world.writer.status["watchlist_valid"] is False and world.writer.status["watchlist_members"] == 2


# ====================================================================== watchlist.json


async def test_watchlist_file_is_what_observe_says_at_that_moment(world):
    """写入器每次写之前调的是 WatchlistSource.observe()：写出的内容和同一时刻 observe() 的结果相同。"""
    calls: list[dict] = []
    real = world.source.observe

    def spying():
        result = real()
        calls.append(result[0])
        return result

    world.source.observe = spying
    steps = [
        None,                                                                     # 还没拉取：第 1 行
        (200, payload(two_members())),                                            # 采用：第 9 行
        ListFetchError("连接被拒"),                                                # 第 7 行
        (200, variant(valid=False)),                                              # 第 8 行
        (503, None),                                                              # 作废之后：仍是第 8 行
        (200, payload(two_members())),                                            # 重新采用
    ]
    expected_valid = [False, True, True, False, False, True]
    for response, expected in zip(steps, expected_valid):
        if response is not None:
            await world.poll(response)
        before = len(calls)
        assert await world.writer.write_now() is True
        assert len(calls) == before + 1                                           # 每次写之前恰好调一次
        raw = world.watchlist()
        assert list(raw) == WATCHLIST_KEYS and "_malformed" not in raw
        observed = {k: v for k, v in calls[-1].items() if k != "_malformed"}
        assert {k: v for k, v in raw.items() if k != "written_ms"} == observed
        again = real()[0]                                                         # 同一时刻再看一次：同一个结论
        assert (raw["valid"], raw["reason"]) == (again["valid"], again["reason"]) and raw["valid"] is expected
        status = world.writer.status
        assert status["watchlist_written"] is True and status["watchlist_written_ms"] == raw["written_ms"]
        assert status["watchlist_valid"] is raw["valid"] and status["watchlist_reason"] == raw["reason"]
        assert status["watchlist_members"] == len(raw["members"])
        assert engine_accepts_watchlist(raw)
        world.clock.advance(10_000)


async def test_watchlist_file_fields_and_member_order(world):
    members = [member("TIAUSDT", "LONG", 70.0, first="2026-10-16T02:00:00Z"),
               member("APRUSDT", "SHORT", 60.0, first="2026-10-16T01:15:00Z"),
               member("ZKUSDT", "LONG", 65.0, first="2026-10-16T01:15:00Z"),
               member("NOPEUSDT", "LONG", 99.0)]                                  # 不在交易所清单里：名单同步自己拒收
    await world.poll((200, payload(members)))
    await world.writer.write_now()
    raw = world.watchlist()
    assert list(raw) == WATCHLIST_KEYS
    assert raw["written_ms"] == SAMPLE_NOW_MS and raw["valid"] is True and raw["reason"] is None
    assert raw["business_date"] == TODAY and raw["valid_until_ms"] == UNTIL_MS
    first = iso_ms("2026-10-16T01:15:00Z")
    assert raw["members"] == [                                                    # 首次入选早的在前；同时刻分数高的在前
        {"symbol": "ZKUSDT", "first_selected_ms": first, "direction": "LONG", "score": 65.0},
        {"symbol": "APRUSDT", "first_selected_ms": first, "direction": "SHORT", "score": 60.0},
        {"symbol": "TIAUSDT", "first_selected_ms": iso_ms("2026-10-16T02:00:00Z"), "direction": "LONG", "score": 70.0},
    ]
    assert all(list(m) == MEMBER_KEYS for m in raw["members"])
    assert "NOPEUSDT" not in json.dumps(raw)                                      # 被拒收的成员不写进文件
    assert world.sync.current().rejected == (("NOPEUSDT", "交易所合约清单里查不到"),)


async def test_bridge_facade_watchlist_is_the_same_outlet(world):
    facade = bridge.EngineBridge(layout=world.layout, clock=world.clock, reader=None, writer=world.writer,
                                 commands=None, config_get=world.config_get, lists=world.source,
                                 kernel_boot_id=BOOT_ID)
    assert facade.watch is None and facade.lists is world.source
    await adopt(world)
    await world.poll((200, variant(valid=False)))
    content, view = await facade.watchlist()                                      # 门面只是转一道
    assert view == world.sync.current() and content["valid"] is False
    assert world.source.voided is not None                                        # 经门面看的这一次也更新了作废状态
    await world.writer.write_now()
    assert world.watchlist()["valid"] is content["valid"] is False
    assert world.watchlist()["reason"] == content["reason"]


# ====================================================================== 引擎读取器验收
# 下面的规则抄自引擎的 bit/multi/control_reader.py:251-351（_read_settings、_read_watchlist、_parse_members）和
# :124-150（valid_timeframe_pair、_is_fresh）、:194-204（Watchlist.usable），抄于 2026-12-03。
# 周期表抄自 bit/config/bit_config.py 的 SUPPORTED_TIMEFRAMES、TIMEFRAME_MINUTES（两个字面量）。

ENGINE_GATES = ("running", "stopped")
ENGINE_MODELS = ("m1", "m2")
ENGINE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ENGINE_TIMEFRAME_MINUTES = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240,
                            "6h": 360, "8h": 480, "12h": 720, "1d": 1440, "3d": 4320, "1w": 10080, "1M": 43200}
ENGINE_STALE_S, ENGINE_SKEW_S = 60, 5


def _e_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _e_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def engine_fresh(written_ms: Any, now_ms: int) -> bool:
    if not _e_int(written_ms):
        return False
    return -ENGINE_SKEW_S * 1000 <= now_ms - written_ms <= ENGINE_STALE_S * 1000


def engine_to_ccxt_symbol(list_symbol: Any) -> str | None:
    if not isinstance(list_symbol, str) or not list_symbol.endswith("USDT"):
        return None
    base = list_symbol[:-4]
    return base + "/USDT" if base and base.isalnum() else None


def engine_accepts_settings(raw: Any) -> bool:
    """引擎的 _read_settings 里 well_formed 的十三条。"""
    if not isinstance(raw, dict):
        return False
    capital = raw.get("capital_usdt")
    return bool(
        _e_int(raw.get("written_ms"))
        and _e_int(raw.get("settings_version"))
        and raw.get("gate") in ENGINE_GATES
        and raw.get("model") in ENGINE_MODELS
        and _e_number(raw.get("trade_notional_usdt")) and raw["trade_notional_usdt"] > 0
        and "capital_usdt" in raw and (capital is None or (_e_number(capital) and capital > 0))
        and isinstance(raw.get("timeframe_short"), str)
        and isinstance(raw.get("timeframe_long"), str)
        and _e_int(raw.get("max_symbols"))
        and _e_number(raw.get("leverage_cap"))
        and isinstance(raw.get("live_confirm"), bool)
        and isinstance(raw.get("long_program"), bool)
        and isinstance(raw.get("kernel_boot_id"), str)
    )


def engine_timeframes_valid(short: Any, long_: Any) -> bool:
    if not isinstance(short, str) or not isinstance(long_, str):
        return False
    if short not in ENGINE_TIMEFRAME_MINUTES or long_ not in ENGINE_TIMEFRAME_MINUTES:
        return False
    return ENGINE_TIMEFRAME_MINUTES[long_] > ENGINE_TIMEFRAME_MINUTES[short]


def engine_members(items: Any) -> list[dict] | None:
    if not isinstance(items, list):
        return None
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            return None
        symbol = item.get("symbol")
        if (engine_to_ccxt_symbol(symbol) is None or symbol in seen or not _e_int(item.get("first_selected_ms"))
                or not isinstance(item.get("direction"), str) or not _e_number(item.get("score"))):
            return None
        seen.add(symbol)
    return items


def engine_accepts_watchlist(raw: Any) -> bool:
    """引擎的 _read_watchlist 里 well_formed 的六条。"""
    if not isinstance(raw, dict):
        return False
    business_date = raw.get("business_date")
    return bool(
        _e_int(raw.get("written_ms"))
        and isinstance(raw.get("valid"), bool)
        and _e_int(raw.get("valid_until_ms"))
        and "business_date" in raw
        and (business_date is None or (isinstance(business_date, str) and ENGINE_DATE_RE.match(business_date)))
        and engine_members(raw.get("members")) is not None
    )


def engine_watchlist_usable(raw: dict, now_ms: int) -> bool:
    if not (engine_accepts_watchlist(raw) and engine_fresh(raw["written_ms"], now_ms) and raw["valid"]):
        return False
    if now_ms > raw["valid_until_ms"]:
        return False
    return raw["business_date"] == datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def test_the_copied_engine_rules_reject_what_the_engine_rejects():
    """抄来的规则自己先验一遍：缺键、类型不对的文件判不过。"""
    good = {"written_ms": 1, "settings_version": 1, "gate": "stopped", "model": "m1", "trade_notional_usdt": 10.0,
            "capital_usdt": None, "timeframe_short": "30m", "timeframe_long": "2h", "max_symbols": 30,
            "leverage_cap": 10.0, "live_confirm": False, "long_program": False, "kernel_boot_id": "k1",
            "trade_notional_by_symbol": {}, "expected_leverage_max": None, "expected_margin_mode": None,
            "expected_multi_assets": None}
    assert engine_accepts_settings(good) and list(good) == SETTINGS_KEYS
    for key in SETTINGS_KEYS[:13]:
        assert not engine_accepts_settings({k: v for k, v in good.items() if k != key}), key
    for key in SETTINGS_KEYS[13:]:                       # 第二阶段 §2.1：四个新键对引擎全部可选
        assert engine_accepts_settings({k: v for k, v in good.items() if k != key}), key
    for key, bad in (("gate", "open"), ("model", "m3"), ("trade_notional_usdt", "10"), ("trade_notional_usdt", 0),
                     ("capital_usdt", 0), ("max_symbols", 30.0), ("live_confirm", 0), ("settings_version", True),
                     ("written_ms", 1.0), ("leverage_cap", None), ("kernel_boot_id", None)):
        assert not engine_accepts_settings({**good, key: bad}), (key, bad)
    assert engine_timeframes_valid("30m", "2h") and not engine_timeframes_valid("2h", "30m")
    assert not engine_timeframes_valid("30m", "30m") and not engine_timeframes_valid("7m", "2h")
    item = {"symbol": "EULUSDT", "first_selected_ms": 5, "direction": "LONG", "score": 1.5}
    wl = {"written_ms": 1, "valid": True, "reason": None, "business_date": "2026-10-16", "valid_until_ms": 9,
          "members": [item]}
    assert engine_accepts_watchlist(wl)
    for key in ("written_ms", "valid", "business_date", "valid_until_ms", "members"):
        assert not engine_accepts_watchlist({k: v for k, v in wl.items() if k != key}), key
    for bad in ({**item, "first_selected_ms": None}, {**item, "symbol": "EUL/USDT"}, {**item, "score": "1.5"},
                {**item, "direction": None}, {k: v for k, v in item.items() if k != "score"}):
        assert not engine_accepts_watchlist({**wl, "members": [bad]}), bad
    assert not engine_accepts_watchlist({**wl, "members": [item, item]})                    # 重复
    assert not engine_accepts_watchlist({**wl, "business_date": "2026/10/16"})
    assert engine_fresh(1000, 61_000) and not engine_fresh(1000, 61_001)
    assert engine_fresh(6000, 1000) and not engine_fresh(6001, 1000)


async def test_engine_rules_accept_every_settings_file_the_writer_produces(world):
    guard = Guard(False)
    world.writer.boot_guard = guard
    states = [STOPPED, RUNNING, ModelStateSnapshot(active_model=Model.M2, gate=Gate.RUNNING),
              ModelStateSnapshot(active_model=Model.M3), ModelStateSnapshot(gate=Gate.RUNNING,
                                                                            op_locks=frozenset({OpLock.SWITCHING}))]
    configs = [{}, {"trade_notional_usdt": None}, {"trade_notional_usdt": Decimal("150")},
               {"trade_notional_usdt": Decimal("5")}, {"timeframe_short": "4h", "timeframe_long": "1m"},
               {"max_symbols": 0}, {"max_symbols": 35, "timeframe_short": "1m", "timeframe_long": "4h"}]
    for snapshot in states:
        for override in configs:
            for changed in (False, True):
                world.state.snapshot = snapshot
                world.config.clear()
                world.config.update({**good_config(), **override})
                guard.changed = changed
                world.clock.advance(1000)
                assert await world.writer.write_now() is True
                raw = world.settings()
                assert list(raw) == SETTINGS_KEYS and engine_accepts_settings(raw), raw
                assert engine_fresh(raw["written_ms"], world.clock.now_ms())
                assert engine_timeframes_valid(raw["timeframe_short"], raw["timeframe_long"]), raw
                assert raw["live_confirm"] is False and 1 <= raw["max_symbols"] <= 35
                assert NOTIONAL_MIN <= Decimal(str(raw["trade_notional_usdt"])) <= NOTIONAL_MAX
                if changed or override not in ({}, {"trade_notional_usdt": None}, configs[-1]):
                    assert raw["gate"] == "stopped"


async def test_engine_rules_accept_the_watchlist_file_in_every_row(world):
    async def check(valid: bool, reason_prefix: str | None) -> dict:
        world.clock.advance(1000)
        assert await world.writer.write_now() is True
        raw = world.watchlist()
        assert list(raw) == WATCHLIST_KEYS and engine_accepts_watchlist(raw), raw
        assert engine_fresh(raw["written_ms"], world.clock.now_ms())
        assert raw["valid"] is valid
        if reason_prefix is None:
            assert raw["reason"] is None
        else:
            assert raw["reason"].startswith(reason_prefix)
        assert engine_watchlist_usable(raw, world.clock.now_ms()) is valid        # 引擎会不会按它开仓
        return raw

    await check(False, "尚未拉取名单")                                             # 第 1 行
    await world.poll((200, payload(two_members())))
    await check(True, None)                                                       # 第 9 行
    await world.poll(ListFetchError("连接被拒"))
    await check(True, "接口不可达")                                                # 第 7 行
    await world.poll((200, variant(valid=False)))
    await check(False, "接口返回 valid=false")                                     # 第 8 行
    await world.poll((200, payload(two_members() + [member("ZKUSDT", "LONG", 65.0, first=None)])))
    await check(False, "member_malformed:1")                                      # 第 6 行
    await world.poll((200, payload(two_members(), business_date="2026-10-15")))
    assert (await check(False, "business_date_not_today"))["business_date"] == "2026-10-15"   # 第 4 行
    await world.poll((200, payload(two_members(), business_date="16/10/2026")))
    assert (await check(False, "business_date_malformed"))["business_date"] is None           # 第 3 行
    await world.poll((200, payload(two_members())))
    saved, world.rules._by_symbol = world.rules._by_symbol, {}
    await check(False, "instrument_rules_unavailable")                            # 第 5 行
    world.rules._by_symbol = saved
    await check(True, None)
    world.clock.set(UNTIL_MS)
    raw = await check(False, "已过 valid_until_utc")                               # 第 2 行
    assert raw["members"] == []


async def test_engine_rules_accept_a_fully_valid_pair_and_dump_it_for_the_cross_check(world):
    """全部取值合格、名单有效（第 9 行）的那一份。``DMR_BRIDGE_DUMP_DIR`` 有值时把两个文件另存到那个目录下的
    ``control/``，供主控用引擎自己的读取器（``p3/tools/cross_check_reader.py``）核对；这是唯一另存的用例。"""
    kernel_boot_id = bridge.new_kernel_boot_id()
    writer = world.make_writer(kernel_boot_id)
    world.state.snapshot = RUNNING
    world.config.update({"trade_notional_usdt": Decimal("10"), "timeframe_short": "30m", "timeframe_long": "2h",
                         "max_symbols": 30})
    members = [member("TIAUSDT", "LONG", 73.57597782800536, first="2026-10-16T02:00:00Z"),
               member("APRUSDT", "SHORT", 60.25, first="2026-10-16T01:15:00Z"),
               member("ZKUSDT", "LONG", 65.0, first="2026-10-16T01:15:00Z")]
    assert (await world.poll((200, payload(members)))).valid is True
    await writer.start()

    settings, watchlist = world.settings(), world.watchlist()
    now = world.clock.now_ms()
    assert writer.status["settings_ok"] is True and writer.status["watchlist_valid"] is True
    assert list(settings) == SETTINGS_KEYS and engine_accepts_settings(settings)
    assert engine_fresh(settings["written_ms"], now + 1000)
    assert engine_timeframes_valid(settings["timeframe_short"], settings["timeframe_long"])
    assert settings == {"written_ms": now, "settings_version": 1, "gate": "running", "model": "m1",
                        "trade_notional_usdt": 10.0, "capital_usdt": None, "timeframe_short": "30m",
                        "timeframe_long": "2h", "max_symbols": 30, "leverage_cap": 10.0, "live_confirm": False,
                        "long_program": False, "kernel_boot_id": kernel_boot_id,
                        "trade_notional_by_symbol": {}, "expected_leverage_max": None, "expected_margin_mode": None,
                        "expected_multi_assets": None}
    assert not settings["kernel_boot_id"].startswith("stub-")
    assert list(watchlist) == WATCHLIST_KEYS and engine_accepts_watchlist(watchlist)
    assert watchlist["valid"] is True and watchlist["reason"] is None and len(watchlist["members"]) == 3
    assert all(list(m) == MEMBER_KEYS for m in watchlist["members"])
    assert engine_watchlist_usable(watchlist, now + 1000)
    assert asdict(writer.last_values) == {
        k: (tuple(sorted(settings[k].items())) if k == "trade_notional_by_symbol" else settings[k])
        for k in SETTINGS_KEYS[2:]}
    await writer.stop()

    dump_dir = os.environ.get("DMR_BRIDGE_DUMP_DIR")
    if dump_dir:
        target = Path(dump_dir) / "control"
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(world.layout.settings, target / "settings.json")
        shutil.copyfile(world.layout.watchlist, target / "watchlist.json")
        assert read_json(target / "settings.json") == settings and read_json(target / "watchlist.json") == watchlist


# ====================================================================== P4 §2.5：四项按配置写出（追加）
#
# 投入资金、总杠杆上限、真实模式确认、启用长周期程序不再是写死的值，取自五个新配置项（第五个 trade_notional_max_usdt
# 不写给引擎，只当单笔金额的上限）。任何一项读不到或不合格：闸强制 stopped，这一项回退，说明里有这一项。

P4_KEYS = ("engine_capital_usdt", "engine_leverage_cap", "trade_notional_max_usdt", "engine_live_confirm",
           "engine_long_program")
P4_NOT_DEFAULT = {"engine_capital_usdt": Decimal("250.5"), "engine_leverage_cap": Decimal("3"),
                  "engine_live_confirm": True, "engine_long_program": True}


def test_p4_constants_and_the_shape_of_the_file_are_unchanged():
    assert SAFE_DEFAULTS["leverage_cap"] == 1.0 and type(SAFE_DEFAULTS["leverage_cap"]) is float
    assert set(SAFE_DEFAULTS) == {"trade_notional_usdt", "timeframe_short", "timeframe_long", "max_symbols",
                                  "leverage_cap"}
    assert "capital_usdt" not in SAFE_DEFAULTS and "live_confirm" not in SAFE_DEFAULTS      # 这两项另有固定的回退
    assert writer_module.CONFIG_KEYS == ("trade_notional_usdt", "timeframe_short", "timeframe_long", "max_symbols",
                                         *P4_KEYS, "trade_notional_by_symbol", "engine_expected_leverage_max",
                                         "engine_expected_margin_mode", "engine_expected_multi_assets")
    assert (NOTIONAL_MIN, NOTIONAL_MAX) == (Decimal("6"), Decimal("100"))                   # 100 留作后备
    assert [f for f in BridgeValues.__dataclass_fields__] == SETTINGS_KEYS[2:]              # 字段和顺序没动
    assert list(writer_module._SETTINGS_KEYS) == SETTINGS_KEYS and len(SETTINGS_KEYS) == 17
    assert not hasattr(writer_module, "_LEVERAGE_CAP")                                      # 写死的 10 倍已经删掉
    assert set(P4_KEYS) <= set(good_config())                                               # 假配置带着五个新键


def test_the_four_items_follow_the_configuration():
    values, problems = values_for(RUNNING, {**good_config(), **P4_NOT_DEFAULT})
    assert problems == []
    assert values == BridgeValues(gate="running", model="m1", trade_notional_usdt=20.0, capital_usdt=250.5,
                                  timeframe_short="30m", timeframe_long="2h", max_symbols=30, leverage_cap=3.0,
                                  live_confirm=True, long_program=True, kernel_boot_id=BOOT_ID)
    assert type(values.capital_usdt) is float and type(values.leverage_cap) is float
    assert values.live_confirm is True and values.long_program is True
    # 缺省配置：空、10 倍、否、否（和 P3 写死的值相同）
    values, problems = values_for(RUNNING)
    assert problems == [] and values.capital_usdt is None and values.leverage_cap == 10.0
    assert values.live_confirm is False and values.long_program is False and values.gate == "running"
    # 数的几种写法、边界值（两头都算在内）
    for ok in (Decimal("0.01"), Decimal("1000000"), 500, 12.5):
        values, problems = values_for(RUNNING, {**good_config(), "engine_capital_usdt": ok})
        assert problems == [] and values.capital_usdt == float(ok) and values.gate == "running", ok
    for ok in (Decimal("1"), Decimal("10"), 1, 10, 2.5, Decimal("7.25")):
        values, problems = values_for(RUNNING, {**good_config(), "engine_leverage_cap": ok})
        assert problems == [] and values.leverage_cap == float(ok) and values.gate == "running", ok
    # 四项各管各的：只改长周期程序，别的不动
    values, problems = values_for(RUNNING, {**good_config(), "engine_long_program": True})
    assert problems == [] and values.long_program is True and values.live_confirm is False


@pytest.mark.parametrize("bad", [Decimal("0"), Decimal("-5"), 0, -1, Decimal("NaN"), Decimal("Infinity"),
                                 float("nan"), float("inf"), "500", True, False, [500], Decimal("1E+400"),
                                 Decimal("1E-400"), Decimal("0.001"), Decimal("0.0099"), 0.009])
def test_capital_that_is_neither_empty_nor_positive(bad):
    last_good = values_for(RUNNING, {**good_config(), "engine_capital_usdt": Decimal("300")})[0]
    values, problems = values_for(RUNNING, {**good_config(), "engine_capital_usdt": bad}, last_good=last_good)
    assert len(problems) == 1 and "投入资金" in problems[0] and "不是空也不是正数" in problems[0]
    assert values.gate == "stopped"                               # 有不合格项：闸一律已停止
    assert values.capital_usdt == 300.0                           # 用上一次写成的合格值
    assert (values.trade_notional_usdt, values.leverage_cap, values.max_symbols) == (20.0, 10.0, 30)   # 其余照现值
    values, problems = values_for(RUNNING, {**good_config(), "engine_capital_usdt": bad})
    assert values.capital_usdt is None and values.gate == "stopped" and len(problems) == 1    # 没有合格值可用：空
    # 上一次写成的合格值本身是空：回退到空
    empty = values_for(RUNNING)[0]
    assert values_for(RUNNING, {**good_config(), "engine_capital_usdt": bad}, last_good=empty)[0].capital_usdt is None


@pytest.mark.parametrize("bad", [Decimal("0.99"), Decimal("10.01"), 0, 11, 20, -1, None, "5", True, False,
                                 Decimal("NaN"), Decimal("Infinity"), float("nan"), float("inf"), [5]])
def test_leverage_cap_out_of_range_or_of_the_wrong_type(bad):
    last_good = values_for(RUNNING, {**good_config(), "engine_leverage_cap": Decimal("4")})[0]
    values, problems = values_for(RUNNING, {**good_config(), "engine_leverage_cap": bad}, last_good=last_good)
    assert len(problems) == 1 and "总杠杆上限" in problems[0] and "1 到 10" in problems[0]
    assert values.gate == "stopped" and values.leverage_cap == 4.0
    assert (values.trade_notional_usdt, values.capital_usdt, values.max_symbols) == (20.0, None, 30)
    values, problems = values_for(RUNNING, {**good_config(), "engine_leverage_cap": bad})
    assert values.leverage_cap == SAFE_DEFAULTS["leverage_cap"] == 1.0 and values.gate == "stopped"
    assert len(problems) == 1


@pytest.mark.parametrize("other", [1, 0, "true", "True", "yes", "on", 1.0, Decimal("1"), [True], None, ""])
def test_long_program_is_true_only_when_configuration_is_exactly_true(other):
    enabled = values_for(RUNNING, {**good_config(), "engine_long_program": True})[0]
    assert enabled.long_program is True and enabled.gate == "running"
    values, problems = values_for(RUNNING, {**good_config(), "engine_long_program": other}, last_good=enabled)
    assert values.long_program is False                           # 不沿用上一次的「是」
    assert len(problems) == 1 and "启用长周期程序" in problems[0] and values.gate == "stopped"
    assert values.live_confirm is False


@pytest.mark.parametrize("key", P4_KEYS)
def test_each_new_key_that_cannot_be_read_is_a_problem_and_closes_the_gate(key):
    """假配置里没有这个键（``config_get`` 抛 KeyError）：不许当成合格。"""
    last_good = values_for(RUNNING, {**good_config(), **P4_NOT_DEFAULT})[0]
    assert last_good.gate == "running"
    missing = {k: v for k, v in {**good_config(), **P4_NOT_DEFAULT}.items() if k != key}
    values, problems = values_for(RUNNING, missing, last_good=last_good)
    assert problems == [f"读不到配置项 {key}（KeyError）"]
    assert values.gate == "stopped"
    expected = {"engine_capital_usdt": replace(last_good, gate="stopped"),              # 回退到上一次的 250.5
                "engine_leverage_cap": replace(last_good, gate="stopped"),              # 回退到上一次的 3 倍
                "trade_notional_max_usdt": replace(last_good, gate="stopped"),          # 单笔金额 20 按后备上限 100 仍合格
                "engine_live_confirm": replace(last_good, gate="stopped", live_confirm=False),
                "engine_long_program": replace(last_good, gate="stopped", long_program=False)}[key]
    assert values == expected
    values, problems = values_for(RUNNING, missing)               # 没有上一次的合格值
    assert values.gate == "stopped" and len(problems) == 1
    if key == "engine_capital_usdt":
        assert values.capital_usdt is None
    if key == "engine_leverage_cap":
        assert values.leverage_cap == 1.0
    if key == "engine_live_confirm":
        assert values.live_confirm is False and values.long_program is True
    if key == "engine_long_program":
        assert values.long_program is False and values.live_confirm is True


def test_engine_values_never_raises_with_the_new_keys_either():
    def broken(key: str) -> Any:
        raise RuntimeError(f"no {key}")

    values, problems = engine_values(snapshot=RUNNING, config_get=broken, kernel_boot_id=BOOT_ID)
    assert len(problems) == 13 and values.gate == "stopped"       # 原来的四项加五个新键，再加第二阶段四个，各一条
    assert sorted(problems) == sorted(f"读不到配置项 {key}（RuntimeError）" for key in writer_module.CONFIG_KEYS)
    assert values == BridgeValues(gate="stopped", model="m1", trade_notional_usdt=10.0, capital_usdt=None,
                                  timeframe_short="30m", timeframe_long="2h", max_symbols=1, leverage_cap=1.0,
                                  live_confirm=False, long_program=False, kernel_boot_id=BOOT_ID)
    every_bad = {**good_config(), "engine_capital_usdt": Decimal("-1"), "engine_leverage_cap": 99,
                 "trade_notional_max_usdt": "x", "engine_live_confirm": "yes", "engine_long_program": 1}
    values, problems = values_for(RUNNING, every_bad)
    assert len(problems) == 5 and values.gate == "stopped"
    assert (values.capital_usdt, values.leverage_cap, values.live_confirm, values.long_program) == (
        None, 1.0, False, False)
    assert values.trade_notional_usdt == 20.0                     # 单笔金额自己合格（按后备上限 100 判）


def test_the_gate_is_never_running_with_a_problem_and_live_confirm_is_never_true_unless_exactly_true():
    """约定 §11 第 10 条：有不合格项时不许写出 running；配置不是恰好为真时不许写出 live_confirm = true。"""
    candidates = {
        "engine_live_confirm": [True, False, 1, "true", None, "missing"],
        "engine_long_program": [True, False, "on", "missing"],
        "engine_capital_usdt": [None, Decimal("100"), Decimal("0"), "missing"],
        "engine_leverage_cap": [Decimal("10"), Decimal("11"), "missing"],
        "trade_notional_max_usdt": [Decimal("100"), Decimal("10"), Decimal("5"), "missing"],
    }
    previous = values_for(RUNNING, {**good_config(), **P4_NOT_DEFAULT})[0]        # 上一次写成的：live_confirm 是真
    seen_running = seen_stopped = 0
    names = list(candidates)

    def walk(index: int, config: dict) -> None:
        nonlocal seen_running, seen_stopped
        if index < len(names):
            for choice in candidates[names[index]]:
                trial = dict(config)
                if choice == "missing" and isinstance(choice, str):
                    trial.pop(names[index])
                else:
                    trial[names[index]] = choice
                walk(index + 1, trial)
            return
        for last_good in (None, previous):
            values, problems = values_for(RUNNING, config, last_good=last_good)
            assert not (problems and values.gate == "running"), (config, problems)
            assert values.gate == ("stopped" if problems else "running")
            exactly_true = "engine_live_confirm" in config and config["engine_live_confirm"] is True
            assert values.live_confirm is exactly_true, config
            assert values.long_program is ("engine_long_program" in config and config["engine_long_program"] is True)
            seen_running += values.gate == "running"
            seen_stopped += values.gate == "stopped"

    walk(0, good_config())
    assert seen_running > 0 and seen_stopped > seen_running       # 两种结果都走到了


def test_the_notional_limit_follows_trade_notional_max_usdt():
    # 上限调低：原来合格的 60 不合格了，说明里是现在的上限
    last_good = values_for(RUNNING, {**good_config(), "trade_notional_usdt": Decimal("60")})[0]
    assert last_good.trade_notional_usdt == 60.0 and last_good.gate == "running"
    low = {**good_config(), "trade_notional_usdt": Decimal("60"), "trade_notional_max_usdt": Decimal("50")}
    values, problems = values_for(RUNNING, low, last_good=last_good)
    assert problems == ["单笔金额 60 不在 6 到 50 USDT 之间"] and values.gate == "stopped"
    assert values.trade_notional_usdt == 60.0                     # 回退值（上一次写成的），闸已停止所以不会生效
    assert values_for(RUNNING, low)[0].trade_notional_usdt == 10.0
    # 上限调高：150 合格了；恰好等于上限也合格
    high = {**good_config(), "trade_notional_usdt": Decimal("150"), "trade_notional_max_usdt": Decimal("200")}
    values, problems = values_for(RUNNING, high)
    assert problems == [] and values.trade_notional_usdt == 150.0 and values.gate == "running"
    for limit in (Decimal("6"), Decimal("50"), Decimal("10000"), 50, 50.0):
        at_limit = {**good_config(), "trade_notional_usdt": Decimal(str(limit)), "trade_notional_max_usdt": limit}
        values, problems = values_for(RUNNING, at_limit)
        assert problems == [] and values.trade_notional_usdt == float(limit), limit
    over = {**good_config(), "trade_notional_usdt": Decimal("50.01"), "trade_notional_max_usdt": Decimal("50")}
    assert values_for(RUNNING, over)[0].gate == "stopped"
    # 上限不写给引擎
    assert "trade_notional_max_usdt" not in BridgeValues.__dataclass_fields__


@pytest.mark.parametrize("bad", [Decimal("5.99"), Decimal("10000.01"), 0, -1, None, "100", True,
                                 Decimal("NaN"), Decimal("Infinity"), float("nan"), [100]])
def test_an_unusable_notional_limit_falls_back_to_one_hundred_and_closes_the_gate(bad):
    values, problems = values_for(RUNNING, {**good_config(), "trade_notional_max_usdt": bad})
    assert len(problems) == 1 and problems[0].startswith("单笔金额上限") and "100 USDT" in problems[0]
    assert values.gate == "stopped" and values.trade_notional_usdt == 20.0        # 20 按后备上限 100 仍合格，照写
    config = {**good_config(), "trade_notional_max_usdt": bad, "trade_notional_usdt": Decimal("150")}
    values, problems = values_for(RUNNING, config)
    assert len(problems) == 2 and problems[1] == "单笔金额 150 不在 6 到 100 USDT 之间"
    assert values.trade_notional_usdt == 10.0 and values.gate == "stopped"


async def test_the_four_items_reach_the_file_and_the_engine_rules_accept_them(world):
    """四项都不是缺省值的那一份 settings.json。环境变量 ``DMR_BRIDGE_EXPORT_DIR`` 有值时把写出的两个文件另存到
    那个目录下的 ``control/``，供主控用引擎自己的读取器核对（P4 约定 §9.1 的交叉核对；和 P3 那一条用的
    ``DMR_BRIDGE_DUMP_DIR`` 不是同一个变量，互不覆盖）。"""
    kernel_boot_id = bridge.new_kernel_boot_id()
    writer = world.make_writer(kernel_boot_id)
    world.state.snapshot = RUNNING
    world.config.update({"trade_notional_usdt": Decimal("12.5"), "trade_notional_max_usdt": Decimal("50"),
                         "engine_capital_usdt": Decimal("250.5"), "engine_leverage_cap": Decimal("3"),
                         "engine_live_confirm": True, "engine_long_program": True, "max_symbols": 7})
    assert (await world.poll((200, payload(two_members())))).valid is True
    await writer.start()

    settings, watchlist = world.settings(), world.watchlist()
    now = world.clock.now_ms()
    assert writer.status["settings_ok"] is True and writer.status["settings_problem"] is None
    assert settings == {"written_ms": now, "settings_version": 1, "gate": "running", "model": "m1",
                        "trade_notional_usdt": 12.5, "capital_usdt": 250.5, "timeframe_short": "30m",
                        "timeframe_long": "2h", "max_symbols": 7, "leverage_cap": 3.0, "live_confirm": True,
                        "long_program": True, "kernel_boot_id": kernel_boot_id,
                        "trade_notional_by_symbol": {}, "expected_leverage_max": None, "expected_margin_mode": None,
                        "expected_multi_assets": None}
    assert list(settings) == SETTINGS_KEYS                                        # 仍是 13 个键，顺序没变
    text = world.layout.settings.read_text(encoding="utf-8")
    assert '"capital_usdt": 250.5' in text and '"leverage_cap": 3.0' in text      # 数字，不是字符串
    assert '"live_confirm": true' in text and '"long_program": true' in text
    assert "trade_notional_max_usdt" not in text and "notional_max" not in text   # 上限不写给引擎
    assert engine_accepts_settings(settings) and engine_fresh(settings["written_ms"], now + 1000)
    assert engine_timeframes_valid(settings["timeframe_short"], settings["timeframe_long"])
    assert engine_accepts_watchlist(watchlist) and watchlist["valid"] is True
    assert asdict(writer.last_values) == {
        k: (tuple(sorted(settings[k].items())) if k == "trade_notional_by_symbol" else settings[k])
        for k in SETTINGS_KEYS[2:]}
    audits = await world.audits()
    assert audits[-1].after["capital_usdt"] == 250.5 and audits[-1].after["live_confirm"] is True
    await writer.stop()

    export_dir = os.environ.get("DMR_BRIDGE_EXPORT_DIR")
    if export_dir:
        target = Path(export_dir) / "control"
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(world.layout.settings, target / "settings.json")
        shutil.copyfile(world.layout.watchlist, target / "watchlist.json")
        assert read_json(target / "settings.json") == settings and read_json(target / "watchlist.json") == watchlist


@pytest.mark.parametrize("key, bad, word, kept", [
    ("engine_capital_usdt", Decimal("-1"), "投入资金", ("capital_usdt", 250.5)),
    ("engine_leverage_cap", Decimal("11"), "总杠杆上限", ("leverage_cap", 3.0)),
    ("engine_live_confirm", "true", "真实模式确认", ("live_confirm", False)),
    ("engine_long_program", 1, "启用长周期程序", ("long_program", False)),
])
async def test_an_invalid_new_item_is_written_as_stopped_and_recovers(world, key, bad, word, kept):
    world.state.snapshot = RUNNING
    world.config.update(P4_NOT_DEFAULT)
    assert await world.writer.write_now() is True
    good = world.settings()
    assert good["gate"] == "running" and good["settings_version"] == 1
    assert (good["capital_usdt"], good["leverage_cap"], good["live_confirm"], good["long_program"]) == (
        250.5, 3.0, True, True)

    world.clock.advance(1000)
    world.config[key] = bad
    assert await world.writer.write_now() is True                                 # 文件照写
    raw = world.settings()
    assert list(raw) == SETTINGS_KEYS and raw["written_ms"] == SAMPLE_NOW_MS + 1000
    assert raw["gate"] == "stopped"                                               # 闸强制已停止
    assert raw[kept[0]] == kept[1]                                                # 数回退到上一次的合格值，开关写假
    status = world.writer.status
    assert status["settings_written"] is True and status["settings_ok"] is False
    assert word in status["settings_problem"]                                     # 说明里有这一项
    alerts = world.alerts("bridge_settings_invalid")
    assert len(alerts) == 1 and alerts[0]["level"] is AlertLevel.CRITICAL and word in alerts[0]["message"]
    assert engine_accepts_settings(raw)                                           # 引擎照样读得进去（读到的是已停止）

    world.clock.advance(1000)
    world.config[key] = P4_NOT_DEFAULT[key]                                       # 改回合格值：恢复
    assert await world.writer.write_now() is True
    raw = world.settings()
    assert raw["gate"] == "running" and world.writer.status["settings_ok"] is True
    assert (raw["capital_usdt"], raw["leverage_cap"], raw["live_confirm"], raw["long_program"]) == (
        250.5, 3.0, True, True)
    assert len(world.alerts("bridge_write_recovered")) == 1


async def test_the_alert_names_the_current_notional_limit(world):
    world.state.snapshot = RUNNING
    world.config.update({"trade_notional_max_usdt": Decimal("50"), "trade_notional_usdt": Decimal("60")})
    assert await world.writer.write_now() is True
    assert world.settings()["gate"] == "stopped" and world.settings()["trade_notional_usdt"] == 10.0
    assert world.writer.status["settings_problem"] == "单笔金额 60 不在 6 到 50 USDT 之间"
    message = world.alerts("bridge_settings_invalid")[0]["message"]
    assert "（单笔金额是 6 到 50 USDT）" in message and "6 到 100" not in message
    world.config["trade_notional_max_usdt"] = Decimal("80")                       # 上限调高到 80：60 合格了
    assert await world.writer.write_now() is True
    assert world.settings()["gate"] == "running" and world.settings()["trade_notional_usdt"] == 60.0


async def test_config_changed_for_each_new_key_triggers_a_rewrite(world):
    await world.bus.start()
    await world.writer.start()
    assert world.settings()["written_ms"] == SAMPLE_NOW_MS
    changes = {"engine_capital_usdt": Decimal("400"), "engine_leverage_cap": Decimal("5"),
               "trade_notional_max_usdt": Decimal("10"), "engine_live_confirm": True, "engine_long_program": True}
    assert tuple(changes) == P4_KEYS
    for step, (key, value) in enumerate(changes.items(), start=1):
        world.clock.advance(1000)
        world.config[key] = value
        world.bus.publish(ConfigChanged(key=key, at_ms=world.clock.now_ms()))
        await eventually(lambda: world.settings()["written_ms"] == SAMPLE_NOW_MS + step * 1000)
    raw = world.settings()
    assert (raw["capital_usdt"], raw["leverage_cap"], raw["live_confirm"], raw["long_program"]) == (
        400.0, 5.0, True, True)
    # 上限调到 10：单笔金额 20 不合格了（所以这个键变了也要重写）
    assert world.writer.status["settings_ok"] is False
    assert world.writer.status["settings_problem"] == "单笔金额 20 不在 6 到 10 USDT 之间"

    world.clock.advance(1000)
    world.config["engine_leverage_cap"] = Decimal("2")
    world.bus.publish(ConfigChanged(key="engine_used", at_ms=world.clock.now_ms()))     # 不相干的键：不写
    world.bus.publish(ConfigChanged(key="live_confirm", at_ms=world.clock.now_ms()))    # 不带 engine_ 前缀：不写
    await world.bus.drain()
    await asyncio.sleep(0.05)
    assert world.settings()["written_ms"] == SAMPLE_NOW_MS + 5000 and world.settings()["leverage_cap"] == 5.0
    await world.writer.stop()
    await world.bus.stop()


# ====================================================================== 约定 §13.0 N5(3)、N5(4)：写入器的范围和配置定义一致


def test_the_writers_ranges_are_the_ranges_of_the_definitions():
    """写入器是最后一道检查，它自己抄了一份范围：这里钉住两边相等，改了定义忘了改写入器就会在这里失败。"""
    from dmr_kernel.core import configdefs

    notional_max = configdefs.DEFINITIONS["trade_notional_max_usdt"]
    leverage_cap = configdefs.DEFINITIONS["engine_leverage_cap"]
    capital = configdefs.DEFINITIONS["engine_capital_usdt"]
    assert writer_module._NOTIONAL_MAX_RANGE == (notional_max.min, notional_max.max) == (Decimal("6"), Decimal("10000"))
    assert writer_module._NOTIONAL_MAX_RANGE == configdefs.engine_range(notional_max)
    assert writer_module._LEVERAGE_CAP_RANGE == (leverage_cap.min, leverage_cap.max) == (Decimal("1"), Decimal("10"))
    assert writer_module._LEVERAGE_CAP_RANGE == configdefs.engine_range(leverage_cap)
    assert writer_module._CAPITAL_MIN == capital.min == Decimal("0.01") and capital.max is None
    assert configdefs.engine_range(capital) == (writer_module._CAPITAL_MIN, None)
    assert NOTIONAL_MIN == configdefs.ENGINE_NOTIONAL_MIN == configdefs.engine_range(
        configdefs.DEFINITIONS["trade_notional_usdt"])[0]
    assert NOTIONAL_MAX == notional_max.default                                    # 上限读不到时的后备值 = 上限的缺省值
    assert writer_module._MAX_SYMBOLS_LIMIT == configdefs.DEFINITIONS["max_symbols"].max


def test_capital_at_the_floor_passes_and_just_below_it_is_a_problem_that_names_the_floor():
    values, problems = values_for(RUNNING, {**good_config(), "engine_capital_usdt": Decimal("0.01")})
    assert problems == [] and values.capital_usdt == 0.01 and values.gate == "running"
    values, problems = values_for(RUNNING, {**good_config(), "engine_capital_usdt": Decimal("0.009")})
    assert problems == ["投入资金 Decimal('0.009') 不是空也不是正数（要填就不能小于 0.01 USDT）"]
    assert values.capital_usdt is None and values.gate == "stopped"

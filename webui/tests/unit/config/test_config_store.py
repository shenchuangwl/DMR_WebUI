"""core.config.ConfigStore：配置读写（W2b）。

覆盖：首次 load 写入初始值、重启后值保留、get/snapshot、set 的范围/跨字段/部署级开关校验、改动写 audit_log 并发布
ConfigChanged（同一事务）、describe 字段齐全、missing_for_live。
"""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from dmr_kernel.core import configdefs as cd
from dmr_kernel.core.config import ConfigChange, ConfigStore
from dmr_kernel.core.events import ConfigChanged
from dmr_kernel.core.types import Environment
from dmr_kernel.ledger import repo_audit, repo_config

D = Decimal


def make_store(ledger, bus, clock, env=Environment.STANDIN, *, deploy_switch=False) -> ConfigStore:
    return ConfigStore(ledger, bus, clock, env, deploy_switch=deploy_switch)


async def loaded(ledger, bus, clock, env=Environment.STANDIN, *, deploy_switch=False) -> ConfigStore:
    store = make_store(ledger, bus, clock, env, deploy_switch=deploy_switch)
    await store.load()
    return store


async def audit_rows(ledger):
    return await ledger.read(repo_audit.recent)


# ====================================================================== load


async def test_first_load_writes_the_standin_initial_values(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    rows = {r.key: r for r in await ledger.read(repo_config.load_all)}
    assert set(rows) == {k for k, d in cd.DEFINITIONS.items() if not d.engine_only}  # 每个定义的键都有一行
    assert store.snapshot() == cd.initial_values(Environment.STANDIN)
    # 账本里是 JSON 写法：Decimal 是字符串
    assert rows["trade_notional_usdt"].value == "10"
    assert rows["leverage"].value == 2
    assert rows["margin_mode"].value == "isolated"
    assert rows["takeover_symbols"].value == []
    assert {r.updated_by for r in rows.values()} == {"system"}
    assert {r.updated_ms for r in rows.values()} == {clock.now_ms()}
    # 初始化不是操作员的改动：不写审计、不发事件
    assert await audit_rows(ledger) == []


async def test_first_load_does_not_publish_config_changed(ledger, bus, clock, event_log):
    log = event_log(ConfigChanged)
    await loaded(ledger, bus, clock)
    assert await log.settle() == []


async def test_standin_has_nothing_missing_for_live(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    assert store.missing_for_live() == []


async def test_user_decided_items_are_stored_as_null_outside_the_standin(ledger, bus, clock):
    store = await loaded(ledger, bus, clock, Environment.TESTNET)
    required = [k for k, d in cd.DEFINITIONS.items() if d.required_for_live]
    assert required  # 定义表里确有「待你定」的项
    rows = {r.key: r for r in await ledger.read(repo_config.load_all)}
    for key in required:
        assert rows[key].value is None  # 行在、值为空
        assert store.get(key) is None
    assert sorted(store.missing_for_live()) == sorted(required)
    assert store.get("max_symbols") == 30  # 有通用默认值的项照常


async def test_restart_keeps_the_stored_values_and_their_types(ledger, bus, clock):
    first = await loaded(ledger, bus, clock)
    await first.set("trade_notional_usdt", "12.5", operator="alice")
    await first.set("leverage", 3, operator="alice")
    await first.set("margin_mode", "cross", operator="alice")
    await first.set("require_direction_match", False, operator="alice")
    await first.set("takeover_symbols", "btcusdt, ethusdt", operator="alice")
    expected = first.snapshot()
    second = await loaded(ledger, bus, clock)  # 新实例，同一账本
    assert second.snapshot() == expected
    assert second.get("trade_notional_usdt") == D("12.5") and isinstance(second.get("trade_notional_usdt"), Decimal)
    assert second.get("leverage") == 3 and second.get("require_direction_match") is False
    assert second.get("takeover_symbols") == ["BTCUSDT", "ETHUSDT"]


async def test_load_twice_does_not_overwrite_changes(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    await store.set("leverage", 4, operator="alice")
    await store.load()
    assert store.get("leverage") == 4


async def test_load_fills_in_only_the_missing_keys(ledger, bus, clock, raw):
    first = await loaded(ledger, bus, clock)
    await first.set("leverage", 5, operator="alice")
    raw.exec("DELETE FROM config_item WHERE key IN ('cooldown_bars', 'intent_ttl_s')")
    clock.advance(1000)
    second = await loaded(ledger, bus, clock)
    assert second.get("cooldown_bars") == 4 and second.get("intent_ttl_s") == 60  # 缺的补上初始值
    assert second.get("leverage") == 5  # 已有的不动
    rows = {r.key: r for r in await ledger.read(repo_config.load_all)}
    assert rows["cooldown_bars"].updated_ms == clock.now_ms() and rows["leverage"].updated_by == "alice"


async def test_load_ignores_stored_keys_that_are_not_defined(ledger, bus, clock, raw):
    await loaded(ledger, bus, clock)
    raw.exec("INSERT INTO config_item(key, value, updated_by, updated_ms) VALUES ('legacy_x', '1', 'old', 1)")
    store = await loaded(ledger, bus, clock)
    assert "legacy_x" not in store.snapshot()
    with pytest.raises(KeyError):
        store.get("legacy_x")
    assert raw.query("SELECT value FROM config_item WHERE key = 'legacy_x'") == [("1",)]  # 行原样保留


@pytest.mark.parametrize("key, stored", [
    ("leverage", "999"),              # 超出范围
    ("leverage", '"abc"'),            # 类型不对
    ("margin_mode", '"weird"'),       # 不在可选项里
    ("trade_notional_usdt", '"x"'),   # 不是数
    ("correction_signal", "true"),    # 首期只能为关
])
async def test_load_refuses_a_corrupt_stored_value(ledger, bus, clock, raw, key, stored):
    await loaded(ledger, bus, clock)
    raw.exec("UPDATE config_item SET value = ? WHERE key = ?", (stored, key))
    with pytest.raises(cd.ConfigError) as exc:
        await loaded(ledger, bus, clock)
    assert key in str(exc.value)  # 说明是哪一项出了问题


async def test_load_refuses_null_for_an_item_that_must_have_a_value(ledger, bus, clock, raw):
    await loaded(ledger, bus, clock)
    raw.exec("UPDATE config_item SET value = NULL WHERE key = 'max_symbols'")  # max_symbols 有通用默认值，不该为空
    with pytest.raises(cd.ConfigError) as exc:
        await loaded(ledger, bus, clock)
    assert "max_symbols" in str(exc.value)


# ====================================================================== get / snapshot


async def test_get_returns_typed_current_values(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    assert store.get("leverage") == 2
    assert store.get("trade_notional_usdt") == D("10")
    assert store.get("require_direction_match") is True
    assert store.get("margin_mode") == "isolated"
    assert store.get("takeover_symbols") == []


async def test_get_unknown_key_raises_keyerror(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    with pytest.raises(KeyError):
        store.get("no_such_key")


async def test_get_before_load_is_a_program_error_but_unknown_keys_are_still_keyerror(ledger, bus, clock):
    store = make_store(ledger, bus, clock)
    with pytest.raises(KeyError):
        store.get("no_such_key")
    with pytest.raises(RuntimeError):
        store.get("leverage")  # 已知的键，但还没 load
    with pytest.raises(RuntimeError):
        store.snapshot()


async def test_config_get_style_usage_via_bound_method(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    config_get = store.get  # 其它模块用 config_get: Callable[[str], Any] 接收它
    assert config_get("kline_ready_deadline_s") == 20


async def test_snapshot_and_get_return_copies(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    await store.set("takeover_symbols", ["BTCUSDT"], operator="alice")
    snap = store.snapshot()
    snap["leverage"] = 99
    snap["takeover_symbols"].append("HACKUSDT")
    got = store.get("takeover_symbols")
    got.append("OTHERUSDT")
    assert store.get("leverage") == 2
    assert store.get("takeover_symbols") == ["BTCUSDT"]
    assert store.snapshot()["takeover_symbols"] == ["BTCUSDT"]


# ====================================================================== set：范围与类型


@pytest.mark.parametrize("key, bad", [
    ("leverage", 0),
    ("leverage", 21),
    ("leverage", "abc"),
    ("leverage", 2.5),
    ("leverage", True),
    ("leverage", None),
    ("max_symbols", 36),
    ("max_symbols", 0),
    ("trade_notional_usdt", "0.5"),
    ("trade_notional_usdt", "abc"),
    ("trade_notional_usdt", 10_001),
    ("margin_mode", "weird"),
    ("timeframe_short", "7m"),
    ("require_direction_match", "maybe"),
    ("correction_signal", True),
    ("takeover_symbols", ["btc usdt!"]),
    ("no_such_key", 1),
])
async def test_set_rejects_invalid_values_and_changes_nothing(ledger, bus, clock, event_log, key, bad):
    store = await loaded(ledger, bus, clock)
    log = event_log(ConfigChanged)
    before = store.snapshot()
    stored_before = await ledger.read(repo_config.load_all)
    with pytest.raises(cd.ConfigError) as exc:
        await store.set(key, bad, operator="alice")
    assert str(exc.value)  # 有中文原因
    assert store.snapshot() == before
    assert await ledger.read(repo_config.load_all) == stored_before
    assert await audit_rows(ledger) == []
    assert await log.settle() == []


@pytest.mark.parametrize("key, given, expected", [
    ("leverage", 3, 3),
    ("leverage", "4", 4),
    ("trade_notional_usdt", "12.5", D("12.5")),
    ("trade_notional_usdt", D("20"), D("20")),
    ("trade_notional_usdt", 15, D("15")),
    ("margin_mode", "cross", "cross"),
    ("require_direction_match", "false", False),
    ("require_direction_match", False, False),
    ("takeover_symbols", "btcusdt, ethusdt", ["BTCUSDT", "ETHUSDT"]),
    ("takeover_symbols", ["BTCUSDT", "btcusdt"], ["BTCUSDT"]),
    ("max_symbols", 35, 35),
    ("max_symbols", 10, 10),
])
async def test_set_accepts_valid_values_and_normalizes_them(ledger, bus, clock, key, given, expected):
    store = await loaded(ledger, bus, clock)
    change = await store.set(key, given, operator="alice")
    assert change.new == expected and store.get(key) == expected
    assert type(store.get(key)) is type(expected)
    # 账本里也是这个值（重启后读到的一致）
    again = await loaded(ledger, bus, clock)
    assert again.get(key) == expected


async def test_set_requires_an_operator_name(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    with pytest.raises(ValueError):
        await store.set("leverage", 3, operator="")
    assert store.get("leverage") == 2


async def test_set_before_load_is_a_program_error(ledger, bus, clock):
    store = make_store(ledger, bus, clock)
    with pytest.raises(RuntimeError):
        await store.set("leverage", 3, operator="alice")


# ====================================================================== set：返回值、审计、事件


async def test_set_returns_the_change_with_apply_mode_text(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    change = await store.set("leverage", 3, operator="alice")
    assert isinstance(change, ConfigChange)
    assert (change.key, change.old, change.new) == ("leverage", 2, 3)
    assert change.applies == cd.APPLY_MODES["next_signal"]  # 中文说明，不是代码
    assert change.affects_existing is False
    change = await store.set("stop_trigger_price_type", "MARK_PRICE", operator="alice")
    assert (change.old, change.new) == ("CONTRACT_PRICE", "MARK_PRICE")
    assert change.applies == cd.APPLY_MODES["next_stop"] and change.affects_existing is True
    change = await store.set("timeframe_short", "5m", operator="alice")
    assert change.applies == cd.APPLY_MODES["restart"]
    change = await store.set("kline_delay_s", 5, operator="alice")
    assert change.applies == cd.APPLY_MODES["immediate"]


async def test_config_change_is_a_frozen_dataclass():
    change = ConfigChange(key="k", old=1, new=2, applies="立即生效", affects_existing=False)
    with pytest.raises(Exception):
        change.new = 3  # type: ignore[misc]


async def test_set_writes_audit_log_and_publishes_config_changed(ledger, bus, clock, event_log):
    store = await loaded(ledger, bus, clock)
    log = event_log(ConfigChanged)
    clock.advance(5_000)
    await store.set("leverage", 3, operator="alice")
    clock.advance(1_000)
    await store.set("trade_notional_usdt", "12.5", operator="bob")
    audits = list(reversed(await audit_rows(ledger)))  # 从旧到新
    assert [(a.operator, a.action, a.target, a.result) for a in audits] == [
        ("alice", "config.set", "leverage", "ok"), ("bob", "config.set", "trade_notional_usdt", "ok")]
    assert [a.at_ms for a in audits] == [clock.now_ms() - 1_000, clock.now_ms()]
    assert audits[0].before == {"value": 2} and audits[0].after == {"value": 3}
    assert audits[1].before == {"value": "10"} and audits[1].after == {"value": "12.5"}  # Decimal 在 JSON 里是字符串
    events = await log.settle()
    assert events == [ConfigChanged(key="leverage", at_ms=clock.now_ms() - 1_000),
                      ConfigChanged(key="trade_notional_usdt", at_ms=clock.now_ms())]
    stored = {r.key: r for r in await ledger.read(repo_config.load_all)}
    assert (stored["leverage"].value, stored["leverage"].updated_by, stored["leverage"].updated_ms) == \
           (3, "alice", clock.now_ms() - 1_000)


async def test_event_is_published_after_the_change_is_visible(ledger, bus, clock):
    """订阅者收到 ConfigChanged 时，get 已经是新值，账本也已落盘。"""
    store = await loaded(ledger, bus, clock)
    seen: list = []

    async def handler(event):
        stored = await ledger.read(repo_config.get_item, event.key)
        seen.append((store.get(event.key), stored.value))

    bus.subscribe(ConfigChanged, handler, name="probe")
    await bus.start()
    await store.set("leverage", 6, operator="alice")
    await bus.drain()
    assert seen == [(6, 6)]


async def test_setting_the_same_value_is_a_no_op(ledger, bus, clock, event_log):
    store = await loaded(ledger, bus, clock)
    log = event_log(ConfigChanged)
    change = await store.set("leverage", 2, operator="alice")
    assert (change.old, change.new) == (2, 2)
    change = await store.set("trade_notional_usdt", "10.0", operator="alice")  # 数值相同，写法不同
    assert change.old == change.new == D("10")
    assert await audit_rows(ledger) == []
    assert await log.settle() == []


async def test_set_audits_a_change_from_unset_on_non_standin_environments(ledger, bus, clock):
    store = await loaded(ledger, bus, clock, Environment.TESTNET)
    change = await store.set("leverage", 3, operator="alice")
    assert change.old is None and change.new == 3
    audit = (await audit_rows(ledger))[0]
    assert audit.before == {"value": None} and audit.after == {"value": 3}
    assert "leverage" not in store.missing_for_live()


async def test_audit_failure_rolls_back_the_value_and_nothing_is_published(ledger, bus, clock, event_log, monkeypatch):
    store = await loaded(ledger, bus, clock)
    log = event_log(ConfigChanged)

    def boom(*args, **kwargs):
        raise RuntimeError("审计写不进去")

    monkeypatch.setattr(repo_audit, "append", boom)
    with pytest.raises(RuntimeError, match="审计写不进去"):
        await store.set("leverage", 7, operator="alice")
    monkeypatch.undo()
    assert store.get("leverage") == 2  # 缓存没变
    assert (await ledger.read(repo_config.get_item, "leverage")).value == 2  # 账本也没变（同一事务回滚）
    assert await audit_rows(ledger) == []
    assert await log.settle() == []
    # 之后照常可以改
    await store.set("leverage", 7, operator="alice")
    assert store.get("leverage") == 7


# ====================================================================== set：跨字段


async def test_stop_band_a_must_be_below_b(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)  # A=1, B=5
    for bad in ("1", "0.9", "0.5"):
        with pytest.raises(cd.ConfigError) as exc:
            await store.set("init_stop_max_pct", bad, operator="alice")
        assert "A < B" in str(exc.value)
    for bad in ("5", "6", "20"):
        with pytest.raises(cd.ConfigError) as exc:
            await store.set("init_stop_min_pct", bad, operator="alice")
        assert "A < B" in str(exc.value)
    assert (store.get("init_stop_min_pct"), store.get("init_stop_max_pct")) == (D("1"), D("5"))
    await store.set("init_stop_max_pct", "6", operator="alice")  # 正例
    await store.set("init_stop_min_pct", "0.5", operator="alice")
    assert (store.get("init_stop_min_pct"), store.get("init_stop_max_pct")) == (D("0.5"), D("6"))


async def test_stop_band_b_must_stay_below_the_estimated_liquidation_distance(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)  # 杠杆 2，B=5
    for bad in (19, 20):  # 19 倍：强平约 4.76%；20 倍：4.5% —— B=5 都不够
        with pytest.raises(cd.ConfigError) as exc:
            await store.set("leverage", bad, operator="alice")
        assert "强平距离" in str(exc.value)
    assert store.get("leverage") == 2
    await store.set("leverage", 10, operator="alice")  # 强平约 9.5%，正例
    with pytest.raises(cd.ConfigError) as exc:
        await store.set("init_stop_max_pct", "9.5", operator="alice")  # 等于强平距离也不行
    assert "强平距离" in str(exc.value)
    await store.set("init_stop_max_pct", "9.4", operator="alice")
    assert store.get("init_stop_max_pct") == D("9.4")


async def test_takeover_notional_floor_must_be_below_ceiling(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)  # 5 / 200
    for bad in ("5", "4", "0"):
        with pytest.raises(cd.ConfigError) as exc:
            await store.set("takeover_max_notional", bad, operator="alice")
        assert "下限 < 上限" in str(exc.value)
    for bad in ("200", "300"):
        with pytest.raises(cd.ConfigError):
            await store.set("takeover_min_notional", bad, operator="alice")
    await store.set("takeover_max_notional", "100", operator="alice")
    await store.set("takeover_min_notional", "99.99", operator="alice")
    assert (store.get("takeover_min_notional"), store.get("takeover_max_notional")) == (D("99.99"), D("100"))


async def test_degraded_symbol_limit_cannot_exceed_the_normal_limit(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)  # 30 / 10
    with pytest.raises(cd.ConfigError) as exc:
        await store.set("max_symbols", 9, operator="alice")
    assert "降级" in str(exc.value)
    with pytest.raises(cd.ConfigError):
        await store.set("max_symbols_degraded", 31, operator="alice")
    await store.set("max_symbols", 10, operator="alice")  # 相等可以
    await store.set("max_symbols_degraded", 5, operator="alice")
    await store.set("max_symbols", 6, operator="alice")
    assert (store.get("max_symbols"), store.get("max_symbols_degraded")) == (6, 5)


async def test_short_timeframe_must_be_below_the_long_one(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)  # 15m / 1h
    for bad in ("1h", "2h", "4h"):
        with pytest.raises(cd.ConfigError) as exc:
            await store.set("timeframe_short", bad, operator="alice")
        assert "短周期必须小于长周期" in str(exc.value)
    for bad in ("15m", "5m"):
        with pytest.raises(cd.ConfigError):
            await store.set("timeframe_long", bad, operator="alice")
    await store.set("timeframe_long", "4h", operator="alice")
    await store.set("timeframe_short", "1h", operator="alice")
    assert (store.get("timeframe_short"), store.get("timeframe_long")) == ("1h", "4h")


async def test_cross_field_check_uses_the_new_snapshot_and_rejects_without_side_effects(ledger, bus, clock, event_log):
    store = await loaded(ledger, bus, clock)
    log = event_log(ConfigChanged)
    with pytest.raises(cd.ConfigError):
        await store.set("init_stop_max_pct", "0.9", operator="alice")
    assert await audit_rows(ledger) == []
    assert (await ledger.read(repo_config.get_item, "init_stop_max_pct")).value == "5"
    assert await log.settle() == []


async def test_concurrent_conflicting_sets_are_serialized(ledger, bus, clock):
    """两个单独看都合法、合起来违反 A < B 的修改同时到达：必须有一个被拒绝，最终配置满足约束。"""
    store = await loaded(ledger, bus, clock)  # A=1, B=5
    results = await asyncio.gather(
        store.set("init_stop_min_pct", "4", operator="alice"),   # 单看：4 < 5 合法
        store.set("init_stop_max_pct", "3", operator="bob"),     # 单看：1 < 3 合法
        return_exceptions=True)
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(errors) == 1 and isinstance(errors[0], cd.ConfigError)
    assert store.get("init_stop_min_pct") < store.get("init_stop_max_pct")
    assert cd.cross_field_problems(store.snapshot()) == []
    assert len(await audit_rows(ledger)) == 1  # 只有成功的那次留痕


async def test_unrelated_key_can_still_be_set_when_the_rest_is_consistent(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    await store.set("cooldown_bars", 8, operator="alice")
    assert store.get("cooldown_bars") == 8


# ====================================================================== set：部署级开关


@pytest.mark.parametrize("key, value", [
    ("m3_ai_tier", "shadow"),
    ("m3_exec_tier", "paper"),
    ("m3_master_switch", True),
    ("m3_form", "ai_proposal_sealed"),
    ("m3_max_notional_usdt", "100"),
    ("m3_max_symbols", 3),
])
async def test_model3_items_need_the_deploy_level_switch(ledger, bus, clock, event_log, key, value):
    off = await loaded(ledger, bus, clock, deploy_switch=False)
    log = event_log(ConfigChanged)
    before = off.get(key)
    with pytest.raises(cd.ConfigError) as exc:
        await off.set(key, value, operator="alice")
    assert "部署级开关" in str(exc.value)
    assert off.get(key) == before
    assert await audit_rows(ledger) == []
    assert await log.settle() == []
    on = await loaded(ledger, bus, clock, deploy_switch=True)
    change = await on.set(key, value, operator="alice")
    assert on.get(key) == change.new
    assert len(await audit_rows(ledger)) == 1


async def test_items_that_do_not_need_the_switch_are_unaffected_by_it(ledger, bus, clock):
    off = await loaded(ledger, bus, clock, deploy_switch=False)
    await off.set("leverage", 3, operator="alice")
    assert off.get("leverage") == 3


async def test_an_invalid_value_is_rejected_for_what_it_is_even_without_the_switch(ledger, bus, clock):
    off = await loaded(ledger, bus, clock, deploy_switch=False)
    with pytest.raises(cd.ConfigError) as exc:
        await off.set("m3_ai_tier", "bogus", operator="alice")
    assert "部署级开关" not in str(exc.value)  # 先校验取值，再看开关


# ====================================================================== describe / missing_for_live


DESCRIBE_FIELDS = {"key", "group", "label", "value", "default", "min", "max", "choices", "unit", "apply",
                   "affects_existing", "required_for_live", "requires_deploy_switch", "note"}


async def test_describe_has_every_field_for_every_item(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    items = store.describe()
    assert [i["key"] for i in items] == [k for k, d in cd.DEFINITIONS.items() if not d.engine_only]  # 按定义表的顺序，一项不缺
    for item in items:
        assert set(item) == DESCRIBE_FIELDS, item["key"]


async def test_describe_reflects_definitions_and_current_values(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    await store.set("leverage", 3, operator="alice")
    by_key = {i["key"]: i for i in store.describe()}
    lev = by_key["leverage"]
    assert lev["value"] == 3 and lev["default"] == 2  # default 是本环境的初始值
    assert (lev["min"], lev["max"], lev["unit"], lev["group"], lev["label"]) == (1, 20, "倍", "资金", "杠杆")
    assert lev["apply"] == cd.APPLY_MODES["next_signal"]  # 中文说明
    assert lev["required_for_live"] is True and lev["requires_deploy_switch"] is False
    assert lev["affects_existing"] is False and lev["note"]
    mm = by_key["margin_mode"]
    assert mm["choices"] == ("isolated", "cross") or list(mm["choices"]) == ["isolated", "cross"]
    assert by_key["stop_trigger_price_type"]["affects_existing"] is True
    assert by_key["m3_master_switch"]["requires_deploy_switch"] is True
    assert by_key["timeframe_short"]["apply"] == cd.APPLY_MODES["restart"]
    assert by_key["trade_notional_usdt"]["value"] == D("10") and by_key["trade_notional_usdt"]["min"] == D("1")
    assert all(i["apply"] in cd.APPLY_MODES.values() for i in by_key.values())


async def test_describe_shows_unset_items_as_none_outside_the_standin(ledger, bus, clock):
    store = await loaded(ledger, bus, clock, Environment.MAINNET_SHADOW)
    item = {i["key"]: i for i in store.describe()}["leverage"]
    assert item["value"] is None and item["default"] is None and item["required_for_live"] is True


async def test_describe_returns_copies(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    await store.set("takeover_symbols", ["BTCUSDT"], operator="alice")
    items = store.describe()
    entry = {i["key"]: i for i in items}["takeover_symbols"]
    entry["value"].append("HACKUSDT")
    entry["label"] = "被改了"
    assert store.get("takeover_symbols") == ["BTCUSDT"]
    assert {i["key"]: i for i in store.describe()}["takeover_symbols"]["label"] != "被改了"


async def test_missing_for_live_shrinks_as_items_are_decided(ledger, bus, clock):
    store = await loaded(ledger, bus, clock, Environment.TESTNET)
    missing = store.missing_for_live()
    assert "leverage" in missing and "trade_notional_usdt" in missing
    await store.set("leverage", 3, operator="alice")
    await store.set("trade_notional_usdt", "20", operator="alice")
    now_missing = store.missing_for_live()
    assert "leverage" not in now_missing and "trade_notional_usdt" not in now_missing
    assert set(now_missing) == set(missing) - {"leverage", "trade_notional_usdt"}

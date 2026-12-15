"""core.config.ConfigStore 在引擎环境下的行为（P4 §2.3、§2.4），以及缺省环境下五个新键「不存在」的凭据。

缺省环境的凭据主要在 ``test_config_store.py``（除约定 §13 N1 允许的两处等号右边外一个字没改）；这里另加几条：
缺省环境不写新键、不列新键、不能取、不能改，加载之前 ``get`` 的先后没变。
"""
from __future__ import annotations

import logging
from decimal import Decimal

import pytest

from dmr_kernel.core import configdefs as cd
from dmr_kernel.core.config import ConfigChange, ConfigStore
from dmr_kernel.core.events import ConfigChanged
from dmr_kernel.core.types import Environment
from dmr_kernel.ledger import repo_audit, repo_config

D = Decimal

NEW_KEYS = ["engine_capital_usdt", "engine_leverage_cap", "trade_notional_max_usdt", "engine_live_confirm",
            "engine_long_program"]
# 第二阶段（约定 §2.7）：再追加 9 个 engine_only 的键
S2_KEYS = ["trade_notional_by_symbol", "engine_expected_leverage_max", "engine_expected_margin_mode",
           "engine_expected_multi_assets", "engine_alert_list_empty_min", "engine_alert_rules_stale_h",
           "engine_alert_cycle_overdue_min", "engine_alert_consecutive_cycles", "engine_alert_backfill_cycles"]
OLD_KEYS = [k for k, d in cd.DEFINITIONS.items() if not d.engine_only]
DESCRIBE_FIELDS = ["key", "group", "label", "value", "default", "min", "max", "choices", "unit", "apply",
                   "affects_existing", "required_for_live", "requires_deploy_switch", "note"]
ENGINE_FIELDS = DESCRIBE_FIELDS + ["engine_used", "editable_by", "nullable", "engine_only", "effective",
                                   "kind"]                                  # 第二阶段 K-1 第 6 条：第 20 个键
DEFAULT_ENVS = [Environment.STANDIN, Environment.TESTNET, Environment.MAINNET_SHADOW, Environment.MAINNET_LIVE]


def make_store(ledger, bus, clock, env=Environment.ENGINE, *, deploy_switch=False) -> ConfigStore:
    return ConfigStore(ledger, bus, clock, env, deploy_switch=deploy_switch)


async def loaded(ledger, bus, clock, env=Environment.ENGINE, *, deploy_switch=False) -> ConfigStore:
    store = make_store(ledger, bus, clock, env, deploy_switch=deploy_switch)
    await store.load()
    return store


async def audit_rows(ledger):
    return await ledger.read(repo_audit.recent)


async def stored(ledger) -> dict:
    return {r.key: r.value for r in await ledger.read(repo_config.load_all)}


async def refused(store, key, value, operator="dev1") -> str:
    with pytest.raises(cd.ConfigError) as caught:
        await store.set(key, value, operator=operator)
    return str(caught.value)


# ====================================================================== 引擎环境：load


async def test_a_fresh_ledger_loaded_in_the_engine_environment(ledger, bus, clock, event_log):
    log = event_log(ConfigChanged)
    store = await loaded(ledger, bus, clock)
    rows = {r.key: r for r in await ledger.read(repo_config.load_all)}
    assert set(rows) == set(cd.DEFINITIONS) and len(rows) == 82            # 68 个已有键 + 5 个新键 + 第二阶段 9 个
    assert store.snapshot() == cd.initial_values(Environment.ENGINE)
    assert (store.get("timeframe_short"), store.get("timeframe_long")) == ("30m", "2h")
    assert store.get("trade_notional_usdt") == D("10") and store.get("max_symbols") == 30
    assert store.get("engine_capital_usdt") is None
    assert store.get("engine_leverage_cap") == D("10") and store.get("trade_notional_max_usdt") == D("100")
    assert store.get("engine_live_confirm") is False and store.get("engine_long_program") is False
    # 账本里的写法：Decimal 是字符串，空是 SQL NULL，布尔是布尔
    assert rows["trade_notional_usdt"].value == "10" and rows["engine_leverage_cap"].value == "10"
    assert rows["trade_notional_max_usdt"].value == "100" and rows["engine_capital_usdt"].value is None
    assert rows["engine_live_confirm"].value is False and rows["engine_long_program"].value is False
    assert rows["timeframe_short"].value == "30m" and rows["timeframe_long"].value == "2h"
    assert {r.updated_by for r in rows.values()} == {"system"}
    assert await audit_rows(ledger) == [] and await log.settle() == []     # 初始化不留审计、不发事件


async def test_engine_initial_values_are_only_written_once(ledger, bus, clock):
    """引擎初值只在全新的数据目录第一次加载时写入；以后加载不覆盖已有的值。"""
    first = await loaded(ledger, bus, clock)
    await first.set("timeframe_long", "4h", operator="dev1")
    await first.set("engine_live_confirm", True, operator="dev1")
    await first.set("engine_capital_usdt", "500", operator="dev1")
    again = await loaded(ledger, bus, clock)
    assert again.get("timeframe_long") == "4h" and again.get("timeframe_short") == "30m"
    assert again.get("engine_live_confirm") is True                         # 内核重启不清真实模式确认（§2.6）
    assert again.get("engine_capital_usdt") == D("500")


async def test_a_ledger_first_loaded_in_default_mode_gets_only_the_missing_keys_in_engine_mode(ledger, bus, clock):
    """先以替身环境建的账本（周期是 15m / 1h，单笔金额 10）再以引擎环境加载：只补五个新键，已有的不动。"""
    await loaded(ledger, bus, clock, Environment.STANDIN)
    assert set(await stored(ledger)) == set(OLD_KEYS)
    store = await loaded(ledger, bus, clock, Environment.ENGINE)
    assert set(await stored(ledger)) == set(cd.DEFINITIONS)
    assert (store.get("timeframe_short"), store.get("timeframe_long")) == ("15m", "1h")
    assert store.get("engine_leverage_cap") == D("10") and store.get("engine_live_confirm") is False


async def test_a_stored_empty_capital_decodes_as_empty_and_other_empty_new_keys_refuse_to_load(ledger, bus, clock, raw):
    store = await loaded(ledger, bus, clock)
    await store.set("engine_capital_usdt", "300", operator="dev1")
    raw.exec("UPDATE config_item SET value = NULL WHERE key = 'engine_capital_usdt'")
    assert (await loaded(ledger, bus, clock)).get("engine_capital_usdt") is None
    raw.exec("UPDATE config_item SET value = NULL WHERE key = 'engine_leverage_cap'")
    with pytest.raises(cd.ConfigError) as caught:
        await loaded(ledger, bus, clock)
    assert "engine_leverage_cap" in str(caught.value) and "为空" in str(caught.value)


# ====================================================================== 引擎环境：describe


async def test_engine_describe_lists_every_key_with_nineteen_fields(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    items = store.describe()
    assert [i["key"] for i in items] == list(cd.DEFINITIONS) and len(items) == 82
    for item in items:
        assert list(item) == ENGINE_FIELDS, item["key"]                      # 14 个原有键在前，5 个新键在后
        defn = cd.DEFINITIONS[item["key"]]
        assert item["engine_used"] is defn.engine_used and item["engine_only"] is defn.engine_only
        assert item["editable_by"] == list(defn.editable_by) and type(item["editable_by"]) is list
        assert item["nullable"] is defn.nullable
        assert item["effective"] is None                                    # 由接口层填
        assert item["value"] == store.get(item["key"])
    assert sum(1 for i in items if i["engine_used"]) == 31
    assert [i["key"] for i in items if i["engine_only"]] == NEW_KEYS + S2_KEYS
    assert [i["key"] for i in items if i["editable_by"] == ["developer", "investor"]] == [
        "trade_notional_usdt", "engine_capital_usdt", "trade_notional_by_symbol"]
    assert [i["key"] for i in items if i["nullable"]] == ["engine_capital_usdt", "engine_expected_leverage_max",
                                                           "engine_expected_margin_mode", "engine_expected_multi_assets"]


async def test_engine_describe_uses_engine_defaults_ranges_and_apply_texts(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    by_key = {i["key"]: i for i in store.describe()}
    notional = by_key["trade_notional_usdt"]
    assert notional["default"] == D("10") and notional["value"] == D("10")
    assert (notional["min"], notional["max"]) == (D("6"), D("100"))          # 上限是「单笔金额上限」的现值
    assert notional["apply"] == cd.ENGINE_APPLY_MODES["engine_next_open"]
    assert notional["note"] == cd.ENGINE_NOTES["trade_notional_usdt"] and notional["unit"] == "USDT"
    assert (by_key["timeframe_short"]["default"], by_key["timeframe_long"]["default"]) == ("30m", "2h")
    assert by_key["timeframe_short"]["apply"] == by_key["timeframe_long"]["apply"] == (
        "立即写给引擎：没有持仓的币下一轮起用新周期，有持仓的币平仓后才换")
    assert by_key["timeframe_short"]["note"] == (        # X1 §11 V13 (6)（TP1）
        "短周期可以设到 2h，但要先把长周期改成 4h（短周期必须小于长周期）；页面上长周期最长 4h，所以短周期 4h 现在设不了。"
        "设为 2h 时按本机整点触发，本机是 +07 时比 K 线收盘晚 1 小时（原策略的现有行为）")
    assert by_key["timeframe_short"]["choices"] == list(cd.TIMEFRAMES)
    assert by_key["max_symbols"]["apply"] == "引擎下一轮起生效"
    assert (by_key["max_symbols"]["min"], by_key["max_symbols"]["max"], by_key["max_symbols"]["default"]) == (1, 35, 30)
    capital = by_key["engine_capital_usdt"]
    assert (capital["value"], capital["default"], capital["min"], capital["max"]) == (None, None, D("0.01"), None)
    assert capital["apply"] == "引擎下一轮起生效" and capital["group"] == "引擎" and capital["label"] == "投入资金"
    leverage = by_key["engine_leverage_cap"]
    assert (leverage["value"], leverage["default"], leverage["min"], leverage["max"]) == (D("10"), D("10"), D("1"), D("10"))
    assert leverage["apply"] == "引擎下一轮起生效" and leverage["unit"] == "倍"
    limit = by_key["trade_notional_max_usdt"]
    assert (limit["value"], limit["min"], limit["max"]) == (D("100"), D("6"), D("10000"))
    assert limit["apply"] == "立即生效（只在内核一侧：收紧单笔金额的上限）"
    assert by_key["engine_live_confirm"]["apply"] == cd.ENGINE_APPLY_MODES["engine_restart"]
    assert by_key["engine_live_confirm"]["value"] is False and by_key["engine_live_confirm"]["default"] is False
    assert by_key["engine_long_program"]["apply"] == "只对以长周期程序启动的引擎有效，引擎下次启动时生效"
    # 没有引擎模式文字的项沿用原来的；不使用的项照样列出（页面按 engine_used 决定显示不显示）
    assert by_key["heartbeat_s"]["apply"] == "内核重启后生效" and by_key["heartbeat_s"]["engine_used"] is True
    assert by_key["kline_delay_s"]["apply"] == "立即生效"
    assert by_key["leverage"]["engine_used"] is False and by_key["leverage"]["value"] is None
    assert by_key["leverage"]["note"] == cd.DEFINITIONS["leverage"].note


async def test_engine_describe_follows_the_current_notional_limit(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    await store.set("trade_notional_max_usdt", "50", operator="dev1")
    by_key = {i["key"]: i for i in store.describe()}
    assert (by_key["trade_notional_usdt"]["min"], by_key["trade_notional_usdt"]["max"]) == (D("6"), D("50"))
    assert by_key["trade_notional_max_usdt"]["value"] == D("50")


# ====================================================================== 引擎环境：set 被拒（TV-39）


@pytest.mark.parametrize("key, bad, text", [
    ("trade_notional_usdt", "5.99", "单笔名义金额 不能小于 6USDT"),
    ("trade_notional_usdt", 5, "单笔名义金额 不能小于 6USDT"),
    ("trade_notional_usdt", "0.5", "单笔名义金额 不能小于 1USDT"),
    ("trade_notional_usdt", "100.01", "单笔名义金额 的新值与其它配置冲突：单笔金额不能大于单笔金额上限（现在是 100 USDT）"),
    ("trade_notional_usdt", 10_001, "单笔名义金额 不能大于 10000USDT"),
    ("trade_notional_usdt", None, "单笔名义金额 不能为空"),
    ("trade_notional_usdt", "abc", "无法解析为数值：'abc'"),
    ("trade_notional_max_usdt", "9.99", "单笔金额上限 的新值与其它配置冲突：单笔金额上限不能小于现在的单笔金额（10 USDT），请先调低单笔金额"),
    ("trade_notional_max_usdt", "5", "单笔金额上限 不能小于 6USDT"),
    ("trade_notional_max_usdt", "10001", "单笔金额上限 不能大于 10000USDT"),
    ("trade_notional_max_usdt", None, "单笔金额上限 不能为空"),
    ("engine_capital_usdt", "0", "投入资金 不能小于 0.01USDT"),
    ("engine_capital_usdt", "-1", "投入资金 不能小于 0.01USDT"),
    ("engine_capital_usdt", "NaN", "无法解析为数值（不能是 NaN 或无穷大）：'NaN'"),
    ("engine_leverage_cap", "0.99", "总杠杆上限 不能小于 1倍"),
    ("engine_leverage_cap", "10.5", "总杠杆上限 不能大于 10倍"),
    ("engine_leverage_cap", None, "总杠杆上限 不能为空"),
    ("engine_live_confirm", "maybe", "真实模式确认 需要是或否"),
    ("engine_live_confirm", None, "真实模式确认 不能为空"),
    ("engine_long_program", 2, "启用长周期程序 需要是或否"),
    ("max_symbols", 36, "持仓合约数上限 不能大于 35个"),
    ("max_symbols", 0, "持仓合约数上限 不能小于 1个"),
    ("timeframe_short", "7m", "短周期（入场） 只能取 1m, 3m, 5m, 15m, 30m, 1h, 2h, 4h"),
    ("timeframe_short", "2h", "短周期（入场） 的新值与其它配置冲突：短周期必须小于长周期"),
    ("timeframe_long", "30m", "长周期（定方向） 的新值与其它配置冲突：短周期必须小于长周期"),
    ("leverage", 3, "杠杆 在引擎模式下不使用，不能修改"),
    ("max_symbols_degraded", 5, "仅轮询降级时的上限 在引擎模式下不使用，不能修改"),
    ("m3_ai_tier", "shadow", "AI 档 在引擎模式下不使用，不能修改"),
    ("no_such_item", 1, "未知的配置项：no_such_item"),
])
async def test_engine_set_rejects_and_changes_nothing(ledger, bus, clock, event_log, key, bad, text):
    store = await loaded(ledger, bus, clock)
    log = event_log(ConfigChanged)
    before = store.snapshot()
    stored_before = await ledger.read(repo_config.load_all)
    assert await refused(store, key, bad) == text
    assert store.snapshot() == before                                       # 缓存没变
    assert await ledger.read(repo_config.load_all) == stored_before         # 账本没变
    assert await audit_rows(ledger) == []                                   # 没有审计
    assert await log.settle() == []                                         # 没有事件


async def test_engine_set_refuses_unused_keys_even_with_the_deploy_switch(ledger, bus, clock):
    store = await loaded(ledger, bus, clock, deploy_switch=True)
    assert await refused(store, "m3_master_switch", True) == "模型 3 总闸 在引擎模式下不使用，不能修改"
    assert await audit_rows(ledger) == []


# ====================================================================== 引擎环境：set 成功（TV-38）


async def test_engine_set_leaves_one_audit_row_with_operator_before_and_after(ledger, bus, clock, event_log):
    store = await loaded(ledger, bus, clock)
    log = event_log(ConfigChanged)
    clock.advance(5_000)
    change = await store.set("trade_notional_usdt", "25", operator="inv1")
    assert change == ConfigChange(key="trade_notional_usdt", old=D("10"), new=D("25"),
                                  applies=cd.ENGINE_APPLY_MODES["engine_next_open"], affects_existing=False)
    assert store.get("trade_notional_usdt") == D("25")
    rows = await audit_rows(ledger)
    assert len(rows) == 1
    row = rows[0]
    assert (row.action, row.target, row.operator, row.at_ms) == ("config.set", "trade_notional_usdt", "inv1",
                                                                 clock.now_ms())
    assert row.before == {"value": "10"} and row.after == {"value": "25"}
    record = {r.key: r for r in await ledger.read(repo_config.load_all)}["trade_notional_usdt"]
    assert (record.value, record.updated_by, record.updated_ms) == ("25", "inv1", clock.now_ms())
    events = await log.settle()
    assert [(e.key, e.at_ms) for e in events] == [("trade_notional_usdt", clock.now_ms())]


@pytest.mark.parametrize("key, given, expected, applies", [
    ("trade_notional_usdt", "6", D("6"), "engine_next_open"),
    ("trade_notional_usdt", 100, D("100"), "engine_next_open"),
    ("engine_capital_usdt", "0.01", D("0.01"), "engine_next_cycle"),
    ("engine_capital_usdt", "2500.75", D("2500.75"), "engine_next_cycle"),
    ("engine_leverage_cap", "1", D("1"), "engine_next_cycle"),
    ("engine_leverage_cap", 3.5, D("3.5"), "engine_next_cycle"),
    ("trade_notional_max_usdt", "10", D("10"), "engine_immediate"),
    ("trade_notional_max_usdt", 10000, D("10000"), "engine_immediate"),
    ("engine_live_confirm", True, True, "engine_restart"),
    ("engine_live_confirm", "true", True, "engine_restart"),
    ("engine_long_program", "on", True, "engine_long_start"),
    ("max_symbols", 35, 35, "engine_next_cycle"),
    ("timeframe_short", "1h", "1h", "engine_timeframe"),
    ("timeframe_long", "4h", "4h", "engine_timeframe"),
])
async def test_engine_set_accepts_normalizes_and_reports_the_engine_apply_text(ledger, bus, clock, key, given,
                                                                               expected, applies):
    store = await loaded(ledger, bus, clock)
    change = await store.set(key, given, operator="dev1")
    assert change.new == expected and type(change.new) is type(expected)
    assert change.applies == cd.ENGINE_APPLY_MODES[applies]
    assert store.get(key) == expected
    again = await loaded(ledger, bus, clock)                                # 重启后读到的一致
    assert again.get(key) == expected and type(again.get(key)) is type(expected)
    assert len(await audit_rows(ledger)) == 1


async def test_engine_set_of_a_key_without_an_engine_apply_text_keeps_the_old_text(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    assert (await store.set("kline_delay_s", 7, operator="dev1")).applies == "立即生效"
    assert (await store.set("heartbeat_s", 45, operator="dev1")).applies == "内核重启后生效"


async def test_engine_set_to_the_same_value_leaves_no_trace(ledger, bus, clock, event_log):
    store = await loaded(ledger, bus, clock)
    log = event_log(ConfigChanged)
    for key, same in (("trade_notional_usdt", "10"), ("trade_notional_usdt", D("10.00")), ("timeframe_short", "30m"),
                      ("engine_capital_usdt", None), ("engine_leverage_cap", 10), ("engine_live_confirm", False),
                      ("engine_long_program", "false"), ("max_symbols", 30)):
        change = await store.set(key, same, operator="dev1")
        assert change.old == change.new, key
    assert await audit_rows(ledger) == [] and await log.settle() == []
    assert {r.updated_by for r in await ledger.read(repo_config.load_all)} == {"system"}


async def test_the_nullable_item_can_be_set_emptied_and_set_again(ledger, bus, clock, event_log):
    store = await loaded(ledger, bus, clock)
    log = event_log(ConfigChanged)
    assert (await store.set("engine_capital_usdt", "500", operator="inv1")).new == D("500")
    assert (await stored(ledger))["engine_capital_usdt"] == "500"
    emptied = await store.set("engine_capital_usdt", None, operator="inv1")
    assert (emptied.old, emptied.new) == (D("500"), None) and store.get("engine_capital_usdt") is None
    assert (await stored(ledger))["engine_capital_usdt"] is None            # 账本里是空（SQL NULL），行还在
    assert (await loaded(ledger, bus, clock)).get("engine_capital_usdt") is None
    restored = await store.set("engine_capital_usdt", "800.5", operator="dev1")
    assert (restored.old, restored.new) == (None, D("800.5"))
    rows = list(reversed(await audit_rows(ledger)))
    assert [(r.operator, r.before, r.after) for r in rows] == [
        ("inv1", {"value": None}, {"value": "500"}),
        ("inv1", {"value": "500"}, {"value": None}),                        # 由有值改为空：after 是 {"value": null}
        ("dev1", {"value": None}, {"value": "800.5"}),
    ]
    assert all(r.action == "config.set" and r.target == "engine_capital_usdt" for r in rows)
    assert [e.key for e in await log.settle()] == ["engine_capital_usdt"] * 3


# ====================================================================== 引擎环境：跨项


async def test_the_notional_and_its_limit_move_only_in_a_consistent_order(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    # 想把单笔金额调到 150：先调高上限
    assert "单笔金额不能大于单笔金额上限（现在是 100 USDT）" in await refused(store, "trade_notional_usdt", 150)
    await store.set("trade_notional_max_usdt", 200, operator="dev1")
    await store.set("trade_notional_usdt", 150, operator="inv1")
    assert store.get("trade_notional_usdt") == D("150")
    # 想把上限调回 100：先调低单笔金额
    assert await refused(store, "trade_notional_max_usdt", 100) == (
        "单笔金额上限 的新值与其它配置冲突：单笔金额上限不能小于现在的单笔金额（150 USDT），请先调低单笔金额")
    await store.set("trade_notional_usdt", 100, operator="inv1")
    await store.set("trade_notional_max_usdt", 100, operator="dev1")        # 恰好相等：可以
    assert (store.get("trade_notional_usdt"), store.get("trade_notional_max_usdt")) == (D("100"), D("100"))


async def test_lowering_max_symbols_below_the_hidden_degraded_limit_works_in_engine_mode(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    assert store.get("max_symbols_degraded") == 10                          # 引擎模式不用也不显示的那一项
    change = await store.set("max_symbols", 5, operator="dev1")
    assert change.new == 5 and store.get("max_symbols") == 5
    assert change.applies == "引擎下一轮起生效"
    await store.set("max_symbols", 1, operator="dev1")
    assert store.get("max_symbols") == 1 and store.get("max_symbols_degraded") == 10


async def test_default_mode_still_blocks_max_symbols_below_the_degraded_limit(ledger, bus, clock):
    store = await loaded(ledger, bus, clock, Environment.STANDIN)
    assert await refused(store, "max_symbols", 5) == "持仓合约数上限 的新值与其它配置冲突：仅轮询降级时的上限不能大于持仓合约数上限"
    assert store.get("max_symbols") == 30


async def test_timeframes_must_stay_in_order_in_engine_mode(ledger, bus, clock):
    store = await loaded(ledger, bus, clock)
    assert "短周期必须小于长周期" in await refused(store, "timeframe_short", "4h")
    await store.set("timeframe_long", "4h", operator="dev1")
    await store.set("timeframe_short", "2h", operator="dev1")               # 2h / 4h：允许（§2.7 只写说明，不限制）
    assert (store.get("timeframe_short"), store.get("timeframe_long")) == ("2h", "4h")


# ====================================================================== 缺省环境：五个新键不存在


@pytest.mark.parametrize("env", DEFAULT_ENVS)
async def test_default_mode_load_writes_no_new_keys_and_describe_is_unchanged(ledger, bus, clock, env):
    store = await loaded(ledger, bus, clock, env)
    assert list(await stored(ledger)) == sorted(OLD_KEYS) and len(OLD_KEYS) == 68       # 账本里没有多出五行
    assert list(store.snapshot()) == sorted(OLD_KEYS)
    assert store.snapshot() == cd.initial_values(env)
    items = store.describe()
    assert [i["key"] for i in items] == OLD_KEYS and len(items) == 68
    for item in items:
        assert list(item) == DESCRIBE_FIELDS, item["key"]                   # 14 个键，一个不多一个不少
        defn = cd.DEFINITIONS[item["key"]]
        assert item["apply"] == cd.APPLY_MODES[defn.apply] and item["note"] == defn.note
        assert (item["min"], item["max"]) == (defn.min, defn.max)
        assert item["default"] == defn.initial(env)
    by_key = {i["key"]: i for i in items}
    assert by_key["timeframe_short"]["default"] == "15m" and by_key["timeframe_short"]["apply"] == "内核重启后生效"
    assert by_key["timeframe_short"]["note"] == ""
    assert (by_key["trade_notional_usdt"]["min"], by_key["trade_notional_usdt"]["max"]) == (D("1"), D("10000"))
    assert by_key["trade_notional_usdt"]["apply"] == "下一个信号起生效（不影响已有持仓）"
    assert by_key["trade_notional_usdt"]["note"] == "待你定（DMR 现值 10）"


async def test_default_mode_ledger_describe_and_definitions_agree_minus_the_five_engine_only_keys(ledger, bus, clock):
    """约定 §13 N1 的含义没变：缺省模式下账本的键、describe() 的键相等，并且恰好比 DEFINITIONS 少五个 engine_only 的键。
    （/config 的键同样相等，三者一起比的那一条在 tests/unit/api/test_api_config_default_keys.py。）"""
    store = await loaded(ledger, bus, clock, Environment.STANDIN)
    ledger_keys = set(await stored(ledger))
    described = {i["key"] for i in store.describe()}
    assert ledger_keys == described == set(store.snapshot())
    assert set(cd.DEFINITIONS) - ledger_keys == set(NEW_KEYS + S2_KEYS) and len(set(cd.DEFINITIONS) - ledger_keys) == 14
    assert ledger_keys < set(cd.DEFINITIONS)
    assert {k for k, d in cd.DEFINITIONS.items() if d.engine_only} == set(NEW_KEYS + S2_KEYS)


@pytest.mark.parametrize("key", NEW_KEYS)
async def test_default_mode_get_and_set_treat_a_new_key_as_unknown(ledger, bus, clock, event_log, key):
    store = await loaded(ledger, bus, clock, Environment.STANDIN)
    log = event_log(ConfigChanged)
    with pytest.raises(KeyError) as caught:
        store.get(key)
    assert caught.value.args == (key,)
    stored_before = await ledger.read(repo_config.load_all)
    value = cd.DEFINITIONS[key].default if cd.DEFINITIONS[key].default is not None else "100"
    assert await refused(store, key, value, operator="alice") == f"未知的配置项：{key}"
    with pytest.raises(cd.ConfigError) as unknown:                           # 和真正不存在的键是同一句话
        await store.set("no_such_item", 1, operator="alice")
    assert str(unknown.value) == "未知的配置项：no_such_item"
    assert await ledger.read(repo_config.load_all) == stored_before
    assert await audit_rows(ledger) == [] and await log.settle() == []
    assert key not in store.snapshot() and key not in {i["key"] for i in store.describe()}


async def test_default_mode_before_load_known_keys_are_a_program_error_and_new_keys_are_keyerror(ledger, bus, clock):
    store = make_store(ledger, bus, clock, Environment.STANDIN)
    with pytest.raises(RuntimeError):
        store.get("leverage")                                               # 已知的键，但还没 load：先后没变
    with pytest.raises(RuntimeError):
        store.get("trade_notional_usdt")
    for key in NEW_KEYS:
        with pytest.raises(KeyError):
            store.get(key)                                                  # 缺省模式下它和未知键一样
    with pytest.raises(KeyError):
        store.get("no_such_key")


async def test_engine_mode_before_load_new_keys_are_a_program_error_like_any_known_key(ledger, bus, clock):
    store = make_store(ledger, bus, clock, Environment.ENGINE)
    for key in ("leverage", *NEW_KEYS):
        with pytest.raises(RuntimeError):
            store.get(key)
    with pytest.raises(KeyError):
        store.get("no_such_key")


async def test_default_mode_ignores_engine_only_rows_left_in_the_ledger(ledger, bus, clock, caplog):
    """同一个账本先被引擎环境加载过（多了五行），再以缺省环境加载：五行原样留着，但不进缓存、不列出。"""
    engine_store = await loaded(ledger, bus, clock, Environment.ENGINE)
    await engine_store.set("engine_live_confirm", True, operator="dev1")
    with caplog.at_level(logging.WARNING, logger="dmr_kernel.core.config"):
        store = await loaded(ledger, bus, clock, Environment.STANDIN)
    warned = [r.getMessage() for r in caplog.records if "只在引擎模式使用的配置项" in r.getMessage()]
    assert sorted(warned) == sorted(f"账本里有只在引擎模式使用的配置项 {key}，已忽略（行原样保留）"
                                    for key in NEW_KEYS + S2_KEYS)
    assert list(store.snapshot()) == sorted(OLD_KEYS)
    assert [i["key"] for i in store.describe()] == OLD_KEYS
    assert (await stored(ledger))["engine_live_confirm"] is True            # 行原样保留
    with pytest.raises(KeyError):
        store.get("engine_live_confirm")
    assert await refused(store, "engine_live_confirm", False, operator="alice") == "未知的配置项：engine_live_confirm"


# ====================================================================== 约定 §13.0 N5(5)：账本里的真实模式确认不是 JSON 布尔值

LIVE = "engine_live_confirm"
NOT_A_BOOLEAN = ['"true"', '"TRUE"', '"yes"', '"on"', '"1"', "1", "1.0", '"false"', "0", '"maybe"', '""', "[true]",
                 '{"value": true}', "null", None]


@pytest.mark.parametrize("dirty", NOT_A_BOOLEAN, ids=lambda value: repr(value))
async def test_a_live_confirm_row_that_is_not_a_json_boolean_loads_as_false_with_a_warning(ledger, bus, clock, raw,
                                                                                             caplog, dirty):
    """账本平时只有内核写（写进去的一定是布尔）。被人手改成 ``"yes"``、``1`` 这类写法时，加载后**绝不**当成真：
    一律按「否」，记一条警告，账本里的那一行原样留着。"""
    store = await loaded(ledger, bus, clock)
    await store.set(LIVE, True, operator="dev1")
    assert raw.query("SELECT value FROM config_item WHERE key = ?", (LIVE,)) == [("true",)]    # 内核写的是 JSON 布尔
    raw.exec("UPDATE config_item SET value = ? WHERE key = ?", (dirty, LIVE))
    audits_before = len(await audit_rows(ledger))

    with caplog.at_level(logging.WARNING, logger="dmr_kernel.core.config"):
        reloaded = await loaded(ledger, bus, clock)

    assert reloaded.get(LIVE) is False and reloaded.snapshot()[LIVE] is False
    assert [item["value"] for item in reloaded.describe() if item["key"] == LIVE] == [False]
    warned = [record for record in caplog.records if LIVE in record.getMessage()]
    assert len(warned) == 1 and warned[0].levelno == logging.WARNING
    assert "不是布尔值" in warned[0].getMessage() and "按「否」" in warned[0].getMessage()
    assert raw.query("SELECT value FROM config_item WHERE key = ?", (LIVE,)) == [(dirty,)]     # 行原样保留
    assert len(await audit_rows(ledger)) == audits_before                                      # 加载不留审计
    assert reloaded.get("engine_leverage_cap") == D("10")                                      # 别的项照常加载


@pytest.mark.parametrize("clean, expected", [("true", True), ("false", False)])
async def test_a_json_boolean_live_confirm_row_loads_as_it_is_without_a_warning(ledger, bus, clock, raw, caplog,
                                                                                clean, expected):
    await loaded(ledger, bus, clock)
    raw.exec("UPDATE config_item SET value = ? WHERE key = ?", (clean, LIVE))

    with caplog.at_level(logging.WARNING, logger="dmr_kernel.core.config"):
        store = await loaded(ledger, bus, clock)

    assert store.get(LIVE) is expected
    assert [record for record in caplog.records if LIVE in record.getMessage()] == []


async def test_after_a_dirty_live_confirm_row_only_an_explicit_change_makes_it_true_again(ledger, bus, clock, raw):
    store = await loaded(ledger, bus, clock)
    raw.exec("UPDATE config_item SET value = ? WHERE key = ?", ('"yes"', LIVE))
    store = await loaded(ledger, bus, clock)
    assert store.get(LIVE) is False

    change = await store.set(LIVE, "yes", operator="dev1")           # set() 的换算没有变：经接口的「改成是」照常换算成布尔真
    assert (change.old, change.new) == (False, True) and store.get(LIVE) is True
    assert (await stored(ledger))[LIVE] is True                      # 这一次落的是布尔真
    assert (await loaded(ledger, bus, clock)).get(LIVE) is True


async def test_the_other_switch_and_other_kinds_keep_the_strict_decoding(ledger, bus, clock, raw):
    """这条放宽只给真实模式确认一项，而且只往「否」的方向：别的项账本值不合法时照旧拒绝加载。"""
    await loaded(ledger, bus, clock)
    raw.exec("UPDATE config_item SET value = ? WHERE key = ?", ('"maybe"', "engine_long_program"))
    with pytest.raises(cd.ConfigError) as caught:
        await loaded(ledger, bus, clock)
    assert "engine_long_program" in str(caught.value) and "取值不合法" in str(caught.value)


async def test_default_mode_never_decodes_a_dirty_live_confirm_row(ledger, bus, clock, raw, caplog):
    """缺省模式下这一行在解码之前就被跳过：不按假、也不为它记「不是布尔值」的警告。"""
    await loaded(ledger, bus, clock, Environment.ENGINE)
    raw.exec("UPDATE config_item SET value = ? WHERE key = ?", ('"yes"', LIVE))
    with caplog.at_level(logging.WARNING, logger="dmr_kernel.core.config"):
        store = await loaded(ledger, bus, clock, Environment.STANDIN)
    assert [record.getMessage() for record in caplog.records if "不是布尔值" in record.getMessage()] == []
    with pytest.raises(KeyError):
        store.get(LIVE)

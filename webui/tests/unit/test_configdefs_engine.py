"""core.configdefs 的引擎模式部分（P4 §2.1、§2.2、§2.4）：``ConfigDef`` 的 8 个新属性、五个新键、引擎初值、
引擎模式的单项校验 ``validate_engine_value`` 和跨项校验 ``engine_problems``、角色常量和 ``effective_role``。

缺省模式的凭据在 ``test_configdefs.py``（一个字不改）；这里另外钉住：缺省环境的初值表不含五个新键，其余逐项和
P4 之前相同。
"""
from __future__ import annotations

import dataclasses
from decimal import Decimal

import pytest

from dmr_kernel.core import configdefs as cd
from dmr_kernel.core.types import Environment

D = Decimal

NEW_KEYS = ["engine_capital_usdt", "engine_leverage_cap", "trade_notional_max_usdt", "engine_live_confirm",
            "engine_long_program"]
# 第二阶段（约定 §2.7）：追加在 NEW_KEYS 之后的 9 个，全部 engine_only、engine_used
S2_KEYS = ["trade_notional_by_symbol", "engine_expected_leverage_max", "engine_expected_margin_mode",
           "engine_expected_multi_assets", "engine_alert_list_empty_min", "engine_alert_rules_stale_h",
           "engine_alert_cycle_overdue_min", "engine_alert_consecutive_cycles", "engine_alert_backfill_cycles"]
# §2.2：引擎模式下内核或引擎在读的 22 个键（9 个方案点名的 + 13 个内核自己在读的），清单定死（P4-D33）
ENGINE_USED = {
    "trade_notional_usdt", "engine_capital_usdt", "timeframe_short", "timeframe_long", "max_symbols",
    "engine_leverage_cap", "trade_notional_max_usdt", "engine_live_confirm", "engine_long_program",
    "list_poll_s", "list_member_ttl_h", "list_max_new_per_poll", "list_invalid_alert_min",
    "reauth_window_s", "seat_lease_s", "session_idle_min", "kline_delay_s", "kline_ready_deadline_s",
    "close_all_timeout_s", "switch_preview_ttl_s", "heartbeat_s", "ex_close_min_notional_exempt",
    *S2_KEYS,                                                              # 第二阶段 §2.7：9 个，全部 engine_used
}
INVESTOR_EDITABLE = {"trade_notional_usdt", "engine_capital_usdt",
                     "trade_notional_by_symbol"}                            # 清单一；第二阶段单币种表（OD-15）
NULLABLE = {"engine_capital_usdt", "engine_expected_leverage_max", "engine_expected_margin_mode",
            "engine_expected_multi_assets"}                                 # 第二阶段 §2.7：三个期望值可空
# P4 之前 ConfigDef 的 15 个字段和缺省环境的初值表（抄自 P3 结束时的 configdefs.py，用来证明缺省模式没变）
OLD_FIELDS = ["key", "group", "label", "kind", "default", "standin_default", "min", "max", "choices", "unit",
              "apply", "affects_existing", "required_for_live", "requires_deploy_switch", "note"]
NEW_FIELDS = ["engine_default", "engine_used", "engine_only", "editable_by", "nullable", "engine_min", "engine_max",
              "engine_apply"]
STANDIN_INITIAL = {
    "trade_notional_usdt": D("10"), "leverage": 2, "margin_mode": "isolated", "max_symbols": 30,
    "max_symbols_degraded": 10, "max_orders_per_symbol_10m": 25, "daily_loss_limit": D("50"),
    "max_drawdown": D("10"), "daily_trade_limit": 50, "init_stop_min_pct": D("1"), "init_stop_max_pct": D("5"),
    "stop_trigger_price_type": "CONTRACT_PRICE", "protect_target_s": 5, "protect_retry_window_s": 30,
    "protect_retries": 3, "stop_gap_target_s": 3, "stop_gap_max_s": 30, "timeframe_short": "15m",
    "timeframe_long": "1h", "correction_signal": False, "cooldown_bars": 4, "intent_ttl_s": 60,
    "order_unknown_grace_s": 15, "list_poll_s": 60, "list_member_ttl_h": 0, "require_direction_match": True,
    "list_max_new_per_poll": 40, "list_invalid_alert_min": 30, "takeover_symbols": [],
    "takeover_min_notional": D("5"), "takeover_max_notional": D("200"), "takeover_signal_exit": False,
    "pending_remind_min": 30, "kline_delay_s": 3, "kline_ready_deadline_s": 20, "kline_missing_alert_periods": 2,
    "stream_silence_s": 90, "stream_recover_stable_s": 60, "listenkey_stale_min": 50,
    "reconcile_mismatch_stop_s": 300, "reconcile_positions_s": 10, "reconcile_orders_s": 60,
    "clock_skew_max_ms": 1000, "weight_soft_limit": 1500, "partial_close_pause_s": 30, "close_one_timeout_s": 15,
    "close_all_timeout_s": 120, "close_all_wait_open_s": 10, "shutdown_drain_s": 10, "switch_settle_s": 10,
    "switch_preview_ttl_s": 60, "reauth_window_s": 300, "seat_lease_s": 60, "session_idle_min": 30,
    "heartbeat_s": 30, "heartbeat_alert_after_s": 60, "ex_stop_update_mode": "gap", "ex_resend_client_id": "new",
    "ex_qty_stop_protect_rule": "equal_only", "ex_close_min_notional_exempt": False,
    "ex_conditional_limit": "per_symbol_10", "ex_stream_enabled": True, "m3_form": "strategy_exec_ai_veto",
    "m3_ai_tier": "off", "m3_exec_tier": "off", "m3_master_switch": False, "m3_max_notional_usdt": D("0"),
    "m3_max_symbols": 0,
}


# ====================================================================== ConfigDef 的新属性


def test_the_eight_new_fields_come_last_and_all_have_defaults():
    names = [f.name for f in dataclasses.fields(cd.ConfigDef)]
    assert names == OLD_FIELDS + NEW_FIELDS
    plain = cd.ConfigDef("k", "组", "名", "int", 1)                  # 不写新属性：含义和以前一样
    assert plain.engine_default is cd._UNSET and plain.engine_used is False and plain.engine_only is False
    assert plain.editable_by == ("developer",) and plain.nullable is False
    assert plain.engine_min is None and plain.engine_max is None and plain.engine_apply is None
    assert plain.initial(Environment.ENGINE) == 1 and plain.initial(Environment.STANDIN) == 1


def test_initial_prefers_the_engine_default_only_in_the_engine_environment():
    defn = cd.ConfigDef("k", "组", "名", "int", 1, 2, engine_default=3)
    assert defn.initial(Environment.ENGINE) == 3
    assert defn.initial(Environment.STANDIN) == 2
    assert defn.initial(Environment.TESTNET) == 1 and defn.initial(Environment.MAINNET_LIVE) == 1
    empty = cd.ConfigDef("k", "组", "名", "decimal", D("5"), engine_default=None)   # 引擎初值可以是「空」
    assert empty.initial(Environment.ENGINE) is None and empty.initial(Environment.STANDIN) == D("5")


def test_apply_modes_are_untouched_and_engine_apply_modes_are_separate():
    assert list(cd.APPLY_MODES) == ["immediate", "next_signal", "next_stop", "next_takeover", "next_start", "restart"]
    assert list(cd.ENGINE_APPLY_MODES) == ["engine_next_open", "engine_next_cycle", "engine_timeframe",
                                           "engine_immediate", "engine_restart", "engine_long_start",
                                           "engine_alert"]                                 # 第二阶段 §2.7
    assert cd.ENGINE_APPLY_MODES["engine_next_cycle"] == "引擎下一轮起生效"
    assert cd.ENGINE_APPLY_MODES["engine_next_open"] == (
        "引擎下一轮起的每一笔新开仓用新金额（含反手时新开的那一笔）；已有持仓的数量、止损、平仓不变")
    assert cd.ENGINE_APPLY_MODES["engine_timeframe"] == "立即写给引擎：没有持仓的币下一轮起用新周期，有持仓的币平仓后才换"
    assert cd.ENGINE_APPLY_MODES["engine_immediate"] == "立即生效（只在内核一侧：收紧单笔金额的上限）"
    assert cd.ENGINE_APPLY_MODES["engine_restart"] == (
        "由「否」改「是」：引擎下次以真实模式启动时才进入真实模式；引擎已经在真实模式运行时，改回「是」立即恢复新开仓。"
        "由「是」改「否」：真实模式的引擎立即停止新开仓")
    assert cd.ENGINE_APPLY_MODES["engine_long_start"] == "只对以长周期程序启动的引擎有效，引擎下次启动时生效"
    for key, defn in cd.DEFINITIONS.items():
        assert defn.apply in cd.APPLY_MODES, key
        assert defn.engine_apply is None or defn.engine_apply in cd.ENGINE_APPLY_MODES, key
    assert cd.ENGINE_NOTIONAL_MIN == D("6")


# ====================================================================== 逐键表（§2.2）


def test_the_five_new_keys_are_defined_as_the_contract_says():
    d = cd.DEFINITIONS
    assert list(d)[-14:-9] == NEW_KEYS                             # 追加在末尾（模型 3 那一组之后）；其后是第二阶段的 9 个
    assert list(d)[-15] == "m3_max_symbols" and len(d) == 82
    assert [k for k, defn in d.items() if defn.engine_only] == NEW_KEYS + S2_KEYS
    for key in NEW_KEYS:
        assert d[key].group == "引擎" and d[key].engine_used is True and d[key].engine_only is True, key
        assert d[key].apply == "immediate" and d[key].standin_default is cd._UNSET, key
        assert d[key].required_for_live is False and d[key].requires_deploy_switch is False, key
        assert d[key].affects_existing is False and d[key].note, key
    assert [d[k].label for k in NEW_KEYS] == ["投入资金", "总杠杆上限", "单笔金额上限", "真实模式确认", "启用长周期程序"]
    assert [d[k].kind for k in NEW_KEYS] == ["decimal", "decimal", "decimal", "bool", "bool"]
    assert [d[k].unit for k in NEW_KEYS] == ["USDT", "倍", "USDT", "", ""]
    assert [d[k].default for k in NEW_KEYS] == [None, D("10"), D("100"), False, False]
    assert [d[k].engine_apply for k in NEW_KEYS] == ["engine_next_cycle", "engine_next_cycle", "engine_immediate",
                                                    "engine_restart", "engine_long_start"]
    assert [d[k].nullable for k in NEW_KEYS] == [True, False, False, False, False]
    assert (d["engine_capital_usdt"].min, d["engine_capital_usdt"].max) == (D("0.01"), None)      # 不设上限（P4-D9）
    assert (d["engine_leverage_cap"].min, d["engine_leverage_cap"].max) == (D("1"), D("10"))
    assert (d["trade_notional_max_usdt"].min, d["trade_notional_max_usdt"].max) == (D("6"), D("10000"))
    assert d["engine_capital_usdt"].editable_by == ("developer", "investor")
    for key in NEW_KEYS[1:]:
        assert d[key].editable_by == ("developer",), key
    assert "留空表示用全部账户权益" in d["engine_capital_usdt"].note and "演练" in d["engine_capital_usdt"].note
    assert "不要把它当暂停开关" in d["engine_live_confirm"].note
    assert "短周期程序" in d["engine_long_program"].note and "不写给引擎" in d["trade_notional_max_usdt"].note


def test_the_four_existing_keys_named_by_the_plan():
    d = cd.DEFINITIONS
    notional = d["trade_notional_usdt"]
    assert notional.default is None and notional.standin_default == D("10")          # 通用缺省、替身取值不动
    assert (notional.min, notional.max) == (D("1"), D("10000"))                     # 通用范围不动
    assert notional.engine_default == D("10") and notional.engine_min == D("6") and notional.engine_max is None
    assert notional.engine_apply == "engine_next_open" and notional.editable_by == ("developer", "investor")
    assert (d["timeframe_short"].default, d["timeframe_short"].engine_default) == ("15m", "30m")
    assert (d["timeframe_long"].default, d["timeframe_long"].engine_default) == ("1h", "2h")
    assert d["timeframe_short"].engine_apply == d["timeframe_long"].engine_apply == "engine_timeframe"
    assert d["timeframe_short"].choices == d["timeframe_long"].choices == cd.TIMEFRAMES
    assert d["max_symbols"].default == 30 and d["max_symbols"].engine_default is cd._UNSET
    assert (d["max_symbols"].min, d["max_symbols"].max) == (1, 35)
    assert d["max_symbols"].engine_apply == "engine_next_cycle"
    for key in ("timeframe_short", "timeframe_long", "max_symbols"):
        assert d[key].editable_by == ("developer",) and d[key].engine_used is True, key
    # 两个周期的生效方式（缺省模式）没变：仍是「内核重启后生效」
    assert d["timeframe_short"].apply == d["timeframe_long"].apply == "restart"


def test_engine_used_is_exactly_the_twenty_two_keys():
    used = {key for key, defn in cd.DEFINITIONS.items() if defn.engine_used}
    assert used == ENGINE_USED and len(used) == 31
    assert len(cd.DEFINITIONS) - len(used) == 51
    for key in ("kline_missing_alert_periods", "clock_skew_max_ms", "heartbeat_alert_after_s", "close_one_timeout_s",
                "cooldown_bars", "switch_settle_s", "close_all_wait_open_s", "partial_close_pause_s",
                "reconcile_positions_s", "reconcile_orders_s", "shutdown_drain_s", "ex_stream_enabled", "m3_form",
                "m3_ai_tier", "m3_exec_tier", "m3_master_switch", "m3_max_notional_usdt", "m3_max_symbols",
                "leverage", "margin_mode", "max_symbols_degraded", "max_orders_per_symbol_10m",
                "require_direction_match", "daily_loss_limit", "max_drawdown", "daily_trade_limit"):
        assert cd.DEFINITIONS[key].engine_used is False, key        # 约定里点名「容易判错」的那些
    # 能由投资人改的只有清单一的两项；其余一律只有项目总开发师
    assert {k for k, defn in cd.DEFINITIONS.items() if "investor" in defn.editable_by} == INVESTOR_EDITABLE
    for key, defn in cd.DEFINITIONS.items():
        assert defn.editable_by in (("developer",), ("developer", "investor")), key
        assert not (defn.engine_only and not defn.engine_used), key
        assert defn.nullable is (key in NULLABLE), key


def test_the_other_sixty_four_existing_definitions_keep_every_old_attribute():
    """已有的 68 条定义：旧的 15 个属性一个没变（只在行尾追加了新属性）。逐项对着 P4 之前的初值表核。"""
    existing = {k: defn for k, defn in cd.DEFINITIONS.items() if not defn.engine_only}
    assert len(existing) == 68 and list(existing) == list(STANDIN_INITIAL)
    assert {k: defn.initial(Environment.STANDIN) for k, defn in existing.items()} == STANDIN_INITIAL
    untouched = [k for k, defn in existing.items() if not defn.engine_used]
    assert len(untouched) == 51
    for key in untouched:
        defn = existing[key]
        assert (defn.engine_default, defn.engine_only, defn.editable_by, defn.nullable, defn.engine_min,
                defn.engine_max, defn.engine_apply) == (cd._UNSET, False, ("developer",), False, None, None, None), key


# ====================================================================== 初值


def test_engine_initial_values_of_the_nine_keys():
    values = cd.initial_values(Environment.ENGINE)
    assert set(values) == set(cd.DEFINITIONS) and len(values) == 82
    assert (values["timeframe_short"], values["timeframe_long"]) == ("30m", "2h")
    assert values["trade_notional_usdt"] == D("10") and values["max_symbols"] == 30
    assert values["engine_capital_usdt"] is None
    assert values["engine_leverage_cap"] == D("10") and values["trade_notional_max_usdt"] == D("100")
    assert values["engine_live_confirm"] is False and values["engine_long_program"] is False
    # 引擎初值自己过得了引擎模式的校验，跨项也不冲突
    for key in ENGINE_USED:
        assert cd.validate_engine_value(key, values[key]) == values[key], key
    assert cd.cross_field_problems(values, engine=True) == [] and cd.engine_problems(values) == []
    # 没设引擎初值的已有键：和通用缺省相同
    for key, defn in cd.DEFINITIONS.items():
        if defn.engine_default is cd._UNSET:
            assert values[key] == defn.default, key


def test_default_mode_initial_values_have_no_new_keys_and_are_what_they_were():
    standin = cd.initial_values(Environment.STANDIN)
    assert standin == STANDIN_INITIAL and list(standin) == list(STANDIN_INITIAL) and len(standin) == 68
    for env in (Environment.STANDIN, Environment.TESTNET, Environment.MAINNET_SHADOW, Environment.MAINNET_LIVE):
        values = cd.initial_values(env)
        assert not set(values) & set(NEW_KEYS), env
        assert list(values) == [k for k, defn in cd.DEFINITIONS.items() if not defn.engine_only], env
    testnet = cd.initial_values(Environment.TESTNET)
    assert testnet["trade_notional_usdt"] is None and testnet["timeframe_short"] == "15m"
    assert testnet["timeframe_long"] == "1h"
    first, second = cd.initial_values(Environment.STANDIN), cd.initial_values(Environment.STANDIN)
    assert first["takeover_symbols"] is not second["takeover_symbols"]          # 列表每次给副本（原有行为）


# ====================================================================== validate_engine_value（§2.4）


def test_unknown_key_and_keys_not_used_in_engine_mode():
    with pytest.raises(cd.ConfigError) as caught:
        cd.validate_engine_value("no_such_item", 1)
    assert str(caught.value) == "未知的配置项：no_such_item"
    for key, text in (("leverage", "杠杆 在引擎模式下不使用，不能修改"),
                      ("max_symbols_degraded", "仅轮询降级时的上限 在引擎模式下不使用，不能修改"),
                      ("m3_ai_tier", "AI 档 在引擎模式下不使用，不能修改"),
                      ("takeover_symbols", "接管清单 在引擎模式下不使用，不能修改")):
        with pytest.raises(cd.ConfigError) as caught:
            cd.validate_engine_value(key, cd.DEFINITIONS[key].initial(Environment.STANDIN))
        assert str(caught.value) == text
    for key in cd.DEFINITIONS:                                     # 51 个不使用的键一个不漏，取值再合法也不行
        if key not in ENGINE_USED:
            with pytest.raises(cd.ConfigError, match="在引擎模式下不使用，不能修改"):
                cd.validate_engine_value(key, cd.initial_values(Environment.ENGINE)[key])


def test_empty_value_is_accepted_only_for_the_nullable_item():
    assert cd.validate_engine_value("engine_capital_usdt", None) is None
    for key, text in (("trade_notional_usdt", "单笔名义金额 不能为空"), ("engine_leverage_cap", "总杠杆上限 不能为空"),
                      ("trade_notional_max_usdt", "单笔金额上限 不能为空"), ("engine_live_confirm", "真实模式确认 不能为空"),
                      ("engine_long_program", "启用长周期程序 不能为空"), ("max_symbols", "持仓合约数上限 不能为空"),
                      ("timeframe_short", "短周期（入场） 不能为空")):
        with pytest.raises(cd.ConfigError) as caught:
            cd.validate_engine_value(key, None)
        assert str(caught.value) == text
    with pytest.raises(cd.ConfigError) as caught:                  # 通用校验不认可空：缺省模式的行为没变
        cd.validate_value("engine_capital_usdt", None)
    assert str(caught.value) == "投入资金 不能为空"


def test_generic_validation_still_applies_first():
    assert cd.validate_engine_value("trade_notional_usdt", "12.5") == D("12.5")
    assert cd.validate_engine_value("max_symbols", "5") == 5
    assert cd.validate_engine_value("timeframe_short", " 30m ") == "30m"
    assert cd.validate_engine_value("engine_live_confirm", "true") is True
    assert cd.validate_engine_value("engine_live_confirm", "0") is False
    assert cd.validate_engine_value("engine_long_program", True) is True
    for key, bad, text in (
            ("trade_notional_usdt", "abc", "无法解析为数值：'abc'"),
            ("trade_notional_usdt", True, "需要数值"),
            ("trade_notional_usdt", "nan", "无法解析为数值（不能是 NaN 或无穷大）：'nan'"),
            ("trade_notional_usdt", D("10001"), "单笔名义金额 不能大于 10000USDT"),
            ("max_symbols", 36, "持仓合约数上限 不能大于 35个"),
            ("max_symbols", 0, "持仓合约数上限 不能小于 1个"),
            ("max_symbols", "x", "持仓合约数上限 需要整数"),
            ("timeframe_short", "7m", "短周期（入场） 只能取 1m, 3m, 5m, 15m, 30m, 1h, 2h, 4h"),
            ("engine_live_confirm", "maybe", "真实模式确认 需要是或否"),
            ("engine_long_program", 2, "启用长周期程序 需要是或否"),
            ("engine_leverage_cap", D("0.5"), "总杠杆上限 不能小于 1倍"),
            ("engine_leverage_cap", D("10.01"), "总杠杆上限 不能大于 10倍"),
            ("trade_notional_max_usdt", D("5.99"), "单笔金额上限 不能小于 6USDT"),
            ("trade_notional_max_usdt", D("10000.01"), "单笔金额上限 不能大于 10000USDT"),
            ("engine_capital_usdt", D("0"), "投入资金 不能小于 0.01USDT"),
            ("engine_capital_usdt", D("-100"), "投入资金 不能小于 0.01USDT"),
            ("engine_capital_usdt", "inf", "无法解析为数值（不能是 NaN 或无穷大）：'inf'"),
    ):
        with pytest.raises(cd.ConfigError) as caught:
            cd.validate_engine_value(key, bad)
        assert str(caught.value) == text, (key, bad)
    # 边界值两头都算在内；投入资金不设上限
    assert cd.validate_engine_value("engine_leverage_cap", 1) == D("1")
    assert cd.validate_engine_value("engine_leverage_cap", "10") == D("10")
    assert cd.validate_engine_value("trade_notional_max_usdt", 6) == D("6")
    assert cd.validate_engine_value("trade_notional_max_usdt", 10000) == D("10000")
    assert cd.validate_engine_value("engine_capital_usdt", "0.01") == D("0.01")
    assert cd.validate_engine_value("engine_capital_usdt", "123456789012") == D("123456789012")


def test_engine_range_tightens_the_notional_floor():
    notional = cd.DEFINITIONS["trade_notional_usdt"]
    assert cd.engine_range(notional) == (D("6"), D("10000"))
    assert cd.engine_range(cd.DEFINITIONS["max_symbols"]) == (1, 35)
    assert cd.engine_range(cd.DEFINITIONS["engine_capital_usdt"]) == (D("0.01"), None)
    assert cd.engine_range(cd.DEFINITIONS["timeframe_short"]) == (None, None)
    both = cd.ConfigDef("k", "组", "名", "int", 5, min=1, max=100, engine_min=10, engine_max=20)
    assert cd.engine_range(both) == (10, 20)
    assert cd.validate_value("trade_notional_usdt", D("5")) == D("5")              # 缺省模式的下限仍是 1
    assert cd.validate_engine_value("trade_notional_usdt", D("6")) == D("6")       # 恰好 6：可以
    for bad in (D("5.99"), D("5"), 1, "3"):
        with pytest.raises(cd.ConfigError) as caught:
            cd.validate_engine_value("trade_notional_usdt", bad)
        assert str(caught.value) == "单笔名义金额 不能小于 6USDT", bad
    with pytest.raises(cd.ConfigError) as caught:                  # 低于通用下限：先被通用校验拒
        cd.validate_engine_value("trade_notional_usdt", D("0.5"))
    assert str(caught.value) == "单笔名义金额 不能小于 1USDT"


# ====================================================================== engine_problems / cross_field_problems


def test_engine_problems_the_two_sides_of_the_notional_rule():
    values = cd.initial_values(Environment.ENGINE)
    assert cd.engine_problems(values) == []
    assert cd.engine_problems(dict(values, trade_notional_usdt=D("100"))) == []                 # 等于上限：可以
    over = dict(values, trade_notional_usdt=D("100.01"))
    assert cd.engine_problems(over) == ["单笔金额不能大于单笔金额上限（现在是 100 USDT）"]
    assert cd.engine_problems(over, changed="trade_notional_usdt") == ["单笔金额不能大于单笔金额上限（现在是 100 USDT）"]
    lowered = dict(values, trade_notional_max_usdt=D("8"))                                     # 现在的单笔金额是 10
    assert cd.engine_problems(lowered, changed="trade_notional_max_usdt") == [
        "单笔金额上限不能小于现在的单笔金额（10 USDT），请先调低单笔金额"]
    assert cd.engine_problems(lowered) == ["单笔金额不能大于单笔金额上限（现在是 8 USDT）"]
    assert cd.engine_problems(dict(values, trade_notional_max_usdt=D("10")),
                              changed="trade_notional_max_usdt") == []                         # 调到恰好等于：可以
    # 单笔金额是空（还没定）时不比；别的键怎么变都和这条规则无关
    assert cd.engine_problems(dict(values, trade_notional_usdt=None, trade_notional_max_usdt=D("6"))) == []
    assert cd.engine_problems(dict(values, engine_capital_usdt=D("1")), changed="engine_capital_usdt") == []
    assert cd.engine_problems({}) == []


def test_lowering_max_symbols_is_not_blocked_by_the_degraded_limit_in_engine_mode():
    values = dict(cd.initial_values(Environment.ENGINE), max_symbols=5)        # 降级上限的初值是 10
    assert values["max_symbols_degraded"] == 10
    assert cd.cross_field_problems(values, engine=True) == []
    assert cd.cross_field_problems(values) == ["仅轮询降级时的上限不能大于持仓合约数上限"]         # 缺省调用仍被挡住
    assert cd.cross_field_problems(values, engine=False) == ["仅轮询降级时的上限不能大于持仓合约数上限"]
    with pytest.raises(TypeError):
        cd.cross_field_problems(values, True)                      # 仅限关键字
    # 引擎模式下别的跨项规则照旧：短周期必须小于长周期
    swapped = dict(values, timeframe_short="2h", timeframe_long="30m")
    assert cd.cross_field_problems(swapped, engine=True) == ["短周期必须小于长周期"]
    same = dict(values, timeframe_short="2h", timeframe_long="2h")
    assert cd.cross_field_problems(same, engine=True) == ["短周期必须小于长周期"]


# ====================================================================== 角色


def test_role_constants():
    assert (cd.ROLE_DEVELOPER, cd.ROLE_INVESTOR) == ("developer", "investor")
    assert cd.ROLES == ("developer", "investor")
    assert cd.ROLE_LABELS == {"developer": "项目总开发师", "investor": "投资人"}


@pytest.mark.parametrize("role, expected", [
    ("developer", "developer"),
    ("investor", "investor"),
    ("admin", "investor"),             # 旧账号
    ("", "investor"), (None, "investor"),
    ("Developer", "investor"), ("DEVELOPER", "investor"), (" developer", "investor"), ("developer ", "investor"),
    ("developer\n", "investor"), ("dev", "investor"), ("root", "investor"), ("项目总开发师", "investor"),
    (1, "investor"), (True, "investor"), (["developer"], "investor"), (("developer",), "investor"),
    ({"role": "developer"}, "investor"), (b"developer", "investor"),
])
def test_effective_role_is_developer_only_for_the_exact_string(role, expected):
    assert cd.effective_role(role) == expected


def test_effective_role_does_not_trust_objects_that_claim_to_equal_developer():
    class Sly:
        def __eq__(self, other):
            return True

        def __hash__(self):
            return 0

    assert cd.effective_role(Sly()) == "investor"


def test_engine_notes_only_describe_keys_that_exist_and_are_used():
    assert set(cd.ENGINE_NOTES) == {"trade_notional_usdt", "timeframe_short", "max_symbols"}   # 第二阶段 §2.7 末尾
    assert cd.ENGINE_NOTES["timeframe_short"] == (       # X1 §11 V13 (6)（TP1）：如实写 2h 要先改长周期、4h 设不了
        "短周期可以设到 2h，但要先把长周期改成 4h（短周期必须小于长周期）；页面上长周期最长 4h，所以短周期 4h 现在设不了。"
        "设为 2h 时按本机整点触发，本机是 +07 时比 K 线收盘晚 1 小时（原策略的现有行为）")
    assert "已有持仓" in cd.ENGINE_NOTES["trade_notional_usdt"]
    assert cd.DEFINITIONS["timeframe_short"].note == ""            # 缺省模式的说明没变
    assert cd.DEFINITIONS["trade_notional_usdt"].note == "待你定（DMR 现值 10）"


# ====================================================================== 约定 §13.0 N5(2)：大到换不成浮点数的数


@pytest.mark.parametrize("huge", ["1E+309", D("1E+309"), "1e400", D("1.8E+308"), D("1E+999999"), "9" * 400])
def test_a_capital_too_large_to_be_written_to_the_engine_is_refused(huge):
    """投入资金不设上限，但它要写成浮点数给引擎：是有限的 Decimal、换成浮点数却是无穷大的数，在配置层就要拒绝
    （否则写入器把它判为不合格，开仓闸一直被强制为已停止，页面上看不出原因）。"""
    assert D(str(huge)).is_finite() and float(D(str(huge))) == float("inf")      # 就是评审说的那一类数
    with pytest.raises(cd.ConfigError) as caught:
        cd.validate_engine_value("engine_capital_usdt", huge)
    assert str(caught.value) == "投入资金 太大了，写不成给引擎的数值"


def test_large_capitals_that_still_fit_a_float_are_accepted_and_ranged_keys_keep_their_own_message():
    for fine in ("1E+308", D("1.7976931348623157E+308"), "123456789012", D("0.01")):
        assert cd.validate_engine_value("engine_capital_usdt", fine) == D(str(fine))
    assert cd.validate_engine_value("engine_capital_usdt", None) is None          # 可空照旧
    # 有上限的项先被自己的范围挡住，文字不变
    for key, text in (("trade_notional_usdt", "单笔名义金额 不能大于 10000USDT"),
                      ("trade_notional_max_usdt", "单笔金额上限 不能大于 10000USDT"),
                      ("engine_leverage_cap", "总杠杆上限 不能大于 10倍")):
        with pytest.raises(cd.ConfigError) as caught:
            cd.validate_engine_value(key, "1E+309")
        assert str(caught.value) == text
    # 缺省模式用的通用校验没有变：它本来就不认识「引擎专有」之外的规则
    assert cd.validate_value("engine_capital_usdt", "1E+309") == D("1E+309")

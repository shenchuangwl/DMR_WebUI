"""缺省模式下 ``GET /config`` 的键（P4 约定 §13 N1 要求另加的一条）。

五个新配置项放进了同一张定义表 ``DEFINITIONS``，但它们只在引擎模式存在。这里钉住「含义没变」：缺省模式下账本的键、
``describe()`` 的键、``/config`` 的键三者相等，并且恰好比 ``DEFINITIONS`` 少五个 ``engine_only`` 的键；每项仍是 14 个键。
（缺省模式下 ``PUT`` 这五个键的答复由 K2 的 ``test_api_config_default_newkeys.py`` 验。）
"""
from __future__ import annotations

from dmr_kernel.core import configdefs
from dmr_kernel.ledger import repo_config

NEW_KEYS = {"engine_capital_usdt", "engine_leverage_cap", "trade_notional_max_usdt", "engine_live_confirm",
            "engine_long_program",
            # 第二阶段（约定 §2.7）：再加 9 个 engine_only 的键，缺省模式下同样不存在
            "trade_notional_by_symbol", "engine_expected_leverage_max", "engine_expected_margin_mode",
            "engine_expected_multi_assets", "engine_alert_list_empty_min", "engine_alert_rules_stale_h",
            "engine_alert_cycle_overdue_min", "engine_alert_consecutive_cycles", "engine_alert_backfill_cycles"}
ITEM_KEYS = ["key", "group", "label", "value", "default", "min", "max", "choices", "unit", "apply",
             "affects_existing", "required_for_live", "requires_deploy_switch", "note"]


def test_default_mode_ledger_describe_and_config_route_agree_and_lack_exactly_the_five_engine_only_keys(kit):
    sess = kit.login("alice")
    items = sess.get("/config").json()["items"]
    route_keys = [item["key"] for item in items]
    described = [item["key"] for item in kit.config.describe()]
    ledger_keys = {record.key for record in kit.ledger.read_sync(repo_config.load_all)}

    assert route_keys == described                                   # 接口就是 describe() 的结果，顺序相同
    assert set(route_keys) == ledger_keys and len(route_keys) == len(ledger_keys) == 68
    assert set(configdefs.DEFINITIONS) - ledger_keys == NEW_KEYS     # 恰好少五个，少的就是 engine_only 的那五个
    assert {k for k, d in configdefs.DEFINITIONS.items() if d.engine_only} == NEW_KEYS
    assert len(configdefs.DEFINITIONS) == 82                          # 68 + 5 + 第二阶段 9
    assert route_keys == [k for k, d in configdefs.DEFINITIONS.items() if not d.engine_only]
    for item in items:
        assert list(item) == ITEM_KEYS, item["key"]                  # 14 个键：没有 engine_used、effective 这些
    by_key = {item["key"]: item for item in items}
    assert by_key["timeframe_short"]["default"] == "15m" and by_key["timeframe_long"]["default"] == "1h"
    assert by_key["timeframe_short"]["apply"] == "内核重启后生效" and by_key["timeframe_short"]["note"] == ""
    assert by_key["trade_notional_usdt"]["min"] == "1" and by_key["trade_notional_usdt"]["max"] == "10000"
    assert by_key["trade_notional_usdt"]["note"] == "待你定（DMR 现值 10）"

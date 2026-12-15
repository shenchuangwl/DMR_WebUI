"""第二阶段 S2-T-85（约定 §4.3；C 层 C-1、C-4、C-5、C-6，WP-01/04/06/16/19/20）：控制台在引擎模式下的新展示。

纯逻辑：新原因码中英；风险中心八块（null / 空 / 有数据 / 演练注；能力标记不为空而键为 null 写「还没核对」；对应关系、在途单、
待撤旧止损单、迁移失败各行；D-S-12 演练与真实的「已核实」）；名单页新列（K-S-9「未生效，按全局」）；任务页本币金额、暂停；
订单页三列；持仓页两列与页头提示；逐笔页「—」与 cost_basis（K-C-6）；configview 的 symbol_amounts 解析与显示、kind 取法、
可空布尔；估算文字与 ``capacity_estimate`` 手算样本；统计口径文字按模式、资金与执行（avg_capital_usage 比值换算成百分比）。
控制器与客户端：缺省模式统计请求与结果形状不变；引擎模式只多要选中的那一种分组并保留 engine_cost、engine_extra；
权益曲线 ``GET /engine/account_history``（最近 7 天、500 点）。页面：引擎模式下各页能打开并显示第二阶段的数据。

测试替身按 §10 R-20 ③ 在本文件里继承 ``EngineFakeKernelClient``，不改 ``console_kit.py``。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import timezone
from decimal import Decimal
from typing import Any

import pytest
from console_kit import (GOOD_TOKEN, START_MS, EngineFakeKernelClient, FakeKernel, FakeKernelClient, ManualClock,
                         make_engine_state, make_position, make_stat_block, make_stats, make_trade, make_trades, make_watchlist)
from test_console_engine_pages import (CONFIG, EXTERNAL, ORDERS, SEAT_MINE, SYMBOLS, allowed_all, config_item, engine_api,
                                       grid_rows, login_engine, symbol_item)
from ui_kit import running_console

from dmr_console import analytics as A
from dmr_console import configview as C
from dmr_console import engineviews as EV
from dmr_console.client import KernelClient
from dmr_console.components import grids as G
from dmr_console.fmt import DASH
from dmr_console.i18n import EN_US, locale_scope
from dmr_console.live import LiveController
from dmr_console.session import ConsoleSession

UTC = timezone.utc
WHEN = "2025-10-09 08:53:20"  # START_MS 在 UTC 下
CAPS = ["s2_guard", "open_holds", "clear_open_hold", "per_symbol_notional", "exchange_orders_check", "account_config",
        "kline_freshness", "margin_precheck", "cost_ledger_v2"]


@dataclass
class S2FakeKernelClient(EngineFakeKernelClient):
    """§10 R-20 ③：引擎假客户端补一个 ``engine_account_history``（只在本文件里，console_kit 不改）。"""

    async def engine_account_history(self, token: str, **query: Any) -> dict:
        return await self._answer("engine_account_history", (token,), query, {"items": [], "engine": {"link": "ok"}},
                                  token=token)


def blocks_of(state: Any) -> dict[str, EV.RiskBlock]:
    return {block.key: block for block in EV.risk_blocks(state, tz=UTC)}


def rows_of(block: EV.RiskBlock) -> list[tuple[str, str]]:
    return [(row.label, row.text) for row in block.rows]


# ------------------------------------------------------------------ 原因码（C-5 第 2 条，§2.8）

NEW_CODES = {
    "exchange_rule": ("不满足交易所下单规则（最小金额、数量或精度）", "Fails exchange order rules (minimum notional, quantity or precision)"),
    "untracked_position": ("账户里有引擎没记录的同币仓位", "The account holds a position in this symbol that the engine has not recorded"),
    "open_hold": ("该币已暂停新开（见风险中心的暂停表）", "New entries paused for this symbol (see the hold list in the risk centre)"),
    "data_stale": ("这一轮的 K 线过期", "Klines for this cycle are stale"),
    "margin_insufficient": ("可用保证金不足", "Insufficient available margin"),
    "leverage_mismatch": ("交易所杠杆或保证金模式不符合期望值", "Exchange leverage or margin mode does not match the expected value"),
    "guard_error": ("系统保护检查出错（看引擎日志）", "System protection check failed (see the engine log)"),
    "open_failed": ("交易所拒绝了开仓单", "The exchange rejected the entry order"),
}


@pytest.mark.parametrize("code", sorted(NEW_CODES))
def test_new_reason_codes_have_chinese_and_english_text(code):
    zh, en = NEW_CODES[code]
    assert EV.avoid_text(code) == zh
    with locale_scope(EN_US):
        assert EV.avoid_text(code) == en


def test_the_avoid_table_is_the_old_sixteen_plus_the_eight_new_codes():
    assert len(EV.AVOID_LABELS) == 24 and set(NEW_CODES) <= set(EV.AVOID_LABELS)
    assert EV.action_text({"action": "none", "permit": "denied", "permit_reason": "open_hold"}) == "无：该币已暂停新开（见风险中心的暂停表）"
    # §2.5：symbol_cycle.action 的新取值 open_failed，任务页「本轮动作」写成原因码的文字并附错误（≤80 字）
    assert EV.action_text({"action": "open_failed", "permit": "granted", "error": "-2019 Margin is insufficient."}) == (
        "交易所拒绝了开仓单：-2019 Margin is insufficient.")
    assert EV.action_text({"action": "open_failed"}) == "交易所拒绝了开仓单"


# ------------------------------------------------------------------ 风险中心（C-4）

def test_risk_centre_has_eight_blocks_and_the_new_footer():
    blocks = EV.risk_blocks(make_engine_state(), tz=UTC)
    assert [b.key for b in blocks] == ["account", "leverage", "slots", "selfcheck", "margin", "holds", "exchange", "account_config"]
    assert [b.title for b in blocks[4:]] == ["保证金与敞口", "暂停新开的币", "交易所核对", "账户设置（只读）"]
    assert EV.RISK_FOOTER == ("日亏损、回撤、连续亏损限额：未启用（原策略 KB-01）。账户级的限制是总杠杆和名额；"
                              "系统保护只拦新开仓，不平仓、不撤单")
    with locale_scope(EN_US):
        english = EV.risk_blocks(make_engine_state(), tz=UTC)
        assert [b.title for b in english[4:]] == ["Margin and exposure", "Symbols paused for new entries", "Exchange reconciliation",
                                                  "Account settings (read-only)"]


def test_old_engine_without_capabilities_says_not_supported_and_dry_notes():
    blocks = blocks_of(make_engine_state())  # 演练、没有任何第二阶段的键（旧内核或旧引擎）
    assert rows_of(blocks["margin"]) == [
        ("已用保证金（估）", "演练不模拟保证金（恒为 0）"), ("保证金占用率", "演练不模拟保证金（恒为 0）"),
        ("多头名义合计", DASH), ("空头名义合计", DASH), ("净名义", DASH),
        ("单笔金额 × 名额上限（估）", "300.00 USDT"), ("总资金 × 总杠杆上限（估）", "10,000.00 USDT")]
    assert blocks["margin"].note == "总杠杆 = 全账户名义 ÷ 总资金，不是交易所杠杆"
    assert rows_of(blocks["holds"]) == [("", "引擎版本还不支持（需要第二阶段的引擎）")]
    assert blocks["holds"].note == "由项目总开发师在服务器上解除：python -m dmr_kernel.cli clear-open-hold --symbol 合约代码"
    assert rows_of(blocks["exchange"]) == [("", "引擎版本还不支持（需要第二阶段的引擎）"), ("账本错误次数", "0")]
    assert blocks["exchange"].note == "演练：止损单由演练账簿模拟，只记录、不进暂停表"
    assert rows_of(blocks["account_config"]) == [("", "引擎版本还不支持（需要第二阶段的引擎）")]
    with locale_scope(EN_US):
        english = blocks_of(make_engine_state())
        assert english["holds"].note == "Cleared by the lead developer on the server: python -m dmr_kernel.cli clear-open-hold --symbol SYMBOL"
        assert english["holds"].rows[0].text == "Not supported by this engine version (needs the stage-2 engine)"


def test_capabilities_present_but_keys_null_say_not_checked_yet_and_an_empty_hold_list_says_none():
    state = make_engine_state(engine={"capabilities": CAPS, "open_holds": [], "stop_missing": None, "exchange_orders": None,
                                      "account_config": None})
    blocks = blocks_of(state)
    assert rows_of(blocks["holds"]) == [("", "无")]
    assert rows_of(blocks["exchange"])[0] == ("", "还没核对（引擎启动后第一轮结束才有）")
    assert rows_of(blocks["account_config"]) == [("", "还没核对（引擎启动后第一轮结束才有）")]
    assert blocks["holds"].rows[0].tone == "ok"


def live_state(**engine: Any) -> dict:
    base = {
        "mode": "live", "capabilities": CAPS, "ledger_errors": 3, "ledger_ext_error": "OperationalError: database is locked",
        "exposure": {"long_notional": "600", "short_notional": "100", "net_notional": "500", "margin_used_est": "250",
                     "margin_note": ""},
        "open_holds": [{"symbol": "BTCUSDT", "reason": "qty_mismatch", "reasons": ["qty_mismatch", "foreign_order"],
                        "since_ms": START_MS, "detail": "side=long", "cid": None},
                       {"symbol": "XUSDT", "reason": "weird_reason", "reasons": ["weird_reason"], "since_ms": START_MS,
                        "detail": None, "cid": None}],
        "stop_missing": [{"symbol": "BTCUSDT", "side": "LONG", "stop_order_id": "9", "stop_price": "58000",
                          "exchange_contracts": "0.01", "since_ms": START_MS, "mapping": "unverified"},
                         {"symbol": "ETHUSDT", "side": "SHORT", "stop_order_id": "10", "stop_price": None,
                          "exchange_contracts": "1", "since_ms": START_MS, "mapping": "verified"}],
        "exchange_orders": {"checked_ms": START_MS, "ok_ms": START_MS, "read_ok": True, "algo_count": 2, "open_count": 0,
                            "mapping": "verified", "algo_id_verified_ms": START_MS,
                            "foreign": [{"symbol": "SOLUSDT", "kind": "algo", "id": "77", "side": "SELL", "position_side": "LONG"}],
                            "inflight_count": 2, "stale_stops": [{"symbol": "XRPUSDT", "side": "SHORT", "id": "5", "since_ms": START_MS}]},
        "account_config": {"status": "ok", "checked_ms": START_MS, "multi_assets": False,
                           "expected": {"leverage_max": 5, "margin_mode": "cross", "multi_assets": None}},
        "bridge": {"effective": {"trade_notional_by_symbol": {"AAAUSDT": 50.0, "BBBUSDT": 30.0}, "max_symbols": 3}},
    }
    base.update(engine)
    return make_engine_state(engine=base)


def test_risk_blocks_with_stage2_data_live():
    blocks = blocks_of(live_state())
    assert rows_of(blocks["margin"]) == [
        ("已用保证金（估）", "250.00 USDT"), ("保证金占用率", "25.00%"), ("多头名义合计", "600.00 USDT"),
        ("空头名义合计", "100.00 USDT"), ("净名义", "500.00 USDT"),
        ("单笔金额 × 名额上限（估）", "90.00 USDT"),  # 生效金额最大的 3 个：50 + 30 + 10（m11）
        ("总资金 × 总杠杆上限（估）", "10,000.00 USDT")]
    assert rows_of(blocks["holds"]) == [
        ("BTCUSDT", f"暂停原因：数量与交易所不一致、有不是引擎的挂单，自 {WHEN}"),
        ("XUSDT", f"暂停原因：weird_reason，自 {WHEN}")]
    assert rows_of(blocks["exchange"]) == [
        ("止损单缺失", "2 条：BTCUSDT 多、ETHUSDT 空（含单号对应关系未核实的 1 条）"),
        ("不是引擎的挂单", "1 条：SOLUSDT 多"),
        ("待撤的旧止损单", "1 条：XRPUSDT 空"),
        ("引擎在途单", "2"),
        ("止损单号对应关系", f"已核实（{WHEN}）"),
        ("核对时间", WHEN),
        ("账本错误次数", "3"),
        ("", "账本扩展列迁移失败：OperationalError: database is locked（扩展信息不显示；交易、平仓不受影响）")]
    tones = [row.tone for row in blocks["exchange"].rows]
    assert tones == ["danger", "danger", "warn", "info", "ok", "info", "warn", "warn"]
    assert blocks["exchange"].note == ""  # 真实模式没有演练注
    assert rows_of(blocks["account_config"]) == [("读取状态", "ok"), ("联合保证金", "否"),
                                                 ("期望值", "杠杆上限 5 · 保证金模式 全仓 · 联合保证金 未设（只记录）")]


def test_d_s_12_verified_mapping_in_dry_run_says_dry_book_only():
    dry = blocks_of(live_state(mode="dry"))
    assert dict(rows_of(dry["exchange"]))["止损单号对应关系"] == f"已核实（演练账簿，不代表真实交易所）（{WHEN}）"
    assert dict(rows_of(blocks_of(live_state())["exchange"]))["止损单号对应关系"] == f"已核实（{WHEN}）"
    with locale_scope(EN_US):
        english = blocks_of(live_state(mode="dry"))
        assert dict(rows_of(english["exchange"]))["Stop order id mapping"] == (
            f"Verified (dry book only; says nothing about the real exchange) ({WHEN})")


def test_unverified_mapping_read_failure_and_empty_lists():
    orders = {"checked_ms": START_MS, "ok_ms": START_MS - 60_000, "read_ok": False, "mapping": "unverified", "foreign": [],
              "inflight_count": 0, "stale_stops": []}
    exchange = dict(rows_of(blocks_of(live_state(exchange_orders=orders, stop_missing=[], ledger_ext_error=None,
                                                 ledger_errors=0))["exchange"]))
    assert exchange["止损单号对应关系"] == ("未核实：引擎还没在交易所条件单里见过自己的止损单号，止损单缺失和条件单类外来单只记录、不暂停")
    assert exchange["核对时间"] == "上一轮读取失败"
    assert (exchange["止损单缺失"], exchange["不是引擎的挂单"], exchange["待撤的旧止损单"], exchange["引擎在途单"]) == ("0", "0", "0", "0")
    assert "" not in exchange  # 没有迁移失败那一行
    many = [{"symbol": f"S{i}USDT", "side": "LONG", "since_ms": START_MS, "mapping": "verified"} for i in range(7)]
    text = dict(rows_of(blocks_of(live_state(stop_missing=many))["exchange"]))["止损单缺失"]
    assert text == "7 条：S0USDT 多、S1USDT 多、S2USDT 多、S3USDT 多、S4USDT 多…"  # 前 5 个


def test_account_config_dry_and_read_failed():
    dry = blocks_of(live_state(mode="dry", account_config={"status": "dry_not_checked", "multi_assets": None,
                                                         "expected": {"leverage_max": None, "margin_mode": None,
                                                                      "multi_assets": None}}))
    assert rows_of(dry["account_config"]) == [
        ("读取状态", "演练不查"), ("联合保证金", "演练不查"),
        ("期望值", "杠杆上限 未设（只记录） · 保证金模式 未设（只记录） · 联合保证金 未设（只记录）")]
    failed = blocks_of(live_state(account_config={"status": "read_failed", "multi_assets": None,
                                                 "expected": {"leverage_max": None, "margin_mode": "isolated", "multi_assets": True}}))
    assert [(r.text, r.tone) for r in failed["account_config"].rows][0] == ("读取失败", "warn")
    assert failed["account_config"].rows[2].text == "杠杆上限 未设（只记录） · 保证金模式 逐仓 · 联合保证金 是"


def test_risk_blocks_never_raise_on_junk():
    for junk in ({"env": "engine", "engine": {"capabilities": "x", "open_holds": "y", "stop_missing": {}, "exchange_orders": [],
                                              "account_config": 3, "exposure": "z", "ledger_errors": "n"}},
                 {"env": "engine", "engine": {"capabilities": CAPS, "open_holds": [1, None, {"since_ms": "x"}],
                                              "exchange_orders": {"foreign": 5, "stale_stops": "q", "mapping": 1}}},
                 None, "x"):
        blocks = EV.risk_blocks(junk, tz=UTC)
        assert len(blocks) == 8 and all(isinstance(r.text, str) and r.text for b in blocks for r in b.rows)


# ------------------------------------------------------------------ 名单页（C-5 第 2 条，K-S-9）

def s2_watchlist(*, per_symbol: Any = True) -> dict:
    return make_watchlist(members=[
        {"symbol": "LTCUSDT", "direction": "LONG", "score": "8", "first_selected_ms": START_MS, "held": False,
         "avoid_reason": "open_failed", "avoid_detail": "-4164 Order's notional must be no smaller than 20 " + "x" * 100,
         "notional_usdt": "20", "exchange_leverage": 5, "margin_mode": "cross", "open_hold": "qty_mismatch"},
        {"symbol": "ETHUSDT", "direction": "SHORT", "score": "7", "first_selected_ms": START_MS, "held": True,
         "avoid_reason": "exchange_rule", "avoid_detail": None, "notional_usdt": "10", "exchange_leverage": None,
         "margin_mode": None, "open_hold": None},
    ], rules_refreshed_ms=START_MS, per_symbol_effective=per_symbol)


def table_state(*, caps: Any = CAPS) -> dict:
    return make_engine_state(engine={"capabilities": caps, "bridge": {"effective": {"trade_notional_by_symbol": {"LTCUSDT": 20.0}}}})


def test_watchlist_rows_show_the_four_new_cells_and_the_open_failed_detail():
    rows = EV.watchlist_rows(s2_watchlist(), table_state(), tz=UTC)
    first, second = rows
    detail = "-4164 Order's notional must be no smaller than 20 " + "x" * 100
    assert first["avoid"] == "交易所拒绝了开仓单（" + detail[:80] + "…）"
    assert (first["notional_usdt"], first["exchange_leverage"], first["margin_mode"], first["open_hold"]) == (
        "20", "5x", "全仓", "数量与交易所不一致")
    assert second["avoid"] == "不满足交易所下单规则（最小金额、数量或精度）"
    assert (second["notional_usdt"], second["exchange_leverage"], second["margin_mode"], second["open_hold"]) == ("10", DASH, DASH, DASH)


def test_watchlist_notional_says_not_in_effect_when_per_symbol_is_not_effective():
    rows = EV.watchlist_rows(s2_watchlist(per_symbol=False), table_state(caps=None), tz=UTC)
    assert [r["notional_usdt"] for r in rows] == ["未生效，按全局", "10"]  # 表里有的币不显示表里的值（K-S-9）
    old = EV.watchlist_rows(make_watchlist(), make_engine_state(), tz=UTC)  # 旧内核：没有新键
    assert {(r["notional_usdt"], r["exchange_leverage"], r["margin_mode"], r["open_hold"]) for r in old} == {(DASH, DASH, DASH, DASH)}


def test_watchlist_grid_puts_the_four_new_columns_before_the_reason():
    options = EV.engine_watchlist_grid_options(EV.watchlist_rows(s2_watchlist(), table_state(), tz=UTC))
    fields = [c["field"] for c in options["columnDefs"]]
    assert fields == ["symbol", "side", "first_selected", "score", "held", "notional_usdt", "exchange_leverage", "margin_mode",
                      "open_hold", "avoid"]
    headers = {c["field"]: c["headerName"] for c in options["columnDefs"]}
    assert [headers[f] for f in fields[5:9]] == ["本币金额", "交易所杠杆", "保证金模式", "暂停"]
    with locale_scope(EN_US):
        english = EV.engine_watchlist_grid_options([])
        assert [c["headerName"] for c in english["columnDefs"]][5:9] == ["Notional", "Exchange leverage", "Margin mode", "Paused"]


def test_watchlist_notes():
    notes = EV.watchlist_notes(s2_watchlist(per_symbol=False), table_state(caps=None), tz=UTC)
    assert notes == [("rules", f"合约清单更新于 {WHEN}", "info"),
                     ("per_symbol", "单币种金额要第二阶段的引擎才生效，现在按全局金额", "warn")]
    assert EV.watchlist_notes(s2_watchlist(), table_state(), tz=UTC) == [("rules", f"合约清单更新于 {WHEN}", "info")]
    assert EV.watchlist_notes(make_watchlist(), make_engine_state(), tz=UTC) == []  # 旧内核、没有单币种表


# ------------------------------------------------------------------ 任务页（C-5 第 3 条，R-21 ②）

def test_task_rows_show_notional_and_hold_and_follow_the_capability():
    data = {"cycle": {"cycle_id": 41}, "items": [
        {**symbol_item("LTCUSDT"), "notional_usdt": "20", "open_hold": "fill_mismatch"},
        {**symbol_item("ETHUSDT"), "notional_usdt": "10", "open_hold": None},
    ]}
    rows = EV.task_rows(data, tz=UTC, state=table_state())
    assert [(r["notional"], r["open_hold"]) for r in rows] == [("20", "成交数量不符"), ("10", DASH)]
    without = EV.task_rows(data, tz=UTC, state=table_state(caps=None))
    assert [r["notional"] for r in without] == ["未生效，按全局", "10"]
    assert [r["notional"] for r in EV.task_rows(data, tz=UTC)] == ["20", "10"]  # 不传 state：没有单币种表可比，照内核给的显示
    assert dict(EV.TASK_COLUMNS)["notional"] == "本币金额" and dict(EV.TASK_COLUMNS)["open_hold"] == "暂停"


# ------------------------------------------------------------------ 订单页（C-5 第 4 条，R-21 ④）

def test_order_rows_carry_the_three_engine_cells_and_the_columns_are_separate():
    data = {"system": [
        {"client_order_id": "c-1", "symbol": "BTCUSDT", "position_side": "LONG", "kind": "open", "qty": "0.010",
         "avg_price": "60000.5", "state": "FILLED", "raw_status": "ok", "sent_ms": START_MS, "ref_price": "60010",
         "exchange_order_id": "88001", "exchange_status": "FILLED", "verify_result": None},
        {"client_order_id": None, "kind": "stop_cancel", "state": "CANCELLED", "raw_status": "dry", "sent_ms": START_MS},
    ]}
    rows = EV.order_rows(data, tz=UTC)
    assert [(r["ref_price"], r["avg_price"], r["exchange_order_id"]) for r in rows] == [("60010", "60000.5", "88001"),
                                                                                       (DASH, DASH, DASH)]
    assert [label for _f, label in EV.ORDER_ENGINE_COLUMNS] == ["下单参考价", "成交均价", "交易所订单号"]
    assert [f for f, _l in EV.ORDER_COLUMNS] == ["time", "symbol", "side", "kind", "reason", "qty", "price", "result", "order_id",
                                                 "mode"]  # 原有列不改
    with locale_scope(EN_US):
        assert [c["label"] for c in EV.table_columns(EV.ORDER_ENGINE_COLUMNS)] == ["Order ref. price", "Average fill",
                                                                                   "Exchange order ID"]


# ------------------------------------------------------------------ 持仓页（C-5 第 1 条，R-21 ③）

def test_position_columns_add_margin_mode_and_exchange_qty_before_the_note():
    fields = [c["field"] for c in EV.engine_position_columns("strategy")]
    assert fields[-3:] == ["margin_mode_text", "exchange_qty", "note"] and fields.count("note") == 1
    assert fields[:-3] == [c["field"] for c in G.position_columns("strategy")]  # 「杠杆」「强平价」本来就在
    columns = {c["field"]: c for c in EV.engine_position_columns("strategy")}
    assert (columns["margin_mode_text"]["headerName"], columns["exchange_qty"]["headerName"]) == ("保证金模式", "交易所数量")
    assert columns["exchange_qty"][":cellClass"] == EV.EXCHANGE_QTY_WARN_JS
    assert [c["field"] for c in EV.engine_position_columns("untracked")] == [c["field"] for c in G.position_columns("external")]
    groups = EV.engine_position_groups([make_position(id=1, margin_mode="isolated", exchange_qty="0.02", consistent=False),
                                        make_position(id=2, symbol="ETHUSDT", margin_mode=None, exchange_qty=None)], [], tz=UTC)
    first, second = groups[0].rows
    assert (first["margin_mode_text"], first["exchange_qty"], first["exchange_qty_warn"]) == ("逐仓", "0.02", True)
    assert (second["margin_mode_text"], second["exchange_qty"], second["exchange_qty_warn"]) == (DASH, DASH, False)
    hostile = EV.engine_position_grid_options("strategy", [{**first, "symbol": "'); alert(1); //"}])
    assert not any("alert" in str(c.get(":cellClass", "")) for c in hostile["columnDefs"])


def test_positions_notes_quote_time_and_contracts_no_longer_tradable():
    positions = [{"id": 1, "quote_ms": START_MS - 1_000}, {"id": 2, "quote_ms": START_MS}, {"id": 3}]
    state = make_engine_state(engine={"anomalies": [{"symbol": "LUNAUSDT", "kind": "held_no_market"},
                                                    {"symbol": "LUNAUSDT", "kind": "held_no_market"},
                                                    {"symbol": "XUSDT", "kind": "other"}]})
    assert EV.positions_notes(positions, state, tz=UTC) == [
        ("quote", f"行情是引擎上一轮 {WHEN} 的值", "info"),
        ("no_market", "合约已不可交易：LUNAUSDT（只提示，持仓照常由原策略管理）", "warn")]
    assert EV.positions_notes([make_position()], make_engine_state(), tz=UTC) == []


# ------------------------------------------------------------------ 逐笔页（C-5 第 5 条，K-C-6）

def test_trade_rows_dash_unknown_fees_and_funding_and_cost_basis_actual_has_no_estimate_mark():
    data = make_trades(
        make_trade(id=1, pnl_is_estimate=False, cost_basis="actual", fee_known=True, funding_known=True, entry_reason="signal"),
        make_trade(id=2, pnl_is_estimate=True, cost_basis="estimate", fee_known=False, funding_known=False, entry_reason=None,
                   fees="0", funding=None),
        make_trade(id=3, pnl_is_estimate=None, cost_basis="actual", fee_known=True, funding_known=False, entry_reason="claimed"),
        make_trade(id=4))  # 旧内核：没有新键，照原样
    rows = EV.trade_rows(data, tz=UTC)
    assert [r["net"] for r in rows] == ["+9.40", "+9.40（估）", "+9.40", "+9.40（估）"]
    assert [(r["fees"], r["funding"]) for r in rows] == [("0.50", "0.10"), (DASH, DASH), ("0.50", DASH), ("0.50", "0.10")]
    assert [r["entry_reason"] for r in rows] == ["signal", DASH, "claimed", "名单做多 BTCUSDT（分数 8.5）"]
    assert EV.TRADES_COST_NOTE == "手续费、资金费「—」= 还不知道，不是 0"
    with locale_scope(EN_US):
        from dmr_console.i18n import tr
        assert tr(EV.TRADES_COST_NOTE) == "\"—\" for fees or funding means not known yet, not zero"


# ------------------------------------------------------------------ 设置页的纯逻辑（C-1、C-2）

AMOUNTS_ITEM = config_item("trade_notional_by_symbol", {"LTCUSDT": "20", "ETHUSDT": "15"}, group="引擎",
                           editable_by=("developer", "investor"), effective={"ETHUSDT": "15.0", "LTCUSDT": "20"},
                           kind="symbol_amounts", default={})


def amounts_row() -> C.ConfigRow:
    return C.config_groups([AMOUNTS_ITEM])[0].rows[0]


def test_symbol_amounts_row_kind_display_and_input_text():
    row = amounts_row()
    assert row.kind == "symbol_amounts"
    assert row.value_text == "ETHUSDT=15, LTCUSDT=20" and row.input_text == "ETHUSDT=15\nLTCUSDT=20"
    assert row.default_text == "（空：所有币用全局单笔金额）"
    assert C.format_value({}) == "（空：所有币用全局单笔金额）"
    with locale_scope(EN_US):
        assert C.format_value({}) == "(empty: every symbol uses the global notional)"
    engine_row = EV.engine_config_groups([AMOUNTS_ITEM], role="investor")[0].rows[0]
    assert engine_row.differs is False and engine_row.editable is True  # 金额按 Decimal 比：15 与 15.0 相同
    assert EV.same_value({"LTCUSDT": "20"}, {"LTCUSDT": 20.0}) is True
    assert EV.same_value({"LTCUSDT": "20"}, {"LTCUSDT": "21"}) is False
    assert EV.same_value({"LTCUSDT": "20"}, {"ETHUSDT": "20"}) is False
    assert EV.same_value({}, None) is False and EV.same_value({"A": 1}, "1") is False


def test_kind_comes_from_the_kernel_when_it_is_known_otherwise_it_is_inferred():
    bool_item = config_item("engine_expected_multi_assets", None, group="引擎", nullable=True, kind="bool")
    assert C.config_groups([bool_item])[0].rows[0].kind == "bool"  # 值和缺省都是空：没有 kind 时会推成 decimal
    assert C.config_groups([{**bool_item, "kind": None}])[0].rows[0].kind == "decimal"
    assert C.config_groups([{**bool_item, "kind": "weird"}])[0].rows[0].kind == "decimal"
    plain = {k: v for k, v in AMOUNTS_ITEM.items() if k != "kind"}
    assert C.config_groups([plain])[0].rows[0].kind == "symbol_amounts"  # 字典 → symbol_amounts


@pytest.mark.parametrize("text,expected", [
    ("ltcusdt=20, ETHUSDT = 15.5; 币安人生USDT=6\n\n", ({"LTCUSDT": "20", "ETHUSDT": "15.5", "币安人生USDT": "6"}, "")),
    ("", ({}, "")),
    ("  \n ,; ", ({}, "")),
    ("LTC=20", (None, "LTC 不是交易所合约代码（要以 USDT 结尾，例如 LTCUSDT）")),
    ("LTCUSDC=20", (None, "LTCUSDC 不是交易所合约代码（要以 USDT 结尾，例如 LTCUSDT）")),
    ("USDT=5", (None, "USDT 不是交易所合约代码（要以 USDT 结尾，例如 LTCUSDT）")),
    ("LTC-USDT=20", (None, "第 1 行写法不对：LTC-USDT=20")),
    ("LTCUSDT=20\nETHUSDT=abc", (None, "第 2 行写法不对：ETHUSDT=abc")),
    ("LTCUSDT=0", (None, "第 1 行写法不对：LTCUSDT=0")),
    ("LTCUSDT=20\nltcusdt=30", (None, "合约代码重复：LTCUSDT")),
])
def test_parse_symbol_amounts(text, expected):
    assert C.parse_input(amounts_row(), text) == expected


def test_parse_symbol_amounts_in_english():
    with locale_scope(EN_US):
        assert C.parse_input(amounts_row(), "LTC=20")[1] == "LTC is not an exchange symbol (it must end with USDT, e.g. LTCUSDT)"
        assert C.parse_input(amounts_row(), "x")[1] == "Line 1 is malformed: x"
        assert C.parse_input(amounts_row(), "AUSDT=1,AUSDT=2")[1] == "Duplicate symbol: AUSDT"


def test_nullable_bool_parse_and_display():
    item = config_item("engine_expected_multi_assets", None, group="引擎", nullable=True, kind="bool")
    row = EV.engine_config_groups([item], role="developer")[0].rows[0]
    assert row.nullable is True and row.kind == "bool"
    assert C.parse_input(row, None) == (None, "")
    assert C.parse_input(row, True) == (True, "") and C.parse_input(row, False) == (False, "")
    assert row.value_text == "未设（只记录）"
    assert C.format_row_value(row, None) == "未设（只记录）" and C.format_row_value(row, False) == "否"
    assert C.format_value(None, nullable_bool=True) == "未设（只记录）" and C.format_value(None) == "未设置"
    strict = replace(row, nullable=False)
    assert C.parse_input(strict, None) == (None, "需要选择是或否")  # 不可空的布尔项照旧
    assert C.format_row_value(strict, None) == "未设置"


def test_setting_texts_say_written_to_the_engine_and_the_version_line():
    rows = {r.key: r for g in EV.engine_config_groups(CONFIG, role="developer") for r in g.rows}
    assert EV.setting_texts(rows["trade_notional_usdt"])[0] == "已写给引擎的值：10"
    assert EV.settings_version_text(make_engine_state()) == "设置版本：已写 7，引擎已读 7"
    assert EV.settings_version_text({"env": "engine"}) == f"设置版本：已写 {DASH}，引擎已读 {DASH}"
    with locale_scope(EN_US):
        assert EV.settings_version_text(make_engine_state()) == "Settings version: written 7, read by engine 7"


def test_symbol_amounts_warning_only_when_the_engine_lacks_the_capability_and_the_table_is_not_empty():
    assert EV.symbol_amounts_unsupported(make_engine_state(), {"LTCUSDT": "20"}) is True  # capabilities 为 null
    assert EV.symbol_amounts_unsupported(make_engine_state(engine={"capabilities": ["s2_guard"]}), {"LTCUSDT": "20"}) is True
    assert EV.symbol_amounts_unsupported(make_engine_state(engine={"capabilities": CAPS}), {"LTCUSDT": "20"}) is False
    assert EV.symbol_amounts_unsupported(make_engine_state(), {}) is False


# ------------------------------------------------------------------ 估算（C-2 第 4 条、m11）

def test_capacity_estimate_hand_samples():
    assert EV.capacity_estimate(10, {"A": 50, "B": 30}, 3) == Decimal("90")
    assert EV.capacity_estimate(10, {"A": 50, "B": 30}, 1) == Decimal("50")
    assert EV.capacity_estimate("10", {}, 30) == Decimal("300")
    assert EV.capacity_estimate(10, {"C": 5}, 2) == Decimal("20")  # 低于全局金额的项不会被取到
    assert EV.capacity_estimate(None, {"A": 50}, 3) is None and EV.capacity_estimate(10, {}, None) is None


def test_confirm_estimates_per_key():
    table = make_engine_state(engine={"bridge": {"effective": {"trade_notional_by_symbol": {"AUSDT": 50.0, "BUSDT": 30.0},
                                                               "max_symbols": 3}}})
    plain = make_engine_state()  # 全局 10、名额 30、总杠杆上限 10、权益 1000、总资金口径 1000、单币种表空
    assert EV.confirm_estimate("trade_notional_usdt", "10", table) == [
        "按名额上限 3 个、取生效金额最大的 3 个币，满额约 90.00 USDT 名义", "单独设置了金额的 2 个币不跟着变（最高 50 USDT）"]
    assert EV.confirm_estimate("trade_notional_usdt", "12", plain) == ["每笔新开仓名义 12 USDT；按名额上限 30 个满额约 360.00 USDT 名义"]
    assert EV.confirm_estimate("trade_notional_by_symbol", {"AUSDT": "50", "BUSDT": "30"}, plain) == [
        "共 2 个币单独设置，最高 50 USDT", "按名额上限 30 个、取生效金额最大的 30 个币，满额约 360.00 USDT 名义"]
    assert EV.confirm_estimate("trade_notional_by_symbol", None, plain) == ["每笔新开仓名义 10 USDT；按名额上限 30 个满额约 300.00 USDT 名义"]
    assert EV.confirm_estimate("max_symbols", 5, plain) == ["满额约 50.00 USDT 名义"]
    assert EV.confirm_estimate("max_symbols", 2, table) == ["按名额上限 2 个、取生效金额最大的 2 个币，满额约 80.00 USDT 名义"]
    assert EV.confirm_estimate("engine_capital_usdt", "500", plain) == [
        "总资金取权益和 500 里较小的一个；按总杠杆上限 10 倍最多约 5,000.00 USDT 名义"]
    assert EV.confirm_estimate("engine_capital_usdt", None, plain) == ["总资金 全部权益 1,000.00 × 10 倍 ≈ 10,000.00 USDT 名义上限"]
    assert EV.confirm_estimate("engine_leverage_cap", 5, plain) == ["总资金 1,000.00 × 5 倍 ≈ 5,000.00 USDT 名义上限"]
    assert EV.confirm_estimate("trade_notional_max_usdt", "50", plain) == ["单笔金额（含单币种金额）都不能超过 50 USDT"]
    for key in ("engine_expected_leverage_max", "engine_expected_margin_mode", "engine_expected_multi_assets"):
        assert EV.confirm_estimate(key, None, plain) == ["填了以后，交易所设置不符或读不到的币不再新开仓；留空只记录展示"]
    for key in ("timeframe_short", "timeframe_long"):
        assert EV.confirm_estimate(key, "1h", plain) == ["没有持仓的币下一轮起用新周期，有持仓的币平仓后才换"]
    assert EV.confirm_estimate("engine_long_program", True, plain) == []
    assert EV.confirm_estimate("trade_notional_usdt", "12", {"env": "engine"}) == []  # 取不到的项不写


def test_confirm_view_and_the_live_summary():
    row = {r.key: r for g in EV.engine_config_groups(CONFIG, role="developer") for r in g.rows}["trade_notional_usdt"]
    view = EV.confirm_view(row, "12", False, make_engine_state())
    assert (view.title, view.change, view.applies, view.mode, view.mode_tone, view.submit) == (
        "确认修改 trade_notional_usdt", "原值 10 → 新值 12", "生效：引擎下一轮起生效", "引擎当前模式：演练", "info", "确认保存")
    assert view.estimates == ("估算：每笔新开仓名义 12 USDT；按名额上限 30 个满额约 360.00 USDT 名义",)
    cleared = EV.confirm_view(row, None, True, make_engine_state(engine={"mode": "live"}))
    assert (cleared.change, cleared.mode, cleared.mode_tone, cleared.submit) == ("原值 10 → 新值 未设置", "引擎当前模式：真实", "danger",
                                                                                 "确认清空")
    assert EV.CONFIRM_KEYS == ("trade_notional_usdt", "engine_capital_usdt", "trade_notional_max_usdt", "max_symbols",
                               "engine_leverage_cap", "trade_notional_by_symbol", "engine_expected_leverage_max",
                               "engine_expected_margin_mode", "engine_expected_multi_assets", "timeframe_short", "timeframe_long",
                               "engine_long_program")
    assert EV.live_confirm_summary(make_engine_state()) == (
        "参数：单笔 10 USDT · 投入资金 全部权益 · 总杠杆上限 10 倍 · 名额 30 · 模型 模型 1 · 完全自动化量化交易")
    assert "投入资金 500 USDT" in EV.live_confirm_summary(make_engine_state(engine={"bridge": {"effective": {"capital_usdt": 500.0}}}))
    assert EV.live_confirm_summary({"env": "engine"}).startswith(f"参数：单笔 {DASH} USDT · 投入资金 {DASH}")
    with locale_scope(EN_US):
        assert EV.confirm_view(row, "12", False, make_engine_state()).change == "10 → 12"
        assert EV.live_confirm_summary(make_engine_state()).startswith("Parameters: 10 USDT per entry · capital Full equity")


def test_start_view_per_mode():
    dry = EV.start_view(make_engine_state())
    assert (dry.mode_text, dry.mode_tone, dry.dry, dry.live, dry.summary, dry.unconfirmed) == (
        "引擎当前模式：演练", "warn", True, False, "", False)
    live = EV.start_view(make_engine_state(engine={"mode": "live"}))
    assert (live.mode_text, live.mode_tone, live.live, live.unconfirmed) == ("引擎当前模式：真实", "danger", True, True)
    assert live.summary.startswith("参数：单笔 10 USDT")
    confirmed = EV.start_view(make_engine_state(engine={"mode": "live", "bridge": {"effective": {"live_confirm": True}}}))
    assert confirmed.unconfirmed is False
    unknown = EV.start_view(make_engine_state(engine={"mode": None}))
    assert (unknown.mode_text, unknown.mode_tone) == ("引擎当前模式：未知", "unknown")


# ------------------------------------------------------------------ 统计页的纯逻辑（C-6）

EXTRA = {"profit_factor": "1.5", "max_drawdown": "12.3456", "max_loss_streak": 3, "max_equity_drawdown_pct": "2.5",
         "net_return_pct": "-1.25", "capital_base": "1000", "avg_capital_usage": "0.1234",
         "execution": {"open": {"count": 2, "slippage_bps": {"mean": "1.5", "p50": "1", "p90": "3"},
                                "sent_latency_ms": {"mean": "1200", "p50": 1000, "p90": 2000},
                                "report_latency_ms": {"mean": None, "p50": None, "p90": None}}}}


def test_stats_kernel_note_by_mode():
    assert EV.stats_kernel_note(make_engine_state(), {}) == "演练：全部是估算，未扣手续费和资金费，没有滑点，止损单不触发"
    live = make_engine_state(engine={"mode": "live"})
    stats = {"engine_cost": {"actual_count": 3, "estimate_count": 1, "fee_unknown_count": 1, "funding_unknown_count": 2}}
    assert EV.stats_kernel_note(live, stats) == "真实：实际 3 笔、估算 1 笔；手续费未知 1 笔、资金费未知 2 笔"
    assert EV.stats_kernel_note(live, None) == f"真实：实际 {DASH} 笔、估算 {DASH} 笔；手续费未知 {DASH} 笔、资金费未知 {DASH} 笔"
    assert EV.stats_kernel_note(make_engine_state(engine={"mode": None}), stats) is None
    with locale_scope(EN_US):
        assert EV.stats_kernel_note(live, stats) == "Live: 3 actual and 1 estimated trades; fees unknown for 1, funding unknown for 2"


def test_method_notes_in_engine_mode_name_the_kernel_for_drawdown_and_streak():
    """审查 C-V-1：引擎模式的口径说明第 2、3 条写明最大回撤、最长连续亏损由内核按所选区间的全部已平仓交易计算，第 5 条的「只含最近的
    交易」不含这两项，第 7 条不说「内核没有权益时间序列」；条数不变；缺省模式逐字不变；英文没有汉字。"""
    label = "UTC+07:00"
    default, engine = A.method_notes(label), A.method_notes(label, engine=True)
    assert A.method_notes(label, engine=False) == default and len(default) == len(engine) == 7
    assert default[1].startswith("派生指标与图表由控制台按逐笔数据计算（Decimal）") and "最大回撤附发生区间" in default[1]
    assert default[2].startswith("最长连续亏损：按平仓时间顺序") and default[6].startswith("不提供夏普比率：内核没有权益时间序列")
    assert [engine[i] for i in (0, 3, 5)] == [default[i] for i in (0, 3, 5)]  # 第 1、4、6 条两种模式相同
    assert engine[1].startswith("派生指标里的最大回撤由内核按所选区间的全部已平仓交易计算")
    assert "其余派生指标与图表由控制台按逐笔数据计算" in engine[1] and "最大回撤附发生区间" not in engine[1]
    assert engine[2].startswith("最长连续亏损由内核按所选区间的全部已平仓交易计算")
    assert "除最大回撤、最长连续亏损外" in engine[4] and "1000" in engine[4] and "30" in engine[4]
    assert "夏普比率" in engine[6] and "权益时间序列" not in engine[6]
    assert all("权益时间序列" not in note for note in engine)
    with locale_scope(EN_US):
        english = A.method_notes(label, engine=True)
        assert len(english) == 7 and not any("\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef"
                                             for note in english for ch in note), english
        assert english[1].startswith("In the derived metrics, the maximum drawdown is computed by the kernel")
        assert english[2].startswith("The longest losing streak is computed by the kernel")
        assert "equity time series" not in english[6] and "Sharpe" in english[6]
        assert A.method_notes(label)[6].startswith("No Sharpe ratio is provided: the kernel has no equity time series")


def test_engine_extra_rows_execution_and_derived_texts():
    assert EV.engine_extra_rows(EXTRA) == [
        ("profit_factor", "利润因子", "1.50"), ("max_loss_streak", "最长连续亏损", "3 笔"),
        ("max_drawdown", "逐笔最大回撤（USDT）", "12.35"), ("max_equity_drawdown_pct", "权益最大回撤", "2.50%"),
        ("net_return_pct", "区间净收益率", "-1.25%"), ("avg_capital_usage", "平均资金使用率", "12.34%")]  # 比值 0.1234 → 12.34%
    assert [text for _k, _l, text in EV.engine_extra_rows(None)] == [DASH] * 6
    assert EV.execution_rows(EXTRA) == [
        {"category": "开仓", "count": "2", "slippage": "均值 1.50 · 中位 1.00 · 90 分位 3.00",
         "sent": "均值 1.2 秒 · 中位 1.0 秒 · 90 分位 2.0 秒", "report": DASH},
        {"category": "平仓", "count": DASH, "slippage": DASH, "sent": DASH, "report": DASH}]
    derived = EV.engine_derived_texts(EXTRA)
    assert (derived["max_drawdown"]["value"], derived["streak"]["value"]) == ("-12.35", "3 笔")
    assert derived["max_drawdown"]["sub"] == "内核按所选区间的全部已平仓交易计算"
    assert EV.engine_derived_texts(None)["max_drawdown"]["value"] == DASH
    assert EV.engine_derived_texts({"max_drawdown": "0", "max_loss_streak": 0})["max_drawdown"]["value"] == "0.00"
    by, rows = EV.engine_group_rows({"engine_groups": {"by": "program", "groups": [{"key": "short", "stats": make_stat_block()}]}})
    assert by == "program" and [r["key"] for r in rows] == ["short"]
    assert EV.engine_group_rows({}) == (None, [])
    with locale_scope(EN_US):
        assert [label for _k, label, _t in EV.engine_extra_rows(EXTRA)] == [
            "Profit factor", "Longest losing streak", "Max trade-sequence drawdown (USDT)", "Max equity drawdown",
            "Net return over the period", "Average capital usage"]


def test_account_equity_chart_uses_only_constant_javascript():
    data = {"items": [{"ts_ms": START_MS, "equity": "1000"}, {"ts_ms": START_MS - 60_000, "equity": "990.5"},
                      {"ts_ms": "x", "equity": "1"}, {"ts_ms": START_MS + 1, "equity": "abc"}]}
    points = A.account_points(data)
    assert [(p.ts_ms, p.equity) for p in points] == [(START_MS - 60_000, Decimal("990.5")), (START_MS, Decimal("1000"))]
    option = A.account_equity_option(points, tz=UTC, updown="global")
    assert option["series"][0]["data"] == [990.5, 1000.0] and option["series"][0]["name"] == "权益"
    assert option["xAxis"]["data"] == ["2025-10-09 08:52:20", WHEN]

    def dynamic(node: Any) -> set[str]:
        found: set[str] = set()
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(key, str) and key.startswith(":"):
                    found.add(value)
                else:
                    found |= dynamic(value)
        elif isinstance(node, list):
            for value in node:
                found |= dynamic(value)
        return found

    assert dynamic(option) and dynamic(option) <= A.CHART_JS
    assert A.account_equity_aria(points) == "权益曲线：2 个点，最新 1,000.00 USDT"
    assert A.account_equity_aria([]) == f"权益曲线：0 个点，最新 {DASH} USDT"


# ------------------------------------------------------------------ 客户端与控制器（§10 R-20）

BASE = "http://127.0.0.1:18200/api/v1"


async def test_client_engine_account_history_is_a_get_with_only_set_parameters():
    kernel = FakeKernel()
    body = {"items": [{"ts_ms": START_MS, "equity": "1000"}], "engine": {"link": "ok"}}
    kernel.reply("GET", "/engine/account_history", body)
    client = KernelClient(BASE, transport=kernel.transport())
    assert await client.engine_account_history(GOOD_TOKEN, since_ms=5, max_points=500, until_ms=None) == body
    sent = kernel.requests[0]
    assert sent.method == "GET" and sent.url.path == "/api/v1/engine/account_history"
    assert dict(sent.url.params) == {"since_ms": "5", "max_points": "500"}
    await client.aclose()


def make_controller(api: Any) -> tuple[LiveController, ManualClock]:
    clock = ManualClock()
    session = ConsoleSession(browser_id="b1", token=GOOD_TOKEN, operator="dev1", session_id="s1", idle_timeout_min=30.0,
                             opened_ms=clock.now_ms(), last_seen_ms=clock.now_ms())
    return LiveController(api, session, clock, operations_enabled=True), clock


def stats_answer(_token: str, **query: Any) -> dict:
    group = query.get("group_by")
    return {**make_stats(groups=[{"key": f"{group}-key", "stats": make_stat_block()}]), "engine": {"link": "ok"},
            "engine_cost": {"actual_count": 1, "estimate_count": 0, "fee_unknown_count": 0, "funding_unknown_count": 0,
                            "from": group},
            "engine_extra": {**EXTRA, "from": group}}


async def test_default_mode_stats_requests_and_shape_are_unchanged():
    api = FakeKernelClient()
    controller, _ = make_controller(api)
    await controller.refresh(["state"])
    await controller.refresh_stats({})
    assert [kw["group_by"] for (n, _a, kw) in api.calls if n == "stats"] == ["model", "ownership", "side", "symbol"]
    assert sorted(controller.stats) == ["groups", "mixed", "overall"]
    assert sorted(controller.stats["groups"]) == ["model", "ownership", "side", "symbol"]


async def test_engine_mode_asks_only_the_chosen_engine_group_and_keeps_cost_and_extra():
    api = S2FakeKernelClient()
    api.set("stats", stats_answer)
    controller, _ = make_controller(api)
    await controller.refresh(["state"])
    await controller.refresh_stats({})
    asked = [kw["group_by"] for (n, _a, kw) in api.calls if n == "stats"]
    assert asked == ["model", "ownership", "side", "symbol", "program"]  # 只多 1 个请求（R-20 ②）
    assert controller.stats["engine_cost"]["from"] == "model" and controller.stats["engine_extra"]["from"] == "model"  # 第一份响应
    assert controller.stats["engine_groups"]["by"] == "program"
    assert controller.stats["engine_groups"]["groups"][0]["key"] == "program-key"
    assert controller.stats["groups"]["side"][0]["key"] == "side-key"
    await controller.refresh_stats(engine_group="week")
    assert [kw["group_by"] for (n, _a, kw) in api.calls if n == "stats"][-5:] == ["model", "ownership", "side", "symbol", "week"]
    assert controller.engine_stats_group == "week" and controller.stats["engine_groups"]["by"] == "week"
    await controller.refresh_stats(engine_group="bogus")  # 不认识的分组不记
    assert controller.engine_stats_group == "week"


async def test_account_history_is_fetched_on_request_for_the_last_seven_days():
    api = S2FakeKernelClient()
    api.set("engine_account_history", {"items": [{"ts_ms": START_MS, "equity": "1000"}], "engine": {"link": "ok"}})
    controller, clock = make_controller(api)
    await controller.refresh(["state"])
    assert not api.calls_of("engine_account_history") and controller.account_history is None
    await controller.refresh_account_history()
    (name, _args, query), = [c for c in api.calls if c[0] == "engine_account_history"]
    assert query == {"since_ms": START_MS - 7 * 24 * 3_600_000, "max_points": 500}
    assert controller.account_history["items"][0]["equity"] == "1000" and controller.versions["account_history"] == 1
    assert await controller.refresh_account_history_if_due(max_age_s=60) is False
    clock.advance(61)
    assert await controller.refresh_account_history_if_due(max_age_s=60) is True


# ------------------------------------------------------------------ 页面：引擎模式下第二阶段的数据（无浏览器、无网络）

def s2_api(state: dict | None = None) -> S2FakeKernelClient:
    """引擎模式各页的假数据（沿用 test_console_engine_pages 的 engine_api），状态缺省是带第二阶段各键的演练状态。"""
    api = S2FakeKernelClient()
    api.script.update(engine_api().script)
    api.set("state", state if state is not None else make_engine_state(seat=SEAT_MINE, allowed=allowed_all(),
                                                                       engine=live_state(mode="dry")["engine"]))
    return api


async def test_pages_show_the_stage2_data_in_engine_mode():
    api = s2_api()
    api.set("positions", [make_position(id=1, quote_ms=START_MS, margin_mode="cross", exchange_qty="0.010",
                                        origin_note="引擎 short 程序 · 周期 30m/2h")])
    api.set("positions_external", EXTERNAL)
    api.set("watchlist", s2_watchlist(per_symbol=True))
    api.set("trades", make_trades(make_trade(id=1, cost_basis="estimate", pnl_is_estimate=True, fee_known=False,
                                             funding_known=False, entry_reason=None)))
    api.set("orders", {**ORDERS, "system": [{**ORDERS["system"][0], "ref_price": "60010", "exchange_order_id": "88001"}]})
    api.set("engine_symbols", {**SYMBOLS, "items": [{**SYMBOLS["items"][0], "notional_usdt": "10", "open_hold": "qty_mismatch"}]})
    async with running_console(api) as h:
        await login_engine(h)
        # 总览：操作面板下的四行操作说明、新的风险说明
        await h.wait_until(lambda: h.has("ov-engine-op-note-4"), "总览的操作说明")
        assert h.text("ov-engine-op-note-1") == "暂停新开仓 = 按「停止」：已有持仓照常止损和平仓（不要用改「真实模式确认」来暂停）"
        assert h.text("ov-engine-op-note-3") == ("紧急停止 = 一键全部平仓（引擎不在时走应急平仓通道）；只平引擎记录的仓，"
                                                "账户里引擎没记录的仓不在内")
        assert h.text("ov-engine-risk-note") == EV.RISK_FOOTER

        await h.goto("/risk", "rk-engine-blocks")
        await h.wait_until(lambda: h.has("rk-engine-account_config-value-0"), "风险中心第二阶段的四块")
        for key in ("margin", "holds", "exchange", "account_config"):
            assert h.has(f"rk-engine-{key}")
        assert h.text("rk-engine-holds-value-0") == "暂停原因：数量与交易所不一致、有不是引擎的挂单，自 2025-10-09 15:53:20"
        assert h.text("rk-engine-exchange-value-4").startswith("已核实（演练账簿，不代表真实交易所）")
        assert h.text("rk-engine-exchange-note") == "演练：止损单由演练账簿模拟，只记录、不进暂停表"
        assert h.text("rk-engine-footer") == EV.RISK_FOOTER
        assert "dmr-eng-tone--danger" in h.element("rk-engine-exchange-value-0").classes

        await h.goto("/positions", "group-strategy")
        await h.wait_until(lambda: h.has("pos-engine-note-quote"), "持仓页的行情时刻")
        assert h.text("pos-engine-note-quote") == "行情是引擎上一轮 2025-10-09 15:53:20 的值"
        assert not h.has("pos-engine-note-no_market")
        await h.wait_until(lambda: h.has("grid-strategy"), "策略开仓的表")
        assert [c["field"] for c in h.element("grid-strategy").options["columnDefs"]][-3:] == ["margin_mode_text", "exchange_qty",
                                                                                               "note"]
        assert grid_rows(h, "grid-strategy")[0]["margin_mode_text"] == "全仓"

        await h.goto("/watchlist", "watchlist-members")
        await h.wait_until(lambda: h.has("watchlist-grid") and h.has("watchlist-engine-note-rules"), "名单表和页头提示")
        assert h.text("watchlist-engine-note-rules") == "合约清单更新于 2025-10-09 15:53:20"
        assert not h.has("watchlist-engine-note-per_symbol")
        assert [m["notional_usdt"] for m in grid_rows(h, "watchlist-grid")] == ["20", "10"]

        await h.goto("/trades", "trades-cost-note")
        assert h.text("trades-cost-note") == "手续费、资金费「—」= 还不知道，不是 0"
        await h.wait_until(lambda: h.has("trades-grid"), "逐笔表")
        assert (grid_rows(h, "trades-grid")[0]["fees"], grid_rows(h, "trades-grid")[0]["funding"]) == (DASH, DASH)

        await h.goto("/orders", "orders-table")
        await h.wait_until(lambda: len(h.rows_of_table("orders-table")) == 1, "下单记录")
        assert [c["label"] for c in h.element("orders-table").columns][-3:] == ["下单参考价", "成交均价", "交易所订单号"]
        assert [c["label"] for c in h.element("orders-table").columns][8] == "客户端订单号"
        row = h.rows_of_table("orders-table")[0]
        assert (row["ref_price"], row["avg_price"], row["exchange_order_id"]) == ("60010", "60000", "88001")

        await h.goto("/tasks", "tasks-table")
        await h.wait_until(lambda: len(h.rows_of_table("tasks-table")) == 1, "任务表")
        assert [c["label"] for c in h.element("tasks-table").columns][-2:] == ["本币金额", "暂停"]
        assert (h.rows_of_table("tasks-table")[0]["notional"], h.rows_of_table("tasks-table")[0]["open_hold"]) == (
            "10", "数量与交易所不一致")


async def test_watchlist_page_warns_when_per_symbol_is_not_effective():
    state = make_engine_state(seat=SEAT_MINE, allowed=allowed_all(),
                              engine={"bridge": {"effective": {"trade_notional_by_symbol": {"LTCUSDT": 20.0}}}})
    api = s2_api(state)
    api.set("watchlist", s2_watchlist(per_symbol=False))
    async with running_console(api) as h:
        await login_engine(h)
        await h.goto("/watchlist", "watchlist-members")
        await h.wait_until(lambda: h.has("watchlist-engine-note-per_symbol"), "单币种金额不生效的警示")
        assert h.text("watchlist-engine-note-per_symbol") == "单币种金额要第二阶段的引擎才生效，现在按全局金额"
        assert "dmr-eng-note--warn" in h.element("watchlist-engine-note-per_symbol").classes
        await h.wait_until(lambda: h.has("watchlist-grid"), "名单表")
        assert [m["notional_usdt"] for m in grid_rows(h, "watchlist-grid")] == ["未生效，按全局", "10"]


async def test_stats_page_engine_panels_note_group_dropdown_and_equity_curve():
    api = s2_api()
    api.set("stats", stats_answer)
    api.set("engine_account_history", {"items": [{"ts_ms": START_MS - 60_000, "equity": "990"}, {"ts_ms": START_MS, "equity": "1000"}],
                                       "engine": {"link": "ok"}})
    async with running_console(api) as h:
        await login_engine(h)
        await h.goto("/stats", "stats-toolbar")
        await h.wait_until(lambda: h.has("stats-grid-engine"), "引擎分组表")
        assert [r["key"] for r in h.rows("stats-grid-engine")] == ["program-key"]
        assert h.element("stats-engine-group-select").value == "program"
        assert h.element("stats-engine-group-select").options == {"program": "程序", "timeframe": "周期", "exit_reason": "平仓原因",
                                                                 "day": "按日", "week": "按周", "month": "按月"}
        await h.wait_until(lambda: h.has("stats-engine-extra"), "资金与执行面板")
        assert h.text("stats-engine-extra-avg_capital_usage") == "12.34%"
        assert h.text("stats-engine-extra-profit_factor") == "1.50"
        assert h.text("stats-engine-net-return-note") == "净收益率的资金口径待项目负责人确认（OD-20），暂按区间起点的总资金"
        assert h.rows_of_table("stats-engine-execution")[0]["slippage"] == "均值 1.50 · 中位 1.00 · 90 分位 3.00"
        assert h.text("stats-engine-exec-dry-note") == "演练的成交价是模拟的，偏差只反映取价时刻不同"
        await h.wait_until(lambda: h.has("stats-engine-equity"), "权益曲线")
        assert h.element("stats-engine-equity").props["aria-label"] == "权益曲线：2 个点，最新 1,000.00 USDT"
        query = [kw for (n, _a, kw) in api.calls if n == "engine_account_history"][0]
        assert query["max_points"] == 500 and query["since_ms"] == START_MS - 7 * 24 * 3_600_000
        assert h.text("stats-kernel-note") == "演练：全部是估算，未扣手续费和资金费，没有滑点，止损单不触发"
        assert not h.has("stats-engine-unrealized-note")
        await h.wait_until(lambda: h.text("stat-derived-streak-value") == "3 笔", "派生指标用内核的连亏")
        assert h.text("stat-derived-max_drawdown-value") == "-12.35"
        # 审查 C-V-1：口径说明是引擎模式的写法（回撤、连亏由内核算；第 7 条不说「内核没有权益时间序列」）
        engine_notes = A.method_notes("UTC+00:00", engine=True)
        assert [h.text(f"stats-method-note-{i}") for i in (2, 3, 7)] == [engine_notes[1], engine_notes[2], engine_notes[6]]
        assert "权益时间序列" not in h.text("stats-method-note-7")
        before = len([1 for (n, _a, _k) in api.calls if n == "stats"])
        h.element("stats-engine-group-select").set_value("week")
        await h.wait_until(lambda: [r["key"] for r in h.rows("stats-grid-engine")] == ["week-key"], "换成按周")
        after = [kw["group_by"] for (n, _a, kw) in api.calls if n == "stats"][before:]
        assert after[:5] == ["model", "ownership", "side", "symbol", "week"]


async def test_stats_page_live_mode_note_lists_the_cost_counts():
    state = make_engine_state(seat=SEAT_MINE, allowed=allowed_all(), engine={"mode": "live"})
    api = s2_api(state)
    api.set("stats", stats_answer)
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "真实", "真实模式的外壳")
        await h.goto("/stats", "stats-toolbar")
        await h.wait_until(lambda: h.text("stats-kernel-note").startswith("真实："), "真实模式的口径")
        assert h.text("stats-kernel-note") == "真实：实际 1 笔、估算 0 笔；手续费未知 0 笔、资金费未知 0 笔"
        assert h.text("stats-engine-unrealized-note") == "未实现盈亏不含平仓手续费和未结算的资金费"
        assert not h.has("stats-engine-exec-dry-note")


async def test_default_mode_stats_page_has_no_engine_panels():
    api = FakeKernelClient()
    async with running_console(api) as h:
        await h.login()
        await h.goto("/stats", "stats-toolbar")
        await h.wait_until(lambda: h.has("stats-grid-model"), "四张分组表")
        assert not h.has("stats-engine-group") and not h.has("stats-engine-extra") and not h.has("stats-engine-group-select")
        assert h.text("stats-kernel-note").startswith("净盈亏已扣除手续费和资金费")
        # 审查 C-V-1：缺省模式的口径说明仍是原文
        assert h.text("stats-method-note-2").startswith("派生指标与图表由控制台按逐笔数据计算（Decimal）")
        assert h.text("stats-method-note-7").startswith("不提供夏普比率：内核没有权益时间序列")
        assert {kw["group_by"] for (n, _a, kw) in api.calls if n == "stats"} == {"model", "ownership", "side", "symbol"}
        await asyncio.sleep(0.2)
        assert not [c for c in api.calls if c[0] == "engine_account_history"]


async def test_settings_page_shows_the_version_line_the_new_effective_text_and_the_symbol_amounts_row():
    api = s2_api(make_engine_state(seat=SEAT_MINE, allowed=allowed_all()))  # capabilities 为 null：单币种金额不生效
    api.set("config", [*CONFIG, AMOUNTS_ITEM])
    async with running_console(api) as h:
        await login_engine(h)
        await h.goto("/settings", "cfg-list")
        await h.wait_until(lambda: h.has("cfg-input-trade_notional_by_symbol"), "单币种金额一行")
        assert h.text("cfg-settings-version") == "设置版本：已写 7，引擎已读 7"
        assert h.text("cfg-effective-trade_notional_usdt") == "已写给引擎的值：10"
        assert h.element("cfg-input-trade_notional_by_symbol").value == "ETHUSDT=15\nLTCUSDT=20"
        assert h.text("cfg-current-trade_notional_by_symbol") == "ETHUSDT=15, LTCUSDT=20"
        assert h.text("cfg-hint-trade_notional_by_symbol") == "每行一个：合约代码=金额，例如 LTCUSDT=20；留空 = 所有币用全局单笔金额"
        assert h.text("cfg-symbol-amounts-unsupported") == "单币种金额要第二阶段的引擎才生效，现在按全局金额"
        assert not h.has("btn-clear-trade_notional_by_symbol")  # 不可空：没有「清空」

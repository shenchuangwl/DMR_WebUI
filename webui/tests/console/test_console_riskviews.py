"""v3 风险视图（dmr_console.riskviews）：敞口、资金利用率、距强平与止损距离、风控余量条。只做加减乘除，不抛异常。"""
from __future__ import annotations

import re
from decimal import Decimal

from console_kit import make_position, make_state
from dmr_console import riskviews as R
from dmr_console.fmt import DASH
from dmr_console.i18n import EN_US, locale_scope
from dmr_console.state import build_status_bar
from dmr_console.link import LinkStatus

CJK = re.compile(r"[　-〿一-鿿＀-￯]")


def test_dec_accepts_kernel_strings_and_rejects_garbage_without_raising():
    assert R.dec("60000.5") == Decimal("60000.5") and R.dec(5) == Decimal(5) and R.dec(" 1 ") == Decimal(1)
    for bad in (None, "", "  ", "abc", True, "NaN", "Infinity", [], {}):
        assert R.dec(bad) is None


def test_margin_usage_is_used_margin_over_equity_and_needs_a_positive_equity():
    state = make_state(account={"known": True, "equity": "1000", "available": "750"})
    assert R.margin_used(state) == Decimal(250)
    assert R.margin_usage(state) == Decimal("0.25")
    assert R.fmt_ratio(R.margin_usage(state)) == "25.00%"
    assert R.margin_usage(make_state(account={"known": True, "equity": "0", "available": "0"})) is None
    assert R.margin_usage(make_state(account={"known": False, "equity": "1000", "available": "900"})) is None
    assert R.margin_usage({"account": {"equity": "x", "available": "1"}}) is None
    assert R.margin_usage(None) is None and R.margin_used("bad") is None


def test_notional_uses_the_mark_price_and_falls_back_to_the_entry_price():
    assert R.notional(make_position(qty="0.010", mark_price="60100")) == Decimal("601.000")
    assert R.notional(make_position(qty="-0.5", mark_price="", avg_price="2000")) == Decimal("1000.0")
    assert R.notional(make_position(qty="0.5", mark_price="0", avg_price="2000")) == Decimal("1000.0")
    assert R.notional(make_position(qty=None)) is None
    assert R.notional(make_position(mark_price=None, avg_price=None)) is None


def test_exposure_sums_long_and_short_per_symbol_skips_closed_duplicates_and_unknown_sides():
    registered = [
        make_position(id=1, symbol="BTCUSDT", side="LONG", qty="0.01", mark_price="60000"),
        make_position(id=2, symbol="ETHUSDT", side="SHORT", qty="1", mark_price="3000"),
        make_position(id=3, symbol="BTCUSDT", side="SHORT", qty="0.005", mark_price="60000"),
        make_position(id=4, symbol="SOLUSDT", side="LONG", qty="10", mark_price="150", status="closed"),
        make_position(id=5, symbol="XRPUSDT", side="BOTH", qty="10", mark_price="1"),
        "not-a-dict",
    ]
    external = [make_position(id=2, symbol="ETHUSDT", side="SHORT", qty="1", mark_price="3000"),  # 重复编号只计一次
                make_position(id=9, symbol="ETHUSDT", side="LONG", qty="0.5", mark_price="3000", status="pending")]
    exp = R.exposure(registered, external, None)
    assert exp.long == Decimal("600.00") + Decimal("1500.0")
    assert exp.short == Decimal(3000) + Decimal("300.000")
    assert exp.gross == exp.long + exp.short and exp.net == exp.long - exp.short
    assert exp.counted == 4 and exp.skipped == 1
    assert [s.symbol for s in exp.by_symbol] == ["ETHUSDT", "BTCUSDT"]  # 按总敞口从大到小
    eth = exp.by_symbol[0]
    assert eth.long == Decimal("1500.0") and eth.short == Decimal(3000) and eth.net == Decimal("-1500.0")
    empty = R.exposure([], None, "x")
    assert empty.gross == 0 and empty.counted == 0 and empty.by_symbol == []


def test_unrealized_total_counts_only_valid_values():
    total, count = R.unrealized_total([make_position(id=1, unrealized_pnl="1.50"), make_position(id=2, unrealized_pnl="-4"),
                                       make_position(id=3, unrealized_pnl=None)], [make_position(id=1, unrealized_pnl="99")])
    assert total == Decimal("-2.50") and count == 2
    assert R.unrealized_total([], None) == (None, 0)


def test_distance_is_positive_while_safe_for_both_sides_and_none_when_missing():
    assert R.distance("LONG", "100", "90") == Decimal("0.1")
    assert R.distance("SHORT", "100", "110") == Decimal("0.1")
    assert R.distance("LONG", "100", "101") == Decimal("-0.01")  # 已越过
    for args in (("LONG", "100", None), ("LONG", None, "90"), ("LONG", "100", "0"), ("BOTH", "100", "90"), ("LONG", "0", "90")):
        assert R.distance(*args) is None
    assert [R.distance_tone(x) for x in (None, Decimal("0.05"), Decimal("0.051"), Decimal("0.15"), Decimal("0.2"))] == \
        ["unknown", "danger", "warn", "warn", "ok"]
    assert R.fmt_ratio(None) == DASH and R.fmt_ratio(Decimal("-0.00001")) == "0.00%" and R.fmt_ratio(Decimal("12.3456")) == "1,234.56%"


def test_position_risk_rows_sort_by_liquidation_distance_and_flag_unprotected_registered_positions():
    rows = R.position_risk_rows([
        make_position(id=1, symbol="BTCUSDT", side="LONG", mark_price="100", liquidation_price="60", stop_price="95"),
        make_position(id=2, symbol="ETHUSDT", side="SHORT", mark_price="100", liquidation_price="104", stop_price="",
                      protection_state="none"),
        make_position(id=3, symbol="SOLUSDT", side="LONG", mark_price="100", liquidation_price=None),
    ])
    assert [r["symbol"] for r in rows] == ["ETHUSDT", "BTCUSDT", "SOLUSDT"]
    eth, btc, sol = rows
    assert eth["liq_distance"] == "4.00%" and eth["liq_tone"] == "danger" and eth["danger"] is True
    assert btc["liq_distance"] == "40.00%" and btc["liq_tone"] == "ok" and btc["stop_distance"] == "5.00%" and btc["stop_tone"] == "danger"
    assert sol["liq_distance"] == DASH and sol["liq_tone"] == "unknown"
    assert btc["side"] == "多 LONG" and btc["side_code"] == "LONG" and btc["protection"] == "系统保护"


def test_headroom_meters_reuse_the_status_bar_texts_and_tones_and_add_used_ratios():
    state = make_state(risk={"daily_loss_limit": "50", "daily_loss_remaining": "10", "max_drawdown_pct": "10",
                             "drawdown_remaining_pct": "7.50", "trades_remaining": 2},
                       limits={"used": 3, "reserved": 1, "cap": 30, "stale": False})
    meters = R.headroom_meters(state)
    assert [m["key"] for m in meters] == ["margin_symbols", "margin_daily_loss", "margin_drawdown", "margin_trades",
                                          "margin_model_loss", "risk"]
    bar = build_status_bar(state, LinkStatus(), now_ms=0, fetched_ms=0)
    for meter in meters:
        chip = bar.chip(meter["key"])
        assert (meter["label"], meter["text"], meter["tone"]) == (chip.label, chip.text, chip.tone)
    by = {m["key"]: m for m in meters}
    assert by["margin_daily_loss"]["ratio"] == Decimal("0.8") and by["margin_daily_loss"]["ratio_text"] == "80.00%"
    assert by["margin_drawdown"]["ratio"] == Decimal("0.25")
    assert by["margin_symbols"]["ratio"] == Decimal(4) / Decimal(30)
    assert by["margin_trades"]["ratio"] is None and by["margin_trades"]["fill"] is None
    over = R.headroom_meters(make_state(risk={"daily_loss_limit": "50", "daily_loss_remaining": "-5"}))
    assert {m["key"]: m for m in over}["margin_daily_loss"]["fill"] == 1  # 进度条封顶
    assert [m["tone"] for m in R.headroom_meters(None)] == ["unknown"] * 6


def test_english_rows_and_meters_have_no_chinese_except_kernel_free_text():
    with locale_scope(EN_US):
        rows = R.position_risk_rows([make_position(stop_note="")])
        meters = R.headroom_meters(make_state())
    for row in rows:
        for key in ("side", "ownership", "protection", "leverage"):
            assert not CJK.search(row[key]), (key, row[key])
    for meter in meters:
        assert not CJK.search(meter["label"]) and not CJK.search(meter["text"]), meter

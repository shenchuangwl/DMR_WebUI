"""派生指标模块的坏数据健壮性（W3-fix，独立安全审查 S3）：riskviews、analytics、strategyviews 的说明写着「任何输入都不抛异常」。

- 不可哈希的持仓编号与状态（列表、对象）：不去重、按「不是登记持仓」处理，不抛 TypeError；
- 超大金额（1e30 这类超出默认 28 位精度、1e400 这类超出 fmt_money 80 位精度、极小分母算出的比值）：两位舍入用足够精度的
  localcontext，格式化用 safefmt（与 fmt 输出逐字节相同，只在超出精度时显示「—」）。

只新增用例；正常数据的口径与输出由各模块原有的测试断言。
"""
from __future__ import annotations

from datetime import timedelta, timezone
from decimal import Decimal

import pytest

from console_kit import make_position, make_state

TZ = timezone(timedelta(hours=7))
UNHASHABLE = ([1], {"a": 1})
HUGE = ("123456789012345678901234567890.123", "1E+30", 10**30, "1e400", "-1e400", Decimal("1e90"))


# ------------------------------------------------------------------ safefmt：正常值与 fmt 逐字节相同，超出精度显示「—」

@pytest.mark.parametrize("value", ["0", "-0.004", "1234567.885", "12.5", 3, Decimal("-9876.545"), None, "", "x", "1e-30", 10**30])
def test_safefmt_matches_fmt_byte_for_byte_on_formattable_values(value):
    from dmr_console import fmt, safefmt

    assert safefmt.fmt_money(value) == fmt.fmt_money(value) and safefmt.fmt_money(value, 4) == fmt.fmt_money(value, 4)
    assert safefmt.fmt_signed_money(value) == fmt.fmt_signed_money(value)
    assert safefmt.fmt_pct(value) == fmt.fmt_pct(value)


def test_safefmt_shows_a_dash_where_fmt_money_runs_out_of_precision():
    from decimal import InvalidOperation

    from dmr_console import fmt, safefmt

    for value in ("1e400", "-1e78", Decimal("1e90")):
        with pytest.raises(InvalidOperation):  # v2 的 fmt 原样保留（不改）
            fmt.fmt_money(value)
        assert safefmt.fmt_money(value) == safefmt.fmt_signed_money(value) == safefmt.fmt_pct(value) == "—"


# ------------------------------------------------------------------ riskviews

@pytest.mark.parametrize("bad", UNHASHABLE, ids=["list", "dict"])
def test_riskviews_take_unhashable_ids_and_statuses_without_raising(bad):
    from dmr_console import riskviews as R

    registered = [make_position(id=bad, status=bad), make_position(id=bad, symbol="ETHUSDT")]
    external = [make_position(id=7, status="pending", protection_state="none")]
    exposure = R.exposure(registered, external)
    assert exposure.counted == 3  # 不可哈希的编号不去重，照常计入
    assert R.unrealized_total(registered, external)[1] == 3
    rows = R.position_risk_rows(registered, external)
    assert len(rows) == 3 and not any(row["danger"] for row in rows)  # 状态不是字符串：不当登记持仓
    assert R.pnl_leaders(registered, external)[1] == 3
    assert R.protection_tone({"protection_state": "none", "status": bad}) == "neutral"
    assert R.registered("managed") and not R.registered(bad) and not R.registered(None)


def test_riskviews_format_huge_values_as_a_dash_instead_of_raising():
    from dmr_console import riskviews as R

    assert R.fmt_ratio(Decimal("1e90")) == "—" and R.fmt_ratio(None) == "—" and R.fmt_ratio(Decimal("0.0523")) == "5.23%"
    huge = [make_position(qty="1e400", mark_price="2", unrealized_pnl="1e400", liquidation_price="1"),
            make_position(id=2, symbol="ETHUSDT", mark_price="1e-400", liquidation_price="5", stop_price="5")]
    rows = {row["id"]: row for row in R.position_risk_rows(huge)}
    assert rows[1]["notional"] == "—" and rows[1]["pnl"] == "—" and rows[1]["liq_distance"] == "50.00%"
    assert rows[2]["liq_distance"] == "—" and rows[2]["stop_distance"] == "—"  # 极小分母：比值超出精度
    by_symbol = {row["symbol"]: row for row in R.exposure_rows(R.exposure(huge))}
    assert by_symbol["BTCUSDT"]["long"] == by_symbol["BTCUSDT"]["gross"] == "—"  # 合计超出精度：格式化为「—」
    assert R.pnl_leaders(huge)[0][0]["pnl"] == "—"
    state = make_state(risk={"daily_loss_remaining": "1e400", "daily_loss_limit": "1e400", "drawdown_remaining_pct": "1",
                             "max_drawdown_pct": "2"})
    assert isinstance(R.headroom_meters(state), list)


# ------------------------------------------------------------------ analytics

@pytest.mark.parametrize("value", HUGE)
def test_analytics_money_sign_and_rounding_handle_huge_values(value):
    from dmr_console import analytics as A

    expected = -1 if str(value).startswith("-") else 1
    assert A.money_sign(value) == expected


def test_analytics_texts_and_charts_do_not_raise_on_huge_trades():
    from dmr_console import analytics as A

    data = {"items": [{"id": 1, "symbol": "BTCUSDT", "net_pnl": "1e400", "close_ms": 1_795_000_000_000},
                      {"id": 2, "symbol": "ETHUSDT", "net_pnl": "-123456789012345678901234567890.5", "close_ms": 1_795_000_100_000},
                      {"id": 3, "symbol": "BTCUSDT", "net_pnl": "1e-400", "close_ms": 1_795_000_200_000}], "total": 3}
    analysis = A.analyze(data, tz=TZ)
    texts = A.metric_texts(analysis, overall={"count": 3, "net_pnl": "1e400"})
    assert isinstance(texts, dict)
    for option in ("equity_option", "daily_option", "symbol_option", "histogram_option"):
        assert isinstance(getattr(A, option)(analysis, updown="global"), dict)
    for aria in ("equity_aria", "daily_aria", "symbol_aria", "histogram_aria"):
        assert isinstance(getattr(A, aria)(analysis), str)
    summary = A.loaded_summary_texts(A.loaded_summary(data))
    assert summary["net"] == "—" and summary["net_sign"] == 1  # 合计超出精度：显示「—」，语气照算


# ------------------------------------------------------------------ strategyviews

@pytest.mark.parametrize("bad", UNHASHABLE, ids=["list", "dict"])
def test_strategyviews_symbol_positions_take_unhashable_ids_and_statuses(bad):
    from dmr_console import strategyviews as S

    rows = S.symbol_positions([make_position(id=bad, status=bad), make_position(id=bad)], [], "BTCUSDT")
    assert len(rows) == 2 and not rows[0]["danger"]


def test_strategyviews_perf_and_market_summary_show_dashes_for_huge_values():
    from dmr_console import strategyviews as S

    perf = S.overall_perf({"overall": {"count": 3, "net_pnl": "1e400", "win_rate": "1e400", "profit_loss_ratio": "1e400"}})
    assert perf.loaded
    summary = S.market_summary({"candles": [[1_795_000_000_000, "1e-400", "2", "1", "1e400", "1"]]}, tz=TZ)
    assert summary.change == "—" and summary.change_tone == "neutral"  # 涨跌幅超出精度：「—」，不是「+—%」

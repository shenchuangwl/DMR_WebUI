"""第二阶段 S2-T-78（约定 K-9，WP-17）：``ledger.engine_stats.extra`` 在固定样本上的手算结果。

利润因子、逐笔最大回撤、最长连续亏损、权益最大回撤、区间净收益率与资金口径、平均资金使用率；执行偏差里买卖两向滑点的符号
（不利为正）、只用合格的行、触发→发出 / 触发→回报的毫秒数、最近秩法分位数。纯函数：不读库、不读时钟。
"""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

from dmr_kernel.ledger import engine_stats

D = Decimal


def trade(trade_id: int, close_ms: int, net: str) -> SimpleNamespace:
    return SimpleNamespace(id=trade_id, close_ms=close_ms, net_pnl=D(net))


# 平仓顺序（相同时刻按编号）：+10, -4, -6, -1, +3, -2, +5；故意打乱给进去
TRADES = [trade(7, 700, "5"), trade(2, 200, "-4"), trade(1, 100, "10"), trade(4, 300, "-1"), trade(3, 300, "-6"),
          trade(6, 600, "-2"), trade(5, 500, "3")]
HISTORY = [{"id": 1, "ts_ms": 1, "equity": 1000.0, "available": 900.0, "gross_notional": 100.0, "capital_basis": 1000.0},
           {"id": 2, "ts_ms": 2, "equity": 1100.0, "available": 900.0, "gross_notional": 200.0, "capital_basis": 1000.0},
           {"id": 3, "ts_ms": 3, "equity": 990.0, "available": 900.0, "gross_notional": 0.0, "capital_basis": 1000.0},
           {"id": 4, "ts_ms": 4, "equity": 1050.0, "available": 900.0, "gross_notional": None, "capital_basis": 1000.0}]


def order(category: str, side: str, ref, avg, *, result: str = "ok", error=None, trigger=None, sent=None, ts=None):
    return {"category": category, "side": side, "ref_price": ref, "avg_price": avg, "result": result, "error": error,
            "trigger_ms": trigger, "sent_ms": sent, "ts_ms": ts}


ORDERS = [
    order("open", "buy", 100.0, 100.5, trigger=1000, sent=1300, ts=1500),          # +50 bp
    order("open", "sell", 200.0, 199.0, trigger=1000, sent=1100, ts=1900),         # +50 bp（卖低了，不利）
    order("open", "buy", 100.0, 99.8, result="dry", trigger=2000, sent=2600, ts=2700),   # -20 bp
    order("open", "buy", 100.0, 120.0, error="InvalidOrder"),                      # 有错误：不算滑点
    order("open", "buy", 100.0, 120.0, result="failed"),                           # 失败：不算
    order("open", "buy", 0.0, 1.0),                                                # 参考价 0：不算
    order("close", "sell", 10.0, 10.1, trigger=5000, sent=5050, ts=5400),          # -100 bp（卖高了，有利）
    order("close", "buy", 10.0, 10.02, trigger=None, sent=6000, ts=6100),          # +20 bp；没有触发时刻：不算延迟
]


def test_the_trade_sequence_metrics():
    out = engine_stats.extra([], TRADES, [], [])
    assert out["profit_factor"] == D("18") / D("13")
    assert out["max_drawdown"] == D("11")                       # 累计 10 → -1
    assert out["max_loss_streak"] == 3
    assert out["max_equity_drawdown_pct"] is None and out["net_return_pct"] is None and out["capital_base"] is None
    assert out["avg_capital_usage"] is None


def test_the_equity_and_capital_metrics():
    out = engine_stats.extra([], TRADES, [], list(reversed(HISTORY)))
    assert out["max_equity_drawdown_pct"] == (D("1100.0") - D("990.0")) / D("1100.0") * 100      # 10%
    assert out["max_equity_drawdown_pct"] == D("10")
    assert out["capital_base"] == D("1000.0")
    assert out["net_return_pct"] == D("5") / D("1000.0") * 100 == D("0.5")
    assert out["avg_capital_usage"] == (D("0.1") + D("0.2") + D("0")) / 3                       # 名义是空的点不算


def test_no_losses_and_no_trades():
    assert engine_stats.extra([], [trade(1, 1, "2")], [], [])["profit_factor"] is None
    empty = engine_stats.extra([], [], [], HISTORY[:1])
    assert empty["profit_factor"] is None and empty["max_drawdown"] == 0 and empty["max_loss_streak"] == 0
    assert empty["max_equity_drawdown_pct"] is None                                            # 少于 2 个点
    assert empty["net_return_pct"] == 0


def test_execution_slippage_signs_and_latencies():
    execution = engine_stats.extra([], [], ORDERS, [])["execution"]
    assert list(execution) == ["open", "close"]
    opened = execution["open"]
    assert opened["count"] == 6
    slip = opened["slippage_bps"]
    assert slip["mean"] == (D("50") + D("50") + D("-20")) / 3
    assert (slip["p50"], slip["p90"]) == (D("50"), D("50"))
    assert opened["sent_latency_ms"] == {"mean": D("1000") / 3, "p50": 300, "p90": 600}
    assert opened["report_latency_ms"] == {"mean": D("2100") / 3, "p50": 700, "p90": 900}
    closed = execution["close"]
    assert closed["count"] == 2
    assert sorted(v for v in (closed["slippage_bps"]["p50"], closed["slippage_bps"]["p90"])) == [D("-100"), D("20")]
    assert closed["slippage_bps"]["mean"] == (D("-100") + D("20")) / 2
    assert closed["sent_latency_ms"] == {"mean": D("50"), "p50": 50, "p90": 50}


def test_nearest_rank_percentiles():
    values = list(range(1, 11))
    assert engine_stats.nearest_rank(values, 50) == 5 and engine_stats.nearest_rank(values, 90) == 9
    assert engine_stats.nearest_rank([7], 90) == 7 and engine_stats.nearest_rank([], 50) is None
    assert engine_stats.nearest_rank([4, 1, 3, 2], 50) == 2
    assert engine_stats.summary([]) == {"mean": None, "p50": None, "p90": None}


def test_bad_values_are_skipped_not_raised():
    odd = [trade(1, 1, "1"), SimpleNamespace(id=2, close_ms=None, net_pnl=D("5")), SimpleNamespace(id=3, close_ms=3,
                                                                                                net_pnl=None)]
    out = engine_stats.extra([], odd, [{"category": "open", "side": "buy", "ref_price": "x", "avg_price": None}],
                             [{"equity": "bad"}, "not a row"])
    assert out["max_drawdown"] == 0 and out["execution"]["open"]["count"] == 1
    assert out["execution"]["open"]["slippage_bps"] == {"mean": None, "p50": None, "p90": None}

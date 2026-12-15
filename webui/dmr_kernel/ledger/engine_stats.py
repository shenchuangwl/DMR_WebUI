"""引擎模式的统计补充与执行偏差（第 1 层 ledger；第二阶段约定 K-9，WP-17）。纯函数：不读库、不读时钟、不写日志。

``extra(trade_rows, records, order_rows, history) -> dict`` 是 ``GET /stats`` 响应里 ``engine_extra`` 的内容
（数值是 ``Decimal``、``int`` 或 ``None``，接口出口由 ``api.views.jsonable`` 转成字符串）：

- ``records``：引擎逐笔换成的 ``TradeRecord``（``bridge.views.trade_record``），按平仓时间、编号排序后算
  利润因子、逐笔最大回撤、最长连续亏损、区间净盈亏；``trade_rows`` 是对应的引擎原始行（目前只用来对上数量，不参与计算）。
- ``history``：``EngineReader.account_history`` 的行（权益、可用、名义、总资金），算权益最大回撤、区间净收益率、平均资金使用率。
  净收益率的资金口径待项目负责人确认（OD-20），暂按区间起点那个账户快照的总资金 ``capital_basis``。
- ``order_rows``：``EngineReader.order_events_window`` 的行（开仓、平仓的下单记录，带那一轮的 ``trigger_ms``），算执行偏差：
  滑点（基点，不利为正；买单 ``(成交均价 − 参考价) ÷ 参考价 × 10000``，卖单反过来）、触发→发出、触发→回报的毫秒数。
  分位数用最近秩法（第 ``ceil(p/100 × N)`` 个）。
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

__all__ = ["extra", "nearest_rank", "summary"]

_ZERO = Decimal("0")
_HUNDRED = Decimal("100")
_BPS = Decimal("10000")
_FILLED_RESULTS = ("ok", "dry")
_CATEGORIES = ("open", "close")


def _dec(value: Any) -> Decimal | None:
    """账本或记录里的数 → 有限的 Decimal；空、布尔、读不懂、非有限给 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def nearest_rank(values: Sequence[Any], pct: int) -> Any:
    """最近秩法分位数：升序排序后取第 ``ceil(pct/100 × N)`` 个（至少第 1 个）；空序列给 None。"""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct * len(ordered) / 100))
    return ordered[min(rank, len(ordered)) - 1]


def summary(values: Sequence[Any]) -> dict[str, Any]:
    """``{"mean", "p50", "p90"}``：均值是 Decimal，分位数保持原类型；空序列各项 None。"""
    if not values:
        return {"mean": None, "p50": None, "p90": None}
    total = sum((Decimal(value) if isinstance(value, int) else value for value in values), _ZERO)
    return {"mean": total / len(values), "p50": nearest_rank(values, 50), "p90": nearest_rank(values, 90)}


def _ordered_nets(records: Iterable[Any]) -> list[Decimal]:
    """逐笔按（平仓时间, 编号）排序后的净盈亏；没有平仓时间或净盈亏不是数的记录跳过。"""
    rows = []
    for record in records:
        close_ms, net = getattr(record, "close_ms", None), _dec(getattr(record, "net_pnl", None))
        if _int(close_ms) is None or net is None:
            continue
        rows.append((close_ms, _int(getattr(record, "id", None)) or 0, net))
    rows.sort(key=lambda item: (item[0], item[1]))
    return [net for _close, _id, net in rows]


def _profit_factor(nets: Sequence[Decimal]) -> Decimal | None:
    gains = sum((net for net in nets if net > 0), _ZERO)
    losses = sum((net for net in nets if net < 0), _ZERO)
    if losses == 0:
        return None
    return gains / abs(losses)


def _max_drawdown(nets: Sequence[Decimal]) -> Decimal:
    """累计净盈亏（从 0 起）的峰值到其后谷值的最大跌幅（≥ 0，USDT）。"""
    cumulative = peak = worst = _ZERO
    for net in nets:
        cumulative += net
        peak = max(peak, cumulative)
        worst = max(worst, peak - cumulative)
    return worst


def _max_loss_streak(nets: Sequence[Decimal]) -> int:
    longest = current = 0
    for net in nets:
        current = current + 1 if net < 0 else 0
        longest = max(longest, current)
    return longest


def _history_points(history: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    rows = [row for row in history if isinstance(row, Mapping)]
    rows.sort(key=lambda row: (_int(row.get("ts_ms")) or 0, _int(row.get("id")) or 0))
    return rows


def _equity_drawdown_pct(points: Sequence[Mapping[str, Any]]) -> Decimal | None:
    equities = [equity for equity in (_dec(row.get("equity")) for row in points) if equity is not None]
    if len(equities) < 2:
        return None
    peak: Decimal | None = None
    worst = _ZERO
    for equity in equities:
        peak = equity if peak is None else max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / peak)
    return worst * _HUNDRED


def _avg_capital_usage(points: Sequence[Mapping[str, Any]]) -> Decimal | None:
    ratios = []
    for row in points:
        gross, capital = _dec(row.get("gross_notional")), _dec(row.get("capital_basis"))
        if gross is not None and capital is not None and capital > 0:
            ratios.append(gross / capital)
    if not ratios:
        return None
    return sum(ratios, _ZERO) / len(ratios)


def _slippage_bps(row: Mapping[str, Any]) -> Decimal | None:
    ref, avg = _dec(row.get("ref_price")), _dec(row.get("avg_price"))
    if ref is None or avg is None or ref <= 0 or avg <= 0:
        return None
    if row.get("result") not in _FILLED_RESULTS or row.get("error"):
        return None
    side = row.get("side")
    side = side.lower() if isinstance(side, str) else None
    if side == "buy":
        return (avg - ref) / ref * _BPS
    if side == "sell":
        return (ref - avg) / ref * _BPS
    return None


def _execution(order_rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    rows = [row for row in order_rows if isinstance(row, Mapping)]
    for category in _CATEGORIES:
        mine = [row for row in rows if row.get("category") == category]
        slippage = [bps for bps in (_slippage_bps(row) for row in mine) if bps is not None]
        sent, report = [], []
        for row in mine:
            trigger = _int(row.get("trigger_ms"))
            if trigger is None:
                continue
            sent_ms, ts_ms = _int(row.get("sent_ms")), _int(row.get("ts_ms"))
            if sent_ms is not None:
                sent.append(sent_ms - trigger)
            if ts_ms is not None:
                report.append(ts_ms - trigger)
        out[category] = {"count": len(mine), "slippage_bps": summary(slippage), "sent_latency_ms": summary(sent),
                         "report_latency_ms": summary(report)}
    return out


def extra(trade_rows: Iterable[Mapping[str, Any]], records: Iterable[Any], order_rows: Iterable[Mapping[str, Any]],
          history: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """``/stats`` 的 ``engine_extra``（键的含义见模块说明）。任何输入为空都给出合法的结果（没有数据的项是 None）。"""
    del trade_rows  # 现在的算法都基于换算后的记录；保留参数是约定的接口（K-9）
    nets = _ordered_nets(records)
    points = _history_points(history)
    first_capital = _dec(points[0].get("capital_basis")) if points else None
    capital_base = first_capital if first_capital is not None and first_capital > 0 else None
    net_total = sum(nets, _ZERO)
    return {
        "profit_factor": _profit_factor(nets),
        "max_drawdown": _max_drawdown(nets),
        "max_loss_streak": _max_loss_streak(nets),
        "max_equity_drawdown_pct": _equity_drawdown_pct(points),
        "net_return_pct": None if capital_base is None else net_total / capital_base * _HUNDRED,
        "capital_base": capital_base,
        "avg_capital_usage": _avg_capital_usage(points),
        "execution": _execution(order_rows),
    }

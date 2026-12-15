"""收益分析（v3，纯逻辑，只用 Decimal）：统计页的派生指标与图表数据。只对内核给出的数做加总、差值与比值，不另算别的。

数据来源：
- 逐笔：``GET /trades``，与统计查询同一时间范围；按平仓时间新的在前，最多取 ``ANALYSIS_LIMIT`` 笔（内核单次上限）。
  ``total`` 大于已取笔数时，曲线、回撤、连续亏损、盈亏笔均值、按日、按合约与分布都只覆盖「最近 N 笔」，页面要明示（``coverage_text``）。
- 汇总：``GET /stats`` 的 ``overall``：平均每笔净盈亏 = 内核净盈亏合计 ÷ 内核笔数；样本提示也按内核笔数。

口径（页面「口径说明」照写，见 ``method_notes``）：
- 累计净盈亏：按平仓时间（相同时按交易编号）从早到晚累加每笔净盈亏，起点为 0。净盈亏是内核给的（已扣手续费、计入资金费）。
- 回撤：累计净盈亏低于此前最高点（含起点 0）的差额；最大回撤取最深的一次，附发生区间（从那次最高点到最低点；回到同一高点后再跌，
  从最近一次高点算起）。单位 USDT，不是百分比：内核没有权益时间序列。
- 最长连续亏损：按平仓时间顺序，净盈亏 < 0 的交易连续出现的最多笔数；净盈亏 ≥ 0 的交易打断连续。
- 盈利笔均值 / 亏损笔均值：净盈亏 > 0（< 0）的交易的平均净盈亏（内核 ``/stats`` 不给，由逐笔算）。
- 每日净盈亏：按本机时区的平仓日期汇总，只列有平仓的日期。
- 按合约净盈亏：不含混合仓，与「按合约」分组表同口径；合约多于 ``MAX_SYMBOL_BARS`` 个时只画净盈亏最高与最低各一半。
- 单笔净盈亏分布：等宽区间（宽度取 1、2、5 乘 10 的整数次幂，区间边界是宽度的整数倍，所以 0 一定是边界），左闭右开，统计笔数。
- 着色按显示值（两位小数）判断：显示为 0.00 时用中性色（P-18c）。
- 夏普比率不提供：内核没有权益时间序列。
- 引擎模式（第二阶段 C-6）：页面上的最大回撤、最长连续亏损改用内核 ``/stats.engine_extra``（全区间），另有账户权益曲线；
  口径说明的第 2、3、5、7 条相应换成 ``method_notes(engine=True)`` 的写法，以上缺省模式口径不变。

图表选项（ECharts）：画布不认 CSS 变量，颜色与字体用带「:」前缀的键——NiceGUI 在浏览器里把它的值当 JS 求值（与 ``components/grids.py``
的列定义同一机制）。这里的 JS 全是 ``CHART_JS`` 里的常量：从 ``body`` 读当前主题（含「跟随系统」）的 ``--dmr-*`` 令牌，或者格式化
数值；**绝不拼进任何内核数据**（合约名等只放在数据数组里，由 ECharts 按文本画在画布上）。涨跌色按习惯取 ``--dmr-green`` /
``--dmr-red``（这两个令牌只随明暗变，不随习惯互换），所以切换习惯后由页面按新习惯重建图表。数值先在这里按 Decimal 四舍五入到
两位再转 float（ECharts 只认数字），提示框里的金额格式与表格一致。

本模块不导入 nicegui，任何坏数据都不抛异常（跳过坏条目）。W3-fix 补齐：两位舍入用足够精度的 localcontext（至少 80 位，与 fmt_money
相同，数更大时随数加位），金额格式化用 ``safefmt``（超出 80 位精度的坏数据显示「—」）。
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import tzinfo
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any

from dmr_console.fmt import DASH, fmt_minute, fmt_time
from dmr_console.i18n import N_, tr, trn
from dmr_console.prefs import UPDOWN_CN
from dmr_console.safefmt import fmt_money, fmt_pct, fmt_signed_money

ANALYSIS_LIMIT = 1000  # 内核 GET /trades 的单次上限（limit 的最大值）
SMALL_SAMPLE = 30  # 笔数少于它：派生指标与图表「样本较少，仅供参考」
MAX_SYMBOL_BARS = 20
HIST_MIN_BINS = 5
HIST_MAX_BINS = 20
SHOW_SYMBOLS_UP_TO = 40  # 累计曲线不多于这么多笔时画出每一笔的点
CENT = Decimal("0.01")
ZERO = Decimal(0)
_COUNT_KEYS = ("count", "trades", "n")  # 与 tradeviews 的别名表相同
_NET_KEYS = ("net_pnl", "net")

SAMPLE_NOTE = N_("样本较少，仅供参考")
START_LABEL = N_("区间起点")


# ------------------------------------------------------------------ 基础

def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _pick(block: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in block:
            return block[key]
    return None


def _cents(value: Decimal) -> Decimal:
    """四舍五入到两位。精度至少 80 位（与 fmt_money 相同），数更大时随数加位：默认的 28 位在约 1e26 以上会抛 InvalidOperation。"""
    with localcontext() as ctx:
        ctx.prec = max(80, value.adjusted() + 3)
        return value.quantize(CENT, rounding=ROUND_HALF_UP)


def money_sign(value: Any) -> int:
    """显示值（四舍五入到两位）的正负：显示为 0.00 时是 0（P-18c：不着色）。"""
    number = _decimal(value)
    if number is None:
        return 0
    rounded = _cents(number)
    return 0 if rounded == 0 else (1 if rounded > 0 else -1)


def shown_sign(text: Any) -> int:
    """已格式化的金额或百分比文字（如 ``+1.23``、``-0.50``、``1,234.00``、``-0.21%``）的正负；``0.00``、``0.00%``、「—」、
    不是数值的文字都是 0。数字的写法两种语言相同（千分位与小数点不随语言变），所以按显示值判断与语言无关。"""
    if not isinstance(text, str):
        return 0
    number = _decimal(text.replace(",", "").removeprefix("+").removesuffix("%"))
    if number is None or number == 0:
        return 0
    return 1 if number > 0 else -1


def tone_of_sign(sign: int) -> str:
    """kit 的数值语气：正 up、负 down、零 flat。"""
    return "up" if sign > 0 else ("down" if sign < 0 else "flat")


def _num(value: Decimal) -> float:
    """画图用的数：先按两位四舍五入，再转 float；不出现 -0.0。"""
    number = float(_cents(value))
    return 0.0 if number == 0 else number


# ------------------------------------------------------------------ 逐笔数据

@dataclass(frozen=True)
class TradePoint:
    close_ms: int
    trade_id: int | None
    symbol: str
    net: Decimal
    mixed: bool


def _items(data: Any) -> list[Mapping[str, Any]]:
    items = data.get("items") if isinstance(data, Mapping) else None
    return [item for item in items if isinstance(item, Mapping)] if isinstance(items, list) else []


def trade_points(data: Any) -> list[TradePoint]:
    """``GET /trades`` 的报文 → 按平仓时间从早到晚（相同时按编号）排好的逐笔点。缺平仓时间或净盈亏的条目跳过。"""
    points: list[TradePoint] = []
    for raw in _items(data):
        net, close = _decimal(raw.get("net_pnl")), _int(raw.get("close_ms"))
        if net is None or close is None:
            continue
        points.append(TradePoint(close_ms=close, trade_id=_int(raw.get("id")), symbol=str(raw.get("symbol") or ""), net=net,
                                 mixed=raw.get("is_mixed") is True))
    points.sort(key=lambda p: (p.close_ms, p.trade_id if p.trade_id is not None else -1))
    return points


@dataclass(frozen=True)
class Coverage:
    loaded: int  # 收到的逐笔条数
    total: int | None  # 内核给的符合条件的总笔数

    @property
    def truncated(self) -> bool:
        return self.total is not None and self.total > self.loaded


def coverage(data: Any) -> Coverage:
    total = _int(data.get("total")) if isinstance(data, Mapping) else None
    return Coverage(loaded=len(_items(data)), total=total)


def coverage_text(cover: Coverage) -> str:
    """取不全时的说明（「仅含最近 N 笔」）；取全了是空串。"""
    if not cover.truncated:
        return ""
    return tr("仅含最近 {n} 笔（共 {total} 笔）").format(n=cover.loaded, total=cover.total)


# ------------------------------------------------------------------ 累计净盈亏与回撤

@dataclass(frozen=True)
class CurvePoint:
    point: TradePoint
    cumulative: Decimal
    peak: Decimal  # 此前（含起点 0 与本笔）的最高累计净盈亏
    drawdown: Decimal  # cumulative − peak（≤ 0）


def equity_curve(points: Iterable[TradePoint]) -> list[CurvePoint]:
    cumulative = peak = ZERO
    out: list[CurvePoint] = []
    for point in points:
        cumulative += point.net
        peak = max(peak, cumulative)
        out.append(CurvePoint(point=point, cumulative=cumulative, peak=peak, drawdown=cumulative - peak))
    return out


@dataclass(frozen=True)
class Drawdown:
    amount: Decimal  # 最大回撤（> 0，USDT）
    peak_index: int  # 回撤开始的那一笔；-1 表示区间起点（累计 0）
    trough_index: int  # 最低点那一笔
    peak_ms: int | None
    trough_ms: int


def max_drawdown(curve: Sequence[CurvePoint]) -> Drawdown | None:
    """最深的一次回撤；只涨不跌（含持平）时为 None。"""
    best: Drawdown | None = None
    peak_value, peak_index = ZERO, -1
    for index, item in enumerate(curve):
        if item.cumulative >= peak_value:
            peak_value, peak_index = item.cumulative, index
            continue
        depth = peak_value - item.cumulative
        if best is None or depth > best.amount:
            best = Drawdown(amount=depth, peak_index=peak_index, trough_index=index,
                            peak_ms=curve[peak_index].point.close_ms if peak_index >= 0 else None, trough_ms=item.point.close_ms)
    return best


def longest_losing_streak(points: Iterable[TradePoint]) -> int:
    best = run = 0
    for point in points:
        run = run + 1 if point.net < 0 else 0
        best = max(best, run)
    return best


@dataclass(frozen=True)
class WinLoss:
    wins: int
    losses: int
    flats: int
    avg_win: Decimal | None
    avg_loss: Decimal | None


def win_loss(points: Iterable[TradePoint]) -> WinLoss:
    nets = [p.net for p in points]
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n < 0]
    flats = sum(1 for n in nets if n == 0)
    return WinLoss(wins=len(wins), losses=len(losses), flats=flats,
                   avg_win=sum(wins, ZERO) / len(wins) if wins else None,
                   avg_loss=sum(losses, ZERO) / len(losses) if losses else None)


def kernel_count(block: Any) -> int | None:
    return _int(_pick(block, _COUNT_KEYS)) if isinstance(block, Mapping) else None


def average_net(block: Any) -> Decimal | None:
    """平均每笔净盈亏 = 内核净盈亏合计 ÷ 内核笔数（``/stats`` 的 overall）。笔数为 0 或缺数据时为 None。"""
    if not isinstance(block, Mapping):
        return None
    count, net = kernel_count(block), _decimal(_pick(block, _NET_KEYS))
    if not count or count <= 0 or net is None:
        return None
    return net / Decimal(count)


def small_sample(count: Any) -> bool:
    number = _int(count)
    return number is not None and 0 < number < SMALL_SAMPLE


# ------------------------------------------------------------------ 按日、按合约、分布

@dataclass(frozen=True)
class Bucket:
    key: str  # 日期（YYYY-MM-DD）或合约
    net: Decimal
    count: int


def _buckets(pairs: Iterable[tuple[str, Decimal]]) -> dict[str, list[Decimal]]:
    out: dict[str, list[Decimal]] = {}
    for key, net in pairs:
        out.setdefault(key, []).append(net)
    return out


def daily_net(points: Iterable[TradePoint], *, tz: tzinfo | None) -> list[Bucket]:
    """按本机时区的平仓日期汇总（只列有平仓的日期，按日期先后）。"""
    stamped = ((fmt_time(p.close_ms, tz), p.net) for p in points)
    days = _buckets((text[:10], net) for text, net in stamped if text != DASH)
    return [Bucket(key=day, net=sum(nets, ZERO), count=len(nets)) for day, nets in sorted(days.items())]


def symbol_net(points: Iterable[TradePoint]) -> list[Bucket]:
    """按合约汇总，不含混合仓（与「按合约」分组表同口径）；净盈亏从高到低。"""
    symbols = _buckets((p.symbol or DASH, p.net) for p in points if not p.mixed)
    rows = [Bucket(key=symbol, net=sum(nets, ZERO), count=len(nets)) for symbol, nets in symbols.items()]
    rows.sort(key=lambda b: (-b.net, b.key))
    return rows


def trim_buckets(buckets: list[Bucket], *, limit: int = MAX_SYMBOL_BARS) -> tuple[list[Bucket], bool]:
    """太多时只留最高与最低各一半（已按净盈亏从高到低排好）。返回（留下的, 是否删减过）。"""
    if len(buckets) <= limit:
        return buckets, False
    half = limit // 2
    return buckets[:half] + buckets[-half:], True


def nice_width(raw: Decimal) -> Decimal:
    """不小于 raw 的「好看」宽度：1、2、5 乘 10 的整数次幂。"""
    if raw <= 0:
        return Decimal(1)
    base = Decimal(1).scaleb(raw.adjusted())
    fraction = raw / base
    for step in (1, 2, 5):
        if fraction <= step:
            return Decimal(step) * base
    return Decimal(10) * base


@dataclass(frozen=True)
class Bin:
    low: Decimal
    high: Decimal
    count: int


@dataclass(frozen=True)
class Histogram:
    bins: list[Bin] = field(default_factory=list)
    width: Decimal | None = None


def histogram(points: Sequence[TradePoint]) -> Histogram:
    values = [p.net for p in points]
    if not values:
        return Histogram()
    low, high = min(values), max(values)
    target = min(max(math.ceil(math.sqrt(len(values))), HIST_MIN_BINS), HIST_MAX_BINS)
    span = (high - low) or abs(high) or Decimal(1)
    width = nice_width(span / target)
    start = (low / width).to_integral_value(rounding=ROUND_FLOOR) * width
    end = ((high / width).to_integral_value(rounding=ROUND_FLOOR) + 1) * width
    size = int(((end - start) / width).to_integral_value(rounding=ROUND_HALF_UP))
    counts = [0] * size
    for value in values:
        index = int(((value - start) / width).to_integral_value(rounding=ROUND_FLOOR))
        counts[min(max(index, 0), size - 1)] += 1
    return Histogram(bins=[Bin(low=start + i * width, high=start + (i + 1) * width, count=counts[i]) for i in range(size)],
                     width=width)


def _places(width: Decimal | None) -> int:
    if width is None:
        return 2
    exponent = width.normalize().as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 2


def bin_label(item: Bin, width: Decimal | None) -> str:
    places = _places(width)
    return f"{fmt_money(item.low, places)} ~ {fmt_money(item.high, places)}"


# ------------------------------------------------------------------ 汇总

@dataclass(frozen=True)
class Analysis:
    points: list[TradePoint]
    curve: list[CurvePoint]
    drawdown: Drawdown | None
    streak: int
    winloss: WinLoss
    daily: list[Bucket]
    symbols: list[Bucket]
    symbols_trimmed: bool
    histogram: Histogram
    cover: Coverage
    tz: tzinfo | None


def analyze(data: Any, *, tz: tzinfo | None) -> Analysis:
    points = trade_points(data)
    curve = equity_curve(points)
    symbols, trimmed = trim_buckets(symbol_net(points))
    return Analysis(points=points, curve=curve, drawdown=max_drawdown(curve), streak=longest_losing_streak(points),
                    winloss=win_loss(points), daily=daily_net(points, tz=tz), symbols=symbols, symbols_trimmed=trimmed,
                    histogram=histogram(points), cover=coverage(data), tz=tz)


def metric_texts(analysis: Analysis, *, overall: Any) -> dict[str, dict[str, str]]:
    """派生指标块的文字：{键: {"value", "sub", "tone"}}。tone 是 kit 的数值语气（up/down/flat/neutral）。"""
    empty = {"value": DASH, "sub": "", "tone": "neutral"}
    has_points = bool(analysis.points)
    out: dict[str, dict[str, str]] = {}
    dd = analysis.drawdown
    if not has_points:
        out["max_drawdown"] = dict(empty)
    elif dd is None:
        out["max_drawdown"] = {"value": fmt_money(ZERO), "sub": tr("区间内没有回撤"), "tone": "flat"}
    else:
        start = fmt_minute(dd.peak_ms, analysis.tz) if dd.peak_ms is not None else tr(START_LABEL)
        out["max_drawdown"] = {"value": fmt_money(-dd.amount), "sub": f"{start} → {fmt_minute(dd.trough_ms, analysis.tz)}",
                               "tone": tone_of_sign(money_sign(-dd.amount))}
    out["streak"] = ({"value": trn("{n} 笔", analysis.streak).format(n=analysis.streak), "sub": tr("按平仓时间顺序"),
                      "tone": "neutral"} if has_points else dict(empty))
    average = average_net(overall)
    out["avg_net"] = (dict(empty) if average is None else
                      {"value": fmt_signed_money(average), "sub": tr("净盈亏合计 ÷ 笔数"), "tone": tone_of_sign(money_sign(average))})
    wl = analysis.winloss
    out["avg_win"] = (dict(empty) if wl.avg_win is None else
                      {"value": fmt_signed_money(wl.avg_win), "sub": trn("{n} 笔盈利", wl.wins).format(n=wl.wins),
                       "tone": tone_of_sign(money_sign(wl.avg_win))})
    out["avg_loss"] = (dict(empty) if wl.avg_loss is None else
                       {"value": fmt_signed_money(wl.avg_loss), "sub": trn("{n} 笔亏损", wl.losses).format(n=wl.losses),
                        "tone": tone_of_sign(money_sign(wl.avg_loss))})
    return out


# ------------------------------------------------------------------ 逐笔交易页的摘要（只算已加载的行）

@dataclass(frozen=True)
class LoadedSummary:
    loaded: int  # 已加载的行数（表格里的笔数）
    counted: int  # 其中净盈亏可用的笔数
    net: Decimal
    wins: int
    losses: int
    total: int | None  # 内核给的符合条件的总笔数（另写，不混进上面的数）

    @property
    def win_rate(self) -> Decimal | None:
        return Decimal(self.wins) / Decimal(self.counted) if self.counted else None


def loaded_summary(data: Any) -> LoadedSummary:
    items = _items(data)
    nets = [n for n in (_decimal(item.get("net_pnl")) for item in items) if n is not None]
    return LoadedSummary(loaded=len(items), counted=len(nets), net=sum(nets, ZERO), wins=sum(1 for n in nets if n > 0),
                         losses=sum(1 for n in nets if n < 0), total=coverage(data).total)


def loaded_summary_texts(summary: LoadedSummary) -> dict[str, Any]:
    rate = summary.win_rate
    return {
        "loaded": trn("已加载 {n} 笔", summary.loaded).format(n=summary.loaded),
        "net": fmt_signed_money(summary.net) if summary.counted else DASH,
        "net_sign": money_sign(summary.net) if summary.counted else 0,
        "win_rate": DASH if rate is None else fmt_pct(rate * 100, 2),
        "split": tr("盈利 {wins} · 亏损 {losses}").format(wins=summary.wins, losses=summary.losses),
    }


# ------------------------------------------------------------------ 图表选项（ECharts）

# 令牌 → 浅色取值（浏览器里读不到令牌时的兜底；正常情况下一律取 body 上当前主题的值）
CHART_TOKENS = {
    "text": "#101828", "text-2": "#475467", "text-3": "#5f6b7d", "border": "#dde3ea", "border-strong": "#788396",
    "surface": "#ffffff", "chart-1": "#4f46e5", "green": "#056a3c", "red": "#b42318", "flat": "#475467",
}
FONT_JS = "getComputedStyle(document.body).fontFamily"
MONEY_JS = ("(v) => (typeof v === 'number' && isFinite(v)) ? (v > 0 ? '+' : '') + "
            "v.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2}) : '—'")
MINUTE_LABEL_JS = "(v) => String(v).slice(5, 16)"  # 「2025-10-09 16:53:20」→「10-09 16:53」（提示框仍显示完整时间）
DAY_LABEL_JS = "(v) => String(v).slice(5)"  # 「2025-10-09」→「10-09」
BIN_LABEL_JS = "(v) => String(v).split(' ~ ')[0]"  # 区间「-1.0 ~ -0.5」的轴标签只写左端


def token_js(name: str) -> str:
    """读一个 ``--dmr-*`` 令牌当前值的常量 JS（令牌名只来自 ``CHART_TOKENS``，不认识的抛 KeyError）。"""
    fallback = CHART_TOKENS[name]
    return f"getComputedStyle(document.body).getPropertyValue('--dmr-{name}').trim() || '{fallback}'"


CHART_JS = frozenset({token_js(name) for name in CHART_TOKENS} | {FONT_JS, MONEY_JS, MINUTE_LABEL_JS, DAY_LABEL_JS, BIN_LABEL_JS})


def updown_tokens(updown: str) -> tuple[str, str]:
    """（涨色令牌, 跌色令牌）：绿涨红跌为 (green, red)，红涨绿跌为 (red, green)。"""
    return ("red", "green") if updown == UPDOWN_CN else ("green", "red")


def _sign_token(sign: int, updown: str) -> str:
    up, down = updown_tokens(updown)
    return up if sign > 0 else (down if sign < 0 else "flat")


def _text_style() -> dict[str, Any]:
    return {":color": token_js("text-2"), ":fontFamily": FONT_JS, "fontSize": 12}


def _axis(kind: str, **extra: Any) -> dict[str, Any]:
    axis: dict[str, Any] = {
        "type": kind,
        "axisLine": {"lineStyle": {":color": token_js("border-strong")}},
        "axisTick": {"show": False},
        "axisLabel": {":color": token_js("text-2"), "hideOverlap": True},
        "splitLine": {"lineStyle": {":color": token_js("border")}},
        "nameTextStyle": {":color": token_js("text-2")},
    }
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(axis.get(key), dict):
            axis[key] = {**axis[key], **value}
        else:
            axis[key] = value
    return axis


def _tooltip(*, money: bool) -> dict[str, Any]:
    tip: dict[str, Any] = {
        "trigger": "axis", "confine": True,
        ":backgroundColor": token_js("surface"), ":borderColor": token_js("border-strong"),
        "textStyle": {":color": token_js("text"), ":fontFamily": FONT_JS, "fontSize": 12},
        "axisPointer": {"type": "line", "lineStyle": {":color": token_js("border-strong")}},
    }
    if money:
        tip[":valueFormatter"] = MONEY_JS
    return tip


def _base(*, money: bool = True) -> dict[str, Any]:
    return {"animation": False, "textStyle": _text_style(), "tooltip": _tooltip(money=money)}


def _shadow_pointer(option: dict[str, Any]) -> None:
    """柱状图的提示指示：整列浅底（颜色取描边令牌，深浅主题都看得见又不刺眼）。"""
    option["tooltip"] = {**option["tooltip"], "axisPointer": {"type": "shadow", "shadowStyle": {":color": token_js("border"),
                                                                                                 "opacity": 0.45}}}


def equity_option(analysis: Analysis, *, updown: str) -> dict[str, Any]:
    """累计净盈亏（上）与回撤（下，水下图）；最大回撤区间在上图加阴影。横轴是每一笔的平仓时间（本机时区）。"""
    _, down = updown_tokens(updown)
    curve = analysis.curve
    labels = [fmt_time(c.point.close_ms, analysis.tz) for c in curve]
    show_points = len(curve) <= SHOW_SYMBOLS_UP_TO
    line = {"name": tr("累计净盈亏"), "type": "line", "xAxisIndex": 0, "yAxisIndex": 0, "data": [_num(c.cumulative) for c in curve],
            "showSymbol": show_points, "symbolSize": 5, "z": 3,
            "lineStyle": {"width": 2, ":color": token_js("chart-1")}, "itemStyle": {":color": token_js("chart-1")},
            "markLine": {"silent": True, "symbol": ["none", "none"], "label": {"show": False},
                         "lineStyle": {":color": token_js("border-strong"), "type": "solid", "width": 1}, "data": [{"yAxis": 0}]}}
    if analysis.drawdown is not None:
        dd = analysis.drawdown
        line["markArea"] = {"silent": True, "itemStyle": {":color": token_js(down), "opacity": 0.1},
                            "data": [[{"xAxis": max(dd.peak_index, 0)}, {"xAxis": dd.trough_index}]]}
    series = [
        line,
        {"name": tr("历史高点"), "type": "line", "xAxisIndex": 0, "yAxisIndex": 0, "data": [_num(c.peak) for c in curve],
         "showSymbol": False, "z": 2, "lineStyle": {"width": 1, "type": "dashed", ":color": token_js("text-3")},
         "itemStyle": {":color": token_js("text-3")}},
        {"name": tr("回撤"), "type": "line", "xAxisIndex": 1, "yAxisIndex": 1, "data": [_num(c.drawdown) for c in curve],
         "showSymbol": False, "lineStyle": {"width": 1.5, ":color": token_js(down)}, "itemStyle": {":color": token_js(down)},
         "areaStyle": {":color": token_js(down), "opacity": 0.18}},
    ]
    option = _base()
    option.update({
        "legend": {"top": 0, "left": 0, "itemWidth": 16, "itemHeight": 8, "textStyle": _text_style()},
        "axisPointer": {"link": [{"xAxisIndex": "all"}]},
        "grid": [{"left": 8, "right": 12, "top": 36, "height": "54%"}, {"left": 8, "right": 12, "top": "72%", "bottom": 8}],
        "xAxis": [_axis("category", data=labels, gridIndex=0, boundaryGap=False, axisLabel={"show": False}),
                  _axis("category", data=labels, gridIndex=1, boundaryGap=False,
                        axisLabel={":formatter": MINUTE_LABEL_JS})],
        "yAxis": [_axis("value", gridIndex=0, scale=True, splitNumber=4),
                  _axis("value", gridIndex=1, max=0, splitNumber=2)],
        "series": series,
    })
    return option


def daily_option(analysis: Analysis, *, updown: str) -> dict[str, Any]:
    data = [{"value": _num(b.net), "itemStyle": {":color": token_js(_sign_token(money_sign(b.net), updown))}}
            for b in analysis.daily]
    option = _base()
    _shadow_pointer(option)
    option.update({
        "grid": {"left": 8, "right": 12, "top": 16, "bottom": 8},
        "xAxis": _axis("category", data=[b.key for b in analysis.daily], axisLabel={":formatter": DAY_LABEL_JS}),
        "yAxis": _axis("value", splitNumber=4),
        "series": [{"name": tr("净盈亏"), "type": "bar", "data": data, "barMaxWidth": 28,
                    "markLine": {"silent": True, "symbol": ["none", "none"], "label": {"show": False},
                                 "lineStyle": {":color": token_js("border-strong"), "type": "solid", "width": 1},
                                 "data": [{"yAxis": 0}]}}],
    })
    return option


def symbol_option(analysis: Analysis, *, updown: str) -> dict[str, Any]:
    """按合约净盈亏的横向条形图：净盈亏最高的在最上面；数值标在条的外端（文字是已格式化的金额，不含内核数据）。"""
    data = []
    for bucket in analysis.symbols:
        sign = money_sign(bucket.net)
        data.append({"value": _num(bucket.net), "itemStyle": {":color": token_js(_sign_token(sign, updown))},
                     "label": {"show": True, "position": "left" if sign < 0 else "right", "formatter": fmt_signed_money(bucket.net),
                               ":color": token_js("text-2"), "fontSize": 11}})
    option = _base()
    _shadow_pointer(option)
    option.update({
        "grid": {"left": 8, "right": 16, "top": 8, "bottom": 8},
        "xAxis": _axis("value", splitNumber=3, axisLabel={"show": False}),
        "yAxis": _axis("category", data=[b.key for b in analysis.symbols], inverse=True, splitLine={"show": False},
                       axisLabel={"hideOverlap": False}),
        "series": [{"name": tr("净盈亏"), "type": "bar", "data": data, "barMaxWidth": 16, "barCategoryGap": "30%"}],
    })
    return option


def histogram_option(analysis: Analysis, *, updown: str) -> dict[str, Any]:
    hist = analysis.histogram
    data = [{"value": b.count, "itemStyle": {":color": token_js(_sign_token(1 if b.low >= 0 else -1, updown))}} for b in hist.bins]
    option = _base(money=False)
    _shadow_pointer(option)
    option.update({
        "grid": {"left": 8, "right": 12, "top": 16, "bottom": 8},
        "xAxis": _axis("category", data=[bin_label(b, hist.width) for b in hist.bins], axisLabel={":formatter": BIN_LABEL_JS}),
        "yAxis": _axis("value", minInterval=1, splitNumber=4),
        "series": [{"name": tr("笔数"), "type": "bar", "data": data, "barCategoryGap": "8%"}],
    })
    return option


def chart_height(analysis: Analysis) -> int:
    """按合约条形图的高度（像素）：随合约数变高，其余图表用样式表里的固定高度。"""
    return max(200, 28 * len(analysis.symbols) + 40)


# ------------------------------------------------------------------ 可访问名称（不含「合约」等 e2e 定位保留词）

def equity_aria(analysis: Analysis) -> str:
    last = analysis.curve[-1].cumulative if analysis.curve else ZERO
    depth = analysis.drawdown.amount if analysis.drawdown is not None else ZERO
    return tr("累计净盈亏与回撤图：{n} 笔交易，期末累计 {last} USDT，最大回撤 {dd} USDT").format(
        n=len(analysis.points), last=fmt_money(last), dd=fmt_money(depth))


def daily_aria(analysis: Analysis) -> str:
    up = sum(1 for b in analysis.daily if money_sign(b.net) > 0)
    down = sum(1 for b in analysis.daily if money_sign(b.net) < 0)
    return tr("每日净盈亏柱状图：{days} 天，盈利 {up} 天，亏损 {down} 天").format(days=len(analysis.daily), up=up, down=down)


def symbol_aria(analysis: Analysis) -> str:
    up = sum(1 for b in analysis.symbols if money_sign(b.net) > 0)
    down = sum(1 for b in analysis.symbols if money_sign(b.net) < 0)
    return tr("按交易品种的净盈亏条形图：{n} 个品种，盈利 {up} 个，亏损 {down} 个").format(n=len(analysis.symbols), up=up, down=down)


def histogram_aria(analysis: Analysis) -> str:
    hist = analysis.histogram
    width = fmt_money(hist.width, _places(hist.width)) if hist.width is not None else DASH
    return tr("单笔净盈亏分布直方图：{n} 笔，分 {bins} 个区间，区间宽 {width} USDT").format(
        n=len(analysis.points), bins=len(hist.bins), width=width)


# ------------------------------------------------------------------ 第二阶段（C-6）：引擎模式的账户权益曲线

@dataclass(frozen=True)
class EquityPoint:
    ts_ms: int
    equity: Decimal


def account_points(data: Any) -> list[EquityPoint]:
    """``GET /engine/account_history`` 的 ``items`` →（时刻, 权益），按时刻升序；时刻或权益不是数的条目跳过。"""
    points = []
    for item in _items(data):
        ts_ms, equity = _int(item.get("ts_ms")), _decimal(item.get("equity"))
        if ts_ms is not None and equity is not None:
            points.append(EquityPoint(ts_ms, equity))
    points.sort(key=lambda point: point.ts_ms)
    return points


def account_equity_option(points: Sequence[EquityPoint], *, tz: tzinfo | None, updown: str) -> dict[str, Any]:
    """引擎模式统计页的权益折线（最近 7 天、最多 500 点）。样式沿用累计净盈亏图（``chart-1`` 色、两位舍入、横轴是本机时区的时刻）；
    JS 只有 ``CHART_JS`` 里的常量。``updown`` 只为与其他图表同形（权益曲线不按涨跌着色）。"""
    del updown
    line = {"name": tr("权益"), "type": "line", "data": [_num(point.equity) for point in points],
            "showSymbol": len(points) <= SHOW_SYMBOLS_UP_TO, "symbolSize": 5, "z": 3,
            "lineStyle": {"width": 2, ":color": token_js("chart-1")}, "itemStyle": {":color": token_js("chart-1")}}
    option = _base()
    option.update({
        "grid": {"left": 8, "right": 12, "top": 16, "bottom": 8},
        "xAxis": _axis("category", data=[fmt_time(point.ts_ms, tz) for point in points], boundaryGap=False,
                       axisLabel={":formatter": MINUTE_LABEL_JS}),
        "yAxis": _axis("value", scale=True, splitNumber=4),
        "series": [line],
    })
    return option


def account_equity_aria(points: Sequence[EquityPoint]) -> str:
    last = points[-1].equity if points else None
    return tr("权益曲线：{n} 个点，最新 {last} USDT").format(n=len(points), last=fmt_money(last) if last is not None else DASH)


# ------------------------------------------------------------------ 口径说明

def method_notes(tz_label: str, *, engine: bool = False) -> list[str]:
    """统计页「口径说明」里的控制台口径（内核口径另见页面上原有的那一条）。

    ``engine`` 为真（引擎模式的统计页，第二阶段 C-6 第 4 条与审查 C-V-1）：派生指标里的最大回撤、最长连续亏损改由内核
    ``/stats.engine_extra`` 按所选区间的全部已平仓交易计算，所以第 2、3 条写明这两项的来源，第 5 条的「只含最近的交易」不含这两项，
    第 7 条不再说「内核没有权益时间序列」（引擎模式另有账户权益曲线）。条数不变；缺省模式（``engine`` 为假）文字与原来逐字相同。"""
    if engine:
        drawdown = tr("派生指标里的最大回撤由内核按所选区间的全部已平仓交易计算：累计净盈亏按平仓时间从早到晚累加，起点为 0，回撤是"
                      "累计净盈亏低于此前最高点（含起点）的差额，取最深的一次，单位 USDT。其余派生指标与图表由控制台按逐笔数据计算"
                      "（Decimal），累计净盈亏图的阴影是按这些逐笔数据算出的最大回撤区间。")
        streak = tr("最长连续亏损由内核按所选区间的全部已平仓交易计算：按平仓时间顺序，净盈亏小于 0 的交易连续出现的最多笔数，净盈亏不"
                    "小于 0 的交易打断连续。平均每笔净盈亏 = 内核净盈亏合计 ÷ 笔数；盈利笔均值与亏损笔均值取净盈亏大于 0、小于 0 的交易"
                    "的平均值（内核没有给出，由控制台按逐笔数据计算）。")
        coverage = tr("逐笔数据一次最多取 {limit} 笔（内核单次上限）；超出时除最大回撤、最长连续亏损外，派生指标与图表只含最近的交易，"
                      "页面上会标明。笔数少于 {n} 笔时样本较少，仅供参考。")
        sharpe = tr("不提供夏普比率：按逐笔净盈亏算出的比率不能代表账户层面的风险调整收益。")
    else:
        drawdown = tr("派生指标与图表由控制台按逐笔数据计算（Decimal）：累计净盈亏按平仓时间从早到晚累加，起点为 0；回撤是累计净盈亏低于"
                      "此前最高点（含起点）的差额，最大回撤附发生区间，单位 USDT。")
        streak = tr("最长连续亏损：按平仓时间顺序，净盈亏小于 0 的交易连续出现的最多笔数，净盈亏不小于 0 的交易打断连续。平均每笔净盈亏 = "
                    "内核净盈亏合计 ÷ 笔数；盈利笔均值与亏损笔均值取净盈亏大于 0、小于 0 的交易的平均值（内核没有给出，由逐笔数据计算）。")
        coverage = tr("逐笔数据一次最多取 {limit} 笔（内核单次上限）；超出时派生指标与图表只含最近的交易，页面上会标明。笔数少于 {n} 笔时"
                      "样本较少，仅供参考。")
        sharpe = tr("不提供夏普比率：内核没有权益时间序列，按逐笔净盈亏算出的比率不能代表账户层面的风险调整收益。")
    return [
        tr("上方三个大数字与绩效明细由内核按所选区间的全部已平仓交易计算，控制台只做格式化。"),
        drawdown,
        streak,
        tr("每日净盈亏按本机时区（{tz}）的平仓日期汇总；按合约净盈亏不含混合仓，与按合约分组表同口径，合约较多时只画净盈亏最高与最低各 "
           "{half} 个；分布图按等宽区间统计笔数，区间左闭右开。").format(tz=tz_label, half=MAX_SYMBOL_BARS // 2),
        coverage.format(limit=ANALYSIS_LIMIT, n=SMALL_SAMPLE),
        tr("盈亏着色按显示值判断：显示为 0.00 时用中性色。"),
        sharpe,
    ]

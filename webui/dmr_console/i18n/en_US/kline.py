"""英文目录：K 线页（pages/kline.py，W2-G4）。术语照 docs/国际化规范.md 的术语表（K 线 Chart、合约 Symbol、止损 Stop-loss）。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    # ---------------------------------------------------------------- 页头与工具条
    "蜡烛图、DMR 副图、进出场标记与止损线（数据来自内核）":
        "Candlesticks, DMR sub-chart, entry and exit markers and stop-loss lines (data from the kernel)",
    "刷新": "Refresh",
    "周期": "Timeframe",
    "15 分钟": "15 min",
    "1 小时": "1 hour",
    "查看": "View",
    "请输入合约代码，例如 BTCUSDT": "Enter a symbol, for example BTCUSDT",
    "有持仓的品种": "Symbols with positions",
    # ---------------------------------------------------------------- 图表面板
    "（还没有这个合约的已收盘 K 线）": "(No closed candles for this symbol yet)",
    "K 线：{error}": "Chart: {error}",
    "K 线图：{symbol} {tf}": "Candlestick chart: {symbol} {tf}",
    "{count} 根已收盘 K 线 · {first} – {last}": ("{count} closed candle · {first} – {last}",
                                             "{count} closed candles · {first} – {last}"),
    "K 线数据截至 {time} 这一根，之后没有取到新的 K 线；图上不是最新行情。":
        "Candle data ends with the {time} candle; no newer candles could be fetched, so the chart is not up to date.",
    "只画出最新的连续一段：更早的 K 线与它之间有缺口，没有画出。":
        "Only the latest unbroken run of candles is drawn; earlier candles are separated from it by a gap and are not shown.",
    "向内核补取 K 线没有成功，图上只有手上连续的这一段；稍后会自动再试。":
        "Fetching more candles from the kernel did not succeed, so the chart shows only the unbroken run on hand; "
        "it will be retried automatically.",
    # ---------------------------------------------------------------- 摘要栏：行情摘要
    "行情摘要": "Market summary",
    "最新收盘": "Last close",
    "区间涨跌幅": "Range change",
    "区间最高": "Range high",
    "区间最低": "Range low",
    "首根开盘 {price}": "First open {price}",
    "按已取的 {count} 根已收盘 K 线计算；区间涨跌幅 = (末根收盘 − 首根开盘) ÷ 首根开盘。": (
        "Based on the {count} closed candle fetched; range change = (last close − first open) ÷ first open.",
        "Based on the {count} closed candles fetched; range change = (last close − first open) ÷ first open."),
    # ---------------------------------------------------------------- 摘要栏：当前持仓
    "当前持仓": "Open positions",
    "前往持仓页": "Go to Positions",
    "没有持仓": "No positions",
    "这个合约目前没有未平仓的持仓。": "There are no open positions on this symbol.",
    "距止损": "To stop",
    "距止损 = 标记价到止损价的距离占标记价的比例；颜色只是提示，不是风控规则。":
        "Distance to stop = distance from the mark price to the stop-loss price as a share of the mark price. "
        "Colours are hints only, not risk rules.",
    # ---------------------------------------------------------------- 摘要栏：近期成交与止损摘要
    "近期成交": "Recent trades",
    "这段 K 线里 {n} 笔": ("{n} trade in this range", "{n} trades in this range"),
    "没有已平仓的成交": "No closed trades",
    "这段 K 线里没有已平仓的交易。": "There are no closed trades in this candle range.",
    "开仓价": "Entry price",
    "平仓价": "Exit price",
    "止损摘要": "Stop-loss summary",
    "当前止损": "Current stop-loss",
    "设定时间": "Set at",
    "没有未平仓持仓的当前止损。": "No open position has a current stop-loss.",
    "图中虚线是止损线；未平仓持仓的当前止损画到最新一根 K 线。":
        "Dashed lines are stop-loss lines; the current stop-loss of an open position is drawn to the latest candle.",
}

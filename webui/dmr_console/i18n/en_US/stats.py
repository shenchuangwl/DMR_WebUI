"""英文目录：统计页（收益分析，v3 W2-G2）与 ``analytics`` 模块的派生指标、图表与口径说明。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    # ---------------------------------------------------------------- analytics：派生指标、覆盖范围、逐笔摘要
    "样本较少，仅供参考": "Small sample, for reference only",
    "区间起点": "Range start",
    "仅含最近 {n} 笔（共 {total} 笔）": "Only the most recent {n} of {total} trades",
    "区间内没有回撤": "No drawdown in this range",
    "{n} 笔": ("{n} trade", "{n} trades"),
    "按平仓时间顺序": "In order of close time",
    "净盈亏合计 ÷ 笔数": "Total net PnL ÷ trade count",
    "{n} 笔盈利": ("{n} winning trade", "{n} winning trades"),
    "{n} 笔亏损": ("{n} losing trade", "{n} losing trades"),
    "已加载 {n} 笔": ("{n} trade loaded", "{n} trades loaded"),
    "盈利 {wins} · 亏损 {losses}": "{wins} won · {losses} lost",
    # ---------------------------------------------------------------- analytics：图表系列与可访问名称
    "累计净盈亏": "Cumulative net PnL",
    "历史高点": "Running high",
    "回撤": "Drawdown",
    "累计净盈亏与回撤图：{n} 笔交易，期末累计 {last} USDT，最大回撤 {dd} USDT":
        "Cumulative net PnL and drawdown chart: {n} trades, ending at {last} USDT, maximum drawdown {dd} USDT",
    "每日净盈亏柱状图：{days} 天，盈利 {up} 天，亏损 {down} 天":
        "Daily net PnL bar chart: {days} days, {up} profitable, {down} losing",
    "按交易品种的净盈亏条形图：{n} 个品种，盈利 {up} 个，亏损 {down} 个":
        "Net PnL by instrument bar chart: {n} instruments, {up} profitable, {down} losing",
    "单笔净盈亏分布直方图：{n} 笔，分 {bins} 个区间，区间宽 {width} USDT":
        "Histogram of net PnL per trade: {n} trades in {bins} bins of {width} USDT",
    # ---------------------------------------------------------------- analytics：口径说明
    "上方三个大数字与绩效明细由内核按所选区间的全部已平仓交易计算，控制台只做格式化。":
        "The three headline figures and the performance details are computed by the kernel from all closed trades in the "
        "selected range; the console only formats them.",
    "派生指标与图表由控制台按逐笔数据计算（Decimal）：累计净盈亏按平仓时间从早到晚累加，起点为 0；回撤是累计净盈亏低于此前最高点"
    "（含起点）的差额，最大回撤附发生区间，单位 USDT。":
        "Derived metrics and charts are computed by the console from per-trade data (Decimal). Cumulative net PnL adds up "
        "trades in order of close time, starting from 0. Drawdown is how far cumulative net PnL is below its previous high "
        "(including the start); the maximum drawdown is shown with the period in which it occurred, in USDT.",
    "最长连续亏损：按平仓时间顺序，净盈亏小于 0 的交易连续出现的最多笔数，净盈亏不小于 0 的交易打断连续。平均每笔净盈亏 = 内核"
    "净盈亏合计 ÷ 笔数；盈利笔均值与亏损笔均值取净盈亏大于 0、小于 0 的交易的平均值（内核没有给出，由逐笔数据计算）。":
        "Longest losing streak: the largest number of consecutive trades with net PnL below 0, in order of close time; a "
        "trade with net PnL of 0 or more ends the streak. Average net PnL per trade = total net PnL from the kernel ÷ trade "
        "count. Average win and average loss are the means of trades with net PnL above 0 and below 0 (the kernel does not "
        "provide them; they are computed from per-trade data).",
    "每日净盈亏按本机时区（{tz}）的平仓日期汇总；按合约净盈亏不含混合仓，与按合约分组表同口径，合约较多时只画净盈亏最高与最低各 "
    "{half} 个；分布图按等宽区间统计笔数，区间左闭右开。":
        "Daily net PnL is grouped by close date in the console time zone ({tz}). Net PnL by symbol excludes mixed positions "
        "and uses the same basis as the By symbol table; with many symbols, only the top and bottom {half} are drawn. The "
        "distribution counts trades in equal-width bins that include the lower edge and exclude the upper edge.",
    "逐笔数据一次最多取 {limit} 笔（内核单次上限）；超出时派生指标与图表只含最近的交易，页面上会标明。笔数少于 {n} 笔时样本较少，"
    "仅供参考。":
        "Up to {limit} trades are fetched at a time (the kernel limit per request); beyond that, derived metrics and charts "
        "cover only the most recent trades and the page says so. With fewer than {n} trades the sample is small and for "
        "reference only.",
    "盈亏着色按显示值判断：显示为 0.00 时用中性色。": "PnL colors follow the displayed value: amounts shown as 0.00 use a neutral color.",
    "不提供夏普比率：内核没有权益时间序列，按逐笔净盈亏算出的比率不能代表账户层面的风险调整收益。":
        "No Sharpe ratio is provided: the kernel has no equity time series, and a ratio computed from per-trade net PnL "
        "would not represent account-level risk-adjusted return.",
    # 引擎模式的口径说明（第二阶段 C-6 第 4 条，审查 C-V-1）：第 2、3、5、7 条换成下面的写法
    "派生指标里的最大回撤由内核按所选区间的全部已平仓交易计算：累计净盈亏按平仓时间从早到晚累加，起点为 0，回撤是累计净盈亏低于此前最高点"
    "（含起点）的差额，取最深的一次，单位 USDT。其余派生指标与图表由控制台按逐笔数据计算（Decimal），累计净盈亏图的阴影是按这些逐笔数据"
    "算出的最大回撤区间。":
        "In the derived metrics, the maximum drawdown is computed by the kernel from all closed trades in the selected range: "
        "cumulative net PnL adds up trades in order of close time, starting from 0; drawdown is how far cumulative net PnL is "
        "below its previous high (including the start), and the deepest one is taken, in USDT. The other derived metrics and "
        "the charts are computed by the console from per-trade data (Decimal); the shaded area in the cumulative net PnL chart "
        "is the maximum drawdown period computed from that per-trade data.",
    "最长连续亏损由内核按所选区间的全部已平仓交易计算：按平仓时间顺序，净盈亏小于 0 的交易连续出现的最多笔数，净盈亏不小于 0 的交易打断"
    "连续。平均每笔净盈亏 = 内核净盈亏合计 ÷ 笔数；盈利笔均值与亏损笔均值取净盈亏大于 0、小于 0 的交易的平均值（内核没有给出，由控制台按"
    "逐笔数据计算）。":
        "The longest losing streak is computed by the kernel from all closed trades in the selected range: the largest number "
        "of consecutive trades with net PnL below 0, in order of close time; a trade with net PnL of 0 or more ends the streak. "
        "Average net PnL per trade = total net PnL from the kernel ÷ trade count. Average win and average loss are the means of "
        "trades with net PnL above 0 and below 0 (the kernel does not provide them; the console computes them from per-trade "
        "data).",
    "逐笔数据一次最多取 {limit} 笔（内核单次上限）；超出时除最大回撤、最长连续亏损外，派生指标与图表只含最近的交易，页面上会标明。笔数少于"
    " {n} 笔时样本较少，仅供参考。":
        "Up to {limit} trades are fetched at a time (the kernel limit per request); beyond that, the charts and the derived "
        "metrics other than the maximum drawdown and the longest losing streak cover only the most recent trades, and the page "
        "says so. With fewer than {n} trades the sample is small and for reference only.",
    "不提供夏普比率：按逐笔净盈亏算出的比率不能代表账户层面的风险调整收益。":
        "No Sharpe ratio is provided: a ratio computed from per-trade net PnL would not represent account-level risk-adjusted "
        "return.",
    # ---------------------------------------------------------------- 统计页（pages/stats.py）
    "收益分析：已平仓交易的关键指标、累计净盈亏曲线与分组表现":
        "Return analysis: key metrics of closed trades, cumulative net PnL and performance by group",
    "刷新": "Refresh",
    "查询": "Apply",
    "开始日期（年-月-日）": "Start (YYYY-MM-DD)",  # 短写：180px 字段在文本间距放大后仍放得下（G5 N10）
    "结束日期（年-月-日）": "End (YYYY-MM-DD)",
    "当前区间：全部": "Range: all time",
    "当前区间：{since} 至 {until}": "Range: {since} to {until}",
    "当前区间：{since} 起": "Range: from {since}",
    "当前区间：截至 {until}": "Range: through {until}",
    "统计：{error}": "Performance: {error}",
    "收益分析：{error}": "Return analysis: {error}",
    "绩效明细": "Performance details",
    "内核按所选区间的全部已平仓交易计算": "Computed by the kernel from all closed trades in the selected range",
    "派生指标": "Derived metrics",
    "控制台按逐笔数据计算": "Computed by the console from per-trade data",
    "最大回撤（USDT）": "Max drawdown (USDT)",
    "最长连续亏损": "Longest losing streak",
    "平均每笔净盈亏（USDT）": "Avg net PnL per trade (USDT)",
    "盈利笔均值（USDT）": "Average win (USDT)",
    "亏损笔均值（USDT）": "Average loss (USDT)",
    "累计净盈亏与回撤": "Cumulative net PnL and drawdown",
    "按平仓时间逐笔累计（USDT）；阴影为最大回撤区间":
        "Accumulated trade by trade in order of close time (USDT); the shaded area marks the maximum drawdown",
    "每日净盈亏": "Daily net PnL",
    "按本机时区的平仓日期汇总（USDT）": "By close date in the console time zone (USDT)",
    "按合约净盈亏": "Net PnL by symbol",
    "不含混合仓，与按合约分组表同口径（USDT）": "Excludes mixed positions; same basis as the By symbol table (USDT)",
    "单笔净盈亏分布": "Distribution of net PnL per trade",
    "按净盈亏区间统计笔数（USDT）": "Number of trades per net PnL bin (USDT)",
    "所选区间内没有已平仓的交易": "No closed trades in the selected range",
    "换一个统计区间再查询；交易平仓后会出现在这里。": "Try another range; trades appear here once they are closed.",
    "暂时取不到逐笔数据": "Per-trade data is unavailable",
    "内核给的原因见上方的错误行；恢复后会自动重画。":
        "The reason from the kernel is shown in the error line above; the charts redraw automatically once data is back.",
    "混合仓（单列，不并入上面的任何分组）": "Mixed positions (listed separately, not included in any group above)",
    "口径说明": "Methodology",
    "净盈亏已扣除手续费和资金费；盈亏比 = 盈利交易平均净盈亏 ÷ |亏损交易平均净盈亏|；盈利率 = 净盈亏合计 ÷ 开仓名义金额合计。":
        "Net PnL is after fees and funding. Profit/loss ratio = average net PnL of winning trades ÷ |average net PnL of "
        "losing trades|. Return on notional = total net PnL ÷ total opening notional.",
    # ---------------------------------------------------------------- 第二阶段（C-6）：引擎模式的统计口径、资金与执行、引擎分组
    "演练：全部是估算，未扣手续费和资金费，没有滑点，止损单不触发":
        "Dry run: all figures are estimates, without fees or funding, no slippage, stop orders never trigger",
    "真实：实际 {actual} 笔、估算 {estimate} 笔；手续费未知 {fee} 笔、资金费未知 {funding} 笔":
        "Live: {actual} actual and {estimate} estimated trades; fees unknown for {fee}, funding unknown for {funding}",
    "未实现盈亏不含平仓手续费和未结算的资金费": "Unrealised PnL excludes closing fees and unsettled funding",
    "资金与执行": "Capital and execution",
    "利润因子": "Profit factor",
    "逐笔最大回撤（USDT）": "Max trade-sequence drawdown (USDT)",
    "权益最大回撤": "Max equity drawdown",
    "区间净收益率": "Net return over the period",
    "平均资金使用率": "Average capital usage",
    "净收益率的资金口径待项目负责人确认（OD-20），暂按区间起点的总资金":
        "The capital base for net return awaits the project owner (OD-20); the period-start capital is used for now",
    "滑点（基点，不利为正）": "Slippage (bps, adverse positive)",
    "触发→发出": "Trigger→sent",
    "触发→回报": "Trigger→fill report",
    "演练的成交价是模拟的，偏差只反映取价时刻不同": "Dry-run fills are simulated; deviations only reflect different price times",
    "均值 {mean} · 中位 {p50} · 90 分位 {p90}": "mean {mean} · median {p50} · p90 {p90}",
    "引擎分组": "Engine grouping",
    "分组方式": "Group by",
    "程序": "Program",
    "周期": "Timeframe",
    "平仓原因": "Exit reason",
    "按日": "By day",
    "按周": "By week",
    "按月": "By month",
    "权益曲线（最近 7 天）": "Equity curve (last 7 days)",
    "最近 7 天没有账户快照": "No account snapshots in the last 7 days",
    "权益曲线：{n} 个点，最新 {last} USDT": "Equity curve: {n} points, latest {last} USDT",
    "权益曲线：{error}": "Equity curve: {error}",
}

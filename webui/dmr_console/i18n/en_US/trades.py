"""英文目录：逐笔交易页（v3 W2-G2）。与统计页共用的「刷新」「查询」与日期输入框见 ``stats.py``。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    "已平仓交易逐笔明细：一笔是仓位从开出到全部平掉；筛选在内核做":
        "Closed trades one by one: a trade runs from opening a position until it is fully closed; filters are applied by "
        "the kernel",
    "全部": "All",
    "按筛选条件": "Matching filters",
    "共 {n} 笔": ("{n} trade in total", "{n} trades in total"),
    "共 {total} 笔，显示 {shown} 笔": "{total} trades in total, showing {shown}",
    "盈亏笔数": "Wins / losses",
    "表格只列出最近 {shown} 笔；要看更早的交易，请缩小时间范围或调整筛选后再查询。":
        "The table lists only the most recent {shown} trades. To see earlier trades, narrow the date range or adjust the "
        "filters and apply them again.",
    "（暂无逐笔交易）": "(no trades yet)",
    "逐笔交易：{error}": "Trades: {error}",
}

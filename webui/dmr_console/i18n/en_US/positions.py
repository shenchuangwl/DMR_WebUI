"""英文目录：持仓页（``pages/positions.py``），以及本组三页共用的几条（刷新、页内分区、口径说明、更新时间）。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    # 本组共用
    "刷新": "Refresh",
    "页内分区": "Page sections",
    "口径说明": "Methodology",
    "更新时间": "Updated",
    # 页头与分区
    "按归属分组的全部持仓与交易所挂单；行内操作是否可用以内核判定为准":
        "All positions grouped by ownership, plus open exchange orders. The kernel decides whether a row action is allowed",
    "托管": "Managed",
    "外部与待确认": "External & pending",
    "{title}（{count}）": "{title} ({count})",
    # 指标块
    "持仓数": "Open positions",
    "多头名义": "Long notional",
    "空头名义": "Short notional",
    "未实现盈亏合计": "Total unrealized PnL",
    "待确认与外部": "Pending & external",
    "登记 {registered} · 待确认与外部 {other}": "Registered {registered} · Pending & external {other}",
    "净敞口 {net}": "Net exposure {net}",
    "总敞口 {gross}": "Gross exposure {gross}",
    "{n} 个持仓缺少价格，未计入": ("{n} position without a price is excluded", "{n} positions without a price are excluded"),
    "{n} 个持仓计入": ("{n} position counted", "{n} positions counted"),
    "登记仓里没有任何保护": "Registered, no protection",
    "待确认 {pending} · 外部 {external}": "Pending {pending} · External {external}",
    # 操作面板
    "持仓操作": "Position actions",
    "待确认与接管仓操作": "Pending & takeover actions",
    "接管、忽略、恢复托管、取消托管、交给系统管理止损；置灰时旁边写明原因，最终由内核判定。":
        "Take over, ignore, restore management, cancel management or hand the stop-loss to the system. A greyed-out action "
        "shows its reason; the kernel has the final say.",
    "（没有托管持仓）": "(No managed positions)",
    "（没有待确认或接管的持仓）": "(No pending or takeover positions)",
    " · {reason}": " · {reason}",
    "{name} · {status}{suffix}": "{name} · {status}{suffix}",
    "{label}：{reason}": "{label}: {reason}",
    # 无保护持仓
    "登记仓（接管中、托管中、平仓中）里没有任何保护的持仓，与各组表里标红的行相同":
        "Registered positions (taking over, managed, closing) with no protection at all; the same rows are red in their groups",
    "（没有无保护的登记持仓）": "(No unprotected registered positions)",
    # 挂单
    "交易所挂单快照 · {time}": "Exchange order snapshot · {time}",
    "交易所挂单快照（普通挂单与条件单）": "Exchange order snapshot (regular and conditional orders)",
    "（交易所没有挂单）": "(No open orders on the exchange)",
    "挂单：{error}": "Orders: {error}",
    "条件单": "Conditional",
    "普通挂单": "Regular",
    "买入": "Buy",
    "卖出": "Sell",
    "最新价": "Last price",
    "全部平仓": "Entire position",
    "只减仓": "Reduce only",
    "持仓方向": "Position side",
    "买卖": "Order side",
    "类别": "Category",
    "已成交": "Filled",
    "触发价": "Trigger price",
    "触发依据": "Trigger on",
    "平仓属性": "Close flags",
    "订单号": "Order ID",
    # 口径说明
    "名义金额 = |数量| × 标记价；没有有效标记价时改用开仓均价。多头、空头分别加总，含登记、待确认与外部持仓；"
    "缺少价格的持仓不计入并在指标块上注明。":
        "Notional = |quantity| × mark price; the entry price is used when there is no valid mark price. Long and short are "
        "summed separately and include registered, pending and external positions; a position without a price is left out "
        "and noted on the tile.",
    "净敞口 = 多头名义 − 空头名义；总敞口 = 多头名义 + 空头名义。":
        "Net exposure = long notional − short notional; gross exposure = long notional + short notional.",
    "未实现盈亏合计 = 各持仓内核给出的未实现盈亏之和（按十进制计算，不经浮点），只格式化，不另算。":
        "Total unrealized PnL = the sum of the unrealized PnL the kernel reports for each position (decimal arithmetic, no "
        "floating point); values are formatted only, never recalculated.",
    "持仓数、无保护与待确认的计数取自本页的持仓表；无保护只统计登记仓（接管中、托管中、平仓中）。":
        "Position, unprotected and pending counts come from the position tables on this page; unprotected counts registered "
        "positions only (taking over, managed, closing).",
    "挂单是内核的交易所挂单快照（普通挂单与条件单），快照时间写在挂单面板的标题旁。":
        "Open orders are the kernel's snapshot of exchange orders (regular and conditional); the snapshot time is shown next "
        "to the Orders panel title.",
}

"""英文目录：订单成交页（P4，dmr_console/pages/orders.py 与 engineviews 里订单、成交表的列头）。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    "订单成交": "Orders & fills",
    "引擎的下单记录、交易所上的止损单与真实成交（只读）": "Engine order records, stop orders on the exchange and real fills (read-only)",
    "这个页面只在引擎模式提供": "This page is only available in engine mode",
    "订单": "Orders",
    "成交": "Fills",
    "下单记录": "Order records",
    "最近的 200 条，新的在前": "Latest 200, newest first",
    "交易所上的止损单": "Stop orders on the exchange",
    "交易所快照 · {time}": "Exchange snapshot · {time}",
    "真实成交": "Real fills",
    "成交回补得到的成交，最近的 200 条": "Fills recorded by fill backfill, latest 200",
    "订单：{error}": "Orders: {error}",
    "成交：{error}": "Fills: {error}",
    # 订单、成交表的列头
    "币种": "Symbol",
    "参考价": "Reference price",
    "客户端订单号": "Client order ID",
    "演练 / 真实": "Dry / live",
    "条件单号": "Algo order ID",
    "成交价": "Fill price",
    "已实现盈亏": "Realized PnL",
    "交易所订单号": "Exchange order ID",
    "成交编号": "Trade ID",
}

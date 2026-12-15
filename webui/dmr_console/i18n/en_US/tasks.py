"""英文目录：多币种任务页（P4，dmr_console/pages/tasks.py 与 engineviews 里任务表的列头）。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    "多币种任务": "Multi-symbol tasks",
    "引擎每一轮对名单里每个币的处理：DMR、信号、动作、止损（只读）":
        "What the engine did for each listed symbol in every cycle: DMR, signal, action, stop (read-only)",
    "这个页面只在引擎模式提供": "This page is only available in engine mode",
    "查看某个币的详情": "Show details for a symbol",
    "（引擎还没有处理过任何币）": "(The engine has not processed any symbol yet)",
    "各币种": "Symbols",
    "单个币的详情": "Symbol details",
    "最近若干轮": "Recent cycles",
    "这个币的下单记录": "Orders for this symbol",
    "这个币的拦截记录": "Blocked entries for this symbol",
    "多币种任务：{error}": "Multi-symbol tasks: {error}",
    "详情：{error}": "Details: {error}",
    # 任务表的列头
    "名次": "Rank",
    "短周期 DMR": "Short-period DMR",
    "长周期 DMR 和方向": "Long-period DMR and trend",
    "本轮信号": "Signal this cycle",
    "本轮动作": "Action this cycle",
    "止损单": "Stop order",
    "K 线根数": "Bars",
    "取数延迟": "Fetch delay",
    "处理耗时": "Processing time",
    "这一行是哪一轮的": "Cycle of this row",
    "轮次": "Cycle",
    "细节": "Details",
}

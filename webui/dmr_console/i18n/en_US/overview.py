"""英文目录：总览页（pages/overview.py，v3 W2-G1）。与风险中心共用的文字（风控余量、口径说明、资金利用率……）在 risk.py。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    # 页头
    "账户、风控余量、持仓与统一操作一览": "Account, risk headroom, positions and operations at a glance",
    "刷新": "Refresh",
    # 指标块
    "未实现盈亏合计": "Total unrealized PnL",
    "USDT · {n} 个持仓": ("USDT · {n} position", "USDT · {n} positions"),
    "托管 {n}": "{n} managed",
    "无保护 {unprotected} · 外部 {external} · 待确认 {pending}":
        "{unprotected} unprotected · {external} external · {pending} pending",
    "USDT · 限额 {limit}": "USDT · limit {limit}",
    # 统一操作
    "统一操作": "Operations",
    "置灰只是提示，以内核校验为准": "Greyed-out buttons are hints only; the kernel enforces every check",
    "重新恢复": "Recover",
    "已请求重新恢复": "Recovery requested",
    # 风控余量与持仓快照
    "文字与语气同状态条": "Text and tone match the status bar",
    "查看风险中心": "View Risk",
    "持仓快照": "Position snapshot",
    "按未实现盈亏的绝对值取前 {n} 个": "Top {n} by absolute unrealized PnL",
    "共 {n} 个持仓": ("{n} position in total", "{n} positions in total"),
    "查看全部持仓": "View all positions",
    "登记持仓、待确认与外部持仓都为空。": "There are no registered, pending or external positions.",
    # 状态与可执行操作、最近告警
    "状态与可执行操作": "Status and allowed operations",
    "内核对每个操作的判定；原因为内核原文": "The kernel's verdict on each operation; reasons are kernel text",
    "当前": "Status",
    "原因 / 说明": "Reason / note",
    "最近告警": "Recent alerts",
    "查看全部": "View all",
    "（暂无告警）": "(No alerts yet)",
}

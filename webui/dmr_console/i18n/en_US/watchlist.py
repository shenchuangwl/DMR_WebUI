"""英文目录：选币名单页（``pages/watchlist.py``）。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    "当日入选的合约、名单有效期与被拒收的成员；名单由内核拉取并校验，避让原因照内核原文":
        "Today's selected symbols, list validity and rejected members. The kernel fetches and validates the list; avoid "
        "reasons are shown as the kernel gives them",
    "成员数": "Members",
    "有效性": "Validity",
    "被拒收数": "Rejected",
    "已持仓 {held} · 需避让 {avoid}": "Held {held} · To avoid {avoid}",
    "未通过内核校验，不进入名单": "Failed kernel validation, kept out of the list",
    "有效期至：{time}": "Valid until: {time}",
    "业务日：{date}": "Business date: {date}",
    "最近拉取：{age}": "Last fetched: {age}",
    "名单：{error}": "Universe: {error}",
    "名单成员": "List members",
    "按分数从高到低；标黄的行有避让原因（照内核原文）": "Highest score first; amber rows have an avoid reason (kernel text)",
    "（名单里没有成员）": "(The list has no members)",
    "被拒收的成员": "Rejected members",
    "未通过内核校验、不进入名单的原始代码与原因": "Raw codes that failed kernel validation and stay out of the list, with the reason",
}

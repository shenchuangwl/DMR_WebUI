"""英文目录：操作日志页（``pages/oplog.py``）。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    "内核审计日志（按编号倒序，可继续加载更早的记录）与最近的告警":
        "Kernel audit log (newest first; older records load on demand) and recent alerts",
    "操作记录": "Operation records",
    "最近一次操作": "Latest operation",
    "告警（最近）": "Alerts (recent)",
    "未读告警": "Unread alerts",
    "暂无记录": "No records yet",
    "编号 {first} – {last}": "IDs {first} – {last}",
    "严重 {critical} · 警告 {warning} · 提示 {info}": "Critical {critical} · Warning {warning} · Info {info}",
    "共 {total} 条 · 严重 {critical} · 警告 {warning} · 提示 {info}":
        "{total} in total · Critical {critical} · Warning {warning} · Info {info}",
    "自本会话上次查看告警以来": "Since alerts were last viewed in this session",
    "每次操作的时间、操作人与结果，按编号倒序": "Time, operator and result of each operation, newest first",
    "加载更多": "Load more",
    "已载入 {n} 条": ("{n} record loaded", "{n} records loaded"),
    "，已到最早一条": ", oldest record reached",
    "（暂无操作记录）": "(No operation records yet)",
    "告警级别": "Alert level",
    "全部": "All",
    "（暂无告警）": "(No alerts yet)",
    "（没有这个级别的告警）": "(No alerts at this level)",
}

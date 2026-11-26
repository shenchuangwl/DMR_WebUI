"""英文目录：设置页（``pages/settings.py``）。内核给的组名、显示名、说明、生效方式与单位不在这里（原样显示）。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    "改动需要操作席位；每项的「生效」列说明何时生效、是否影响已有持仓。范围与冲突由内核校验。":
        'Changes need the operator seat. Each item\'s "Applies" note says when a change takes effect and whether it affects '
        "open positions. Ranges and conflicts are validated by the kernel.",
    "刷新": "Refresh",
    "搜索配置项": "Search settings",
    "显示名或配置键": "Display name or key",
    "跳到分组": "Jump to group",
    "没有匹配的配置项": "No matching settings",
    "未保存": "Unsaved",
    "配置项": "Items",
    "可编辑": "Editable",
    "只读": "Read-only",
    "AI 档": "AI tier",
    "执行档": "Execution tier",
    "当前：{value}": "Current: {value}",
    "（默认全关，本期模型 3 只预留，不能启动）": " (all off by default; Model 3 is reserved in this release and cannot be started)",
    "默认 {default}": "Default {default}",
    "范围 {range}": "Range {range}",
    "单位 {unit}": "Unit {unit}",
    "生效：{apply}": "Applies: {apply}",
    "实盘必须配置": "Required for live",
    "{label}：{problem}": "{label}: {problem}",
    "已保存": "Saved",
    "已保存：{applies}": "Saved: {applies}",
    "保存": "Save",
    "配置读取失败：{problem}": "Failed to read settings: {problem}",
    "{group}（{count}）": "{group} ({count})",
}

"""英文目录：v3 新增页面（风险中心、策略）的页头副标题。两页的正文已由 W2 实现（各自另有目录片段）；
骨架阶段的空态说明随骨架删除。风险中心的副标题在 risk.py 里同文同译也有一份（目录合并时一致即可）。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    "敞口、杠杆、距强平与止损的距离、风控余量（只读）":
        "Exposure, leverage, distance to liquidation and stop, and risk headroom (read-only)",
    "生效模型、按模型绩效与策略配置（只读）": "Active model, performance by model and strategy settings (read-only)",
}

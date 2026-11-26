"""英文目录：风险中心（pages/risk.py）与 riskviews.py 末尾追加的口径说明、持仓快照文字（v3 W2-G1）。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    # riskviews.method_notes：口径说明
    "名义金额 = |数量| × 标记价；没有有效标记价时改用开仓均价。多头、空头分别加总；净敞口 = 多头 − 空头，"
    "总敞口 = 多头 + 空头。已平仓的不计；同一持仓编号只计一次；登记持仓与待确认、外部持仓都计入。":
        "Notional = |quantity| × mark price; the entry price is used when there is no valid mark price. Long and short are "
        "summed separately; net exposure = long − short, gross exposure = long + short. Closed positions are excluded and "
        "each position ID counts once; registered, pending and external positions are all included.",
    "已用保证金 = 权益 − 可用保证金；资金利用率 = 已用保证金 ÷ 权益。权益缺失或 ≤ 0 时不计算。":
        "Used margin = equity − available margin; margin usage = used margin ÷ equity. Not calculated when equity is "
        "missing or ≤ 0.",
    "未实现盈亏合计 = 登记持仓与待确认、外部持仓的未实现盈亏之和（内核给出的数，同一持仓编号只计一次）。":
        "Total unrealized PnL = the sum of the unrealized PnL of registered, pending and external positions (kernel "
        "figures; each position ID counts once).",
    "距强平价：多头为 (标记价 − 强平价) ÷ 标记价，空头为 (强平价 − 标记价) ÷ 标记价；距止损价算法相同。"
    "正数表示离触发还有多远，≤ 0 表示已到或已越过。强平价、止损价缺失或 ≤ 0 时不计算。":
        "Distance to liquidation: (mark price − liquidation price) ÷ mark price for longs, (liquidation price − mark price) "
        "÷ mark price for shorts; distance to stop-loss is computed the same way. A positive value is how far away the "
        "trigger is; ≤ 0 means it has been reached or crossed. Not calculated when the liquidation or stop-loss price is "
        "missing or ≤ 0.",
    "余量条的文字、语气与阈值直接取状态条的同名状态卡，这里只补「已用比例」：(上限 − 余量) ÷ 上限，合约数为 "
    "(已占 + 预占) ÷ 上限；当日盈利时余量会大于上限，已用比例为负。内核没有给出上限的项不计算比例。":
        "Headroom bars take their text, tone and thresholds from the status-bar items of the same name and only add the "
        "used share: (limit − headroom) ÷ limit, and (used + reserved) ÷ limit for symbols. On a profitable day the "
        "headroom exceeds the limit and the used share is negative. Items without a limit from the kernel have no share.",
    "距离的提示语气（≤ {danger} 为危险，≤ {warn} 为警示）仅提示：只用来着色，不是风控规则，"
    "不影响任何操作或校验（校验都在内核）。":
        "Distance tones (≤ {danger} danger, ≤ {warn} warning) are hints only: they only color the figures, are not risk "
        "rules and do not affect any operation or check (all checks run in the kernel).",
    "持仓快照按未实现盈亏的绝对值从大到小取前 {n} 个（登记持仓与待确认、外部持仓）。": (
        "Position snapshot: the {n} position with the largest absolute unrealized PnL (registered, pending and external "
        "positions).",
        "Position snapshot: the top {n} positions by absolute unrealized PnL (registered, pending and external positions).",
    ),
    # pages/risk.py：页面与面板（副标题与 pages_stub.py 同文同译：骨架目录日后删掉时这里仍有）
    "敞口、杠杆、距强平与止损的距离、风控余量（只读）":
        "Exposure, leverage, distance to liquidation and stop, and risk headroom (read-only)",
    "风险相关告警": "Risk alerts",
    "只列警告与严重级别": "Warning and critical only",
    "（暂无警告或严重告警）": "(No warning or critical alerts)",
    "查看全部告警": "View all alerts",
    "风控余量": "Risk headroom",
    "文字、语气与阈值同状态条；条长为已用比例": "Text, tone and thresholds match the status bar; bar length shows the used share",
    "内核未给出上限，不计算已用比例": "No limit from the kernel, so no used share",
    "已用 {ratio}": "{ratio} used",
    "交易限制与运行闸": "Trading limits and gates",
    "内核当前是否放行新开仓": "Whether the kernel currently allows new entries",
    "敞口分布": "Exposure by symbol",
    "按合约的多头与空头名义金额（USDT）": "Long and short notional by symbol (USDT)",
    "多空敞口条形图（同样的数据见旁边的表格）": "Long and short exposure bar chart (the same data is in the adjacent table)",
    "敞口分布（USDT）": "Exposure by symbol (USDT)",
    "持仓风险": "Position risk",
    "按距强平从近到远；距离的颜色仅提示": "Nearest to liquidation first; distance colors are hints only",
    "口径说明": "Methodology",
    "持仓暂时读不到": "Positions are temporarily unavailable",
    "当前没有持仓": "No open positions",
    "登记持仓、待确认与外部持仓都为空，没有敞口。": "There are no registered, pending or external positions, so there is no exposure.",
    "没有可计入的敞口": "No exposure to include",
    "{n} 个持仓算不出名义金额，未计入": ("{n} position has no computable notional and is excluded",
                                  "{n} positions have no computable notional and are excluded"),
    # 指标块
    "已用保证金": "Used margin",
    "资金利用率": "Margin usage",
    "多头名义": "Long notional",
    "空头名义": "Short notional",
    "净敞口": "Net exposure",
    "总敞口": "Gross exposure",
    "多头": "Long",
    "空头": "Short",
    "USDT · 钱包余额 {wallet}": "USDT · wallet balance {wallet}",
    "USDT · 已用 {used}": "USDT · {used} used",
    "USDT · 权益 − 可用保证金": "USDT · equity − available margin",
    "USDT · 总敞口 {gross}": "USDT · gross {gross}",
    "已用保证金 ÷ 权益": "Used margin ÷ equity",
    # 持仓风险表的列
    "名义金额": "Notional",
    "距强平": "To liquidation",
    "距止损": "To stop",
    "未实现盈亏": "Unrealized PnL",
}

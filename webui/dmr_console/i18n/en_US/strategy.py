"""英文目录：策略页（pages/strategy.py）与 strategyviews 的策略部分（W2-G4）。术语照 docs/国际化规范.md 的术语表。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    # ---------------------------------------------------------------- strategyviews：模型的说明与状态
    "完全自动化量化交易": "Fully automated quant trading",
    "接管手动订单": "Takeover of manual orders",
    "AI（预留）": "AI (reserved)",
    "按选币名单自动开仓：短周期 DMR12 与长周期 DMR6 给出开仓信号，按名单分数从高到低开仓；出现反向信号时平仓或反手，持仓由系统挂止损保护。":
        "Enters automatically from the universe: the short-timeframe DMR12 and the long-timeframe DMR6 give the entry signal, "
        "and entries follow the universe score from high to low. An opposite signal closes or reverses the position; the "
        "system protects every position with a stop-loss.",
    "自动接管清单内合约的手动持仓：模型 2 运行后新出现、名义金额在上下限之间的手动仓由系统接管并挂止损；其余登记为待确认，由操作员处理。":
        "Takes over manual positions on symbols in the takeover list: a manual position that appears after Model 2 starts, "
        "with a notional within the limits, is taken over and protected with a stop-loss. Others are registered as pending "
        "confirmation for the operator.",
    "AI 模型的预留：本期只预留结构、入口与配置，启动请求一律拒绝，不产生任何交易。":
        "Reserved for an AI model: this release only reserves the structure, entry points and settings. Start requests are "
        "always refused and no trades are made.",
    "生效中": "Active",
    "未生效": "Inactive",
    "预留": "Reserved",
    "托管中 {n} 个": "Managed {n}",
    "全部成交": "All trades",
    "统计页所选范围：{since} – {until}": "Range chosen on the Performance page: {since} – {until}",
    "{n} 项": ("{n} item", "{n} items"),
    # ---------------------------------------------------------------- strategyviews：关键参数
    "单笔名义金额": "Notional per trade",
    "保证金模式": "Margin mode",
    "短周期（入场）": "Short timeframe (entry)",
    "长周期（定方向）": "Long timeframe (direction)",
    "名单方向与信号方向一致才开": "Enter only when the signal matches the universe direction",
    "日交易次数上限（模型级，只停模型 1 新开仓）": "Daily trade limit (model level; stops new Model 1 entries only)",
    "接管清单": "Takeover list",
    "自动接管的名义金额下限": "Minimum notional for auto takeover",
    "自动接管的名义金额上限": "Maximum notional for auto takeover",
    "接管仓是否启用反向信号平仓": "Close takeover positions on an opposite signal",
    "待确认仓多久没处理就重复推送": "Repeat the alert for unhandled pending positions after",
    "模型 3 的形态": "Model 3 form",
    "AI 档": "AI tier",
    "执行档": "Execution tier",
    "模型 3 总闸": "Model 3 master switch",
    "模型 3 资金上限": "Model 3 capital limit",
    "模型 3 持仓上限": "Model 3 position limit",
    "{value} 倍": "{value}x",
    "{value} 次": "{value}",
    "{value} 个": "{value}",
    "{value} 分钟": "{value} min",
    "{value} 秒": "{value} s",
    # ---------------------------------------------------------------- 策略页（pages/strategy.py）
    "当前策略": "Current strategy",
    "开仓闸": "Entry gate",
    "模型状态版本": "Model state version",
    "运行控制": "Run control",
    "启动、停止与模型切换在总览的统一操作中执行": "Start, stop and model switching are done in the unified operations on the Overview page",
    "前往总览": "Go to Overview",
    "按模型绩效": "Performance by model",
    "关键参数": "Key parameters",
    "前往设置": "Go to Settings",
    "还没有这个模型的成交": "No trades for this model yet",
    "没有相关参数": "No related parameters",
    "内核的配置里没有与这个模型相关的项。": "The kernel settings have no items related to this model.",
    "盈 {wins} · 亏 {losses}": "{wins} won · {losses} lost",
    "盈亏比 {ratio}": "Profit/loss ratio {ratio}",
    "统计范围：{scope}": "Scope: {scope}",
    "统计：{error}": "Performance: {error}",
    "配置：{error}": "Settings: {error}",
    "名单概况": "Universe overview",
    "成员数": "Members",
    "有效至": "Valid until",
    "剩余": "Time left",
    "{status} · 剩余 {left}": "{status} · {left} left",
    "前往选币名单": "Go to Universe",
    "口径说明": "Methodology",
    "按模型绩效：统计接口按模型分组的成交；笔数、净盈亏、胜率与统计页「按模型」表的写法相同。没有该模型的分组即 0 笔；"
    "手动与无模型的成交不进任何模型卡，只计入指标块的全部合计。":
        "Performance by model: trades grouped by model by the statistics endpoint; trades, net PnL and win rate are written "
        "as in the \"By model\" table on the Performance page. A model without a group has 0 trades; manual trades and trades "
        "without a model go into no model card and count only in the totals at the top.",
    "统计范围：与统计页共用。统计页没有设时间范围时为全部成交；设了范围时，指标块下方写明所用范围。":
        "Scope: shared with the Performance page. Without a time range set there, it covers all trades; with a range, the "
        "range in use is shown under the metrics.",
    "关键参数：配置接口里与该模型相关的项，按内核给的先后只读展示；修改请到设置页。":
        "Key parameters: the settings related to the model, read-only and in the kernel's order. Change them on the Settings page.",
    "状态：模型代码等于当前生效模型为「生效中」；模型 3 本期只预留，为「预留」；其余为「未生效」。":
        "Status: the model matching the active model is \"Active\"; Model 3 is only reserved in this release and shows "
        "\"Reserved\"; the others are \"Inactive\".",
    "开仓闸、运行方式、抑制原因与操作锁的文字与语气，与顶部状态条的同名状态卡一致。":
        "Entry gate, run mode, suppression reason and operation lock read the same, with the same colours, as the cards of "
        "the same name in the status strip at the top.",
}

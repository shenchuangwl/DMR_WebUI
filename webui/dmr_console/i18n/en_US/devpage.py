"""英文目录：替身开发页（``pages/devpage.py``）。替身与内核给的结果、原因在日志行里原样显示，不在这里。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    "开发工具只在替身环境可用": "Dev tools are available only in the stand-in environment",
    "没有配置替身交易所客户端": "No stand-in exchange client is configured",
    "替身环境专用的演练工具：造仓、注入信号、手动下单、故障开关与价格覆盖；这里的操作都不是真实交易。":
        "Drill tools for the stand-in environment only: test positions, signal injection, manual orders, fault switches and "
        "price overrides. Nothing here is real trading.",
    "测试造仓（走内核 /dev/test_open，需要操作席位）": "Test position (via the kernel /dev/test_open, needs the operator seat)",
    "信号注入（走内核 /dev/inject_signal，需要操作席位）": "Signal injection (via the kernel /dev/inject_signal, needs the operator seat)",
    "构造一次当根已收盘 K 线的信号，走与自然信号完全相同的预检与提交路径；不改任何 K 线数据。":
        "Builds one signal on the last closed candle and sends it through exactly the same pre-checks and submission path as a "
        "natural signal; no candle data is changed.",
    "模拟手动下单（直接调替身交易所，绕过内核）": "Simulated manual orders (straight to the stand-in exchange, bypassing the kernel)",
    "故障开关（替身 /dev/faults）": "Fault switches (stand-in /dev/faults)",
    "价格覆盖（替身 /dev/price_override）": "Price override (stand-in /dev/price_override)",
    "最近的开发操作": "Recent dev actions",
    "已打开的故障开关": "Fault switches on",
    "共 {n} 个": "of {n}",
    "本页操作": "Actions on this page",
    "列出最近 {n} 条": "Latest {n} listed",
    "名义金额（USDT）": "Notional (USDT)",
    "测试造仓 · {direction}": "Test position · {direction}",
    "测试造仓 {symbol} {side} {notional}：{result}": "Test position {symbol} {side} {notional}: {result}",
    "短周期": "Short timeframe",
    "长周期趋势": "Long-timeframe trend",
    "短周期：{value}": "Short timeframe: {value}",
    "长周期趋势：{value}": "Long-timeframe trend: {value}",
    "信号注入 {symbol} 短周期{cross} 长周期{trend}：{result}":
        "Signal injection {symbol} short timeframe {cross}, long timeframe {trend}: {result}",
    "注入信号": "Inject signal",
    "触发价（止损 / 止盈）": "Trigger price (SL / TP)",  # 短写：200px 字段放得下（G5 N10）
    "持仓方向：{direction}": "Position side: {direction}",
    "手动{action} {symbol} {direction} 数量 {qty}": "Manual {action} {symbol} {direction} qty {qty}",
    "手动挂{kind} {symbol} {direction} 触发价 {trigger}": "Manual {kind} order {symbol} {direction} trigger {trigger}",
    "挂{kind}": "Place {kind}",
    "{what} 失败：{reason}": "{what} failed: {reason}",
    "{what} 参数不合法：{reason}": "{what}: invalid parameters: {reason}",
    "{what} 成功": "{what} succeeded",
    "读取故障开关": "Read fault switches",
    "故障开关全部复位": "Reset all fault switches",
    "故障开关 {fault} 打开": "Fault switch {fault} on",
    "故障开关 {fault} 关闭": "Fault switch {fault} off",
    "读取当前开关": "Read current switches",
    "全部复位": "Reset all",
    "价格": "Price",
    "或涨跌百分比（如 -3）": "Or % change (e.g. -3)",
    "价格覆盖 {symbol} 价格 {price}": "Price override {symbol} price {price}",
    "价格覆盖 {symbol} 涨跌 {pct}%": "Price override {symbol} change {pct}%",
    "清除价格覆盖 {symbol}": "Clear price override {symbol}",
    "按价格覆盖": "Override by price",
    "按涨跌覆盖": "Override by change",
    "清除覆盖": "Clear override",
}

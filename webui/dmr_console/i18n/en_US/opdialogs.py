"""英文目录：统一操作的弹窗（``components/opdialogs.py``）。术语照 ``docs/国际化规范.md`` 与 v3 简报的术语表。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    # 共用
    "尚未取得内核状态，请稍后再试": "Kernel state not received yet; try again shortly",
    "界面内部错误，请查看控制台日志": "Internal console error; check the console log",
    "说明": "Details",
    "原因": "Reason",
    "（尚无逐仓结果）": "(no per-position results yet)",
    "关闭（弹窗按钮）": "Dismiss",  # 只关弹窗、不发请求；不用 Close，免得与「Confirm close」「Close this position」混淆
    # 标题栏副标题（内核没给按钮含义时）
    "打开开仓闸": "Open the entry gate",
    "关上开仓闸，撤掉未成交的开仓单": "Close the entry gate and cancel unfilled entry orders",
    "对任何一个托管持仓部分平仓": "Partially close any managed position",
    "默认平策略仓": "Closes strategy positions by default",
    "选择目标模型 → 预览 → 选择处理方式并输入口令 → 确认。预览期间会暂停开仓信号。":
        "Choose the target model → preview → choose how to handle positions and enter your password → confirm. "
        "Entry signals are paused during the preview.",
    # 启动
    "{mark} · {name}：{detail}": "{mark} · {name}: {detail}",
    "启动前内核会逐项自检，全部通过才开闸。": "Before starting, the kernel runs its self-checks; the gate opens only if all of them pass.",
    "口令（实盘启动需要）": "Password (required to start live)",
    "启动请求已受理：{gate}": "Start request accepted: {gate}",
    "已启动：开仓闸已打开": "Started: entry gate open",
    "确认启动": "Confirm start",
    # 停止
    "同时全部平仓（需要口令）": "Also close all positions (password required)",
    "已停止：开仓闸已关闭": "Stopped: entry gate closed",
    "；已另起一键全部平仓（操作号 {op_id}）": "; close all positions started separately (operation ID {op_id})",
    "确认停止": "Confirm stop",
    # 部分平仓
    "部分平仓：选择持仓": "Partial close: choose a position",
    "没有托管持仓": "No managed positions",
    "部分平仓 · {position}": "Partial close · {position}",
    "选择比例，先预览实际平仓数量，再确认。": "Choose a ratio, preview the actual close quantity, then confirm.",
    "实际平仓数量：{close_qty}（持仓 {live_qty}）": "Actual close qty: {close_qty} (position {live_qty})",
    "预计剩余数量：{remaining_qty}，剩余名义金额 {remaining_notional}":
        "Expected remaining qty: {remaining_qty}, remaining notional {remaining_notional}",
    "标记价 {mark_price}，最小名义金额 {min_notional}": "Mark price {mark_price}, minimum notional {min_notional}",
    "自定义百分比（0–100）": "Custom percentage (0–100)",
    "百分比必须大于 0 小于 100（例如 30）": "The percentage must be greater than 0 and less than 100 (for example 30)",
    "预览": "Preview",
    "请先预览": "Preview first",
    "已提交部分平仓": "Partial close submitted",
    "已提交部分平仓：{result}": "Partial close submitted: {result}",
    "确认部分平仓": "Confirm partial close",
    # 平掉此仓
    "平掉此仓 · {position}": "Close this position · {position}",
    "按市价平掉这个持仓的全部数量；只需确认一次，不需要口令。":
        "Closes the full quantity of this position at market; one confirmation, no password.",
    "已提交平仓：{result}": "Close submitted: {result}",
    "确认平掉此仓": "Confirm close",
    # 接管类
    "按接管规则登记这个仓并挂上初始止损；只在模型 2 生效时可用。":
        "Registers this position under the takeover rules and places an initial stop-loss; available only while Model 2 is active.",
    "标记为外部（已忽略）：系统只读，不会动它，有效到它归零。":
        "Marks it as external (ignored): the system only reads it and never touches it, until it goes to zero.",
    "按成交记录找回原来的归属；查不到就登记为手动接管。":
        "Recovers the original ownership from the fill history; if none is found, registers it as a manual takeover.",
    "先挂系统止损，再撤掉你自己挂的止损；之后由系统管理这个仓的止损。":
        "Places the system stop-loss first, then cancels your own stop-loss; from then on the system manages this position's "
        "stop-loss.",
    "状态 {value}": "Status {value}",
    "归属 {value}": "Ownership {value}",
    "保护 {value}": "Protection {value}",
    "已完成：{operation}": "Done: {operation}",
    "确认忽略": "Confirm ignore",
    "确认恢复托管": "Confirm restore",
    "确认交给系统管理止损": "Confirm stop-loss hand-over",
    "取消托管 · {position}": "Cancel management · {position}",
    "二选一：保留止损并移交，或撤掉系统止损。两种方式之后这个仓都变成外部仓（已忽略）。":
        "Choose one: keep the stop-loss and hand over, or remove the system stop-loss. Either way the position then becomes "
        "external (ignored).",
    "已取消托管": "Management canceled",
    "确认取消托管": "Confirm cancel management",
    # 一键全部平仓
    "先选范围并预览，再输入口令确认。外部持仓与待确认持仓永不包含。":
        "Choose a scope and preview, then enter your password to confirm. External and pending positions are never included.",
    "将平掉（{n}）：": "To be closed ({n}):",
    "不在范围内（{n}）：": "Not in scope ({n}):",
    "其中混合仓（单独标出）：": "Mixed positions among them (listed separately):",
    "查询进度失败：{error}": "Progress query failed: {error}",
    "进行中：已有结果 {done} / {total}": "In progress: {done} / {total} results",
    "部分完成：逐仓结果共 {n} 条，未全部平掉，请到持仓页核对": (
        "Partly done: {n} per-position result, not everything was closed; check the Positions page",
        "Partly done: {n} per-position results, not everything was closed; check the Positions page"),
    "被拒绝：{reason}": "Rejected: {reason}",
    "结果未知：请到持仓页与操作日志核对": "Result unknown: check the Positions page and the audit log",
    "完成：{status}，逐仓结果共 {n} 条": ("Done: {status}, {n} per-position result", "Done: {status}, {n} per-position results"),
    "请先选择范围并预览": "Choose a scope and preview first",
    "进行中：已提交，等待逐仓结果": "In progress: submitted, waiting for per-position results",
    "完成：{status}": "Done: {status}",
    "已请求中止：不再发新单，操作锁释放，模型回到已停止":
        "Abort requested: no new orders, the operation lock is released and the model returns to stopped",
    "确认全部平仓": "Confirm close all",
    "中止": "Abort",
    # 模型切换
    "目标：": "Target:",
    "各归属持仓数：": "Positions by ownership:",
    "未完成订单：": "Open orders:",
    "{n} 个": "{n}",
    "请选择处理方式": "Choose how to handle positions",
    "已选择：{mode}": "Selected: {mode}",
    "（{model}）": " ({model})",
    "切换失败，留在旧模型{where}：{reason}": "Switch failed, staying on the old model{where}: {reason}",
    "已切换到 {model}；开仓闸为已停止，需要时请重新启动": "Switched to {model}; the entry gate is stopped, start it again when needed",
    "切换被拒绝：{reason}": "Switch rejected: {reason}",
    "切换结果未知：请到持仓页与操作日志核对": "Switch result unknown: check the Positions page and the audit log",
    "切换进行中：先全部平仓，再停旧模型": "Switch in progress: closing all positions first, then stopping the old model",
}

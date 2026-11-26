"""英文目录：登录页。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    "登录 · {title}": "Sign in · {title}",
    "加密货币合约量化策略控制台": "Quantitative strategy console for crypto futures",
    "实时查看运行状态、持仓与风险余量，复盘逐笔交易；所有操作经内核校验并留痕。":
        "Monitor run status, positions and risk headroom in real time, and review every trade. "
        "Every action is validated by the kernel and recorded.",
    "运行状态、链路与风控余量一屏可见": "Run status, connectivity and risk headroom at a glance",
    "操作席位、二次确认与失联保护": "Operator seat, confirmation steps and disconnect protection",
    "逐笔交易、统计与操作日志可追溯": "Traceable trades, performance and audit log",
    "控制台只经本机回环地址访问内核，不保存口令。":
        "The console reaches the kernel only over the local loopback address and never stores passwords.",
    "使用操作员账号登录": "Sign in with your operator account",
    "用户名": "Username",
    "登录": "Sign in",
}

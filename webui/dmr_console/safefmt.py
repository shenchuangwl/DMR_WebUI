"""派生指标模块（``riskviews``、``analytics``、``strategyviews``）用的金额格式化（W3-fix，独立安全审查 S3）。

与 ``fmt`` 的同名函数输出逐字节相同；只有数大到超出 ``fmt_money`` 的 80 位精度时（绝对值约 1e78 以上，或 ``1e400`` 这类坏数据，
或用极小的分母算出的比值），返回「—」而不是抛 ``InvalidOperation``——这几个模块的说明写着「任何输入都不抛异常」。

``fmt`` 本身不改：v2 的输出与行为原样保留（总览、持仓等 v2 页面照旧直接用它）。纯逻辑，不导入 nicegui。
"""
from __future__ import annotations

from collections.abc import Callable
from decimal import InvalidOperation
from functools import wraps
from typing import Any

from dmr_console import fmt as _fmt
from dmr_console.fmt import DASH


def _guard(fn: Callable[..., str]) -> Callable[..., str]:
    @wraps(fn)
    def call(*args: Any, **kwargs: Any) -> str:
        try:
            return fn(*args, **kwargs)
        except InvalidOperation:  # 超出 80 位精度的坏数据：显示「—」
            return DASH
    return call


fmt_money = _guard(_fmt.fmt_money)
fmt_signed_money = _guard(_fmt.fmt_signed_money)
fmt_pct = _guard(_fmt.fmt_pct)

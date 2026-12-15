"""内核代码 → 中文显示。代码取值来自内核的枚举（docs/设计约定.md 第 9 节、报告 4.6）；这里不导入内核，
只按报文里的字符串对表。表里没有的新代码原样显示（宁可显示英文代码，也不要把它吞掉或写错）。

国际化（v3）：表里的中文是源文，用 ``N_`` 标记；``label_of`` 返回当前语言的文字。页面直接取表（如
``OPERATION_LABELS[key]``）时要自己 ``tr()``。不含汉字的取值（如「AI」）两种语言相同，不标记。
"""
from __future__ import annotations

from typing import Any, Mapping

from dmr_console.i18n import N_, tr

TITLE = N_("DMR 控制台")

MODEL_LABELS = {
    "m1": N_("模型 1 · 完全自动化量化交易"),
    "m2": N_("模型 2 · 接管手动订单"),
    "m3": N_("模型 3 · AI（预留）"),
}

GATE_LABELS = {"stopped": N_("已停止开仓"), "running": N_("运行中")}

ENV_LABELS = {
    "standin": N_("替身（standin）"),
    "testnet": N_("测试网"),
    "mainnet_shadow": N_("主网只读影子"),
    "mainnet_live": N_("主网实盘"),
    "engine": N_("引擎模式"),  # P4：DMR_ENV=engine（bit 多币种引擎）
}

SUPPRESSION_LABELS = {
    "stream_switching": N_("数据流切换中"),
    "reconcile_unknown": N_("对账未知"),
    "reconcile_mismatch": N_("对账不一致"),
    "exchange_restricted": N_("交易所限制"),
    "risk_tripped": N_("风控触发（账户级）"),
    "unprotected": N_("存在无保护持仓"),
    "recovering": N_("恢复中"),
    "mutex_anomaly": N_("互斥异常"),
    "clock_skew": N_("时钟偏差"),
}

OP_LOCK_LABELS = {"switch_preview": N_("切换预览中"), "switching": N_("切换中"), "bulk_closing": N_("批量平仓中")}

RUN_MODE_LABELS = {"normal": N_("正常"), "polling_degraded": N_("仅轮询降级")}

STREAM_STATE_LABELS = {
    "connected": N_("已连接"),
    "connecting": N_("连接中"),
    "reconnecting": N_("重连中"),
    "disconnected": N_("已断开"),
    "stale": N_("数据停滞"),
    "switching": N_("切换中"),
}
STREAM_OK_STATES = frozenset({"connected"})
STREAM_BAD_STATES = frozenset({"disconnected", "stale"})

RECONCILE_STATUS_LABELS = {"ok": N_("一致"), "mismatch": N_("不一致"), "unknown": N_("未知"), "never": N_("未对账"), "running": N_("进行中")}
RECONCILE_OK_STATUSES = frozenset({"ok"})
RECONCILE_BAD_STATUSES = frozenset({"mismatch"})

SIDE_LABELS = {"LONG": N_("多 LONG"), "SHORT": N_("空 SHORT")}

POSITION_STATUS_LABELS = {
    "pending": N_("待确认"),
    "taking_over": N_("接管中"),
    "managed": N_("托管中"),
    "closing": N_("平仓中"),
    "closed": N_("已平"),
    "ignored": N_("外部（已忽略）"),
}
REGISTERED_STATUSES = frozenset({"taking_over", "managed", "closing"})

OWNERSHIP_LABELS = {"strategy": N_("策略"), "takeover": N_("接管"), "ai": "AI", "none": N_("无归属")}

PROTECTION_LABELS = {"system": N_("系统保护"), "external": N_("外部保护"), "rebuilding": N_("重建中"), "none": N_("无保护")}

EXIT_RULESET_LABELS = {
    "strategy": N_("策略规则"),
    "strategy_no_reverse": N_("策略规则（不反手）"),
    "takeover": N_("接管规则"),
}

PENDING_REASON_LABELS = {
    "out_of_scope": N_("不在接管清单"),
    "notional_out_of_range": N_("名义金额不在上下限之间"),
    "preexisting": N_("启动模型 2 时已有"),
    "legacy": N_("旧程序遗留"),
    "unknown_origin": N_("来源不明"),
    "origin_to_verify": N_("来源待核对"),
    "model_not_active": N_("模型 2 未生效或未运行"),
}

EXIT_REASON_LABELS = {
    "stop": N_("止损"),
    "signal": N_("反向信号"),
    "reverse": N_("反手"),
    "manual": N_("手动平仓"),
    "close_all": N_("一键全平"),
    "partial": N_("部分平仓"),
    "protective": N_("保护性平仓"),
    "external": N_("外部平仓"),
    "liquidation": N_("强平"),
    "adl": N_("自动减仓"),
    "settlement": N_("交易所结算"),
    "emergency": N_("应急入口"),
    "unknown": N_("未知"),
}

TRADE_MODEL_LABELS = {"m1": N_("模型 1"), "m2": N_("模型 2"), "m3": N_("模型 3"), "op": N_("手动")}

M3_AI_TIER_LABELS = {"off": N_("关闭"), "shadow": N_("影子记录"), "advise": N_("建议"), "veto": N_("否决")}
M3_EXEC_TIER_LABELS = {"off": N_("关闭"), "shadow": N_("影子"), "paper": N_("模拟盘"), "testnet": N_("测试网"), "live_manual": N_("实盘手动"),
                       "live_auto": N_("实盘自动")}

MARGIN_MODE_LABELS = {"cross": N_("全仓"), "isolated": N_("逐仓")}

ALERT_LEVEL_LABELS = {"info": N_("提示"), "warning": N_("警告"), "critical": N_("严重")}

OPERATION_LABELS = {
    "start": N_("启动"),
    "stop": N_("停止"),
    "partial_close": N_("部分平仓"),
    "close_all": N_("一键全部平仓"),
    "switch": N_("切换模型"),
    "switch_confirm": N_("确认切换"),
    "switch_cancel": N_("取消切换"),
    "close_one": N_("平掉此仓"),
    "abort": N_("中止批量操作"),
    "takeover": N_("接管"),
    "ignore": N_("忽略"),
    "restore": N_("恢复托管"),
    "cancel_takeover": N_("取消托管"),
    "hand_stop_to_system": N_("交给系统管理止损"),
}


def label_of(table: Mapping[str, str], code: Any) -> str:
    """表里有就返回当前语言的文字（中文下即表里的中文），没有就原样显示代码（非字符串转成文字；None 返回空串）。"""
    if isinstance(code, str) and code in table:
        return tr(table[code])
    return "" if code is None else str(code)

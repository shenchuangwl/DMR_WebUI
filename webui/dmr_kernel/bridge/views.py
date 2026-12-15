"""引擎账本的行 → 内核现有的记录和报文（第 4 层 bridge；引擎模式专用）。

接口路径和响应里现有的字段名都不变，只换数据来源：先把引擎账本的行换成内核现有的记录类型（``PositionRecord``、
``TradeRecord``），再交给现有的出口函数（``api.views.position_view``、``routes_read.trade_view``、``ledger.stats.grouped``），
字段名和顺序因此由现有代码保证。引擎账本里没有的字段填空。

这里全部是纯函数和一个小类：不读库、不读时钟（「现在」由调用方传进来）。读库在 ``ledger.engine_reader``。

- 币种：引擎账本里是策略写法 ``XXX/USDT``，出口一律是交易所原始代码 ``XXXUSDT``。方向：账本的持仓、逐笔是
  ``long`` / ``short``，下单记录和成交的 ``side`` 是 ``buy`` / ``sell``、``position_side`` 是 ``LONG`` / ``SHORT``。
- 数值：账本的 ``REAL`` 列一律 ``Decimal(str(值))``；金额、数量、价格在报文里是字符串，DMR 这类指标值是 JSON 数字。
- 空值：账本里任何一列是空，对应的键就是 ``null`` 或下面各函数写明的缺省值，绝不因为空值抛异常
  （撤止损单的下单记录没有方向和数量；数量是空的持仓按 0）。
- 持仓编号由（程序、币种、方向、开仓时间）算出（``bridge.position_id``）。它在一笔仓的存续期内通常不变，但引擎不保证。
- 「账户有、引擎没记录」的仓位一律经 ``untracked_items`` 去重：引擎的账户快照里这份清单是每轮开头算的，接管发生在
  同一轮里，不去重的话接管当轮同一笔仓会既在持仓里又在未记录里。
- 链路 ``link_of``：``ok``、``lost``（账本读得到，心跳超过 60 秒）、``missing``（账本读不到）。监视、/state、各列表接口的
  引擎注记、切换的预检用的都是这一个函数。
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from dmr_kernel.bridge import ENGINE_LOST_MS, position_id, to_raw_symbol
from dmr_kernel.bridge import to_engine_symbol  # 第二阶段：名单写法 → 引擎写法（查暂停表、账户设置）；单列一行
from dmr_kernel.core.configdefs import ROLE_DEVELOPER, effective_role  # 按角色覆盖允许表用；单列一行
from dmr_kernel.core.types import (
    ExitReason,
    ExitRuleset,
    Model,
    Ownership,
    PendingReason,
    PositionSide,
    PositionStatus,
    ProtectionState,
)
from dmr_kernel.ledger.engine_reader import EngineSnapshot
from dmr_kernel.ledger.records import PositionRecord, TradeRecord

log = logging.getLogger(__name__)

__all__ = [
    "BRIDGE_WRITE_FRESH_MS", "ENGINE_LOST_MS", "EngineModelInfo", "EngineQuote", "close_all_rows",
    "engine_allowed_overrides", "engine_models", "engine_note", "engine_start_checks", "engine_state_fields",
    "fill_item", "ledger_dmr_series", "link_of", "list_fields", "order_item", "position_quote", "position_record",
    "reconcile_status", "stop_order_item", "stop_segments", "symbol_detail_view", "symbols_view", "trade_extras",
    "trade_record", "untracked_items", "untracked_record", "watchlist_view",
]

BRIDGE_WRITE_FRESH_MS = 30_000   # 「启动」的自检：设置文件最近一次落盘不能早于这么久

_ZERO = Decimal("0")
_BUTTONS = ("start", "stop", "partial_close", "close_all")
_COUNT_ZERO = {"managed": 0, "unprotected": 0, "taking_over": 0, "closing": 0, "pending": 0, "external": 0}
_CYCLE_KEYS = ("cycle_id", "timeframe", "trigger_ms", "started_ms", "finished_ms", "duration_ms", "symbols", "ok",
               "errors", "skipped", "opens", "closes", "settings_version", "note")
_SYMBOL_CYCLE_KEYS = ("cycle_id", "program", "timeframe", "timeframe_long", "group_no", "started_ms",
                      "fetch_delay_ms", "duration_ms", "prev_dmr", "dmr", "long_dmr", "long_trend", "cross_signal",
                      "final_signal", "signal", "source", "action", "permit", "permit_reason", "error")
_GATE_EVENT_KEYS = ("id", "ts_ms", "cycle_id", "reason", "symbol", "detail")
_RISK_KEYS = ("loaded", "day", "day_start_equity", "peak_equity", "equity", "equity_at_ms", "stale", "daily_loss",
              "daily_loss_limit", "daily_loss_remaining", "drawdown_pct", "max_drawdown_pct",
              "drawdown_remaining_pct", "strategy_net_pnl_today", "strategy_opens_today", "model_day",
              "trades_remaining", "model_loss_remaining", "account_tripped", "daily_loss_tripped",
              "daily_loss_tripped_ms", "drawdown_tripped", "drawdown_tripped_ms", "model_tripped", "reasons",
              "limits_missing")   # 和 riskgate.status() 的 26 个键同名同序
_EXIT_REASONS = {"signal": ExitReason.SIGNAL, "reverse": ExitReason.REVERSE, "stop": ExitReason.STOP,
                 "correction": ExitReason.SIGNAL, "web_command": ExitReason.MANUAL,
                 "close_all": ExitReason.CLOSE_ALL, "external": ExitReason.EXTERNAL,
                 # 第二阶段 K-4 第 6 条：外部平仓的细分（E3）与崩溃窗口补记
                 "external_stop": ExitReason.STOP, "external_liquidation": ExitReason.LIQUIDATION,
                 "external_adl": ExitReason.ADL, "external_other": ExitReason.EXTERNAL,
                 "unrecorded": ExitReason.UNKNOWN}
_ORDER_PURPOSES = {"open": "open", "close": "close", "stop_place": "stop", "stop_cancel": "stop"}
_ORDER_TYPES = {"open": "MARKET", "close": "MARKET", "stop_place": "STOP_MARKET", "stop_cancel": "STOP_MARKET"}
_ORDER_DONE_STATES = {"open": "FILLED", "close": "FILLED", "stop_place": "ACKNOWLEDGED", "stop_cancel": "CANCELLED"}
_ORDER_SIDES = {"buy": "BUY", "sell": "SELL"}
_ACK_RESULTS = {"closed": "closed", "already_flat": "closed_externally", "failed": "failed", "skipped": "skipped"}
_NO_ACK = "没有收到引擎回执"
_TAKEOVER_REFUSAL = "引擎模式不提供逐仓接管操作"
_ABORT_REFUSAL = "引擎模式的一键全平不能中止"
_M3_REFUSAL = "引擎模式不支持模型 3"
_LEDGER_UNREADABLE = "读不到引擎账本"
# 第二阶段 K-4 第 1 条（WP-11）：引擎写进账本的文字可能带签名、密钥类查询参数，出口前一律打码
# （同 exchange/transport.py 的 _SECRET_QUERY，另加 secret；bridge 不导入 exchange 的私有名字，照写一份）
_SECRET_QUERY = re.compile(r"((?:listen_?key|signature|api_?key|secret)=)[^&\s'\"]+", re.IGNORECASE)
# K 层修复第 1 轮（K-S-7，§10 R-16）：再加与引擎 bit/multi/redact.py 的 _APIKEY_HEADER 相同的 API Key 请求头规则
_APIKEY_HEADER = re.compile(r"(X-MBX-APIKEY['\"]?\s*[:=]\s*['\"]?)[A-Za-z0-9]+", re.IGNORECASE)
_LOSS_LIMITS_NOTE = "原策略的日亏损、回撤、连续亏损限额在引擎里不生效（KB-01），本轮未启用"
_EV_LOG_EVERY_MS = 600_000          # /state 新键出错时，每个键每 10 分钟最多记一行日志
_ev_logged: dict[str, int] = {}


# ====================================================================== 小工具：空值和类型


def _dec(value: Any) -> Decimal | None:
    """账本里的数 → Decimal；空或读不懂的值给 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _text(value: Any) -> str | None:
    """金额、数量、价格 → 字符串（不用科学计数法）；空给 None。"""
    number = _dec(value)
    if number is None:
        return None
    return format(number, "f") if number.is_finite() else str(number)


def _int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(Decimal(str(value)))
    except (InvalidOperation, ValueError, OverflowError):
        return None


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value != "" else None


def _raw(value: Any) -> str | None:
    """引擎的币种写法 → 交易所原始代码；空给 None。"""
    return to_raw_symbol(value) if isinstance(value, str) and value else None


def _side(value: Any) -> PositionSide:
    """``long`` / ``short``（不分大小写）→ ``PositionSide``。别的值表达不了，抛 ``ValueError``。"""
    text = value.strip().lower() if isinstance(value, str) else None
    if text == "long":
        return PositionSide.LONG
    if text == "short":
        return PositionSide.SHORT
    raise ValueError(f"引擎账本里的持仓方向不认识：{value!r}")


def _side_text(value: Any) -> str | None:
    """``long`` / ``short`` / ``LONG`` / ``SHORT`` → ``LONG`` / ``SHORT``；别的值给 None。"""
    text = value.strip().upper() if isinstance(value, str) else None
    return text if text in (PositionSide.LONG.value, PositionSide.SHORT.value) else None


def _ownership(origin: Any) -> Ownership:
    """引擎的来源只有两种：``claimed``（接管的）和 ``strategy``（策略开仓，引擎的缺省）。"""
    return Ownership.TAKEOVER if origin == "claimed" else Ownership.STRATEGY


def _utc_text(ms: Any) -> str:
    at = _int(ms)
    if at is None:
        return "时间未知"
    try:
        return datetime.fromtimestamp(at / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OverflowError, OSError, ValueError):
        return "时间未知"


def _flag(value: Any) -> bool | None:
    """engine_state 里的布尔（``'1'`` / ``'0'``）；没有这个键给 None。"""
    return None if value is None else value == "1"


def _redact(text: Any) -> Any:
    """第二阶段 K-4 第 1 条：文字里的签名、密钥类查询参数和 API Key 请求头（``X-MBX-APIKEY``）的值换成 ``***``。
    不是字符串原样返回（None 仍是 None）。"""
    if not isinstance(text, str):
        return text
    return _APIKEY_HEADER.sub(r"\1***", _SECRET_QUERY.sub(r"\1***", text))


def _id_text(value: Any) -> str | None:
    """订单号一类的编号 → 字符串（SQLite 里可能存成整数）；空给 None。"""
    if value is None or isinstance(value, bool) or value == "":
        return None
    return str(value)


def _field(compute: Callable[[], Any]) -> Any:
    """第二阶段新加字段的兜底（v1.1：M2）：单个字段取值出错只让这个字段为 None，不让整行、整个接口出错。"""
    try:
        return compute()
    except Exception:
        log.debug("引擎账本扩展字段取值出错，这一项给空", exc_info=True)
        return None


def _num(value: Any) -> Decimal | None:
    """JSON 里的数（int、float，不含布尔）→ Decimal；字符串、别的类型、非有限数给 None（形状不对的项由调用方跳过）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = Decimal(str(value))
    return number if number.is_finite() else None


def _selfcheck(snap: EngineSnapshot) -> dict[str, dict[str, Any]] | None:
    """engine_state.selfcheck（JSON 文本）→ ``{项名: {"ok", "detail"}}``；没有、读不懂、一项都没有时给 None。"""
    text = snap.state.get("selfcheck") if snap.available else None
    if not isinstance(text, str):
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not data:
        return None
    items: dict[str, dict[str, Any]] = {}
    for name, item in data.items():
        item = item if isinstance(item, dict) else {}
        items[str(name)] = {"ok": item.get("ok") is True, "detail": str(item.get("detail") or "")}
    return items


def _written_by_current(snap: EngineSnapshot, key: str) -> bool:
    """R24：engine_state 的这个键是不是本次引擎进程写的（更新时间不早于指向文件的启动时刻）。

    引擎重启后，账本里还留着上一个进程的 gate_armed、selfcheck，直到新进程重写；更新时间或指向文件取不到也算「不知道」。"""
    pointer = snap.pointer if snap.available else None
    updated = _int(snap.state_updated_ms.get(key)) if snap.available else None
    return pointer is not None and updated is not None and updated >= pointer.started_ms


def _heartbeat_ms(snap: EngineSnapshot) -> int | None:
    return _int(snap.state.get("heartbeat_ms")) if snap.available else None


def _account(snap: EngineSnapshot) -> dict | None:
    account = snap.account if snap.available else None
    return account if isinstance(account, dict) else None


# ====================================================================== 链路和引擎注记


def link_of(snap: EngineSnapshot, now_ms: int) -> tuple[str, str | None]:
    """内核到引擎的链路：``("ok", None)``、``("lost", 说明)``、``("missing", 原因码)``。"""
    if not snap.available:
        return "missing", snap.reason
    heartbeat = _heartbeat_ms(snap)
    if heartbeat is None:
        return "lost", "引擎账本里没有心跳时间"
    age = now_ms - heartbeat
    if age > ENGINE_LOST_MS:
        return "lost", f"引擎心跳已 {age // 1000} 秒没有更新"
    return "ok", None


def engine_note(snap: EngineSnapshot, now_ms: int) -> dict[str, Any]:
    """引擎注记：每个引擎模式的列表类响应都带。``as_of_ms`` 是引擎最后一次心跳的时间。"""
    link, reason = link_of(snap, now_ms)
    mode = snap.state.get("mode") if snap.available else None
    return {"link": link, "mode": mode if mode in ("dry", "live") else None, "as_of_ms": _heartbeat_ms(snap),
            "reason": reason}


# ====================================================================== 持仓


@dataclass(frozen=True)
class EngineQuote:
    """交给 ``api.views.position_view`` 的读数：引擎上一轮记下的标记价和浮动盈亏（都可空）。"""

    mark_price: Decimal | None
    unrealized_pnl: Decimal | None


def position_record(row: Mapping[str, Any]) -> PositionRecord:
    """引擎 ``position`` 表的一行 → ``PositionRecord``。方向不是 ``long`` / ``short`` 时抛 ``ValueError``。

    数量、均价是空时按 0（数量是 0 的持仓可以「平掉此仓」，部分平仓会被数量复核拒绝）；没有止损单号的如实显示为无保护。"""
    program, symbol, side_text = row.get("program"), row.get("symbol"), row.get("side")
    side = _side(side_text)
    entry_ms, updated_ms = _int(row.get("entry_ms")), _int(row.get("updated_ms"))
    amount = _dec(row.get("amount"))
    qty = _ZERO if amount is None else amount
    entry_price = _dec(row.get("entry_price"))
    stop_order_id = row.get("stop_order_id")
    claimed = _ownership(row.get("origin")) is Ownership.TAKEOVER
    return PositionRecord(
        id=position_id(program, symbol, side_text, entry_ms),
        symbol=_raw(symbol) or "",
        side=side,
        generation=1,
        status=PositionStatus.MANAGED,
        ownership=Ownership.TAKEOVER if claimed else Ownership.STRATEGY,
        is_mixed=False,
        pending_reason=None,
        pending_flags=[],
        qty=qty,
        avg_price=_ZERO if entry_price is None else entry_price,
        max_qty=qty,
        open_time_ms=entry_ms,
        open_time_estimated=entry_ms is None,
        anchor_ms=None,
        stop_cycle=_int(row.get("kline_cycle_count")) or 0,
        protection_state=ProtectionState.SYSTEM if stop_order_id is not None else ProtectionState.NONE,
        stop_price=_dec(row.get("stop_price")),
        stop_client_id=None,
        stop_algo_id=None if stop_order_id is None else str(stop_order_id),
        stale_stops=[],
        handed_over_stop=None,
        stop_note="",
        exit_ruleset=ExitRuleset.TAKEOVER if claimed else ExitRuleset.STRATEGY,
        signal_exit=not claimed,
        # 第二阶段 K-4 第 2 条：持仓行的扩展列（旧账本都是空，结果与以前相同）；每个字段各自兜底
        leverage=_field(lambda: _int(row.get("leverage"))),
        margin_mode=_field(lambda: _str(row.get("margin_mode"))),
        liquidation_price=_field(lambda: _dec(row.get("liquidation_price"))),
        exchange_qty=_field(lambda: _dec(row.get("exchange_qty"))),
        exchange_seen_ms=_field(lambda: _int(row.get("exchange_seen_ms"))),
        consistent=_field(lambda: None if row.get("qty_consistent") is None else row.get("qty_consistent") == 1),
        origin_note=f"引擎 {program} 程序 · 周期 {row.get('timeframe_short')}/{row.get('timeframe_long')}",
        opened_by_intent_id=None,
        list_snapshot_id=None,
        list_direction=None,
        list_score=None,
        entry_reason=_field(lambda: _str(row.get("entry_reason"))) or "",
        exit_reason=None,
        closed_ms=None,
        version=_int(row.get("version")) or 0,
        created_ms=entry_ms or updated_ms or 0,
        updated_ms=updated_ms or 0,
    )


def position_quote(row: Mapping[str, Any]) -> EngineQuote:
    """同一行里的标记价和浮动盈亏。它们是引擎上一轮的值，时间看这一行的 ``updated_ms``。"""
    return EngineQuote(mark_price=_dec(row.get("mark_price")), unrealized_pnl=_dec(row.get("unrealized_pnl")))


def untracked_record(item: Mapping[str, Any], *, at_ms: int | None) -> PositionRecord:
    """账户快照「未记录仓位」清单里的一项 → 待确认、来源不明的 ``PositionRecord``。

    ``item`` 是 ``{"symbol", "side", "contracts", "notional"}``；``at_ms`` 是那条账户快照的时间。
    币种、数量、名义价值是空时不抛异常；方向不是 ``long`` / ``short`` 时抛 ``ValueError``。"""
    symbol, side_text = item.get("symbol"), item.get("side")
    side = _side(side_text)
    contracts = _dec(item.get("contracts"))
    qty = _ZERO if contracts is None else contracts
    notional = _text(item.get("notional"))
    at = _int(at_ms)
    return PositionRecord(
        id=position_id("untracked", symbol, side_text, None),
        symbol=_raw(symbol) or "",
        side=side,
        generation=1,
        status=PositionStatus.PENDING,
        ownership=Ownership.NONE,
        is_mixed=False,
        pending_reason=PendingReason.UNKNOWN_ORIGIN,
        pending_flags=[],
        qty=qty,
        avg_price=_ZERO,
        max_qty=qty,
        open_time_ms=None,
        open_time_estimated=True,
        anchor_ms=None,
        stop_cycle=0,
        protection_state=ProtectionState.NONE,
        stop_price=None,
        stop_client_id=None,
        stop_algo_id=None,
        stale_stops=[],
        handed_over_stop=None,
        stop_note="",
        exit_ruleset=None,
        signal_exit=False,
        leverage=None,
        margin_mode=None,
        liquidation_price=None,
        exchange_qty=None,
        exchange_seen_ms=None,
        consistent=None,
        origin_note=(f"账户里有、引擎没有记录（名义价值 {'未知' if notional is None else notional} USDT，"
                     f"取自 {_utc_text(at)} 的账户快照）"),
        opened_by_intent_id=None,
        list_snapshot_id=None,
        list_direction=None,
        list_score=None,
        entry_reason="",
        exit_reason=None,
        closed_ms=None,
        version=0,
        created_ms=at or 0,
        updated_ms=at or 0,
    )


def untracked_items(snap: EngineSnapshot) -> list[dict]:
    """账户快照的未记录清单，去掉同一份快照的 ``position`` 表里已有的（币种, 方向）。只按币种和方向，不比数量、不分程序。

    读不到账本、没有账户快照、清单不是列表 → ``[]``。不是字典的项丢弃；币种或方向不是字符串的项保留
    （对不上任何持仓，照旧显示）。顺序不变。

    P4 §4.13：再去掉「写出这份快照的那一轮开始之后被引擎自己平掉」的项：``snap.recent_exits`` 里有同币种同方向的合计，
    并且平掉的数量之和不小于这一项的 ``contracts``（允许百万分之一的相对误差）。数量对不上、这一项没有数量或数量不是数，
    照常显示（不能因为「刚平过」把真实的余量藏一个周期）。"""
    account = _account(snap)
    listed = account.get("untracked_positions") if account is not None else None
    if not isinstance(listed, list):
        return []
    held = {(_raw(row.get("symbol")), str(row.get("side")).lower()) for row in snap.positions}
    kept: list[dict] = []
    for item in listed:
        if not isinstance(item, dict):
            continue
        symbol, side = item.get("symbol"), item.get("side")
        if isinstance(symbol, str) and isinstance(side, str) and (to_raw_symbol(symbol), side.lower()) in held:
            continue
        if _closed_by_engine(item, snap):
            continue
        kept.append(item)
    return kept


def _closed_by_engine(item: dict, snap: EngineSnapshot) -> bool:
    """P4 §4.13：这一条未记录仓位是不是这一轮里引擎自己管着、之后又被它全部平掉的那一笔（见 ``untracked_items``）。"""
    symbol, side = item.get("symbol"), item.get("side")
    exits = getattr(snap, "recent_exits", ()) or ()
    if not exits or not isinstance(symbol, str) or not isinstance(side, str):
        return False
    contracts = _dec(item.get("contracts"))
    if contracts is None or not contracts.is_finite():
        return False
    key = (to_raw_symbol(symbol), side.lower())
    for exit_symbol, exit_side, _exit_ms, amount in exits:
        if not isinstance(exit_symbol, str) or not isinstance(exit_side, str):
            continue
        if (to_raw_symbol(exit_symbol), exit_side.lower()) != key:
            continue
        closed = _dec(amount)
        if closed is None or not closed.is_finite():
            return False
        return closed >= contracts - abs(contracts) * Decimal("0.000001")
    return False


def reconcile_status(snap: EngineSnapshot) -> str | None:
    """持仓对账的结论：没有账户快照 → None；去重后的未记录仓位和 ``anomalies`` 都空 → ``ok``；否则 ``mismatch``。"""
    account = _account(snap)
    if account is None:
        return None
    return "ok" if not untracked_items(snap) and not account.get("anomalies") else "mismatch"


# ====================================================================== 逐笔


def trade_record(row: Mapping[str, Any]) -> TradeRecord | None:
    """引擎 ``trade`` 表的一行 → ``TradeRecord``。``exit_ms`` 是空的行丢弃（返回 None，记一条警告）；
    方向读不懂的行同样丢弃。演练模式下 ``fee`` 是空：按 0，净盈亏取毛盈亏。"""
    exit_ms = _int(row.get("exit_ms"))
    if exit_ms is None:
        log.warning("引擎账本的逐笔 %s 没有平仓时间，这一行不显示", row.get("id"))
        return None
    program, symbol, side_text = row.get("program"), row.get("symbol"), row.get("side")
    try:
        side = _side(side_text)
    except ValueError:
        log.warning("引擎账本的逐笔 %s 的方向不认识（%r），这一行不显示", row.get("id"), side_text)
        return None
    entry_ms = _int(row.get("entry_ms"))
    amount, entry_price = _dec(row.get("amount")), _dec(row.get("entry_price"))
    gross = _dec(row.get("gross_pnl"))
    gross = _ZERO if gross is None else gross
    fee, net = _dec(row.get("fee")), _dec(row.get("net_pnl"))
    return TradeRecord(
        id=_int(row.get("id")) or 0,
        position_id=position_id(program, symbol, side_text, entry_ms),
        symbol=_raw(symbol) or "",
        side=side,
        ownership=_ownership(row.get("origin")),
        model=_str(row.get("model")),
        is_mixed=False,
        open_ms=entry_ms,
        close_ms=exit_ms,
        open_time_estimated=entry_ms is None,
        max_qty=_ZERO if amount is None else amount,
        open_avg=entry_price,
        close_avg=_dec(row.get("exit_price")),
        open_notional=None if amount is None or entry_price is None else amount * entry_price,
        gross_pnl=gross,
        fees=_ZERO if fee is None else fee,
        funding=_field(lambda: _dec(row.get("funding"))) or _ZERO,       # 第二阶段 K-4 第 3 条：空按 0（口径见 trade_extras）
        net_pnl=gross if net is None else net,
        entry_reason=_field(lambda: _str(row.get("entry_reason"))) or "",
        exit_reason=_EXIT_REASONS.get(row.get("exit_reason"), ExitReason.UNKNOWN),
        list_snapshot_id=None,
        list_direction=None,
        list_score=None,
    )


def trade_extras(row: Mapping[str, Any]) -> dict[str, Any]:
    """/trades 每项在现有 25 个键之后多出的键：原有四个，加第二阶段的 22 个（约定 §2.6 ``/trades`` 一行的顺序）。

    数值转字符串（``_text``），时间、轮次、版本、杠杆是整数；旧账本这些都是 null，``fee_known``、``funding_known`` 为 false。
    每个新字段各自兜底：取值出错只让这一项为 null。"""
    estimate = row.get("pnl_is_estimate")
    extras = {"pnl_is_estimate": None if estimate is None else bool(estimate),
              "engine_exit_reason": row.get("exit_reason"), "mode": row.get("mode"), "program": row.get("program")}
    extras.update({
        "entry_reason": _field(lambda: _str(row.get("entry_reason"))),
        "entry_order_id": _field(lambda: _id_text(row.get("entry_order_id"))),
        "entry_fill_price": _field(lambda: _text(row.get("entry_fill_price"))),
        "entry_fee": _field(lambda: _text(row.get("entry_fee"))),
        "exit_fee": _field(lambda: _text(row.get("exit_fee"))),
        "fee_asset": _field(lambda: _str(row.get("fee_asset"))),
        "funding": _field(lambda: _text(row.get("funding"))),
        "fee_known": bool(_field(lambda: row.get("fee") is not None and row.get("entry_fee") is not None
                                 and row.get("exit_fee") is not None and row.get("fee_asset") == "USDT")),
        "funding_known": bool(_field(lambda: row.get("funding") is not None)),
        "cost_note": _field(lambda: _str(row.get("cost_note"))),
        "cost_basis": _field(lambda: "actual" if row.get("pnl_is_estimate") == 0 else "estimate"),
        "est_exit_price": _field(lambda: _text(row.get("est_exit_price"))),
        "est_gross_pnl": _field(lambda: _text(row.get("est_gross_pnl"))),
        "notional_usdt": _field(lambda: _text(row.get("notional_usdt"))),
        "timeframe_short": _field(lambda: _str(row.get("timeframe_short"))),
        "timeframe_long": _field(lambda: _str(row.get("timeframe_long"))),
        "signal_ms": _field(lambda: _int(row.get("signal_ms"))),
        "entry_cycle_id": _field(lambda: _int(row.get("entry_cycle_id"))),
        "exit_cycle_id": _field(lambda: _int(row.get("exit_cycle_id"))),
        "settings_version": _field(lambda: _int(row.get("settings_version"))),
        "entry_leverage": _field(lambda: _int(row.get("entry_leverage"))),
        "entry_margin_mode": _field(lambda: _str(row.get("entry_margin_mode"))),
    })
    return extras


# ====================================================================== 下单记录、止损单、成交


def order_item(row: Mapping[str, Any]) -> dict[str, Any]:
    """引擎 ``order_event`` 表的一行 → 和 ``api.views.order_view`` 同名同序的 16 个键 + 引擎专用 5 个（第二阶段 K-4 第 5 条：
    ``ref_price``、``exchange_order_id``、``reason``、``exchange_status``、``verify_result``；旧账本没有的是 null）。
    ``raw_status`` 打码。

    行有四种形状（开仓、平仓、挂止损、撤止损），撤止损的行没有方向、数量和下单编号；任何一列是空，对应的键就是 null。
    ``state``：``error`` 非空一律 ``REJECTED``（演练模式下失败的单 ``result`` 也是 ``dry``）。"""
    category, result, error = row.get("category"), row.get("result"), row.get("error")
    if error:
        state = "REJECTED"
    elif result == "failed":
        state = "REJECTED"
    elif result in ("ok", "dry"):
        state = _ORDER_DONE_STATES.get(category)
    else:
        state = None
    side = row.get("side")
    ts_ms = _int(row.get("ts_ms"))
    return {
        "client_order_id": _str(row.get("client_order_id")),
        "intent_id": None,
        "purpose": _ORDER_PURPOSES.get(category),
        "symbol": _raw(row.get("symbol")),
        "side": _ORDER_SIDES.get(side.lower()) if isinstance(side, str) else None,
        "position_side": _side_text(row.get("position_side")),
        "kind": _str(category),
        "order_type": _ORDER_TYPES.get(category),
        "qty": _text(row.get("req_amount")),
        "filled_qty": _text(row.get("filled")),
        "avg_price": _text(row.get("avg_price")),
        "trigger_price": _text(row.get("ref_price")) if category == "stop_place" else None,
        "state": state,
        "raw_status": _redact(f"{result}: {error}" if error else result),
        "sent_ms": ts_ms,
        "updated_ms": ts_ms,
        "ref_price": _field(lambda: _text(row.get("ref_price"))),
        "exchange_order_id": _field(lambda: _id_text(row.get("exchange_order_id"))),
        "reason": _field(lambda: _str(row.get("reason"))),
        "exchange_status": _field(lambda: _str(row.get("exchange_status"))),
        "verify_result": _field(lambda: _str(row.get("verify_result"))),
    }


def stop_order_item(row: Mapping[str, Any]) -> dict[str, Any]:
    """有止损单号的持仓 → 和 ``api.views.exchange_algo_view`` 同名同序的 14 个键。调用方只给 ``stop_order_id`` 非空的行。"""
    position_side = _side_text(row.get("side"))
    side = {"LONG": "SELL", "SHORT": "BUY"}.get(position_side or "")
    stop_order_id = row.get("stop_order_id")
    return {
        "client_algo_id": None,
        "algo_id": None if stop_order_id is None else str(stop_order_id),
        "symbol": _raw(row.get("symbol")),
        "side": side,
        "position_side": position_side,
        "algo_type": "STOP_MARKET",
        "trigger_price": _text(row.get("stop_price")),
        "working_type": None,
        "close_position": False,
        "qty": _text(row.get("amount")),
        "raw_status": None,
        "actual_order_id": None,
        "created_ms": None,
        "updated_ms": _int(row.get("updated_ms")),
    }


def fill_item(row: Mapping[str, Any]) -> dict[str, Any]:
    """引擎 ``fill`` 表的一行（成交页签）。演练模式下这张表是空的。"""
    side = row.get("side")
    return {
        "id": _int(row.get("id")),
        "exchange_trade_id": row.get("exchange_trade_id"),
        "exchange_order_id": row.get("exchange_order_id"),
        "symbol": _raw(row.get("symbol")),
        "side": _ORDER_SIDES.get(side.lower()) if isinstance(side, str) else None,
        "position_side": _side_text(row.get("position_side")),
        "qty": _text(row.get("amount")),
        "price": _text(row.get("price")),
        "fee": _text(row.get("fee")),
        "fee_asset": row.get("fee_asset"),
        "realized_pnl": _text(row.get("realized_pnl")),
        "ts_ms": _int(row.get("ts_ms")),
    }


# ====================================================================== K 线上的止损线和 DMR 曲线


def stop_segments(stop_rows: list[dict], trade_rows: list[dict], position_rows: list[dict]) -> list[dict[str, Any]]:
    """止损记录 → K 线上的止损线段 ``[{"position_id", "price", "from_ms", "to_ms"}…]``，按起点排序。

    每条止损记录是一段：从它的时间到同一笔仓下一条记录的时间。「同一笔仓」这样定：逐笔按持仓编号归并（部分平仓会多出
    一条开仓时间相同的逐笔），取其中最晚的平仓时间作为这笔仓的结束时间；记录的时间落在某笔仓的 [开仓, 结束] 里就属于
    那笔，最后一段到它的结束时间为止；否则属于当前持仓，最后一段的 ``to_ms`` 是 null。
    逐笔归并出来的编号如果就是当前持仓的编号（这笔仓做过部分平仓、现在还开着），它没有结束时间：最后一段同样是 null，
    不然止损线会停在部分平仓那一刻。"""
    spans: dict[tuple, dict[int, list[int]]] = {}      # (币种, 方向, 程序) → {持仓编号: [开仓时间, 结束时间]}
    for trade in trade_rows:
        exit_ms = _int(trade.get("exit_ms"))
        if exit_ms is None:
            continue
        key = (trade.get("symbol"), trade.get("side"), trade.get("program"))
        entry_ms = _int(trade.get("entry_ms"))
        owner = position_id(key[2], key[0], key[1], entry_ms)
        span = spans.setdefault(key, {}).setdefault(owner, [entry_ms or 0, exit_ms])
        span[1] = max(span[1], exit_ms)
    open_ids = {(row.get("symbol"), row.get("side"), row.get("program")):
                position_id(row.get("program"), row.get("symbol"), row.get("side"), _int(row.get("entry_ms")))
                for row in position_rows}

    groups: dict[tuple, dict[str, Any]] = {}           # (键, 持仓编号) → {"end": 结束时间或 None, "points": [(时间, 价格)…]}
    usable = [(ts, _int(row.get("id")) or 0, row) for row in stop_rows if (ts := _int(row.get("ts_ms"))) is not None]
    for ts_ms, _row_id, row in sorted(usable, key=lambda found: found[:2]):
        key = (row.get("symbol"), row.get("side"), row.get("program"))
        owner, end, best_start = None, None, None
        for candidate, (start, finish) in spans.get(key, {}).items():
            if start <= ts_ms <= finish and (best_start is None or start > best_start):
                owner, end, best_start = candidate, finish, start
        if owner is None:                              # 不在任何一笔已平的仓里：属于当前持仓
            owner = open_ids.get(key)
            if owner is None:
                owner = position_id(key[2], key[0], key[1], None)
        elif owner == open_ids.get(key):               # 这笔仓只是部分平过，现在还开着：没有结束时间
            end = None
        group = groups.setdefault((key, owner), {"owner": owner, "end": end, "points": []})
        group["points"].append((ts_ms, _text(row.get("stop_price"))))

    out: list[dict[str, Any]] = []
    for group in groups.values():
        points = group["points"]
        for index, (from_ms, price) in enumerate(points):
            if price is None:
                continue
            to_ms = points[index + 1][0] if index + 1 < len(points) else group["end"]
            out.append({"position_id": group["owner"], "price": price, "from_ms": from_ms, "to_ms": to_ms})
    out.sort(key=lambda segment: (segment["from_ms"], segment["position_id"]))
    return out


def ledger_dmr_series(bar_open_ms: Sequence[int], points: Sequence[dict], tf_ms: int) -> list[list]:
    """引擎每轮记下的 DMR 值对到 K 线上：``[[open_ms, 值或 None]…]``，和 ``bar_open_ms`` 等长、一一对应。

    每个点归到触发时刚开盘的那根（``trigger_ms − trigger_ms % tf_ms``）；同一根上有多个点时取轮次号最大的；
    归不到任何一根已返回 K 线上的点丢弃。值就是账本里的数，不做任何换算、平滑、插值、补算。
    特意不叫 ``dmr_series``：``routes_read.py`` 顶部已经有一个同名的导入，缺省模式在用。"""
    best: dict[int, tuple[int, Any]] = {}
    if tf_ms > 0:
        for item in points:
            trigger_ms, value = _int(item.get("trigger_ms")), item.get("value")
            if trigger_ms is None or value is None:
                continue
            cycle_id = _int(item.get("cycle_id")) or 0
            open_ms = trigger_ms - trigger_ms % tf_ms
            if open_ms not in best or cycle_id >= best[open_ms][0]:
                best[open_ms] = (cycle_id, value)
    return [[open_ms, best[open_ms][1] if open_ms in best else None] for open_ms in bar_open_ms]


# ====================================================================== 一键全平的逐仓明细


def close_all_rows(ack: dict | None, included: Sequence[PositionRecord]) -> list[dict[str, Any]]:
    """一键全平回执的逐仓明细 → 内核的写法：``{"position_id", "symbol", "side", "result", "detail", "order_id",
    "remaining_amount"}``。

    没有回执：``included`` 里的每个持仓各一行 ``unknown``。有回执：回执行的（币种, 方向）和 ``included`` 里某个持仓对得上
    就用那个持仓的编号；对不上、或方向是空，``position_id`` 是 None（不现算编号：没有开仓时间算出来的数和任何一个
    真实编号都不相等），这一行靠 ``symbol``、``side`` 辨认。"""
    if ack is None:
        return [{"position_id": rec.id, "symbol": rec.symbol, "side": rec.side.value, "result": "unknown",
                 "detail": _NO_ACK, "order_id": None, "remaining_amount": None} for rec in included]
    listed = ack.get("per_position") if isinstance(ack, dict) else None
    if not isinstance(listed, list):
        return []
    ids = {(rec.symbol, rec.side.value): rec.id for rec in included}
    rows: list[dict[str, Any]] = []
    for item in listed:
        if not isinstance(item, dict):
            continue
        symbol, side = _raw(item.get("symbol")), _side_text(item.get("side"))
        result, reason = item.get("result"), item.get("reason")
        rows.append({
            "position_id": ids.get((symbol, side)) if symbol is not None and side is not None else None,
            "symbol": symbol,
            "side": side,
            "result": _ACK_RESULTS.get(result, result if isinstance(result, str) else "unknown"),
            "detail": "" if reason is None else str(reason),
            "order_id": item.get("order_id"),
            "remaining_amount": item.get("remaining_amount"),
        })
    return rows


# ====================================================================== 名单：状态条、名单页、任务页


def _score_text(score: Any) -> str | None:
    """分数 → 字符串：整数分数不带小数（``90.0`` → ``"90"``，和缺省模式相同），其余照 ``_text``（P4 约定 §4.8）。"""
    number = _dec(score)
    if number is not None and number.is_finite() and number == number.to_integral_value():
        return format(number.to_integral_value(), "f")
    return _text(score)


def list_fields(content: dict, view: Any) -> dict[str, Any]:
    """/state 的 ``list`` 一组（五个键）。``content``、``view`` 是名单判定唯一出口的结果，和写给引擎的名单文件是同一个结论。
    ``valid`` 为真而 ``reason`` 非空表示「名单还有效，但最近一次没拉到」。"""
    return {"known": view is not None, "valid": bool(content.get("valid")), "reason": content.get("reason") or "",
            "member_count": len(content.get("members") or ()), "valid_until_ms": content.get("valid_until_ms")}


def _avoid_reason(row: Mapping[str, Any] | None, finished_cycle_id: int | None) -> Any:
    """只用最近完成的那一轮里这个币的那一行：被开仓许可拒绝 → 原因码；交易所拒绝了开仓单 → ``open_failed``（第二阶段
    K-4 第 7 条）；这一轮出错或被跳过 → 错误说明（打码）；否则 None。"""
    if row is None or finished_cycle_id is None or _int(row.get("cycle_id")) != finished_cycle_id:
        return None
    if row.get("permit") == "denied":
        return row.get("permit_reason")
    if row.get("action") == "open_failed":
        return "open_failed"
    if row.get("action") in ("error", "skipped"):
        return _redact(row.get("error"))
    return None


def _hold_reason(holds: Any, engine_symbol: Any) -> str | None:
    """暂停表（``engine_state.open_holds`` 解析后的字典）里这个币第一项的原因；没有、形状不对给 None。"""
    if not isinstance(holds, Mapping) or not isinstance(engine_symbol, str):
        return None
    entry = holds.get(engine_symbol)
    items = entry.get("items") if isinstance(entry, Mapping) else None
    first = items[0] if isinstance(items, list) and items else None
    reason = first.get("reason") if isinstance(first, Mapping) else None
    return reason if isinstance(reason, str) else None


def _account_symbol(account_config: Any, engine_symbol: Any, key: str) -> Any:
    """``account_config["symbols"][引擎写法][key]``；取不到给 None。"""
    if not isinstance(account_config, Mapping) or not isinstance(engine_symbol, str):
        return None
    symbols = account_config.get("symbols")
    item = symbols.get(engine_symbol) if isinstance(symbols, Mapping) else None
    return item.get(key) if isinstance(item, Mapping) else None


def _engine_name(raw_symbol: Any) -> str | None:
    """名单写法 ``LTCUSDT`` → 引擎写法 ``LTC/USDT``（``bridge.to_engine_symbol``）；换不了给 None。"""
    return to_engine_symbol(raw_symbol) if isinstance(raw_symbol, str) else None


def watchlist_view(content: dict, view: Any, *, position_rows: list[dict], latest_rows: list[dict],
                   finished_cycle_id: int | None, notional_of: Callable[[str], str | None] | None = None,
                   account_config: Any = None, holds: Any = None, rules_refreshed_ms: Any = None,
                   per_symbol_effective: Any = None) -> dict[str, Any]:
    """/watchlist 的内容（九个顶层键、成员十一个键）。成员按（首次入选时间, 分数高的在前, 币种）排序，就是 ``content``
    里的顺序。``held``：这个币在引擎的持仓表里有行；``avoid_reason``：只取最近完成那一轮的拦截原因（原因码）。

    第二阶段 K-4 第 8 条：成员多五个键 ``notional_usdt``（``notional_of`` 给的本币生效金额）、``exchange_leverage``、
    ``margin_mode``（取自 ``account_config["symbols"]``）、``open_hold``（暂停表里该币第一项的原因）、``avoid_detail``
    （``avoid_reason`` 是 ``open_failed`` 时那一行打过码的错误）；顶层多 ``rules_refreshed_ms``、``per_symbol_effective``。
    新参数都有缺省值：不传时多出的键为 null。每个新字段各自兜底。"""
    held = {_raw(row.get("symbol")) for row in position_rows}
    latest = {_raw(row.get("symbol")): row for row in latest_rows}
    members = []
    for member in content.get("members") or ():
        symbol = member.get("symbol")
        row = latest.get(symbol)
        avoid = _avoid_reason(row, finished_cycle_id)
        engine_symbol = _field(lambda: _engine_name(symbol))
        members.append({
            "symbol": symbol, "direction": member.get("direction"), "score": _score_text(member.get("score")),
            "first_selected_ms": member.get("first_selected_ms"), "held": symbol in held, "avoid_reason": avoid,
            "notional_usdt": _field(lambda: notional_of(symbol) if notional_of is not None else None),
            "exchange_leverage": _field(lambda: _int(_account_symbol(account_config, engine_symbol, "leverage"))),
            "margin_mode": _field(lambda: _str(_account_symbol(account_config, engine_symbol, "margin_mode"))),
            "open_hold": _field(lambda: _hold_reason(holds, engine_symbol)),
            "avoid_detail": _field(lambda: _redact(_str(row.get("error"))) if avoid == "open_failed" and row else None),
        })
    rejected = [{"code": code, "reason": why} for code, why in (getattr(view, "rejected", None) or ())]
    rejected += [{"code": code, "reason": why} for code, why in content.get("_malformed") or ()]
    return {"valid": bool(content.get("valid")), "reason": content.get("reason") or "",
            "fetched_ms": getattr(view, "fetched_ms", None), "valid_until_ms": content.get("valid_until_ms"),
            "business_date": content.get("business_date"), "members": members, "rejected": rejected,
            "rules_refreshed_ms": _field(lambda: _int(rules_refreshed_ms)),
            "per_symbol_effective": _field(lambda: None if per_symbol_effective is None else bool(per_symbol_effective))}


def _cycle_view(cycle: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """``cycle`` 表最新一行 → /state.engine.last_cycle（14 个键；``duration_ms`` 是算出来的，一轮进行中时是 null）。"""
    if cycle is None:
        return None
    started_ms, finished_ms = _int(cycle.get("started_ms")), _int(cycle.get("finished_ms"))
    view = {key: cycle.get(key) for key in _CYCLE_KEYS}
    view["duration_ms"] = None if started_ms is None or finished_ms is None else finished_ms - started_ms
    return view


def _symbol_cycle_view(row: Mapping[str, Any]) -> dict[str, Any]:
    view = {key: row.get(key) for key in _SYMBOL_CYCLE_KEYS}
    view["error"] = _redact(view["error"])          # 第二阶段 K-4 第 1 条
    return view


def _position_brief(row: Mapping[str, Any]) -> dict[str, Any]:
    """任务页列表里一个币的持仓（12 个键）。数量、均价是空时按 0，和 /positions 一致。"""
    amount, entry_price = _text(row.get("amount")), _text(row.get("entry_price"))
    return {
        "position_id": position_id(row.get("program"), row.get("symbol"), row.get("side"), _int(row.get("entry_ms"))),
        "side": _side_text(row.get("side")),
        "qty": "0" if amount is None else amount,
        "avg_price": "0" if entry_price is None else entry_price,
        "stop_price": _text(row.get("stop_price")),
        "stop_on_exchange": row.get("stop_order_id") is not None,
        "stop_cycle": _int(row.get("kline_cycle_count")),
        "ownership": _ownership(row.get("origin")).value,
        "timeframe_short": row.get("timeframe_short"),
        "timeframe_long": row.get("timeframe_long"),
        "version": _int(row.get("version")) or 0,
        "updated_ms": _int(row.get("updated_ms")),
    }


def symbols_view(content: dict, *, position_rows: list[dict], latest_rows: list[dict],
                 cycle: dict | None, notional_of: Callable[[str], str | None] | None = None,
                 holds: Any = None) -> dict[str, Any]:
    """/engine/symbols：当前名单成员、引擎持仓的币、最近几轮里处理过的币，三个集合的并集。

    顺序：名单里的在前（``content`` 里的顺序），其余按币种。不在名单、没有持仓、最近几轮也没处理过的币不出现，
    所以这个列表不会只增不减。一个币两个方向都有持仓时 ``position`` 取排在前面的那一行。
    第二阶段 K-4 第 9 条：每项多 ``notional_usdt``、``open_hold``（参数不传时为 null）。"""
    positions: dict[str, Mapping[str, Any]] = {}
    for row in position_rows:
        symbol = _raw(row.get("symbol"))
        if symbol is not None:
            positions.setdefault(symbol, row)
    latest = {symbol: row for row in latest_rows if (symbol := _raw(row.get("symbol"))) is not None}
    members = {member.get("symbol"): member for member in content.get("members") or ()}
    names = list(members) + sorted((set(positions) | set(latest)) - set(members))
    items = []
    for name in names:
        member, position, last = members.get(name), positions.get(name), latest.get(name)
        items.append({
            "symbol": name,
            "in_list": member is not None,
            "first_selected_ms": None if member is None else member.get("first_selected_ms"),
            "direction": None if member is None else member.get("direction"),
            "score": None if member is None else _score_text(member.get("score")),
            "held": position is not None,
            "position": None if position is None else _position_brief(position),
            "last": None if last is None else _symbol_cycle_view(last),
            "notional_usdt": _field(lambda: notional_of(name) if notional_of is not None else None),
            "open_hold": _field(lambda: _hold_reason(holds, _engine_name(name))),
        })
    return {"items": items, "cycle": _cycle_view(cycle)}


def symbol_detail_view(raw_symbol: str, history: dict[str, list[dict]]) -> dict[str, Any]:
    """/engine/symbols/{symbol}：一个币最近的轮次记录、下单记录、拦截事件（都是新的在前）。"""
    return {
        "symbol": raw_symbol,
        "cycles": [{"id": row.get("id"), **_symbol_cycle_view(row)} for row in history.get("cycles") or ()],
        "orders": [order_item(row) for row in history.get("orders") or ()],
        "gate_events": [{**{key: row.get(key) for key in _GATE_EVENT_KEYS}, "symbol": _raw(row.get("symbol")),
                         "detail": _redact(row.get("detail"))}
                        for row in history.get("gate_events") or ()],
    }


# ====================================================================== 第二阶段：/state.engine 的新键（约定 §2.6、K-4 第 10 条）
#
# 每个新键各用一个辅助函数算，由 ``_guarded`` 调用：出错这个键给 null 并记一行日志（每个键每 10 分钟最多一行），绝不影响
# /state 原有的键。辅助函数对 JSON 的形状一律先判类型再取值：列表项不是对象、时间不是整数、金额不是数字，这一项跳过；
# 整个值不是期望的类型，这个键给 null。


def _guarded(name: str, compute: Callable[..., Any], now_ms: int, *args: Any) -> Any:
    try:
        return compute(*args)
    except Exception:
        last = _ev_logged.get(name)
        if last is None or not 0 <= now_ms - last < _EV_LOG_EVERY_MS:
            _ev_logged[name] = now_ms
            log.exception("/state：引擎新键 %s 算不出来，这一次给 null", name)
        return None


def _trusted(snap: EngineSnapshot) -> bool:
    """能力标记采信：账本读得到，并且 ``capabilities`` 是本进程写的（不要求 ``ledger_ext == "2"``，§10 R-4）。"""
    return bool(snap.available) and _written_by_current(snap, "capabilities")


def _state_json(snap: EngineSnapshot, key: str) -> Any:
    """engine_state 里一个 JSON 文本键 → 解析后的值；没有、解析不了给 None。"""
    text = snap.state.get(key) if snap.available else None
    if not isinstance(text, str):
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _current_json(snap: EngineSnapshot, key: str) -> Any:
    """能力标记采信、并且这个键本身是本进程写的，才解析（引擎重启后第一轮结束前，上一进程的值不采信）。"""
    if not _trusted(snap) or not _written_by_current(snap, key):
        return None
    return _state_json(snap, key)


def _ev_capabilities(snap: EngineSnapshot) -> list[str] | None:
    if not _trusted(snap):
        return None
    value = _state_json(snap, "capabilities")
    if not isinstance(value, list):
        return None
    return [item for item in value if isinstance(item, str)]


def _ev_ledger_ext(snap: EngineSnapshot) -> bool | None:
    """账本 ``ledger_ext == "2"`` 并且是本进程写的（回退到旧引擎、或本次迁移失败时为 false）；读不到账本时 null。"""
    if not snap.available:
        return None
    return snap.state.get("ledger_ext") == "2" and _written_by_current(snap, "ledger_ext")


def _ev_ledger_ext_error(snap: EngineSnapshot) -> str | None:
    """扩展迁移的错误文字（引擎已打码，这里再过一次）：只在本进程所写时给值，上一进程留下的不显示。"""
    if not snap.available:
        return None
    value = snap.state.get("ledger_ext_error")
    if not isinstance(value, str) or not _written_by_current(snap, "ledger_ext_error"):
        return None
    return _redact(value)


def _ev_open_holds(snap: EngineSnapshot) -> list[dict] | None:
    """暂停表（能力标记采信即可：引擎启动时就整份重写）→ 按 ``since_ms`` 升序的列表；形状不对的币跳过。"""
    if not _trusted(snap):
        return None
    value = _state_json(snap, "open_holds")
    if not isinstance(value, dict):
        return None
    out: list[dict] = []
    for symbol, entry in value.items():
        if not isinstance(symbol, str) or not isinstance(entry, dict):
            continue
        items = entry.get("items")
        since = entry.get("since_ms")
        if not isinstance(items, list) or not items or not _is_whole(since):
            continue
        good = [item for item in items if isinstance(item, dict)]
        if not good:
            continue
        first = good[0]
        reasons = [item.get("reason") for item in good if isinstance(item.get("reason"), str)]
        cid = first.get("cid")
        out.append({"symbol": _raw(symbol), "reason": first.get("reason") if isinstance(first.get("reason"), str)
                    else None, "reasons": reasons, "since_ms": since,
                    "detail": _redact(first.get("detail")) if isinstance(first.get("detail"), str) else None,
                    "cid": cid if isinstance(cid, str) else None})
    out.sort(key=lambda item: (item["since_ms"] or 0, item["symbol"] or ""))
    return out


def _is_whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _ev_stop_missing(snap: EngineSnapshot) -> list[dict] | None:
    value = _current_json(snap, "stop_missing")
    if not isinstance(value, list):
        return None
    out: list[dict] = []
    for item in value:
        if not isinstance(item, dict) or not isinstance(item.get("symbol"), str) or not _is_whole(item.get("since_ms")):
            continue
        side = _side_text(item.get("side"))
        if side is None:
            continue
        mapping = item.get("mapping")
        out.append({"symbol": _raw(item.get("symbol")), "side": side,
                    "stop_order_id": _id_text(item.get("stop_order_id")),
                    "stop_price": _text(_num(item.get("stop_price"))),
                    "exchange_contracts": _text(_num(item.get("exchange_contracts"))),
                    "since_ms": item.get("since_ms"),
                    "mapping": mapping if mapping in ("verified", "unverified") else None})
    out.sort(key=lambda entry: (entry["since_ms"] or 0, entry["symbol"] or "", entry["side"]))
    return out


def _list_or_empty(value: Any) -> list:
    """键不存在给空表；存在而不是列表就是形状错误（抛出，整个键给 null）。"""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("应是列表")
    return value


def _ev_exchange_orders(snap: EngineSnapshot) -> dict | None:
    value = _current_json(snap, "exchange_orders")
    if not isinstance(value, dict):
        return None
    foreign = []
    for item in _list_or_empty(value.get("foreign")):
        if not isinstance(item, dict) or not isinstance(item.get("symbol"), str):
            continue
        reduce_only, close_position = item.get("reduce_only"), item.get("close_position")
        foreign.append({"symbol": _raw(item.get("symbol")), "kind": _str(item.get("kind")),
                        "id": _id_text(item.get("id")), "side": _str(item.get("side")),
                        "position_side": _str(item.get("position_side")), "type": _str(item.get("type")),
                        "reduce_only": reduce_only if isinstance(reduce_only, bool) else None,
                        "close_position": close_position if isinstance(close_position, bool) else None,
                        "qty": _text(_num(item.get("qty"))), "trigger_price": _text(_num(item.get("trigger_price"))),
                        "client_id": _str(item.get("client_id")),
                        "since_ms": item.get("since_ms") if _is_whole(item.get("since_ms")) else None})
    stale = []
    for item in _list_or_empty(value.get("stale_stops")):
        if not isinstance(item, dict) or not isinstance(item.get("symbol"), str):
            continue
        stale.append({"symbol": _raw(item.get("symbol")), "side": _side_text(item.get("side")),
                      "id": _id_text(item.get("id")),
                      "since_ms": item.get("since_ms") if _is_whole(item.get("since_ms")) else None})
    inflight = _list_or_empty(value.get("inflight"))
    verified = _state_json(snap, "algo_id_verified")
    read_ok = value.get("read_ok")
    mapping = value.get("mapping")
    return {
        "checked_ms": _int(value.get("checked_ms")) if _is_whole(value.get("checked_ms")) else None,
        "ok_ms": value.get("ok_ms") if _is_whole(value.get("ok_ms")) else None,
        "read_ok": read_ok if isinstance(read_ok, bool) else None,
        "algo_count": value.get("algo_count") if _is_whole(value.get("algo_count")) else None,
        "open_count": value.get("open_count") if _is_whole(value.get("open_count")) else None,
        "mapping": mapping if mapping in ("verified", "unverified") else None,
        "algo_id_verified_ms": (verified.get("ms") if isinstance(verified, dict) and _is_whole(verified.get("ms"))
                                else None),
        "foreign": foreign,
        "inflight_count": sum(1 for item in inflight if isinstance(item, dict)),
        "stale_stops": stale,
    }


def _ev_account_config(snap: EngineSnapshot) -> dict | None:
    value = _current_json(snap, "account_config")
    if not isinstance(value, dict):
        return None
    symbols = value.get("symbols")
    if symbols is not None and not isinstance(symbols, dict):
        raise ValueError("account_config.symbols 应是对象")
    expected = value.get("expected") if isinstance(value.get("expected"), dict) else {}
    leverage_max, margin_mode, multi = (expected.get("leverage_max"), expected.get("margin_mode"),
                                        expected.get("multi_assets"))
    status, multi_assets = value.get("status"), value.get("multi_assets")
    return {"status": status if isinstance(status, str) else None,
            "checked_ms": value.get("checked_ms") if _is_whole(value.get("checked_ms")) else None,
            "multi_assets": multi_assets if isinstance(multi_assets, bool) else None,
            "expected": {"leverage_max": leverage_max if _is_whole(leverage_max) else None,
                         "margin_mode": margin_mode if isinstance(margin_mode, str) else None,
                         "multi_assets": multi if isinstance(multi, bool) else None}}


def _ev_anomalies(snap: EngineSnapshot) -> list[dict]:
    account = _account(snap)
    listed = account.get("anomalies") if account is not None else None
    if not isinstance(listed, list):
        return []
    return [{"symbol": _raw(item.get("symbol")), "kind": item.get("kind")}
            for item in listed if isinstance(item, dict)]


def _ev_backfill_pending(snap: EngineSnapshot) -> dict | None:
    """``backfill_pending``（``{币: 回补起点}``）：演练或键不存在为 null。"""
    if not snap.available or snap.state.get("mode") == "dry":
        return None
    value = _state_json(snap, "backfill_pending")
    if not isinstance(value, dict):
        return None
    starts = [since for since in value.values() if _is_whole(since)]
    return {"symbols": len(value), "oldest_ms": min(starts) if starts else None}


_EXPOSURE_EMPTY = {"long_notional": None, "short_notional": None, "net_notional": None, "margin_used_est": None,
                   "margin_note": None}


def _ev_exposure(snap: EngineSnapshot) -> dict:
    """多空名义：优先用最新账户快照的 ``positions_ext``（全账户每笔持仓），没有就用 ``position`` 表的数量 × 标记价。
    ``margin_used_est`` = 权益 − 可用（真实）；演练为 null 且 ``margin_note="dry_not_simulated"``。"""
    if not snap.available:
        return dict(_EXPOSURE_EMPTY)
    account = _account(snap)
    long_total, short_total = _ZERO, _ZERO
    listed = account.get("positions_ext") if account is not None else None
    if isinstance(listed, list) and listed:
        for item in listed:
            if not isinstance(item, dict):
                continue
            side = _side_text(item.get("side"))
            notional = _num(item.get("notional"))
            if notional is None:
                contracts, mark = _num(item.get("contracts")), _num(item.get("mark_price"))
                if item.get("notional") is not None or contracts is None or mark is None:
                    continue                                      # 金额不是数字：这一项跳过
                notional = contracts * mark
            if side == "LONG":
                long_total += abs(notional)
            elif side == "SHORT":
                short_total += abs(notional)
    else:
        for row in snap.positions:
            amount, mark = _dec(row.get("amount")), _dec(row.get("mark_price"))
            side = _side_text(row.get("side"))
            if amount is None or mark is None or not amount.is_finite() or not mark.is_finite():
                continue
            if side == "LONG":
                long_total += abs(amount * mark)
            elif side == "SHORT":
                short_total += abs(amount * mark)
    margin, note = None, "unknown"
    if snap.state.get("mode") == "dry":
        note = "dry_not_simulated"
    elif account is not None:
        equity, available = _dec(account.get("equity")), _dec(account.get("available"))
        if equity is not None and available is not None and equity.is_finite() and available.is_finite():
            margin, note = equity - available, ""
    return {"long_notional": _text(long_total), "short_notional": _text(short_total),
            "net_notional": _text(long_total - short_total), "margin_used_est": _text(margin), "margin_note": note}


def _ev_loss_limits(snap: EngineSnapshot) -> dict:
    return {"enabled": False, "note": _LOSS_LIMITS_NOTE}


def _unprotected(positions: Sequence[Mapping[str, Any]], stop_missing: list[dict] | None) -> int:
    """没有止损单号的持仓数 + ``stop_missing`` 里（币、方向）在持仓表里、而持仓行记着止损单号的条数（去重；
    ``mapping == "unverified"`` 的照样计入）。``stop_missing`` 为空时就是原算法的值。"""
    count = sum(1 for row in positions if row.get("stop_order_id") is None)
    if not stop_missing:
        return count
    recorded = {(_raw(row.get("symbol")), _side_text(row.get("side"))) for row in positions
                if row.get("stop_order_id") is not None}
    missing = {(item.get("symbol"), item.get("side")) for item in stop_missing}
    return count + len(missing & recorded)


def _orders_reconcile(exchange_orders: dict | None, stop_missing: list[dict] | None) -> dict | None:
    """``exchange_orders`` 采信时的 ``reconcile.orders``；不采信给 None（调用方回到原样）。"""
    if exchange_orders is None:
        return None
    mismatch = bool(exchange_orders.get("foreign")) or bool(stop_missing)
    return {"known": True, "last_ms": exchange_orders.get("ok_ms"), "status": "mismatch" if mismatch else "ok",
            "reason": ""}


# ====================================================================== /state 里由引擎数据决定的那些键


def engine_state_fields(snap: EngineSnapshot, *, now_ms: int, writer_status: dict,
                        effective: Mapping[str, Any] | None, active_model: Model, kernel_boot_id: str,
                        bridge_dir: str, max_symbols: int, leverage_cap: float) -> dict[str, Any]:
    """/state 里由引擎数据决定的九个键：``account``、``counts``、``stream``、``reconcile``、``position_mode``、
    ``restrictions``、``risk``、``limits``、``engine``。金额和比例是字符串，时间是毫秒整数，取不到是 null。

    账本读得到而心跳过期（``lost``）时仍给出账本里的数，那是「最后一次记录」，``account``、``limits``、``risk`` 的 ``stale``
    都是真；账本读不到（``missing``）时各组是空值。``counts.external``、``reconcile.positions.status`` 用去重后的未记录仓位。
    ``risk`` 里日亏损、回撤、日交易笔数这几项检查在引擎里不存在，四个「是否触发」填空，不填 False。
    ``effective`` 是写入器最近一次落盘的那组值，也就是引擎实际拿到的设置。

    第二阶段（约定 §2.6、K-4 第 10 条）：``engine`` 组末尾多 11 个键（``capabilities`` … ``loss_limits``），每个各自兜底；
    ``counts.unprotected``、``reconcile.orders`` 按第二阶段口径改写，出错回到原算法的值。``risk.limits_missing`` 仍是 ``[]``。"""
    link, reason = link_of(snap, now_ms)
    state = snap.state if snap.available else {}
    positions = snap.positions if snap.available else ()
    account = _account(snap)
    heartbeat = _heartbeat_ms(snap)
    selfcheck = _selfcheck(snap)
    stale = link != "ok"

    if account is not None:
        account_view = {"known": True, "equity": _text(account.get("equity")),
                        "available": _text(account.get("available")), "wallet": None,
                        "at_ms": _int(account.get("ts_ms")), "stale": stale}
        reconcile_positions = {"known": True, "last_ms": _int(account.get("ts_ms")),
                               "status": reconcile_status(snap)}
    else:
        account_view = {"known": False, "equity": None, "available": None, "wallet": None, "at_ms": None,
                        "stale": True, "reason": "引擎还没有写过账户快照"}
        reconcile_positions = {"known": False, "last_ms": None, "status": None, "reason": "引擎还没有跑过一轮"}

    # 第二阶段（K-4 第 10 条）：新键各自兜底，先算出来给下面的 counts、reconcile 用
    ev_stop_missing = _guarded("stop_missing", _ev_stop_missing, now_ms, snap)
    ev_exchange_orders = _guarded("exchange_orders", _ev_exchange_orders, now_ms, snap)

    counts = dict(_COUNT_ZERO)
    counts["managed"] = len(positions)
    counts["unprotected"] = sum(1 for row in positions if row.get("stop_order_id") is None)
    try:
        counts["unprotected"] = _unprotected(positions, ev_stop_missing)
    except Exception:
        log.exception("/state：counts.unprotected 按第二阶段口径算不出来，回到原算法的值")
    counts["external"] = len(untracked_items(snap))

    if link == "ok":
        stream = {"known": True, "state": "connected", "last_frame_ms": heartbeat, "reason": ""}
    elif link == "lost":
        stream = {"known": True, "state": "interrupted", "last_frame_ms": heartbeat, "reason": reason or ""}
    else:
        stream = {"known": True, "state": "stopped", "last_frame_ms": None, "reason": reason or ""}

    hedge = (selfcheck or {}).get("hedge_mode")
    if hedge is not None and _written_by_current(snap, "selfcheck"):
        position_mode = {"known": True, "dual_side": hedge["ok"]}
    elif hedge is not None:  # 自检是上一个引擎进程写的（P4 §4.12）：不显示它的结论
        position_mode = {"known": False, "dual_side": None, "reason": "引擎刚启动，自检还没做完"}
    else:
        position_mode = {"known": False, "dual_side": None, "reason": "引擎还没有写过自检结果"}

    leverage_blocked = _flag(state.get("leverage_blocked"))
    risk: dict[str, Any] = dict.fromkeys(_RISK_KEYS)
    risk.update({
        "loaded": snap.available,
        "day": _str(state.get("business_date")),
        "model_day": _str(state.get("business_date")),
        "equity": None if account is None else _text(account.get("equity")),
        "equity_at_ms": None if account is None else _int(account.get("ts_ms")),
        "stale": stale or account is None,
        "strategy_opens_today": _int(state.get("opens_today")),
        "reasons": ["总杠杆闸正在拦截新开仓"] if leverage_blocked else [],
        "limits_missing": [],
    })

    slots_max = _int(state.get("slots_max"))
    limits = {"used": len({_raw(row.get("symbol")) for row in positions}), "reserved": 0,
              "cap": max_symbols if slots_max is None else slots_max, "stale": stale,
              "leverage": _text(state.get("leverage")), "leverage_cap": leverage_cap}

    pointer = snap.pointer if snap.available else None
    engine_model = _str(state.get("model"))
    status = writer_status or {}
    engine = {
        "link": link,
        "reason": reason,
        "mode": state.get("mode") if state.get("mode") in ("dry", "live") else None,
        "program": _str(state.get("program")),
        "model": engine_model,
        "model_agrees": None if engine_model is None else engine_model == active_model.value,
        "boot_id": None if pointer is None else pointer.boot_id,
        "pid": None if pointer is None else pointer.pid,
        "started_ms": None if pointer is None else pointer.started_ms,
        "heartbeat_ms": heartbeat,
        "heartbeat_age_ms": None if heartbeat is None else now_ms - heartbeat,
        "gate_armed": _flag(state.get("gate_armed")) if _written_by_current(snap, "gate_armed") else None,
        "selfcheck": {
            "ok": None if selfcheck is None or not _written_by_current(snap, "selfcheck")
            else all(item["ok"] for item in selfcheck.values()),
            "failed": [name for name, item in (selfcheck or {}).items() if not item["ok"]],
            "items": selfcheck or {},
            "updated_ms": snap.state_updated_ms.get("selfcheck") if snap.available else None,
        },
        "last_cycle": _cycle_view(snap.cycle if snap.available else None),
        "leverage_blocked": leverage_blocked,
        "gross_notional": _text(state.get("gross_notional")),
        "capital_basis": _text(state.get("capital_basis")),
        "opens_today": _int(state.get("opens_today")),
        "denials_today": _int(state.get("denials_today")),
        "business_date": _str(state.get("business_date")),
        "rate_limited_until_ms": _int(state.get("rate_limited_until_ms")),
        "settings_version_seen": _int(state.get("settings_version")),
        "ledger_errors": _int(state.get("ledger_errors")),
        "bridge": {
            "dir": bridge_dir,
            "kernel_boot_id": kernel_boot_id,
            "settings_written_ms": status.get("settings_written_ms"),
            "settings_version": status.get("settings_version"),
            "settings_written": bool(status.get("settings_written")),
            "settings_ok": bool(status.get("settings_ok")),
            "settings_problem": status.get("settings_problem"),
            "watchlist_written_ms": status.get("watchlist_written_ms"),
            "watchlist_written": bool(status.get("watchlist_written")),
            "watchlist_valid": status.get("watchlist_valid"),
            "watchlist_reason": status.get("watchlist_reason"),
            "watchlist_members": status.get("watchlist_members"),
            "effective": None if effective is None else dict(effective),
        },
    }
    engine.update({                     # 第二阶段 §2.6：engine 组末尾追加的键（顺序同约定的表）
        "capabilities": _guarded("capabilities", _ev_capabilities, now_ms, snap),
        "ledger_ext": _guarded("ledger_ext", _ev_ledger_ext, now_ms, snap),
        "ledger_ext_error": _guarded("ledger_ext_error", _ev_ledger_ext_error, now_ms, snap),
        "open_holds": _guarded("open_holds", _ev_open_holds, now_ms, snap),
        "stop_missing": ev_stop_missing,
        "exchange_orders": ev_exchange_orders,
        "account_config": _guarded("account_config", _ev_account_config, now_ms, snap),
        "anomalies": _guarded("anomalies", _ev_anomalies, now_ms, snap),
        "backfill_pending": _guarded("backfill_pending", _ev_backfill_pending, now_ms, snap),
        "exposure": _guarded("exposure", _ev_exposure, now_ms, snap),
        "loss_limits": _guarded("loss_limits", _ev_loss_limits, now_ms, snap),
    })
    orders_reconcile = {"known": False, "last_ms": None, "status": None, "reason": "引擎模式不做挂单对账"}
    try:
        orders_reconcile = _orders_reconcile(ev_exchange_orders, ev_stop_missing) or orders_reconcile
    except Exception:
        log.exception("/state：reconcile.orders 按第二阶段口径算不出来，回到原样")
    return {
        "account": account_view,
        "counts": counts,
        "stream": stream,
        "reconcile": {"positions": reconcile_positions, "orders": orders_reconcile},
        "position_mode": position_mode,
        "restrictions": {"known": False, "restricted": None, "reason": "引擎模式不读取交易所限制"},
        "risk": risk,
        "limits": limits,
        "engine": engine,
    }


def engine_allowed_overrides() -> dict[str, dict[str, Any]]:
    """/state.allowed 里引擎模式恒为不允许的六个键：五个逐仓接管类操作和一键全平的中止。每次返回新的字典。"""
    def refused(reason: str) -> dict[str, Any]:
        return {"allowed": False, "reason": reason, "needs_live_read": False, "note": ""}

    overrides = {key: refused(_TAKEOVER_REFUSAL)
                 for key in ("takeover", "ignore", "restore", "cancel_takeover", "hand_stop_to_system")}
    overrides["abort"] = refused(_ABORT_REFUSAL)
    return overrides


_ROLE_REFUSAL = "需要项目总开发师账号"
_DEVELOPER_ONLY_KEYS = ("start", "switch", "switch_confirm", "switch_cancel")


def engine_role_overrides(role: object) -> dict[str, dict[str, Any]]:
    """/state.allowed 里按角色覆盖的键：生效角色是投资人时，启动和切换的预览、确认、取消四项不允许；
    项目总开发师不覆盖（空字典）。``role`` 给账号表里的原值或生效角色都行：只有恰好是 ``developer`` 才不覆盖。
    这只是给页面置灰用的提示，强制在操作入口（``ops.common.require_role``）。每次返回新的字典。"""
    if effective_role(role) == ROLE_DEVELOPER:
        return {}
    return {key: {"allowed": False, "reason": _ROLE_REFUSAL, "needs_live_read": False, "note": ""}
            for key in _DEVELOPER_ONLY_KEYS}


__all__.append("engine_role_overrides")  # 新增的出口；上面的清单不动

_LINK_REFUSAL = "引擎失联，不能启动或切换模型"
_LINK_KEYS = ("start", "switch", "switch_confirm")


def engine_link_overrides(link: object) -> dict[str, dict[str, Any]]:
    """/state.allowed 里按引擎链路覆盖的键（P4 §13.0 N13 (2)）：链路不是 ``ok``（``lost``、``missing``）时启动、切换的
    预览和确认三项不允许；``ok`` 时不覆盖（空字典）。取消预览不在内。这只是给页面置灰用的提示（启动在操作入口另有自检）。
    每次返回新的字典。"""
    if link == "ok":
        return {}
    return {key: {"allowed": False, "reason": _LINK_REFUSAL, "needs_live_read": False, "note": ""}
            for key in _LINK_KEYS}


__all__.append("engine_link_overrides")  # 修补轮三新增的出口；上面的清单不动
__all__ += ["engine_trusted", "engine_current_json", "hold_reasons"]  # 第二阶段 K-5 用的出口；上面的清单不动


def engine_trusted(snap: EngineSnapshot) -> bool:
    """第二阶段：能力标记是否采信（接口层给名单页传参用）。"""
    try:
        return _trusted(snap)
    except Exception:
        return False


def engine_current_json(snap: EngineSnapshot, key: str, *, current: bool = True) -> Any:
    """第二阶段：engine_state 里一个 JSON 键（``current`` 为真时要求本键也是本进程写的；否则只要能力标记采信）。
    不采信、解析不了都给 None；不抛异常。"""
    try:
        if current:
            return _current_json(snap, key)
        return _state_json(snap, key) if _trusted(snap) else None
    except Exception:
        return None


def hold_reasons(holds: Any) -> dict[str, str]:
    """暂停表（解析后的字典）→ ``{名单写法: 第一项的原因}``；形状不对的项跳过。"""
    out: dict[str, str] = {}
    if isinstance(holds, Mapping):
        for symbol in holds:
            reason = _hold_reason(holds, symbol)
            if reason is not None and isinstance(symbol, str):
                out[_raw(symbol) or symbol] = reason
    return out


# ====================================================================== 「启动」的自检


def _check(name: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail}


def engine_start_checks(snap: EngineSnapshot, writer_status: dict, now_ms: int,
                        active_model: Model) -> list[dict[str, Any]]:
    """「启动」的六项自检，每一项都评估，结果是 ``[{"name", "ok", "detail"}…]``（格式和缺省模式的自检一样）。

    ``engine_ledger``（账本读得到，指向文件和账本里的启动编号、模式一致）、``engine_heartbeat``（心跳不超过 60 秒）、
    ``engine_selfcheck``（引擎自检每一项都通过；没过的每项一条）、``engine_model``（引擎的模型等于内核的生效模型）、
    ``engine_armed``（引擎已解锁）、``bridge_write``（内核最近 30 秒内写成过一份没有不合格项的设置）。"""
    checks: list[dict[str, Any]] = []
    available = snap.available
    state = snap.state if available else {}

    if available:
        pointer = snap.pointer
        boot = "" if pointer is None else f"，启动编号 {pointer.boot_id[:8]}"
        checks.append(_check("engine_ledger", True, f"引擎账本可以读取（模式 {state.get('mode')}{boot}）"))
    else:
        checks.append(_check("engine_ledger", False, f"{_LEDGER_UNREADABLE}（{snap.reason}）"))

    heartbeat = _heartbeat_ms(snap)
    if not available:
        checks.append(_check("engine_heartbeat", False, f"{_LEDGER_UNREADABLE}，不知道引擎的心跳"))
    elif heartbeat is None:
        checks.append(_check("engine_heartbeat", False, "引擎账本里没有心跳时间"))
    else:
        age = now_ms - heartbeat
        fresh = age <= ENGINE_LOST_MS
        checks.append(_check("engine_heartbeat", fresh, f"引擎心跳 {max(age, 0) // 1000} 秒前更新" if fresh
                             else f"引擎心跳已 {age // 1000} 秒没有更新"))

    selfcheck = _selfcheck(snap)
    if selfcheck is None:
        checks.append(_check("engine_selfcheck", False, f"{_LEDGER_UNREADABLE}，不知道引擎的自检结果" if not available
                             else "引擎还没有写过自检结果"))
    elif not _written_by_current(snap, "selfcheck"):
        checks.append(_check("engine_selfcheck", False, "引擎刚启动，自检还没做完"))
    else:
        failed =[(name, item) for name, item in selfcheck.items() if not item["ok"]]
        if failed:
            checks.extend(_check("engine_selfcheck", False, f"{name}：{item['detail']}") for name, item in failed)
        else:
            checks.append(_check("engine_selfcheck", True, f"引擎自检 {len(selfcheck)} 项全部通过"))

    engine_model = _str(state.get("model"))
    if not available:
        checks.append(_check("engine_model", False, f"{_LEDGER_UNREADABLE}，不知道引擎的模型"))
    elif engine_model == active_model.value:
        checks.append(_check("engine_model", True, f"引擎的模型和内核的生效模型都是 {engine_model}"))
    else:
        checks.append(_check("engine_model", False,
                             f"引擎的模型是 {engine_model or '未知'}，内核的生效模型是 {active_model.value}"))

    if not available:
        checks.append(_check("engine_armed", False, f"{_LEDGER_UNREADABLE}，不知道引擎是否已解锁"))
    elif state.get("gate_armed") is not None and not _written_by_current(snap, "gate_armed"):
        checks.append(_check("engine_armed", False, "引擎刚启动，还没有完成解锁"))
    elif state.get("gate_armed") == "1":
        checks.append(_check("engine_armed", True, "引擎已解锁"))
    else:
        checks.append(_check("engine_armed", False, "引擎还没有解锁：它要先读到一份新鲜的、开仓闸是已停止的设置"))

    status = writer_status or {}
    written_ms = _int(status.get("settings_written_ms"))
    if status.get("settings_ok") is not True:
        checks.append(_check("bridge_write", False, str(status.get("settings_problem") or "设置文件没有写成")))
    elif written_ms is None or now_ms - written_ms > BRIDGE_WRITE_FRESH_MS:
        waited = "还没有落盘过" if written_ms is None else f"已 {(now_ms - written_ms) // 1000} 秒没有重写"
        checks.append(_check("bridge_write", False, f"写给引擎的设置文件{waited}"))
    else:
        checks.append(_check("bridge_write", True, "写给引擎的设置文件正常"))
    return checks


# ====================================================================== 模型的按钮文字


class EngineModelInfo:
    """引擎模式下一个模型的按钮含义和启动问题。接口和 ``models.base.TradingModel`` 里被接口层用到的那部分相同，
    但不继承它（``bridge`` 层不能导入 ``models``；原对象的文字描述的是内核自己的模型）。"""

    def __init__(self, model: Model, meanings: Mapping[str, str], problems: Sequence[str] = ()) -> None:
        missing = [key for key in _BUTTONS if key not in meanings]
        if missing:
            raise ValueError(f"没有写明这些按钮的含义：{missing}")
        self.model = model
        self._meanings = {key: str(meanings[key]) for key in _BUTTONS}
        self._problems = tuple(str(problem) for problem in problems)

    def button_meanings(self) -> dict[str, str]:
        """四个按钮在本模型下的含义。返回副本，键顺序固定。"""
        return dict(self._meanings)

    def start_problems(self, ctx: Mapping[str, Any]) -> list[str]:
        """本模型不能启动的原因（空表示没有）。不看上下文，每次返回新列表。"""
        return list(self._problems)


def engine_models() -> dict[Model, EngineModelInfo]:
    """引擎模式下三个模型的描述对象（接口层要求三个模型齐全）。"""
    partial_close, close_all = "引擎记录的任何一个持仓", "平掉引擎记录的全部持仓"
    stop_m1 = "关上开仓闸：不再新开仓，已有持仓照常止损和平仓"
    return {
        Model.M1: EngineModelInfo(Model.M1, {
            "start": "打开开仓闸：引擎对名单里的币按原策略的信号自动开仓", "stop": stop_m1,
            "partial_close": partial_close, "close_all": close_all}),
        Model.M2: EngineModelInfo(Model.M2, {
            "start": "打开开仓闸：模型二下引擎不自动开仓，只管理接管的持仓", "stop": "关上开仓闸",
            "partial_close": partial_close, "close_all": close_all}),
        Model.M3: EngineModelInfo(Model.M3, {
            "start": _M3_REFUSAL, "stop": stop_m1, "partial_close": partial_close, "close_all": close_all},
            problems=(_M3_REFUSAL,)),
    }

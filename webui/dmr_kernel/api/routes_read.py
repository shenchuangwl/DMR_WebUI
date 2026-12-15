"""只读路由（报文约定第 3 节）：``/health``、``/state``、``/positions``、``/positions/external``、``/orders``、
``/oplog``、``/alerts``、``/config``、``/operations/{op_id}``、``/watchlist``（M4 名单页）、``/trades``、``/stats``、``/candles``（M5）。

只读接口绝不改变任何状态：这里不写账本、不发事件、不清理到期的席位；唯一的副作用是鉴权记下会话的最近活动时间。

``GET /operations/{op_id}`` 返回操作记录（``ops.operations.Operations.get``）：``op_id``、``op_type``、``status``、``operator``、
``started_ms``、``ended_ms``（进行中为 null）、``params``、``result``、``per_position``（没有为 null）；没有这个操作号（含不合规、
不可能存在的操作号）404 ``not_found``。服务对象取 ``app.state.services.operations``（装配层放了就用它），没有就按账本现建一个
只读的 ``Operations``（不接总线，``get`` 不写账本、不发事件）。

引擎模式（装配层设置了 ``app.state.engine``）：持仓、订单、逐笔、统计、名单页、K 线上的曲线改从引擎账本取，路径和现有
字段名不变；另有 ``/engine/symbols``、``/engine/symbols/{symbol}``、``/engine/fills`` 三个接口。见文件末尾「引擎模式」一节。
缺省模式下 ``app.state.engine`` 不存在，各处理函数走原来的路径，三个新接口答 404。
"""
from __future__ import annotations

import dataclasses
import math
from decimal import Decimal
from typing import Any

import pandas as pd
from fastapi import APIRouter, Depends, Request

from dmr_kernel.api import errors, views
from dmr_kernel.api.common import Principal
from dmr_kernel.api.deps import ctx_of, int_query, ok, require_principal, services_of
from dmr_kernel.api.state import build_state
from dmr_kernel.algo.dmr import dmr as dmr_series
from dmr_kernel.core.types import Ownership, PositionSide, PositionStatus, Unknown
from dmr_kernel.ledger import repo_audit, repo_candles, repo_orders, repo_stops, repo_trades, stats as ledger_stats
from dmr_kernel.ledger.records import OperationRecord, TradeRecord
from dmr_kernel.ops.operations import Operations, check_op_id

__all__ = ["authed", "public"]

public = APIRouter()
authed = APIRouter(dependencies=[Depends(require_principal)])

DEFAULT_PAGE = 100
MAX_PAGE = 1000
_EXTERNAL = (PositionStatus.PENDING, PositionStatus.IGNORED)


@public.get("/health")
async def health(request: Request):
    ctx = ctx_of(request)
    return ok({"status": "ok", "env": ctx.settings.environment.value, "version": ctx.kernel_version,
               "time_ms": ctx.clock.now_ms()})


@authed.get("/state")
async def state(request: Request, principal: Principal = Depends(require_principal)):
    engine = getattr(request.app.state, "engine", None)
    if engine is not None:
        return ok(await build_state(ctx_of(request), services_of(request), principal, engine=engine))
    return ok(await build_state(ctx_of(request), services_of(request), principal))


async def _position_items(request: Request, wanted: tuple[PositionStatus, ...] | None) -> list[dict]:
    ctx, live = ctx_of(request), services_of(request).live
    if wanted is None:
        records = ctx.registry.registered()
    else:
        records = [rec for rec in ctx.registry.all_active() if rec.status in wanted]
    records.sort(key=lambda rec: (rec.symbol, rec.side.value))
    unconfirmed = views.unconfirmed_keys(await ctx.ledger.read(repo_orders.non_terminal))
    return [views.position_view(rec, quote=live.position_quote(rec.symbol, rec.side),
                                unconfirmed=(rec.symbol, rec.side) in unconfirmed,
                                stop_on_exchange=views.stop_on_exchange(live.orders, rec.symbol, rec.side))
            for rec in records]


@authed.get("/positions")
async def positions(request: Request):
    """登记仓：接管中、托管中、平仓中。"""
    engine = getattr(request.app.state, "engine", None)
    if engine is not None:
        return ok(await _engine_positions(engine))
    return ok({"items": await _position_items(request, None)})


@authed.get("/positions/external")
async def positions_external(request: Request):
    """待确认与外部（已忽略）的仓。"""
    engine = getattr(request.app.state, "engine", None)
    if engine is not None:
        return ok(await _engine_positions_external(engine))
    return ok({"items": await _position_items(request, _EXTERNAL)})


@authed.get("/orders")
async def orders(request: Request):
    engine = getattr(request.app.state, "engine", None)
    if engine is not None:
        return ok(await _engine_orders(engine))
    ctx, live = ctx_of(request), services_of(request).live
    system = await ctx.ledger.read(repo_orders.non_terminal)
    snapshot = live.orders
    return ok({"system": [views.order_view(rec) for rec in system],
               "exchange_open": [] if snapshot is None else [views.exchange_order_view(o) for o in snapshot.open_orders],
               "exchange_algo": [] if snapshot is None else [views.exchange_algo_view(a) for a in snapshot.algo_orders],
               "snapshot_ms": None if snapshot is None else snapshot.at_ms})


@authed.get("/oplog")
async def oplog(request: Request, limit: str | None = None, before_id: str | None = None):
    count = int_query("limit", limit, default=DEFAULT_PAGE, minimum=1, maximum=MAX_PAGE)
    before = int_query("before_id", before_id, default=None, minimum=1, maximum=2**63 - 1)
    records = await ctx_of(request).ledger.read(repo_audit.recent, limit=count, before_id=before)
    return ok({"items": [views.audit_view(rec) for rec in records]})


@authed.get("/alerts")
async def alerts(request: Request, limit: str | None = None):
    count = int_query("limit", limit, default=DEFAULT_PAGE, minimum=1, maximum=MAX_PAGE)
    records = await ctx_of(request).notifier.recent(count)
    return ok({"items": [views.alert_view(rec) for rec in records]})


@authed.get("/config")
async def config(request: Request):
    engine = getattr(request.app.state, "engine", None)
    if engine is not None:
        return ok({"items": _engine_config_items(ctx_of(request).config.describe(), engine)})
    return ok({"items": ctx_of(request).config.describe()})


def _operations_of(request: Request) -> Operations:
    """查操作记录用的服务：装配层把 ``operations`` 放进 ``app.state.services`` 就用它，没有就按账本现建一个只读的。"""
    provided = getattr(services_of(request), "operations", None)
    if provided is not None:
        return provided
    ctx = ctx_of(request)
    return Operations(ctx.ledger, ctx.clock)


def _operation_view(record: OperationRecord) -> dict:
    return {"op_id": record.op_id, "op_type": views.enum_value(record.op_type), "status": views.enum_value(record.status),
            "operator": record.operator, "started_ms": record.started_ms, "ended_ms": record.ended_ms,
            "params": record.params, "result": record.result, "per_position": record.per_position}


@authed.get("/operations/{op_id}")
async def operation(op_id: str, request: Request):
    try:
        check_op_id(op_id)
    except ValueError:  # 不合规的操作号不可能有记录
        raise errors.not_found("没有这个操作") from None
    record = await _operations_of(request).get(op_id)
    if record is None:
        raise errors.not_found("没有这个操作")
    return ok(_operation_view(record))


@authed.get("/watchlist")
async def watchlist(request: Request):
    """名单页（M4）：``{"valid","reason","fetched_ms","valid_until_ms","business_date","members":[{"symbol","direction","score",
    "first_selected_ms","held","avoid_reason"}],"rejected":[{"code","reason"}]}``。``avoid_reason`` 用模型 1 的预检逻辑算出，只读。
    模型 1 没有装配答 501。"""
    engine = getattr(request.app.state, "engine", None)
    if engine is not None:
        return ok(await _engine_watchlist(engine))
    service = getattr(request.app.state, "m1", None)
    if service is None:
        raise errors.not_implemented("名单页需要模型 1")
    return ok(service.watchlist())


# ---------------------------------------------------------------- M5：逐笔交易、统计、K 线

MAX_MS = 2**63 - 1
TRADE_ORDERS = ("asc", "desc")
CANDLE_TIMEFRAMES = {"15m": 12, "1h": 6}  # 周期 → DMR 的 n（短周期 15m 用 12，长周期 1h 用 6）
DEFAULT_CANDLES = 200
MAX_CANDLES = 1000


def _choice(name: str, raw: str | None, enum_type: type, *, upper: bool) -> Any:
    if raw is None or raw == "":
        return None
    try:
        return enum_type(raw.strip().upper() if upper else raw.strip().lower())
    except ValueError:
        values = "、".join(item.value for item in enum_type)
        raise errors.invalid(f"{name} 必须是 {values} 之一") from None


def trade_view(rec: TradeRecord) -> dict[str, Any]:
    """逐笔交易：trade 表的全部字段，另加 ``duration_ms``（平仓 − 开仓，开仓时间未知为 null）与
    ``return_pct``（净盈亏 ÷ 开仓名义金额，是比值不是百分数；没有名义金额为 null）。"""
    view = {field.name: getattr(rec, field.name) for field in dataclasses.fields(rec)}
    view["duration_ms"] = None if rec.open_ms is None else rec.close_ms - rec.open_ms
    view["return_pct"] = rec.net_pnl / rec.open_notional if rec.open_notional else None
    return view


@authed.get("/trades")
async def trades(request: Request, symbol: str | None = None, ownership: str | None = None, model: str | None = None,
                 side: str | None = None, since_ms: str | None = None, until_ms: str | None = None,
                 limit: str | None = None, order: str | None = None):
    """``{"items":[trade...],"total"}``。时间窗按平仓时间（含两端）；``order`` 缺省 ``desc``（新的在前）；``limit`` 缺省 100。"""
    engine = getattr(request.app.state, "engine", None)
    if engine is not None:
        return ok(await _engine_trades(engine, symbol, ownership, model, side, since_ms, until_ms, limit, order))
    count = int_query("limit", limit, default=DEFAULT_PAGE, minimum=1, maximum=MAX_PAGE)
    since = int_query("since_ms", since_ms, default=None, minimum=0, maximum=MAX_MS)
    until = int_query("until_ms", until_ms, default=None, minimum=0, maximum=MAX_MS)
    if order not in (None, "") and order not in TRADE_ORDERS:
        raise errors.invalid("order 必须是 asc 或 desc")
    records, total = await ctx_of(request).ledger.read(
        repo_trades.query, symbol=(symbol.strip().upper() or None) if symbol else None,
        ownership=_choice("ownership", ownership, Ownership, upper=False), model=(model.strip().lower() or None) if model else None,
        side=_choice("side", side, PositionSide, upper=True), since_ms=since, until_ms=until, limit=count,
        order=order or "desc")
    return ok({"items": [trade_view(rec) for rec in records], "total": total})


@authed.get("/stats")
async def stats(request: Request, group_by: str | None = None, since_ms: str | None = None,
                until_ms: str | None = None):
    """``{"overall":{...},"groups":[{"key","stats"}],"mixed":{...}}``；统计口径见 ``ledger.stats``（盈亏比、盈利率、胜率在最前）。
    ``group_by`` 缺省 ``model``；混合仓不进分组，单列在 ``mixed``。"""
    engine = getattr(request.app.state, "engine", None)
    if engine is not None:
        return ok(await _engine_stats(engine, group_by, since_ms, until_ms))
    group = group_by or "model"
    if group not in ledger_stats.GROUP_BY:
        raise errors.invalid("group_by 必须是 " + "、".join(ledger_stats.GROUP_BY) + " 之一")
    since = int_query("since_ms", since_ms, default=None, minimum=0, maximum=MAX_MS)
    until = int_query("until_ms", until_ms, default=None, minimum=0, maximum=MAX_MS)
    records = await ctx_of(request).ledger.read(repo_trades.all_in_window, since_ms=since, until_ms=until)
    return ok(ledger_stats.grouped(records, group))


async def _closed_bars(request: Request, symbol: str, timeframe: str, limit: int) -> list[Any]:
    """已收盘的 K 线（升序，最多 ``limit`` 根）：先取账本的 candle 表；不足时用行情缓存与（装配层放了 ``app.state.candles`` 时）
    经 CandleService 拉取补足；拉不到就用手上有的。"""
    loaded = await ctx_of(request).ledger.read(repo_candles.load_recent, timeframe, [symbol], limit)
    bars = {bar.open_time_ms: bar for bar in loaded.get(symbol, [])}
    service = getattr(request.app.state, "candles", None)
    if service is not None and len(bars) < limit:
        for bar in service.closed(symbol, timeframe):
            bars[bar.open_time_ms] = bar
        if len(bars) < limit:
            fetched = await service.fetch_closed(symbol, timeframe, min(limit, 99))
            if not isinstance(fetched, Unknown):
                for bar in fetched.value:
                    bars.setdefault(bar.open_time_ms, bar)
    return [bars[key] for key in sorted(bars)][-limit:]


@authed.get("/candles")
async def candles(request: Request, symbol: str | None = None, tf: str | None = None, limit: str | None = None):
    """``{"candles":[[open_time_ms,o,h,l,c,v]...],"dmr":[[t,value|null]...],"trades":[...],"stops":[...]}``。
    DMR 用 ``algo.dmr``（15m 的 n=12、1h 的 n=6），前 n−1 个为 null；进出场标记来自 trade 表（只含已平的），止损线来自 stop_history。"""
    engine = getattr(request.app.state, "engine", None)
    if engine is not None:
        return ok(await _engine_candles(request, engine, symbol, tf, limit))
    if not symbol or not symbol.strip():
        raise errors.invalid("symbol 必须给出")
    if tf not in CANDLE_TIMEFRAMES:
        raise errors.invalid("tf 必须是 " + "、".join(CANDLE_TIMEFRAMES) + " 之一")
    count = int_query("limit", limit, default=DEFAULT_CANDLES, minimum=1, maximum=MAX_CANDLES)
    name = symbol.strip().upper()
    bars = await _closed_bars(request, name, tf, count)
    if not bars:
        return ok({"candles": [], "dmr": [], "trades": [], "stops": []})
    values = dmr_series(pd.Series([bar.high for bar in bars], dtype="float64"),
                        pd.Series([bar.low for bar in bars], dtype="float64"), CANDLE_TIMEFRAMES[tf])
    first_ms = bars[0].open_time_ms
    ledger = ctx_of(request).ledger
    marks = await ledger.read(repo_trades.for_symbol, name, since_ms=first_ms)
    segments = await ledger.read(repo_stops.segments, name, since_ms=first_ms)
    return ok({
        "candles": [[bar.open_time_ms, bar.open, bar.high, bar.low, bar.close, bar.volume] for bar in bars],
        "dmr": [[bar.open_time_ms, None if math.isnan(value) else float(value)] for bar, value in zip(bars, values)],
        "trades": [{"position_id": t.position_id, "side": t.side, "open_ms": t.open_ms, "open_price": t.open_avg,
                    "close_ms": t.close_ms, "close_price": t.close_avg, "exit_reason": t.exit_reason} for t in marks],
        "stops": segments,
    })


# ---------------------------------------------------------------- 引擎模式（DMR_ENV=engine）
#
# 装配层只在引擎模式下设置 ``app.state.engine``（桥接的门面对象）。上面各处理函数开头先取它：是 None 就走原来的路径，
# 一个字不变；不是 None 才进这一节。接口路径和响应里现有的字段名都不变，只换数据来源：持仓、订单、逐笔、统计取自引擎账本
# （只读），引擎账本里没有的字段填 null；每个响应多一个顶层键 ``engine``（引擎注记：链路、模式、最后一次心跳的时间、原因）。
# 引擎账本读不到时照常答 200，列表是空的，原因码在注记里。
# 这一节用到的桥接模块都在函数体里导入（缺省模式不加载它们），并且一律写成 ``views as engine_views``：本文件顶部已经有
# ``views``（api.views）和 ``dmr_series``，函数体里再按原名导入会把它们变成局部名字。

ENGINE_NOT_HERE = "没有这个接口（或不支持这种请求方法）"  # 缺省模式下三个新接口的答复：和兜底路由逐字相同
ENGINE_ORDER_ROWS = 200  # /orders 的 system：最近多少条下单记录
ENGINE_DMR_SOURCE = "engine_ledger"  # /candles 的 DMR 曲线只取引擎每轮记下的值
DEFAULT_SYMBOL_CYCLES = 20
MAX_SYMBOL_CYCLES = 200
# /config 每项的 effective（引擎实际拿到的值）：配置项的键 → settings.json 里的键。不在表里的项不写给引擎，effective 是 null
ENGINE_EFFECTIVE_FIELDS = {
    "trade_notional_usdt": "trade_notional_usdt", "timeframe_short": "timeframe_short",
    "timeframe_long": "timeframe_long", "max_symbols": "max_symbols", "engine_capital_usdt": "capital_usdt",
    "engine_leverage_cap": "leverage_cap", "engine_live_confirm": "live_confirm",
    "engine_long_program": "long_program",
    # 第二阶段 K-2 第 6 条
    "trade_notional_by_symbol": "trade_notional_by_symbol", "engine_expected_leverage_max": "expected_leverage_max",
    "engine_expected_margin_mode": "expected_margin_mode", "engine_expected_multi_assets": "expected_multi_assets",
}


def _effective_value(value: Any) -> Any:
    """写给引擎的一个值，换成能和配置项的 ``value`` 直接比的写法：金额、杠杆在设置文件里是浮点数，这里换成十进制数
    （出口照 ``value`` 的写法给字符串，``10.0`` 给出 ``"10"``）；空、布尔、周期、整数原样。"""
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        number = Decimal(str(value))
        return number.to_integral_value() if number == number.to_integral_value() else number.normalize()
    if isinstance(value, tuple) and all(isinstance(item, tuple) and len(item) == 2 for item in value):
        # 第二阶段：单币种金额表（按代码排序的二元组）→ {代码: 规整后的十进制数}，每个金额照上面的浮点数规则
        return {code: _effective_value(amount) for code, amount in value}
    return value


def _engine_config_items(items: list[dict], engine: Any) -> list[dict]:
    """给引擎模式的 /config 每一项补上 ``effective``：最近一次落盘的设置里的同名值；还没写成过、或这一项不写给引擎是 null。"""
    written = engine.writer.last_values
    for item in items:
        field = ENGINE_EFFECTIVE_FIELDS.get(item["key"])
        item["effective"] = None if written is None or field is None else _effective_value(getattr(written, field))
    return items


async def _engine_read(engine: Any, method: str, default: Any, /, *args: Any, **kwargs: Any) -> Any:
    """读引擎账本的一条查询；账本读不到时返回 ``default``（接口照常答 200，原因码在引擎注记里）。"""
    from dmr_kernel.bridge import EngineLedgerUnavailable

    try:
        return await engine.read(method, *args, **kwargs)
    except EngineLedgerUnavailable:
        return default


async def _engine_positions(engine: Any) -> dict[str, Any]:
    """引擎的全部持仓。标记价和浮动盈亏是引擎上一轮记下的值；``has_stop_on_exchange`` 是引擎有没有记下止损单号。
    第二阶段 K-5 第 1 条：每项末尾加 ``quote_ms``（持仓行的 ``updated_ms``，标记价和浮盈的时刻）。"""
    from dmr_kernel.bridge import views as engine_views

    note = await engine.note()
    items = [{**views.position_view(record, quote=engine_views.position_quote(row), unconfirmed=False,
                                    stop_on_exchange=row.get("stop_order_id") is not None),
              "quote_ms": _quote_ms(row)}
             for record, row in await engine.positions()]
    return {"items": items, "engine": note}


def _quote_ms(row: Any) -> int | None:
    """持仓行的 ``updated_ms``（整数才给；别的写法给 null，不让 /positions 出错）。"""
    value = row.get("updated_ms") if isinstance(row, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _notional_of(engine: Any) -> Any:
    """第二阶段 K-5 第 2 条：本币生效金额（字符串）的取法——最近一次落盘的设置里单币种表有就用它，否则全局单笔金额；
    设置从没写成过时恒为 null。返回 ``callable(名单写法) -> str | None``。"""
    written = getattr(engine.writer, "last_values", None)
    if written is None:
        return lambda _symbol: None
    table = dict(getattr(written, "trade_notional_by_symbol", ()) or ())
    default = written.trade_notional_usdt

    def notional(symbol: str) -> str | None:
        value = _effective_value(table.get(symbol, default))
        return views.plain(value) if isinstance(value, Decimal) else (None if value is None else str(value))

    return notional


def _engine_s2_context(engine: Any, snap: Any) -> dict[str, Any]:
    """名单页、任务页用到的第二阶段数据：账户设置（本进程所写才采信）、暂停表（能力标记采信）、
    单币种金额是否生效（能力里有 ``per_symbol_notional``）、合约清单刷新时刻。取不到的项是 None，不抛异常。"""
    from dmr_kernel.bridge import views as engine_views

    trusted = engine_views.engine_trusted(snap)
    capabilities = engine_views.engine_current_json(snap, "capabilities", current=False) if trusted else None
    try:
        refreshed = engine.lists.rules.refreshed_ms
    except Exception:
        refreshed = None
    return {
        "account_config": engine_views.engine_current_json(snap, "account_config") if trusted else None,
        "holds": engine_views.engine_current_json(snap, "open_holds", current=False) if trusted else None,
        "per_symbol_effective": trusted and isinstance(capabilities, list) and "per_symbol_notional" in capabilities,
        "rules_refreshed_ms": refreshed,
    }


async def _engine_positions_external(engine: Any) -> dict[str, Any]:
    """账户里有、引擎没有记录的仓位（引擎账本里已经有同币种同方向持仓的不算）。"""
    note = await engine.note()
    items = [views.position_view(record, quote=None, unconfirmed=False, stop_on_exchange=None)
             for record in await engine.untracked()]
    return {"items": items, "engine": note}


async def _engine_orders(engine: Any) -> dict[str, Any]:
    """``system`` 是引擎最近的下单记录（新的在前；不是「未到终态的订单」）；``exchange_algo`` 是持仓上记着的止损单；
    ``snapshot_ms`` 是最新一轮结束的时间（一轮进行中、还没跑过都是 null）。"""
    from dmr_kernel.bridge import views as engine_views

    note = await engine.note()
    snap = await engine.snapshot()
    if not snap.available:
        return {"system": [], "exchange_open": [], "exchange_algo": [], "snapshot_ms": None, "engine": note}
    rows = await _engine_read(engine, "order_events", [], limit=ENGINE_ORDER_ROWS)
    return {"system": [engine_views.order_item(row) for row in rows],
            "exchange_open": [],
            "exchange_algo": [engine_views.stop_order_item(row) for row in snap.positions
                              if row.get("stop_order_id") is not None],
            "snapshot_ms": None if snap.cycle is None else snap.cycle.get("finished_ms"),
            "engine": note}


async def _engine_watchlist(engine: Any) -> dict[str, Any]:
    """名单页。名单部分取自名单判定的唯一出口（和写给引擎的名单文件是同一个结论），不依赖引擎；
    ``held``、``avoid_reason`` 取自引擎账本，读不到时是 false 和 null。"""
    from dmr_kernel.bridge import views as engine_views

    note = await engine.note()
    content, view = await engine.watchlist()
    snap = await engine.snapshot()
    position_rows: list[dict] = []
    latest_rows, finished_cycle_id = [], None
    if snap.available:
        position_rows = list(snap.positions)
        latest_rows, finished_cycle_id = await _engine_read(engine, "latest_symbol_rows", ([], None))
    extra = _engine_s2_context(engine, snap)
    body = engine_views.watchlist_view(content, view, position_rows=position_rows, latest_rows=latest_rows,
                                       finished_cycle_id=finished_cycle_id, notional_of=_notional_of(engine),
                                       account_config=extra["account_config"], holds=extra["holds"],
                                       rules_refreshed_ms=extra["rules_refreshed_ms"],
                                       per_symbol_effective=extra["per_symbol_effective"])
    body["engine"] = note
    return body


async def _engine_trades(engine: Any, symbol: str | None, ownership: str | None, model: str | None, side: str | None,
                         since_ms: str | None, until_ms: str | None, limit: str | None,
                         order: str | None) -> dict[str, Any]:
    """逐笔。参数的校验和报错文字同缺省模式；每项在现有的键之后多四个（是否估算、引擎的平仓原因、模式、程序）。"""
    from dmr_kernel.bridge import to_engine_symbol
    from dmr_kernel.bridge import views as engine_views

    count = int_query("limit", limit, default=DEFAULT_PAGE, minimum=1, maximum=MAX_PAGE)
    since = int_query("since_ms", since_ms, default=None, minimum=0, maximum=MAX_MS)
    until = int_query("until_ms", until_ms, default=None, minimum=0, maximum=MAX_MS)
    if order not in (None, "") and order not in TRADE_ORDERS:
        raise errors.invalid("order 必须是 asc 或 desc")
    name = (symbol.strip().upper() or None) if symbol else None
    owner = _choice("ownership", ownership, Ownership, upper=False)
    wanted_model = (model.strip().lower() or None) if model else None
    wanted_side = _choice("side", side, PositionSide, upper=True)
    note = await engine.note()
    engine_symbol = None if name is None else to_engine_symbol(name)
    origin = {Ownership.STRATEGY: "strategy", Ownership.TAKEOVER: "claimed"}.get(owner)
    rows, total = [], 0
    # 币种换不成引擎的写法、来源是引擎没有的（ai、none）：一定没有这样的逐笔，不用查
    if not (name is not None and engine_symbol is None) and not (owner is not None and origin is None):
        rows, total = await _engine_read(
            engine, "trades", ([], 0), symbol=engine_symbol,
            side=None if wanted_side is None else wanted_side.value.lower(), model=wanted_model, origin=origin,
            since_ms=since, until_ms=until, limit=count, order=order or "desc")
    items = []
    for row in rows:
        record = engine_views.trade_record(row)
        if record is not None:
            items.append({**trade_view(record), **engine_views.trade_extras(row)})
    return {"items": items, "total": total, "engine": note}


# 第二阶段 K-5 第 3 条：引擎专用的分组（按引擎原始行分；时间按 UTC，周从星期一起）
ENGINE_GROUP_BY = ("program", "timeframe", "exit_reason", "day", "week", "month")


def _engine_group_key(row: dict, group: str) -> str:
    """引擎原始逐笔行的分组键；取不到是 ``unknown``。"""
    from datetime import datetime, timedelta, timezone

    if group in ("program", "timeframe", "exit_reason"):
        value = row.get({"program": "program", "timeframe": "timeframe_short", "exit_reason": "exit_reason"}[group])
        return value if isinstance(value, str) and value else "unknown"
    exit_ms = row.get("exit_ms")
    if isinstance(exit_ms, bool) or not isinstance(exit_ms, int):
        return "unknown"
    try:
        day = datetime.fromtimestamp(exit_ms / 1000, tz=timezone.utc).date()
    except (OverflowError, OSError, ValueError):
        return "unknown"
    if group == "day":
        return day.isoformat()
    if group == "week":
        return (day - timedelta(days=day.weekday())).isoformat()
    return day.strftime("%Y-%m")


def _engine_cost(rows: list[dict]) -> dict[str, int]:
    """``engine_cost``：由原始行算，判法同 ``trade_extras`` 的 ``cost_basis``、``fee_known``、``funding_known``。"""
    actual = estimate = fee_unknown = funding_unknown = 0
    for row in rows:
        if row.get("pnl_is_estimate") == 0:
            actual += 1
        else:
            estimate += 1
        fee_known = (row.get("fee") is not None and row.get("entry_fee") is not None
                     and row.get("exit_fee") is not None and row.get("fee_asset") == "USDT")
        if not fee_known:
            fee_unknown += 1
        if row.get("funding") is None:
            funding_unknown += 1
    return {"actual_count": actual, "estimate_count": estimate, "fee_unknown_count": fee_unknown,
            "funding_unknown_count": funding_unknown}


async def _engine_stats(engine: Any, group_by: str | None, since_ms: str | None,
                        until_ms: str | None) -> dict[str, Any]:
    """统计：引擎账本的逐笔换成内核的逐笔记录，交给同一个 ``ledger.stats.grouped``（引擎专用分组用 ``ledger_stats.compute``
    逐组算，形状相同）。第二阶段：响应末尾加 ``engine_cost``、``engine_extra``（K-9）。"""
    from dmr_kernel.bridge import views as engine_views
    from dmr_kernel.ledger import engine_stats

    group = group_by or "model"
    if group not in ledger_stats.GROUP_BY and group not in ENGINE_GROUP_BY:
        raise errors.invalid("group_by 必须是 " + "、".join((*ledger_stats.GROUP_BY, *ENGINE_GROUP_BY)) + " 之一")
    since = int_query("since_ms", since_ms, default=None, minimum=0, maximum=MAX_MS)
    until = int_query("until_ms", until_ms, default=None, minimum=0, maximum=MAX_MS)
    note = await engine.note()
    rows = await _engine_read(engine, "trades_in_window", [], since_ms=since, until_ms=until)
    pairs = [(row, record) for row, record in ((row, engine_views.trade_record(row)) for row in rows)
             if record is not None]
    records = [record for _row, record in pairs]
    if group in ledger_stats.GROUP_BY:
        body = ledger_stats.grouped(records, group)
    else:
        buckets: dict[str, list[Any]] = {}
        for row, record in pairs:
            buckets.setdefault(_engine_group_key(row, group), []).append(record)
        body = {"overall": ledger_stats.compute(records),
                "groups": [{"key": key, "stats": ledger_stats.compute(buckets[key])} for key in sorted(buckets)],
                "mixed": ledger_stats.compute([])}
    now = engine.clock.now_ms()
    window = {"since_ms": since or 0, "until_ms": until if until is not None else now}
    order_rows = await _engine_read(engine, "order_events_window", [], **window)
    history = await _engine_read(engine, "account_history", [], **window)
    try:
        extra = engine_stats.extra([row for row, _record in pairs], records, order_rows, history)
    except Exception:
        import logging

        logging.getLogger(__name__).exception("/stats：engine_extra 算不出来，这一次给 null")
        extra = None
    return {**body, "engine": note, "engine_cost": _engine_cost([row for row, _record in pairs]),
            "engine_extra": extra}


async def _engine_candles(request: Request, engine: Any, symbol: str | None, tf: str | None,
                          limit: str | None) -> dict[str, Any]:
    """K 线照旧取内核自己的账本和公共行情；允许的周期是配置里的短周期、长周期两个。

    DMR 曲线不在这里算：每个点都是原策略在某一轮算出、由引擎记进账本的值，按那一轮的触发时间归到 K 线上
    （短周期的图取 ``dmr``，长周期的图取 ``long_dmr``）；没有引擎数据的 K 线是 null，不补算、不插值。
    进出场标记、止损线取自引擎账本的逐笔和止损记录。"""
    from dmr_kernel.bridge import to_engine_symbol
    from dmr_kernel.bridge import views as engine_views
    from dmr_kernel.core.clock import interval_ms

    if not symbol or not symbol.strip():
        raise errors.invalid("symbol 必须给出")
    config = ctx_of(request).config
    short_tf, long_tf = config.get("timeframe_short"), config.get("timeframe_long")
    if tf not in (short_tf, long_tf):
        raise errors.invalid(f"tf 必须是 {short_tf}、{long_tf} 之一")
    count = int_query("limit", limit, default=DEFAULT_CANDLES, minimum=1, maximum=MAX_CANDLES)
    name = symbol.strip().upper()
    note = await engine.note()
    bars = await _closed_bars(request, name, tf, count)
    if not bars:
        return {"candles": [], "dmr": [], "dmr_source": ENGINE_DMR_SOURCE, "trades": [], "stops": [], "engine": note}
    tf_ms = interval_ms(tf)
    from_ms, to_ms = bars[0].open_time_ms, bars[-1].open_time_ms + tf_ms
    engine_symbol = to_engine_symbol(name)
    points: list[dict] = []
    trade_rows: list[dict] = []
    stop_rows: list[dict] = []
    position_rows: list[dict] = []
    snap = await engine.snapshot()
    if engine_symbol is not None and snap.available:
        points = await _engine_read(engine, "dmr_points", [], engine_symbol, tf=tf,
                                    role="own" if tf == short_tf else "long", from_ms=from_ms, to_ms=to_ms)
        trade_rows = await _engine_read(engine, "trades_for_symbol", [], engine_symbol, since_ms=from_ms)
        stop_rows = await _engine_read(engine, "stop_history", [], engine_symbol, since_ms=from_ms)
        position_rows = [row for row in snap.positions if row.get("symbol") == engine_symbol]
    marks = [record for record in (engine_views.trade_record(row) for row in trade_rows) if record is not None]
    return {
        "candles": [[bar.open_time_ms, bar.open, bar.high, bar.low, bar.close, bar.volume] for bar in bars],
        "dmr": engine_views.ledger_dmr_series([bar.open_time_ms for bar in bars], points, tf_ms),
        "dmr_source": ENGINE_DMR_SOURCE,
        "trades": [{"position_id": t.position_id, "side": t.side, "open_ms": t.open_ms, "open_price": t.open_avg,
                    "close_ms": t.close_ms, "close_price": t.close_avg, "exit_reason": t.exit_reason} for t in marks],
        "stops": engine_views.stop_segments(stop_rows, trade_rows, position_rows),
        "engine": note,
    }


# 下面三个接口只有引擎模式有。缺省模式下带什么参数都答同一个 404（和请求一个不存在的路径逐字相同）：
# 所以查询参数一律声明成字符串，先判有没有引擎，再解析。


@authed.get("/engine/symbols")
async def engine_symbols(request: Request):
    """多币种任务页的列表：``{"items":[{"symbol","in_list","first_selected_ms","direction","score","held","position","last"}],
    "cycle","engine"}``。``items`` 是当前名单成员、引擎持仓的币、最近几轮里处理过的币三者的并集，名单里的在前。"""
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        raise errors.not_found(ENGINE_NOT_HERE)
    from dmr_kernel.bridge import views as engine_views

    note = await engine.note()
    snap = await engine.snapshot()
    if not snap.available:
        return ok({"items": [], "cycle": None, "engine": note})
    content, _view = await engine.watchlist()
    latest_rows, _finished_cycle_id = await _engine_read(engine, "latest_symbol_rows", ([], None))
    extra = _engine_s2_context(engine, snap)
    body = engine_views.symbols_view(content, position_rows=list(snap.positions), latest_rows=latest_rows,
                                     cycle=snap.cycle, notional_of=_notional_of(engine), holds=extra["holds"])
    body["engine"] = note
    return ok(body)


@authed.get("/engine/symbols/{symbol}")
async def engine_symbol_detail(symbol: str, request: Request, cycles: str | None = None):
    """一个币的详情：``{"symbol","cycles":[...],"orders":[...],"gate_events":[...],"engine"}``（都是新的在前）。
    ``symbol`` 是交易所原始代码；``cycles`` 1 到 200，缺省 20。"""
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        raise errors.not_found(ENGINE_NOT_HERE)
    from dmr_kernel.bridge import to_engine_symbol
    from dmr_kernel.bridge import views as engine_views

    count = int_query("cycles", cycles, default=DEFAULT_SYMBOL_CYCLES, minimum=1, maximum=MAX_SYMBOL_CYCLES)
    name = symbol.strip().upper()
    engine_symbol = to_engine_symbol(name)
    if engine_symbol is None:
        raise errors.invalid("symbol 必须是以 USDT 结尾的合约代码（例如 BTCUSDT）")
    note = await engine.note()
    history = await _engine_read(engine, "symbol_history", {}, engine_symbol, cycles=count)
    body = engine_views.symbol_detail_view(name, history)
    body["engine"] = note
    return ok(body)


@authed.get("/engine/fills")
async def engine_fills(request: Request, symbol: str | None = None, limit: str | None = None):
    """成交：``{"items":[{"id","exchange_trade_id","exchange_order_id","symbol","side","position_side","qty","price","fee",
    "fee_asset","realized_pnl","ts_ms"}],"engine"}``（新的在前）。``limit`` 1 到 1000，缺省 100。演练模式下没有成交记录。"""
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        raise errors.not_found(ENGINE_NOT_HERE)
    from dmr_kernel.bridge import to_engine_symbol
    from dmr_kernel.bridge import views as engine_views

    count = int_query("limit", limit, default=DEFAULT_PAGE, minimum=1, maximum=MAX_PAGE)
    name = (symbol.strip().upper() or None) if symbol else None
    engine_symbol = None if name is None else to_engine_symbol(name)
    note = await engine.note()
    rows: list[dict] = []
    if name is None or engine_symbol is not None:  # 币种换不成引擎的写法：一定没有这样的成交
        rows = await _engine_read(engine, "fills", [], symbol=engine_symbol, limit=count)
    return ok({"items": [engine_views.fill_item(row) for row in rows], "engine": note})


# ---------------------------------------------------------------- 第二阶段 K-5 第 4 条：账户权益曲线（只有引擎模式有）

ACCOUNT_HISTORY_DEFAULT_MS = 7 * 24 * 3_600_000   # 缺省最近 7 天
ACCOUNT_HISTORY_POINTS = 500                      # max_points 缺省
ACCOUNT_HISTORY_POINTS_RANGE = (10, 2000)
_HISTORY_KEYS = ("ts_ms", "equity", "available", "gross_notional", "capital_basis", "leverage")


def _sample_evenly(rows: list[Any], max_points: int) -> list[Any]:
    """超过 ``max_points`` 就等距抽样，保留首尾。"""
    count = len(rows)
    if count <= max_points:
        return list(rows)
    picked = sorted({round(index * (count - 1) / (max_points - 1)) for index in range(max_points)})
    return [rows[index] for index in picked]


@authed.get("/engine/account_history")
async def engine_account_history(request: Request, since_ms: str | None = None, until_ms: str | None = None,
                                 max_points: str | None = None):
    """账户权益曲线：``{"items":[{"ts_ms","equity","available","gross_notional","capital_basis","leverage"}],"engine"}``
    （按时间升序；金额是字符串）。``since_ms``、``until_ms`` 缺省最近 7 天；``max_points`` 10 到 2000，缺省 500，
    超出就等距抽样（保留首尾）。缺省模式答 404（同兜底路由）。"""
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        raise errors.not_found(ENGINE_NOT_HERE)
    from dmr_kernel.bridge import views as engine_views

    now = engine.clock.now_ms()
    until = int_query("until_ms", until_ms, default=now, minimum=0, maximum=MAX_MS)
    since = int_query("since_ms", since_ms, default=max(until - ACCOUNT_HISTORY_DEFAULT_MS, 0), minimum=0,
                      maximum=MAX_MS)
    low, high = ACCOUNT_HISTORY_POINTS_RANGE
    points = int_query("max_points", max_points, default=ACCOUNT_HISTORY_POINTS, minimum=low, maximum=high)
    note = await engine.note()
    rows = await _engine_read(engine, "account_history", [], since_ms=since, until_ms=until)
    items = [{"ts_ms": row.get("ts_ms"), **{key: engine_views._text(row.get(key)) for key in _HISTORY_KEYS[1:]}}
             for row in _sample_evenly(list(rows), points)]
    return ok({"items": items, "engine": note})

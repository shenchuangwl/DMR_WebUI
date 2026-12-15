"""bridge.views：引擎账本的行换成内核现有的记录和报文（逐字段）、未记录仓位的去重、链路判定、/state 里由引擎数据
决定的那些键、「启动」的六项自检，以及门面 ``EngineBridge`` 在这一层补上的方法。

行尽量取自真的读取器（``bridge_kit`` 按引擎的建表语句建的假账本），这样列名和空值的形状和引擎写出来的一样。
测试不导入引擎的任何模块，也不把 ``position_id`` 当成一笔仓存续期内的不变量。
"""
from __future__ import annotations

import dataclasses
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bridge_kit import (
    HALF_HOUR_MS,
    T0,
    make_engine,
    order_row_close,
    order_row_dry_error,
    order_row_open,
    order_row_stop_cancel,
    order_row_stop_place,
    write_pointer,
)
from dmr_kernel import bridge
from dmr_kernel.api import views as api_views
from dmr_kernel.api.routes_read import trade_view
from dmr_kernel.bridge import ENGINE_LOST_MS, EngineBridge, bridge_layout, position_id
from dmr_kernel.bridge import views
from dmr_kernel.core.clock import ManualClock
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
from dmr_kernel.ledger import stats as ledger_stats
from dmr_kernel.ledger.engine_reader import EngineReader, EngineSnapshot
from dmr_kernel.ledger.records import PositionRecord, TradeRecord

D = Decimal
NOW = T0 + 5000
POSITION_VIEW_KEYS = [
    "id", "symbol", "side", "generation", "status", "ownership", "is_mixed", "qty", "avg_price", "mark_price",
    "unrealized_pnl", "liquidation_price", "protection_state", "stop_price", "stop_note", "exit_ruleset",
    "signal_exit", "open_time_ms", "open_time_estimated", "exchange_qty", "consistent", "has_unconfirmed_orders",
    "closing", "pending_reason", "pending_flags", "origin_note", "leverage", "margin_mode", "has_stop_on_exchange",
    "version",
]
TRADE_VIEW_KEYS = [
    "id", "position_id", "symbol", "side", "ownership", "model", "is_mixed", "open_ms", "close_ms",
    "open_time_estimated", "max_qty", "open_avg", "close_avg", "open_notional", "gross_pnl", "fees", "funding",
    "net_pnl", "entry_reason", "exit_reason", "list_snapshot_id", "list_direction", "list_score", "duration_ms",
    "return_pct",
]
ORDER_ITEM_KEYS = [
    "client_order_id", "intent_id", "purpose", "symbol", "side", "position_side", "kind", "order_type", "qty",
    "filled_qty", "avg_price", "trigger_price", "state", "raw_status", "sent_ms", "updated_ms",
]
ALGO_ITEM_KEYS = [
    "client_algo_id", "algo_id", "symbol", "side", "position_side", "algo_type", "trigger_price", "working_type",
    "close_position", "qty", "raw_status", "actual_order_id", "created_ms", "updated_ms",
]
RISK_KEYS = [
    "loaded", "day", "day_start_equity", "peak_equity", "equity", "equity_at_ms", "stale", "daily_loss",
    "daily_loss_limit", "daily_loss_remaining", "drawdown_pct", "max_drawdown_pct", "drawdown_remaining_pct",
    "strategy_net_pnl_today", "strategy_opens_today", "model_day", "trades_remaining", "model_loss_remaining",
    "account_tripped", "daily_loss_tripped", "daily_loss_tripped_ms", "drawdown_tripped", "drawdown_tripped_ms",
    "model_tripped", "reasons", "limits_missing",
]
RISK_FILLED = {"loaded", "day", "equity", "equity_at_ms", "stale", "strategy_opens_today", "model_day", "reasons",
               "limits_missing"}
ENGINE_GROUP_KEYS = [
    "link", "reason", "mode", "program", "model", "model_agrees", "boot_id", "pid", "started_ms", "heartbeat_ms",
    "heartbeat_age_ms", "gate_armed", "selfcheck", "last_cycle", "leverage_blocked", "gross_notional",
    "capital_basis", "opens_today", "denials_today", "business_date", "rate_limited_until_ms",
    "settings_version_seen", "ledger_errors", "bridge",
]
BRIDGE_GROUP_KEYS = [
    "dir", "kernel_boot_id", "settings_written_ms", "settings_version", "settings_written", "settings_ok",
    "settings_problem", "watchlist_written_ms", "watchlist_written", "watchlist_valid", "watchlist_reason",
    "watchlist_members", "effective",
]
CYCLE_KEYS = ["cycle_id", "timeframe", "trigger_ms", "started_ms", "finished_ms", "duration_ms", "symbols", "ok",
              "errors", "skipped", "opens", "closes", "settings_version", "note"]
LAST_KEYS = ["cycle_id", "program", "timeframe", "timeframe_long", "group_no", "started_ms", "fetch_delay_ms",
             "duration_ms", "prev_dmr", "dmr", "long_dmr", "long_trend", "cross_signal", "final_signal", "signal",
             "source", "action", "permit", "permit_reason", "error"]
EFFECTIVE = {"gate": "stopped", "model": "m1", "trade_notional_usdt": 10.0, "capital_usdt": None,
             "timeframe_short": "30m", "timeframe_long": "2h", "max_symbols": 30, "leverage_cap": 10.0,
             "live_confirm": False, "long_program": False, "kernel_boot_id": "k1"}
CHECK_NAMES = ["engine_ledger", "engine_heartbeat", "engine_selfcheck", "engine_model", "engine_armed", "bridge_write"]
# 第二阶段（约定 §2.6、K-4）：各出口末尾追加的键（原有键与顺序不变）
ORDER_ITEM_S2_KEYS = ["ref_price", "exchange_order_id", "reason", "exchange_status", "verify_result"]
TRADE_EXTRA_S2_KEYS = ["entry_reason", "entry_order_id", "entry_fill_price", "entry_fee", "exit_fee", "fee_asset",
                       "funding", "fee_known", "funding_known", "cost_note", "cost_basis", "est_exit_price",
                       "est_gross_pnl", "notional_usdt", "timeframe_short", "timeframe_long", "signal_ms",
                       "entry_cycle_id", "exit_cycle_id", "settings_version", "entry_leverage", "entry_margin_mode"]
MEMBER_S2_EMPTY = {"notional_usdt": None, "exchange_leverage": None, "margin_mode": None, "open_hold": None,
                   "avoid_detail": None}
WATCHLIST_S2_TOP = ["rules_refreshed_ms", "per_symbol_effective"]
SYMBOL_ITEM_S2_KEYS = ["notional_usdt", "open_hold"]
ENGINE_GROUP_S2_KEYS = ["capabilities", "ledger_ext", "ledger_ext_error", "open_holds", "stop_missing",
                        "exchange_orders", "account_config", "anomalies", "backfill_pending", "exposure", "loss_limits"]


def good_status(written_ms: int = NOW) -> dict[str, Any]:
    return {"settings_written_ms": written_ms, "settings_version": 3, "settings_written": True, "settings_ok": True,
            "settings_problem": None, "watchlist_written_ms": written_ms, "watchlist_written": True,
            "watchlist_valid": True, "watchlist_reason": None, "watchlist_members": 2}


@pytest.fixture
def bridge_dir(tmp_path) -> Path:
    return tmp_path / "bridge"


@pytest.fixture
def engine(bridge_dir):
    kit = make_engine(bridge_dir, heartbeat_ms=T0)
    yield kit
    kit.close()


@pytest.fixture
def reader(bridge_dir, engine) -> EngineReader:
    return EngineReader(bridge_dir, now_ms=lambda: NOW)


def snap_of(reader: EngineReader) -> EngineSnapshot:
    snap = reader.snapshot()
    assert snap.available, snap.reason
    return snap


def missing(reason: str = "pointer_missing") -> EngineSnapshot:
    return EngineSnapshot(available=False, reason=reason, read_ms=NOW, pointer=None)


def facade_for(bridge_dir: Path, clock: ManualClock, *, writer: Any = None) -> EngineBridge:
    reader = EngineReader(bridge_dir, now_ms=clock.now_ms)
    return EngineBridge(layout=bridge_layout(bridge_dir), clock=clock, reader=reader, writer=writer, commands=None,
                        config_get=lambda key: None, lists=None, kernel_boot_id="k1")


# ====================================================================== 链路和引擎注记


def test_link_is_missing_with_the_reason_code_when_the_ledger_cannot_be_read():
    assert views.link_of(missing("db_busy"), NOW) == ("missing", "db_busy")


def test_link_is_ok_up_to_sixty_seconds_and_lost_one_millisecond_later(reader, engine):
    engine.heartbeat(T0)
    snap = snap_of(reader)
    assert ENGINE_LOST_MS == 60_000
    assert views.link_of(snap, T0) == ("ok", None)
    assert views.link_of(snap, T0 + 60_000) == ("ok", None)                     # 恰好 60 秒：还算在线
    assert views.link_of(snap, T0 + 60_001) == ("lost", "引擎心跳已 60 秒没有更新")
    assert views.link_of(snap, T0 + 125_000) == ("lost", "引擎心跳已 125 秒没有更新")


def test_link_is_lost_when_the_ledger_has_no_usable_heartbeat(reader, engine):
    engine.set_state("heartbeat_ms", None)
    link, reason = views.link_of(snap_of(reader), NOW)
    assert link == "lost" and "心跳" in reason
    engine.set_state("heartbeat_ms", "not-a-number")
    assert views.link_of(snap_of(reader), NOW)[0] == "lost"


def test_engine_note_has_the_four_keys_in_each_link_state(reader, engine):
    engine.heartbeat(T0 + 1000)
    snap = snap_of(reader)
    assert views.engine_note(snap, NOW) == {"link": "ok", "mode": "dry", "as_of_ms": T0 + 1000, "reason": None}
    assert list(views.engine_note(snap, NOW)) == ["link", "mode", "as_of_ms", "reason"]
    late = views.engine_note(snap, T0 + 100_000)
    assert (late["link"], late["mode"], late["as_of_ms"]) == ("lost", "dry", T0 + 1000) and "秒没有更新" in late["reason"]
    assert views.engine_note(missing("db_missing"), NOW) == {"link": "missing", "mode": None, "as_of_ms": None,
                                                             "reason": "db_missing"}


# ====================================================================== 持仓


def test_position_record_field_by_field_for_a_strategy_position_with_a_stop(reader, engine):
    engine.add_position("EUL/USDT", "long", amount=12.5, entry_price=1.25, entry_ms=T0 - 7000, version=4,
                        stop_price=1.1, stop_order_id="7001", kline_cycle_count=7, mark_price=1.3,
                        unrealized_pnl=0.625, updated_ms=T0 + 100)
    row = reader.positions()[0]
    rec = views.position_record(row)
    assert isinstance(rec, PositionRecord)
    expected = {
        "id": position_id("short", "EUL/USDT", "long", T0 - 7000), "symbol": "EULUSDT", "side": PositionSide.LONG,
        "generation": 1, "status": PositionStatus.MANAGED, "ownership": Ownership.STRATEGY, "is_mixed": False,
        "pending_reason": None, "pending_flags": [], "qty": D("12.5"), "avg_price": D("1.25"), "max_qty": D("12.5"),
        "open_time_ms": T0 - 7000, "open_time_estimated": False, "anchor_ms": None, "stop_cycle": 7,
        "protection_state": ProtectionState.SYSTEM, "stop_price": D("1.1"), "stop_client_id": None,
        "stop_algo_id": "7001", "stale_stops": [], "handed_over_stop": None, "stop_note": "",
        "exit_ruleset": ExitRuleset.STRATEGY, "signal_exit": True, "leverage": None, "margin_mode": None,
        "liquidation_price": None, "exchange_qty": None, "exchange_seen_ms": None, "consistent": None,
        "origin_note": "引擎 short 程序 · 周期 30m/2h", "opened_by_intent_id": None, "list_snapshot_id": None,
        "list_direction": None, "list_score": None, "entry_reason": "", "exit_reason": None, "closed_ms": None,
        "version": 4, "created_ms": T0 - 7000, "updated_ms": T0 + 100,
    }
    assert dataclasses.asdict(rec) == expected
    assert {f.name for f in dataclasses.fields(PositionRecord)} == set(expected)      # 每个字段都对过
    quote = views.position_quote(row)
    assert (quote.mark_price, quote.unrealized_pnl) == (D("1.3"), D("0.625"))


def test_position_record_for_a_claimed_short_position_without_a_stop(reader, engine):
    engine.add_position("ZK/USDT", "short", origin="claimed", amount=40.0, entry_price=0.05, entry_ms=T0 - 1,
                        version=2)
    rec = views.position_record(reader.positions()[0])
    assert (rec.symbol, rec.side, rec.ownership) == ("ZKUSDT", PositionSide.SHORT, Ownership.TAKEOVER)
    assert (rec.exit_ruleset, rec.signal_exit) == (ExitRuleset.TAKEOVER, False)
    assert (rec.protection_state, rec.stop_price, rec.stop_algo_id, rec.stop_cycle) == (
        ProtectionState.NONE, None, None, 0)
    assert rec.id == position_id("short", "ZK/USDT", "short", T0 - 1)


def test_position_with_empty_amount_and_other_empty_columns_does_not_raise(reader, engine):
    engine.add_position("EUL/USDT", "long", amount=None, entry_price=None, entry_ms=None, version=None,
                        kline_cycle_count=None, mark_price=None, unrealized_pnl=None, updated_ms=T0 + 9,
                        timeframe_short=None, timeframe_long=None)
    engine.execute("UPDATE position SET version = NULL")
    row = reader.positions()[0]
    rec = views.position_record(row)
    assert (rec.qty, rec.max_qty, rec.avg_price) == (D("0"), D("0"), D("0"))        # 数量是空：按 0，可以「平掉此仓」
    assert (rec.open_time_ms, rec.open_time_estimated) == (None, True)
    assert (rec.stop_cycle, rec.version, rec.created_ms, rec.updated_ms) == (0, 0, T0 + 9, T0 + 9)
    assert rec.id == position_id("short", "EUL/USDT", "long", None)
    quote = views.position_quote(row)
    assert (quote.mark_price, quote.unrealized_pnl) == (None, None)
    view = api_views.position_view(rec, quote=quote, unconfirmed=False, stop_on_exchange=False)
    assert (view["qty"], view["mark_price"], view["unrealized_pnl"]) == ("0", None, None)
    engine.execute("UPDATE position SET updated_ms = NULL")
    bare = views.position_record(reader.positions()[0])
    assert (bare.created_ms, bare.updated_ms) == (0, 0)


def test_position_view_of_a_converted_record_has_the_thirty_existing_keys_in_order(reader, engine):
    engine.add_position("EUL/USDT", "long", stop_price=1.1, stop_order_id="7001", mark_price=1.6,
                        unrealized_pnl=1.0)
    row = reader.positions()[0]
    view = api_views.position_view(views.position_record(row), quote=views.position_quote(row), unconfirmed=False,
                                   stop_on_exchange=row["stop_order_id"] is not None)
    assert list(view) == POSITION_VIEW_KEYS and len(view) == 30
    assert (view["symbol"], view["side"], view["status"], view["ownership"]) == ("EULUSDT", "LONG", "managed",
                                                                               "strategy")
    assert (view["qty"], view["avg_price"], view["mark_price"], view["unrealized_pnl"]) == ("10.0", "1.5", "1.6",
                                                                                            "1.0")
    assert (view["protection_state"], view["stop_price"], view["has_stop_on_exchange"]) == ("system", "1.1", True)
    assert (view["has_unconfirmed_orders"], view["closing"]) == (False, False)
    json.dumps(api_views.jsonable(view))


def test_position_record_rejects_a_side_it_cannot_express():
    row = {"symbol": "EUL/USDT", "side": "sideways", "program": "short"}
    with pytest.raises(ValueError):
        views.position_record(row)


# ====================================================================== 账户有、引擎没记录的仓位


def test_untracked_record_field_by_field():
    item = {"symbol": "ZK/USDT:USDT", "side": "short", "contracts": 120.0, "notional": 6.5}
    rec = views.untracked_record(item, at_ms=T0)
    assert (rec.id, rec.symbol, rec.side) == (position_id("untracked", "ZK/USDT:USDT", "short", None), "ZKUSDT",
                                              PositionSide.SHORT)
    assert (rec.status, rec.ownership, rec.pending_reason) == (PositionStatus.PENDING, Ownership.NONE,
                                                               PendingReason.UNKNOWN_ORIGIN)
    assert (rec.qty, rec.max_qty, rec.avg_price, rec.protection_state) == (D("120.0"), D("120.0"), D("0"),
                                                                           ProtectionState.NONE)
    assert rec.origin_note.startswith("账户里有、引擎没有记录（名义价值 6.5 USDT，取自 ")
    assert "2026-12-02 20:00:00 UTC" in rec.origin_note and rec.origin_note.endswith(" 的账户快照）")
    assert (rec.version, rec.generation, rec.is_mixed, rec.pending_flags, rec.stale_stops) == (0, 1, False, [], [])
    assert (rec.open_time_ms, rec.open_time_estimated, rec.stop_price, rec.exit_ruleset, rec.signal_exit) == (
        None, True, None, None, False)
    view = api_views.position_view(rec, quote=None, unconfirmed=False, stop_on_exchange=None)
    assert list(view) == POSITION_VIEW_KEYS and (view["status"], view["ownership"]) == ("pending", "none")


def test_untracked_record_tolerates_empty_fields():
    rec = views.untracked_record({"symbol": None, "side": "long", "contracts": None, "notional": None}, at_ms=None)
    assert (rec.symbol, rec.side, rec.qty) == ("", PositionSide.LONG, D("0"))
    assert "名义价值 未知 USDT" in rec.origin_note and "时间未知" in rec.origin_note


def account_snapshot(positions: list[dict], untracked: Any, anomalies: Any = ()) -> EngineSnapshot:
    return EngineSnapshot(available=True, reason=None, read_ms=NOW, pointer=None, state={"heartbeat_ms": str(T0)},
                          positions=tuple(positions),
                          account={"id": 1, "ts_ms": T0, "equity": 1000.0, "available": 900.0,
                                   "untracked_positions": untracked, "anomalies": list(anomalies)})


EUL_LONG = {"symbol": "EUL/USDT", "side": "long", "program": "short", "stop_order_id": None}
ITEM_EUL_LONG = {"symbol": "EUL/USDT", "side": "long", "contracts": 10.0, "notional": 15.0}
ITEM_ZK_SHORT = {"symbol": "ZK/USDT", "side": "short", "contracts": 100.0, "notional": 5.0}


def test_untracked_item_that_the_engine_already_holds_is_dropped():
    snap = account_snapshot([EUL_LONG], [ITEM_EUL_LONG, ITEM_ZK_SHORT])
    assert views.untracked_items(snap) == [ITEM_ZK_SHORT]
    assert views.reconcile_status(snap) == "mismatch"
    fields = views.engine_state_fields(snap, now_ms=NOW, writer_status=good_status(), effective=None,
                                       active_model=Model.M1, kernel_boot_id="k1", bridge_dir="/b", max_symbols=30,
                                       leverage_cap=10.0)
    assert fields["counts"]["external"] == 1 and fields["reconcile"]["positions"]["status"] == "mismatch"


def test_all_untracked_items_held_and_no_anomalies_means_reconciled():
    zk_short = {"symbol": "ZK/USDT", "side": "short", "program": "short", "stop_order_id": None}
    snap = account_snapshot([EUL_LONG, zk_short], [ITEM_EUL_LONG, ITEM_ZK_SHORT])
    assert views.untracked_items(snap) == []
    assert views.reconcile_status(snap) == "ok"
    fields = views.engine_state_fields(snap, now_ms=NOW, writer_status=good_status(), effective=None,
                                       active_model=Model.M1, kernel_boot_id="k1", bridge_dir="/b", max_symbols=30,
                                       leverage_cap=10.0)
    assert fields["counts"]["external"] == 0
    assert fields["reconcile"]["positions"] == {"known": True, "last_ms": T0, "status": "ok"}
    with_anomaly = account_snapshot([EUL_LONG, zk_short], [ITEM_EUL_LONG], anomalies=["state_file_unreadable:ZK"])
    assert views.untracked_items(with_anomaly) == [] and views.reconcile_status(with_anomaly) == "mismatch"


def test_same_symbol_on_the_other_side_is_still_untracked():
    item_short = {"symbol": "EUL/USDT", "side": "short", "contracts": 3.0, "notional": 4.5}
    snap = account_snapshot([EUL_LONG], [item_short])
    assert views.untracked_items(snap) == [item_short]


def test_untracked_items_match_the_exchange_spelling_and_any_program():
    long_program = {"symbol": "EUL/USDT", "side": "long", "program": "long", "stop_order_id": None}
    item = {"symbol": "EUL/USDT:USDT", "side": "LONG", "contracts": 10.0, "notional": 15.0}
    assert views.untracked_items(account_snapshot([long_program], [item])) == []


def test_untracked_items_keep_entries_with_empty_symbol_or_side_and_drop_non_dicts():
    no_symbol = {"symbol": None, "side": "long", "contracts": 1.0, "notional": 1.0}
    no_side = {"symbol": "EUL/USDT", "side": None, "contracts": 1.0, "notional": 1.0}
    snap = account_snapshot([EUL_LONG], [no_symbol, "junk", 7, no_side, ITEM_EUL_LONG])
    assert views.untracked_items(snap) == [no_symbol, no_side]
    views.untracked_record(no_symbol, at_ms=T0)                                    # 保留的项换成记录时也不抛异常


def test_untracked_items_and_reconcile_status_without_an_account_snapshot():
    assert views.untracked_items(missing()) == [] and views.reconcile_status(missing()) is None
    bare = EngineSnapshot(available=True, reason=None, read_ms=NOW, pointer=None, positions=(EUL_LONG,))
    assert views.untracked_items(bare) == [] and views.reconcile_status(bare) is None
    assert views.untracked_items(account_snapshot([], "not-a-list")) == []
    assert views.reconcile_status(account_snapshot([], [])) == "ok"


async def test_facade_holdings_come_from_one_snapshot_and_never_overlap(bridge_dir, engine):
    engine.add_position("ZK/USDT", "short", origin="claimed")
    engine.add_position("EUL/USDT", "long")
    engine.add_account_snapshot(ts_ms=T0 + 30, untracked=[ITEM_ZK_SHORT, {"symbol": "TIA/USDT", "side": "long",
                                                                           "contracts": 2.0, "notional": 9.0}])
    clock = ManualClock(NOW)
    facade = facade_for(bridge_dir, clock)
    calls: list[int] = []
    real = facade.reader.snapshot
    facade.reader.snapshot = lambda: (calls.append(1), real())[1]
    rows, untracked = await facade.holdings()
    assert len(calls) == 1                                                         # 两项取自同一份快照
    assert [(rec.symbol, rec.side.value) for rec, _row in rows] == [("EULUSDT", "LONG"), ("ZKUSDT", "SHORT")]
    assert all(isinstance(rec, PositionRecord) and row["symbol"].endswith("/USDT") for rec, row in rows)
    assert [(rec.symbol, rec.side.value, rec.qty) for rec in untracked] == [("TIAUSDT", "LONG", D("2.0"))]
    held = {(rec.symbol, rec.side) for rec, _row in rows}
    assert not held & {(rec.symbol, rec.side) for rec in untracked}                # 互不重复
    assert "2026-12-02 20:00:00 UTC" in untracked[0].origin_note                   # at_ms 是那条账户快照的 ts_ms
    assert await facade.untracked() == untracked
    assert await facade.positions() == rows


async def test_facade_holdings_are_empty_when_the_ledger_cannot_be_read(bridge_dir):
    facade = facade_for(bridge_dir, ManualClock(NOW))
    assert await facade.holdings() == ([], [])
    assert await facade.positions() == [] and await facade.untracked() == []


async def test_facade_position_lookup_has_three_outcomes(bridge_dir, engine):
    engine.add_position("EUL/USDT", "long", entry_ms=T0 - 5, version=3)
    facade = facade_for(bridge_dir, ManualClock(NOW))
    wanted = position_id("short", "EUL/USDT", "long", T0 - 5)
    record, why = await facade.position_lookup(wanted)
    assert why is None and (record.id, record.symbol, record.version) == (wanted, "EULUSDT", 3)
    assert await facade.position_lookup(wanted + 1) == (None, None)
    engine.add_position("ZK/USDT", "short", entry_ms=T0 - 6)                       # 不等缓存：现读
    found, why = await facade.position_lookup(position_id("short", "ZK/USDT", "short", T0 - 6))
    assert why is None and found.symbol == "ZKUSDT"
    write_pointer(bridge_dir, boot_id="boot-other")
    assert await facade.position_lookup(wanted) == (None, "pointer_mismatch")


async def test_facade_link_and_note_and_start_checks(bridge_dir, engine):
    clock = ManualClock(NOW)
    writer = SimpleNamespace(status=good_status())
    facade = facade_for(bridge_dir, clock, writer=writer)
    assert await facade.link() == ("ok", None)
    assert await facade.note() == {"link": "ok", "mode": "dry", "as_of_ms": T0, "reason": None}
    checks, snap = await facade.start_checks(Model.M1)
    assert snap.available and snap.pointer.boot_id == "boot-a"
    assert [c["name"] for c in checks] == CHECK_NAMES and all(c["ok"] for c in checks)
    engine.set_state("model", "m2")                                                 # 自检和链路都是现读，不等缓存
    checks, _snap = await facade.start_checks(Model.M1)
    assert [c["name"] for c in checks if not c["ok"]] == ["engine_model"]
    clock.advance(70_000)
    link, reason = await facade.link()
    assert link == "lost" and "秒没有更新" in reason
    (bridge_dir / "engine_current.json").unlink()
    assert await facade.link() == ("missing", "pointer_missing")
    checks, snap = await facade.start_checks(Model.M1)
    assert not snap.available and checks[0] == {"name": "engine_ledger", "ok": False,
                                                "detail": "读不到引擎账本（pointer_missing）"}


async def test_facade_per_position_rows_is_the_pure_function(bridge_dir):
    facade = facade_for(bridge_dir, ManualClock(NOW))
    ack = {"status": "ok", "per_position": [{"symbol": "EULUSDT", "side": "long", "result": "closed"}]}
    assert await facade.per_position_rows(ack, []) == views.close_all_rows(ack, [])
    assert await facade.per_position_rows(None, []) == []


# ====================================================================== 逐笔


def test_trade_record_field_by_field(reader, engine):
    trade_id = engine.add_trade("EUL/USDT", "long", exit_ms=T0, model="m1", origin="strategy", amount=10.0,
                                entry_price=1.5, entry_ms=T0 - HALF_HOUR_MS, exit_price=1.6, exit_reason="signal",
                                gross_pnl=1.0, fee=0.012, net_pnl=0.988, pnl_is_estimate=0, mode="live")
    row = reader.trades()[0][0]
    rec = views.trade_record(row)
    assert isinstance(rec, TradeRecord)
    expected = {
        "id": trade_id, "position_id": position_id("short", "EUL/USDT", "long", T0 - HALF_HOUR_MS),
        "symbol": "EULUSDT", "side": PositionSide.LONG, "ownership": Ownership.STRATEGY, "model": "m1",
        "is_mixed": False, "open_ms": T0 - HALF_HOUR_MS, "close_ms": T0, "open_time_estimated": False,
        "max_qty": D("10.0"), "open_avg": D("1.5"), "close_avg": D("1.6"), "open_notional": D("15.00"),
        "gross_pnl": D("1.0"), "fees": D("0.012"), "funding": D("0"), "net_pnl": D("0.988"), "entry_reason": "",
        "exit_reason": ExitReason.SIGNAL, "list_snapshot_id": None, "list_direction": None, "list_score": None,
    }
    assert dataclasses.asdict(rec) == expected
    assert {f.name for f in dataclasses.fields(TradeRecord)} == set(expected)
    assert views.trade_extras(row) == {"pnl_is_estimate": False, "engine_exit_reason": "signal", "mode": "live",
                                       "program": "short",
                                       # 第二阶段 22 个键：旧账本的扩展列都是空；cost_basis 按 pnl_is_estimate 判
                                       **{key: None for key in TRADE_EXTRA_S2_KEYS},
                                       "fee_known": False, "funding_known": False, "cost_basis": "actual"}


def test_trade_position_id_equals_the_id_the_position_had_while_open(reader, engine):
    engine.add_position("EUL/USDT", "long", entry_ms=T0 - 99)
    engine.add_trade("EUL/USDT", "long", exit_ms=T0, entry_ms=T0 - 99)
    assert views.trade_record(reader.trades()[0][0]).position_id == views.position_record(reader.positions()[0]).id


def test_dry_run_trade_with_empty_fee_and_other_empty_columns(reader, engine):
    engine.add_trade("ZK/USDT", "short", exit_ms=T0, origin="claimed", model="m2", amount=None, entry_price=None,
                     entry_ms=None, exit_price=None, gross_pnl=None, fee=None, net_pnl=None, pnl_is_estimate=1)
    row = reader.trades()[0][0]
    rec = views.trade_record(row)
    assert (rec.side, rec.ownership, rec.model) == (PositionSide.SHORT, Ownership.TAKEOVER, "m2")
    assert (rec.open_ms, rec.open_time_estimated, rec.max_qty) == (None, True, D("0"))
    assert (rec.open_avg, rec.close_avg, rec.open_notional) == (None, None, None)
    assert (rec.gross_pnl, rec.fees, rec.funding, rec.net_pnl) == (D("0"), D("0"), D("0"), D("0"))
    assert views.trade_extras(row)["pnl_is_estimate"] is True
    engine.add_trade("ZK/USDT", "short", exit_ms=T0 + 1, gross_pnl=-2.5, fee=None, net_pnl=None)
    newest = views.trade_record(reader.trades()[0][0])
    assert (newest.gross_pnl, newest.net_pnl) == (D("-2.5"), D("-2.5"))             # 净盈亏是空：取毛盈亏


@pytest.mark.parametrize("engine_reason, expected", [
    ("signal", ExitReason.SIGNAL), ("reverse", ExitReason.REVERSE), ("stop", ExitReason.STOP),
    ("correction", ExitReason.SIGNAL), ("web_command", ExitReason.MANUAL), ("close_all", ExitReason.CLOSE_ALL),
    ("external", ExitReason.EXTERNAL), ("something_new", ExitReason.UNKNOWN), (None, ExitReason.UNKNOWN),
])
def test_trade_exit_reason_mapping(engine_reason, expected):
    row = {"id": 1, "symbol": "EUL/USDT", "side": "long", "program": "short", "model": "m1", "origin": "strategy",
           "amount": 1.0, "entry_price": 1.0, "entry_ms": T0, "exit_price": 1.0, "exit_ms": T0 + 1,
           "exit_reason": engine_reason, "gross_pnl": 0.0, "fee": None, "net_pnl": 0.0, "pnl_is_estimate": 1,
           "mode": "dry"}
    assert views.trade_record(row).exit_reason is expected
    assert views.trade_extras(row)["engine_exit_reason"] == engine_reason


def test_trade_without_exit_time_is_dropped_with_a_warning(caplog):
    row = {"id": 9, "symbol": "EUL/USDT", "side": "long", "program": "short", "exit_ms": None}
    with caplog.at_level("WARNING"):
        assert views.trade_record(row) is None
    assert any("9" in record.getMessage() for record in caplog.records)
    assert views.trade_record({"id": 10, "symbol": "EUL/USDT", "side": "up", "program": "short", "exit_ms": T0}) is None


def test_trade_view_of_a_converted_record_has_the_twenty_five_existing_keys(reader, engine):
    engine.add_trade("EUL/USDT", "long", exit_ms=T0)
    row = reader.trades()[0][0]
    view = trade_view(views.trade_record(row))
    assert list(view) == TRADE_VIEW_KEYS and len(view) == 25
    assert view["duration_ms"] == HALF_HOUR_MS and view["return_pct"] == D("1.0") / D("15.00")
    item = {**view, **views.trade_extras(row)}                                       # /trades 每项在 25 个键之后多四个
    assert list(item)[25:] == ["pnl_is_estimate", "engine_exit_reason", "mode", "program",
                               # 第二阶段 22 个键里 entry_reason、funding 原有 25 个键里已有：合并后留在原位、取 trade_extras 的值
                               *[key for key in TRADE_EXTRA_S2_KEYS if key not in TRADE_VIEW_KEYS]]
    assert list(views.trade_extras(row)) == ["pnl_is_estimate", "engine_exit_reason", "mode", "program",
                                             *TRADE_EXTRA_S2_KEYS]                   # trade_extras 本身 26 个键
    json.dumps(api_views.jsonable(item))


def test_ledger_stats_accept_converted_records(reader, engine):
    engine.add_trade("EUL/USDT", "long", exit_ms=T0, model="m1", gross_pnl=1.0, net_pnl=1.0)
    engine.add_trade("ZK/USDT", "short", exit_ms=T0 + 1, model="m2", origin="claimed", gross_pnl=-0.5, net_pnl=-0.5)
    engine.add_trade("TIA/USDT", "long", exit_ms=T0 + 2, model="m1", amount=None, entry_ms=None, gross_pnl=None,
                     net_pnl=None)
    records = [views.trade_record(row) for row in reader.trades_in_window()]
    for group_by in ledger_stats.GROUP_BY:
        result = ledger_stats.grouped(records, group_by)
        assert list(result) == ["overall", "groups", "mixed"]
        json.dumps(api_views.jsonable(result))
    by_model = ledger_stats.grouped(records, "model")
    assert by_model["overall"]["count"] == 3 and by_model["overall"]["net_pnl"] == D("0.5")
    assert [g["key"] for g in by_model["groups"]] == ["m1", "m2"] and by_model["mixed"]["count"] == 0
    assert [g["key"] for g in ledger_stats.grouped(records, "ownership")["groups"]] == ["strategy", "takeover"]
    assert ledger_stats.grouped([], "model")["overall"]["count"] == 0                # 账本读不到时：对空表的统计


# ====================================================================== 下单记录、止损单


def order_rows(reader, engine, *rows: dict) -> list[dict]:
    for row in rows:
        engine.add_order(row)
    return list(reversed(reader.order_events()))


def test_order_item_accepts_the_four_row_shapes(reader, engine):
    rows = order_rows(reader, engine,
                      order_row_open("EUL/USDT", position_side="LONG", ts_ms=T0 + 1, client_order_id="o-1"),
                      order_row_close("EUL/USDT", position_side="SHORT", ts_ms=T0 + 2, client_order_id="c-1"),
                      order_row_stop_place("EUL/USDT", ts_ms=T0 + 3, ref_price=1.4, client_order_id="s-1"),
                      order_row_stop_cancel("EUL/USDT", ts_ms=T0 + 4))
    opened, closed, placed, cancelled = [views.order_item(row) for row in rows]
    for item in (opened, closed, placed, cancelled):
        assert list(item) == ORDER_ITEM_KEYS + ORDER_ITEM_S2_KEYS and len(item) == 21 and item["intent_id"] is None
        json.dumps(item)
    assert opened == {"client_order_id": "o-1", "intent_id": None, "purpose": "open", "symbol": "EULUSDT",
                      "side": "BUY", "position_side": "LONG", "kind": "open", "order_type": "MARKET", "qty": "10.0",
                      "filled_qty": None, "avg_price": None, "trigger_price": None, "state": "FILLED",
                      "raw_status": "dry", "sent_ms": T0 + 1, "updated_ms": T0 + 1,
                      "ref_price": None, "exchange_order_id": None, "reason": "signal", "exchange_status": None,
                      "verify_result": None}
    assert (closed["purpose"], closed["kind"], closed["order_type"], closed["side"], closed["position_side"],
            closed["state"]) == ("close", "close", "MARKET", "BUY", "SHORT", "FILLED")
    assert (placed["purpose"], placed["kind"], placed["order_type"], placed["trigger_price"], placed["state"],
            placed["side"]) == ("stop", "stop_place", "STOP_MARKET", "1.4", "ACKNOWLEDGED", "SELL")
    assert (cancelled["purpose"], cancelled["kind"], cancelled["order_type"], cancelled["state"]) == (
        "stop", "stop_cancel", "STOP_MARKET", "CANCELLED")
    assert (cancelled["side"], cancelled["position_side"], cancelled["qty"]) == (None, None, None)
    assert (cancelled["symbol"], cancelled["client_order_id"], cancelled["trigger_price"]) == ("EULUSDT", None, None)


def test_order_item_with_empty_symbol_and_the_dry_run_failure(reader, engine):
    rows = order_rows(reader, engine, order_row_stop_cancel(None, ts_ms=T0 + 1),
                      order_row_dry_error("EUL/USDT", ts_ms=T0 + 2))
    no_symbol, failed = [views.order_item(row) for row in rows]
    assert (no_symbol["symbol"], no_symbol["side"], no_symbol["position_side"], no_symbol["qty"]) == (None,) * 4
    assert failed["state"] == "REJECTED"                                             # result 是 dry，error 非空
    assert failed["raw_status"] == "dry: InsufficientFunds: margin is insufficient"


@pytest.mark.parametrize("result, error, category, state, raw_status", [
    ("failed", None, "open", "REJECTED", "failed"),
    ("failed", "boom", "close", "REJECTED", "failed: boom"),
    ("ok", None, "open", "FILLED", "ok"),
    ("ok", None, "close", "FILLED", "ok"),
    ("ok", None, "stop_place", "ACKNOWLEDGED", "ok"),
    ("ok", None, "stop_cancel", "CANCELLED", "ok"),
    ("dry", "", "open", "FILLED", "dry"),
    ("ok", None, "something_else", None, "ok"),
    ("pending", None, "open", None, "pending"),
    (None, None, None, None, None),
    (None, "lost", "open", "REJECTED", "None: lost"),
])
def test_order_item_state_rules(result, error, category, state, raw_status):
    item = views.order_item({"id": 1, "ts_ms": T0, "category": category, "result": result, "error": error})
    assert (item["state"], item["raw_status"]) == (state, raw_status)


def test_order_item_of_an_entirely_empty_row_is_all_null():
    item = views.order_item({})
    assert list(item) == ORDER_ITEM_KEYS + ORDER_ITEM_S2_KEYS and set(item.values()) == {None}
    odd = views.order_item({"category": "open", "side": "hold", "position_side": "BOTH", "avg_price": 1.25,
                            "filled": 3.0, "req_amount": 3.0, "ref_price": 9.9})
    assert (odd["side"], odd["position_side"], odd["trigger_price"]) == (None, None, None)
    assert (odd["qty"], odd["filled_qty"], odd["avg_price"]) == ("3.0", "3.0", "1.25")


def test_stop_order_item_has_the_fourteen_existing_keys(reader, engine):
    engine.add_position("EUL/USDT", "long", amount=10.0, stop_price=1.4, stop_order_id="7001", updated_ms=T0 + 5)
    engine.add_position("ZK/USDT", "short", amount=None, stop_price=None, stop_order_id="7002", updated_ms=None)
    long_item, short_item = [views.stop_order_item(row) for row in reader.positions()]
    assert list(long_item) == ALGO_ITEM_KEYS and len(long_item) == 14
    assert long_item == {"client_algo_id": None, "algo_id": "7001", "symbol": "EULUSDT", "side": "SELL",
                         "position_side": "LONG", "algo_type": "STOP_MARKET", "trigger_price": "1.4",
                         "working_type": None, "close_position": False, "qty": "10.0", "raw_status": None,
                         "actual_order_id": None, "created_ms": None, "updated_ms": T0 + 5}
    assert (short_item["side"], short_item["position_side"], short_item["qty"], short_item["trigger_price"],
            short_item["updated_ms"]) == ("BUY", "SHORT", None, None, None)


# ====================================================================== K 线上的止损线和 DMR 曲线


def stop_row(row_id: int, ts_ms: int, price: float, symbol: str = "EUL/USDT", side: str = "long") -> dict:
    return {"id": row_id, "symbol": symbol, "side": side, "program": "short", "stop_price": price, "ts_ms": ts_ms}


def mark_row(row_id: int, entry_ms: int, exit_ms: int, symbol: str = "EUL/USDT", side: str = "long") -> dict:
    return {"id": row_id, "symbol": symbol, "side": side, "program": "short", "entry_price": 1.5,
            "entry_ms": entry_ms, "exit_price": 1.6, "exit_ms": exit_ms, "exit_reason": "stop"}


def test_stop_segments_of_an_open_position_end_with_an_open_segment():
    position = {"symbol": "EUL/USDT", "side": "long", "program": "short", "entry_ms": T0}
    segments = views.stop_segments([stop_row(2, T0 + 200, 1.45), stop_row(1, T0 + 100, 1.4)], [], [position])
    pid = position_id("short", "EUL/USDT", "long", T0)
    assert segments == [{"position_id": pid, "price": "1.4", "from_ms": T0 + 100, "to_ms": T0 + 200},
                        {"position_id": pid, "price": "1.45", "from_ms": T0 + 200, "to_ms": None}]


def test_stop_segments_are_not_cut_by_the_extra_trade_of_a_partial_close():
    # 同一笔仓：T0 开，T0+300 部分平仓（多出一条 entry_ms 相同的逐笔），T0+900 全部平掉
    trades = [mark_row(1, T0, T0 + 300), mark_row(2, T0, T0 + 900)]
    stops = [stop_row(1, T0 + 100, 1.4), stop_row(2, T0 + 500, 1.45), stop_row(3, T0 + 700, 1.5)]
    segments = views.stop_segments(stops, trades, [])
    pid = position_id("short", "EUL/USDT", "long", T0)
    assert segments == [{"position_id": pid, "price": "1.4", "from_ms": T0 + 100, "to_ms": T0 + 500},
                        {"position_id": pid, "price": "1.45", "from_ms": T0 + 500, "to_ms": T0 + 700},
                        {"position_id": pid, "price": "1.5", "from_ms": T0 + 700, "to_ms": T0 + 900}]


def test_stop_segments_of_a_still_open_position_are_not_cut_by_its_partial_close():
    # 这笔仓 T0 开、T0+300 部分平仓（逐笔里多出一条 entry_ms 相同的行），现在还开着：止损线不在部分平仓那一刻截断，
    # 最后一段是开着的（to_ms 是 None），不是「到部分平仓为止」
    position = {"symbol": "EUL/USDT", "side": "long", "program": "short", "entry_ms": T0}
    trades = [mark_row(1, T0, T0 + 300)]
    stops = [stop_row(1, T0 + 100, 1.4), stop_row(2, T0 + 500, 1.45)]
    pid = position_id("short", "EUL/USDT", "long", T0)
    assert views.stop_segments(stops, trades, [position]) == [
        {"position_id": pid, "price": "1.4", "from_ms": T0 + 100, "to_ms": T0 + 500},
        {"position_id": pid, "price": "1.45", "from_ms": T0 + 500, "to_ms": None}]
    # 只有部分平仓之前的那一条止损记录时也一样：这笔仓还开着，这一段没有结束
    assert views.stop_segments(stops[:1], trades, [position]) == [
        {"position_id": pid, "price": "1.4", "from_ms": T0 + 100, "to_ms": None}]


def test_stop_segments_separate_a_closed_position_from_the_one_reopened_later():
    trades = [mark_row(1, T0, T0 + 400)]
    position = {"symbol": "EUL/USDT", "side": "long", "program": "short", "entry_ms": T0 + 1000}
    other_side = {"symbol": "EUL/USDT", "side": "short", "program": "short", "entry_ms": T0 + 50}
    stops = [stop_row(1, T0 + 100, 1.4), stop_row(2, T0 + 1200, 1.7), stop_row(3, T0 + 150, 1.9, side="short")]
    segments = views.stop_segments(stops, trades, [position, other_side])
    old, new = position_id("short", "EUL/USDT", "long", T0), position_id("short", "EUL/USDT", "long", T0 + 1000)
    short = position_id("short", "EUL/USDT", "short", T0 + 50)
    assert segments == [{"position_id": old, "price": "1.4", "from_ms": T0 + 100, "to_ms": T0 + 400},
                        {"position_id": short, "price": "1.9", "from_ms": T0 + 150, "to_ms": None},
                        {"position_id": new, "price": "1.7", "from_ms": T0 + 1200, "to_ms": None}]


def test_stop_segments_tolerate_empty_columns():
    assert views.stop_segments([], [], []) == []
    stops = [stop_row(1, T0 + 100, 1.4), {"id": 2, "symbol": "EUL/USDT", "side": "long", "program": "short",
                                          "stop_price": None, "ts_ms": T0 + 200},
             {"id": 3, "symbol": "EUL/USDT", "side": "long", "program": "short", "stop_price": 1.2, "ts_ms": None}]
    trades = [{"id": 1, "symbol": "EUL/USDT", "side": "long", "program": "short", "entry_ms": None,
               "exit_ms": None}]
    segments = views.stop_segments(stops, trades, [])
    assert [(seg["price"], seg["from_ms"], seg["to_ms"]) for seg in segments] == [("1.4", T0 + 100, T0 + 200)]


def point(cycle_id: int, trigger_ms: int, value: float | None) -> dict:
    return {"cycle_id": cycle_id, "trigger_ms": trigger_ms, "value": value}


def test_dmr_series_puts_one_point_on_each_bar_and_none_where_there_is_no_data():
    bars = [T0, T0 + HALF_HOUR_MS, T0 + 2 * HALF_HOUR_MS]
    series = views.ledger_dmr_series(bars, [point(1, T0, 0.11), point(3, T0 + 2 * HALF_HOUR_MS, -0.33)], HALF_HOUR_MS)
    assert series == [[T0, 0.11], [T0 + HALF_HOUR_MS, None], [T0 + 2 * HALF_HOUR_MS, -0.33]]
    assert len(series) == len(bars)
    assert views.ledger_dmr_series(bars, [], HALF_HOUR_MS) == [[t, None] for t in bars]
    assert views.ledger_dmr_series([], [point(1, T0, 0.1)], HALF_HOUR_MS) == []


def test_dmr_series_takes_the_highest_cycle_when_several_points_fall_on_one_bar():
    two_hours = 4 * HALF_HOUR_MS
    points = [point(12, T0 + HALF_HOUR_MS, 0.2), point(14, T0 + 3 * HALF_HOUR_MS, 0.4),
              point(13, T0 + 2 * HALF_HOUR_MS, 0.3), point(11, T0, 0.1), point(15, T0 + two_hours + 7, 0.5)]
    series = views.ledger_dmr_series([T0, T0 + two_hours], points, two_hours)
    assert series == [[T0, 0.4], [T0 + two_hours, 0.5]]                             # 一根长周期 K 线里取轮次号最大的


def test_dmr_series_drops_points_outside_the_returned_bars_and_unusable_points():
    bars = [T0, T0 + HALF_HOUR_MS]
    points = [point(1, T0 - HALF_HOUR_MS, 9.0), point(2, T0 + 5, 0.2), point(3, T0 + 2 * HALF_HOUR_MS, 9.0),
              point(4, T0 + HALF_HOUR_MS, None), {"cycle_id": 5, "trigger_ms": None, "value": 9.0}]
    assert views.ledger_dmr_series(bars, points, HALF_HOUR_MS) == [[T0, 0.2], [T0 + HALF_HOUR_MS, None]]
    assert views.ledger_dmr_series(bars, points, 0) == [[T0, None], [T0 + HALF_HOUR_MS, None]]


# ====================================================================== 一键全平的逐仓明细


def held(symbol: str, side: str, entry_ms: int = T0) -> PositionRecord:
    return views.position_record({"symbol": symbol, "side": side, "program": "short", "entry_ms": entry_ms,
                                  "amount": 1.0})


def test_close_all_rows_translate_the_five_results():
    eul, zk, tia = held("EUL/USDT", "long"), held("ZK/USDT", "short"), held("TIA/USDT", "long")
    ack = {"status": "partial", "per_position": [
        {"symbol": "EULUSDT", "side": "long", "result": "closed", "order_id": "dry-1", "reason": None,
         "remaining_amount": 0.0},
        {"symbol": "ZKUSDT", "side": "short", "result": "already_flat", "order_id": None, "reason": None,
         "remaining_amount": None},
        {"symbol": "TIAUSDT", "side": "long", "result": "failed", "order_id": None, "reason": "close_order_rejected",
         "remaining_amount": 2.0},
        {"symbol": "PYTHUSDT", "side": "long", "result": "skipped", "order_id": None, "reason": "no_engine_record",
         "remaining_amount": None},
    ]}
    rows = views.close_all_rows(ack, [eul, zk, tia])
    assert [list(row) for row in rows] == [["position_id", "symbol", "side", "result", "detail", "order_id",
                                           "remaining_amount"]] * 4
    assert rows[0] == {"position_id": eul.id, "symbol": "EULUSDT", "side": "LONG", "result": "closed", "detail": "",
                       "order_id": "dry-1", "remaining_amount": 0.0}
    assert (rows[1]["position_id"], rows[1]["side"], rows[1]["result"]) == (zk.id, "SHORT", "closed_externally")
    assert (rows[2]["position_id"], rows[2]["result"], rows[2]["detail"], rows[2]["remaining_amount"]) == (
        tia.id, "failed", "close_order_rejected", 2.0)
    assert (rows[3]["position_id"], rows[3]["symbol"], rows[3]["side"], rows[3]["result"], rows[3]["detail"]) == (
        None, "PYTHUSDT", "LONG", "skipped", "no_engine_record")       # 和预览时的持仓对不上：编号是空
    json.dumps(rows)


def test_close_all_rows_without_an_ack_mark_every_included_position_unknown():
    eul, zk = held("EUL/USDT", "long"), held("ZK/USDT", "short")
    assert views.close_all_rows(None, [eul, zk]) == [
        {"position_id": eul.id, "symbol": "EULUSDT", "side": "LONG", "result": "unknown", "detail": "没有收到引擎回执",
         "order_id": None, "remaining_amount": None},
        {"position_id": zk.id, "symbol": "ZKUSDT", "side": "SHORT", "result": "unknown", "detail": "没有收到引擎回执",
         "order_id": None, "remaining_amount": None},
    ]
    assert views.close_all_rows(None, []) == []


def test_close_all_rows_with_an_empty_side_or_no_match_have_no_position_id():
    eul = held("EUL/USDT", "long")
    ack = {"per_position": [
        {"symbol": "EULUSDT", "side": None, "result": "failed", "reason": "internal_error"},
        {"symbol": "EULUSDT", "side": "short", "result": "closed"},
        {"symbol": "EUL/USDT:USDT", "side": "LONG", "result": "closed"},
        "junk",
    ]}
    rows = views.close_all_rows(ack, [eul])
    assert [(row["position_id"], row["symbol"], row["side"]) for row in rows] == [
        (None, "EULUSDT", None), (None, "EULUSDT", "SHORT"), (eul.id, "EULUSDT", "LONG")]
    assert views.close_all_rows(ack, []) [0]["position_id"] is None                  # 重启后的收尾：没有预览时的持仓可对
    assert views.close_all_rows({"status": "ok"}, [eul]) == []
    assert views.close_all_rows({"per_position": "x"}, [eul]) == []


# ====================================================================== 名单：状态条、名单页、任务页


def content_of(members: list[dict], *, valid: bool = True, reason: Any = None, malformed: Any = ()) -> dict:
    return {"valid": valid, "reason": reason, "business_date": "2026-12-02", "valid_until_ms": T0 + 600_000,
            "members": members, "_malformed": list(malformed)}


MEMBER_A = {"symbol": "EULUSDT", "first_selected_ms": T0 - 3000, "direction": "LONG", "score": 70.5}
MEMBER_B = {"symbol": "ZKUSDT", "first_selected_ms": T0 - 2000, "direction": "SHORT", "score": 61.0}
VIEW = SimpleNamespace(fetched_ms=T0 - 10, rejected=(("DOGE", "不在交易所清单里"),))


def test_list_fields_have_the_five_existing_keys():
    fields = views.list_fields(content_of([MEMBER_A, MEMBER_B]), VIEW)
    assert fields == {"known": True, "valid": True, "reason": "", "member_count": 2, "valid_until_ms": T0 + 600_000}
    assert list(fields) == ["known", "valid", "reason", "member_count", "valid_until_ms"]
    transient = views.list_fields(content_of([MEMBER_A], reason="接口不可达：timeout"), VIEW)
    assert (transient["valid"], transient["reason"]) == (True, "接口不可达：timeout")   # 还有效，但最近一次没拉到
    absent = views.list_fields({"valid": False, "reason": "list_sync_unavailable", "business_date": None,
                                "valid_until_ms": 0, "members": [], "_malformed": []}, None)
    assert absent == {"known": False, "valid": False, "reason": "list_sync_unavailable", "member_count": 0,
                      "valid_until_ms": 0}


def latest(symbol: str, cycle_id: int, **cols: Any) -> dict:
    row = {"id": cycle_id * 10, "cycle_id": cycle_id, "symbol": symbol, "program": "short", "timeframe": "30m",
           "timeframe_long": "2h", "group_no": 1, "in_list": 1, "started_ms": T0, "fetch_delay_ms": 10,
           "duration_ms": 300, "prev_dmr": 0.05, "dmr": 0.1, "long_dmr": 0.2, "long_trend": "up",
           "cross_signal": None, "final_signal": None, "signal": None, "source": None, "action": "none",
           "permit": None, "permit_reason": None, "error": None}
    row.update(cols)
    return row


def test_watchlist_view_shape_and_avoid_reason_only_from_the_latest_finished_cycle():
    position = {"symbol": "ZK/USDT", "side": "short", "program": "short"}
    rows = [latest("EUL/USDT", 7, permit="denied", permit_reason="gate_closed"),
            latest("ZK/USDT", 6, permit="denied", permit_reason="no_slot")]          # 上一轮的拦截原因：不用
    view = views.watchlist_view(content_of([MEMBER_A, MEMBER_B], malformed=[("BADUSDT", "缺少首次入选时间")]), VIEW,
                                position_rows=[position], latest_rows=rows, finished_cycle_id=7)
    assert list(view) == ["valid", "reason", "fetched_ms", "valid_until_ms", "business_date", "members", "rejected",
                          *WATCHLIST_S2_TOP]
    assert (view["valid"], view["reason"], view["fetched_ms"], view["valid_until_ms"], view["business_date"]) == (
        True, "", T0 - 10, T0 + 600_000, "2026-12-02")
    assert view["members"] == [
        {"symbol": "EULUSDT", "direction": "LONG", "score": "70.5", "first_selected_ms": T0 - 3000, "held": False,
         "avoid_reason": "gate_closed", **MEMBER_S2_EMPTY},
        {"symbol": "ZKUSDT", "direction": "SHORT", "score": "61", "first_selected_ms": T0 - 2000, "held": True,
         "avoid_reason": None, **MEMBER_S2_EMPTY},
    ]
    assert view["rejected"] == [{"code": "DOGE", "reason": "不在交易所清单里"},
                                {"code": "BADUSDT", "reason": "缺少首次入选时间"}]
    json.dumps(view)


@pytest.mark.parametrize("cols, expected", [
    ({"permit": "denied", "permit_reason": "leverage_cap"}, "leverage_cap"),
    ({"permit": "granted", "action": "error", "error": "fetch_failed"}, "fetch_failed"),
    ({"action": "skipped", "error": "stale_bar"}, "stale_bar"),
    ({"permit": "granted", "action": "open", "error": None}, None),
    ({"action": "none", "error": "ignored text"}, None),
])
def test_avoid_reason_rules(cols, expected):
    def avoid(finished: int | None, rows: list[dict]) -> Any:
        view = views.watchlist_view(content_of([MEMBER_A]), VIEW, position_rows=[], latest_rows=rows,
                                    finished_cycle_id=finished)
        return view["members"][0]["avoid_reason"]

    assert avoid(7, [latest("EUL/USDT", 7, **cols)]) == expected
    assert avoid(8, [latest("EUL/USDT", 7, **cols)]) is None                         # 不是最近完成的那一轮
    assert avoid(None, [latest("EUL/USDT", 7, **cols)]) is None
    assert avoid(7, []) is None


def test_watchlist_view_when_the_ledger_cannot_be_read_or_there_is_no_list_sync():
    view = views.watchlist_view(content_of([MEMBER_A], valid=False, reason="business_date_not_today"), VIEW,
                                position_rows=[], latest_rows=[], finished_cycle_id=None)
    assert (view["valid"], view["reason"]) == (False, "business_date_not_today")
    assert [(m["held"], m["avoid_reason"]) for m in view["members"]] == [(False, None)]
    absent = views.watchlist_view({"valid": False, "reason": "list_sync_unavailable", "business_date": None,
                                   "valid_until_ms": 0, "members": [], "_malformed": []}, None, position_rows=[],
                                  latest_rows=[], finished_cycle_id=None)
    assert (absent["fetched_ms"], absent["members"], absent["rejected"]) == (None, [], [])


def test_symbols_view_is_the_union_of_list_holdings_and_recent_cycles():
    positions = [
        {"symbol": "TIA/USDT", "side": "long", "program": "short", "amount": 4.0, "entry_price": 2.5,
         "entry_ms": T0 - 50, "origin": "claimed", "timeframe_short": "30m", "timeframe_long": "2h",
         "stop_price": 2.2, "stop_order_id": "7003", "kline_cycle_count": 8, "version": 5, "updated_ms": T0 + 3},
        {"symbol": "ZK/USDT", "side": "short", "program": "short", "amount": None, "entry_price": None,
         "entry_ms": None, "origin": "strategy", "timeframe_short": "30m", "timeframe_long": "2h",
         "stop_price": None, "stop_order_id": None, "kline_cycle_count": None, "version": 1, "updated_ms": None},
    ]
    rows = [latest("APR/USDT", 5, action="close"), latest("EUL/USDT", 7, dmr=0.25, prev_dmr=-0.01)]
    cycle = {"cycle_id": 7, "program": "short", "timeframe": "30m", "trigger_ms": T0, "started_ms": T0 + 2000,
             "finished_ms": T0 + 12_000, "symbols": 3, "ok": 3, "errors": 0, "skipped": 0, "opens": 1, "closes": 0,
             "settings_version": 4, "business_date": "2026-12-02", "model": "m1", "mode": "dry", "note": None}
    view = views.symbols_view(content_of([MEMBER_A, MEMBER_B]), position_rows=positions, latest_rows=rows,
                              cycle=cycle)
    assert list(view) == ["items", "cycle"]
    assert [item["symbol"] for item in view["items"]] == ["EULUSDT", "ZKUSDT", "APRUSDT", "TIAUSDT"]
    eul, zk, apr, tia = view["items"]
    assert list(eul) == ["symbol", "in_list", "first_selected_ms", "direction", "score", "held", "position", "last",
                         *SYMBOL_ITEM_S2_KEYS]
    assert (eul["in_list"], eul["first_selected_ms"], eul["direction"], eul["score"], eul["held"],
            eul["position"]) == (True, T0 - 3000, "LONG", "70.5", False, None)
    assert list(eul["last"]) == LAST_KEYS and (eul["last"]["cycle_id"], eul["last"]["dmr"],
                                               eul["last"]["prev_dmr"]) == (7, 0.25, -0.01)
    assert (zk["held"], zk["last"]) == (True, None)
    assert zk["position"] == {"position_id": position_id("short", "ZK/USDT", "short", None), "side": "SHORT",
                              "qty": "0", "avg_price": "0", "stop_price": None, "stop_on_exchange": False,
                              "stop_cycle": None, "ownership": "strategy", "timeframe_short": "30m",
                              "timeframe_long": "2h", "version": 1, "updated_ms": None}
    assert (apr["in_list"], apr["first_selected_ms"], apr["direction"], apr["score"], apr["held"]) == (
        False, None, None, None, False)
    assert apr["last"]["cycle_id"] == 5 and apr["last"]["action"] == "close"
    assert tia["position"] == {"position_id": position_id("short", "TIA/USDT", "long", T0 - 50), "side": "LONG",
                               "qty": "4.0", "avg_price": "2.5", "stop_price": "2.2", "stop_on_exchange": True,
                               "stop_cycle": 8, "ownership": "takeover", "timeframe_short": "30m",
                               "timeframe_long": "2h", "version": 5, "updated_ms": T0 + 3}
    assert list(view["cycle"]) == CYCLE_KEYS and view["cycle"]["duration_ms"] == 10_000
    json.dumps(view)
    empty = views.symbols_view(content_of([]), position_rows=[], latest_rows=[], cycle=None)
    assert empty == {"items": [], "cycle": None}


def test_symbol_detail_view_and_fill_item(reader, engine):
    cycle_id = engine.add_cycle(trigger_ms=T0)
    engine.add_symbol_cycle(cycle_id, "EUL/USDT", dmr=0.3)
    engine.add_order(order_row_open("EUL/USDT", ts_ms=T0 + 1))
    engine.add_order(order_row_stop_cancel("EUL/USDT", ts_ms=T0 + 2))
    engine.add_gate_event(reason="no_slot", symbol="EUL/USDT", ts_ms=T0 + 3, cycle_id=cycle_id, detail="30/30")
    engine.add_fill("EUL/USDT", exchange_trade_id="t-1", ts_ms=T0 + 4, side="sell", position_side="LONG",
                    realized_pnl=None)
    detail = views.symbol_detail_view("EULUSDT", reader.symbol_history("EUL/USDT"))
    assert list(detail) == ["symbol", "cycles", "orders", "gate_events"] and detail["symbol"] == "EULUSDT"
    assert list(detail["cycles"][0]) == ["id", *LAST_KEYS] and detail["cycles"][0]["dmr"] == 0.3
    assert [list(order) for order in detail["orders"]] == [ORDER_ITEM_KEYS + ORDER_ITEM_S2_KEYS] * 2
    assert [order["kind"] for order in detail["orders"]] == ["stop_cancel", "open"]   # 新的在前
    assert detail["gate_events"] == [{"id": 1, "ts_ms": T0 + 3, "cycle_id": cycle_id, "reason": "no_slot",
                                      "symbol": "EULUSDT", "detail": "30/30"}]
    json.dumps(detail)
    assert views.symbol_detail_view("EULUSDT", {}) == {"symbol": "EULUSDT", "cycles": [], "orders": [],
                                                       "gate_events": []}
    item = views.fill_item(reader.fills()[0])
    assert item == {"id": 1, "exchange_trade_id": "t-1", "exchange_order_id": "9001", "symbol": "EULUSDT",
                    "side": "SELL", "position_side": "LONG", "qty": "10.0", "price": "1.5", "fee": "0.006",
                    "fee_asset": "USDT", "realized_pnl": None, "ts_ms": T0 + 4}
    assert set(views.fill_item({}).values()) == {None}


# ====================================================================== /state 里由引擎数据决定的那些键


def state_fields(snap: EngineSnapshot, now_ms: int = NOW, *, status: dict | None = None, effective: Any = EFFECTIVE,
                 active_model: Model = Model.M1) -> dict[str, Any]:
    return views.engine_state_fields(snap, now_ms=now_ms, writer_status=good_status() if status is None else status,
                                     effective=effective,
                                     active_model=active_model, kernel_boot_id="k1", bridge_dir="/run/bridge",
                                     max_symbols=30, leverage_cap=10.0)


def populate(engine) -> int:
    """两笔持仓（一笔挂了止损）、一轮、一条账户快照（未记录清单里有一笔别的仓）。返回轮次号。"""
    engine.add_position("EUL/USDT", "long", stop_price=1.4, stop_order_id="7001")
    engine.add_position("ZK/USDT", "short", origin="claimed")
    cycle_id = engine.add_cycle(trigger_ms=T0, symbols=2, settings_version=3)
    engine.add_account_snapshot(ts_ms=T0 + 20, cycle_id=cycle_id, equity=1000.5, available=900.25,
                                untracked=[{"symbol": "TIA/USDT", "side": "long", "contracts": 2.0, "notional": 9.0}])
    engine.set_states({"opens_today": "3", "denials_today": "2", "leverage": "0.35", "slots_max": "30",
                       "gross_notional": "350.0", "capital_basis": "1000.0", "settings_version": "3",
                       "ledger_errors": "1", "rate_limited_until_ms": str(T0 + 99)})
    return cycle_id


def test_state_fields_when_the_link_is_ok(reader, engine):
    cycle_id = populate(engine)
    fields = state_fields(snap_of(reader))
    assert list(fields) == ["account", "counts", "stream", "reconcile", "position_mode", "restrictions", "risk",
                            "limits", "engine"]
    assert fields["account"] == {"known": True, "equity": "1000.5", "available": "900.25", "wallet": None,
                                 "at_ms": T0 + 20, "stale": False}
    assert fields["counts"] == {"managed": 2, "unprotected": 1, "taking_over": 0, "closing": 0, "pending": 0,
                                "external": 1}
    assert list(fields["counts"]) == ["managed", "unprotected", "taking_over", "closing", "pending", "external"]
    assert fields["stream"] == {"known": True, "state": "connected", "last_frame_ms": T0, "reason": ""}
    assert fields["reconcile"] == {
        "positions": {"known": True, "last_ms": T0 + 20, "status": "mismatch"},
        "orders": {"known": False, "last_ms": None, "status": None, "reason": "引擎模式不做挂单对账"}}
    assert fields["position_mode"] == {"known": True, "dual_side": True}
    assert fields["restrictions"] == {"known": False, "restricted": None, "reason": "引擎模式不读取交易所限制"}
    assert fields["limits"] == {"used": 2, "reserved": 0, "cap": 30, "stale": False, "leverage": "0.35",
                                "leverage_cap": 10.0}

    risk = fields["risk"]
    assert list(risk) == RISK_KEYS and len(risk) == 26
    assert {key for key, value in risk.items() if value is not None} == RISK_FILLED
    for key in ("account_tripped", "daily_loss_tripped", "drawdown_tripped", "model_tripped"):
        assert risk[key] is None                                                    # 引擎没有这几项检查：填空，不填 False
    assert (risk["loaded"], risk["day"], risk["model_day"], risk["equity"], risk["equity_at_ms"], risk["stale"],
            risk["strategy_opens_today"], risk["reasons"], risk["limits_missing"]) == (
        True, "2026-12-02", "2026-12-02", "1000.5", T0 + 20, False, 3, [], [])

    group = fields["engine"]
    assert list(group) == ENGINE_GROUP_KEYS + ENGINE_GROUP_S2_KEYS
    assert (group["link"], group["reason"], group["mode"], group["program"], group["model"],
            group["model_agrees"]) == ("ok", None, "dry", "short", "m1", True)
    assert (group["boot_id"], group["pid"], group["started_ms"]) == ("boot-a", 4242, T0)
    assert (group["heartbeat_ms"], group["heartbeat_age_ms"], group["gate_armed"]) == (T0, 5000, True)
    assert group["selfcheck"] == {"ok": True, "failed": [], "updated_ms": T0, "items": {
        "hedge_mode": {"ok": True, "detail": ""}, "bridge_dir": {"ok": True, "detail": ""},
        "model_agreement": {"ok": True, "detail": ""}}}
    assert list(group["selfcheck"]) == ["ok", "failed", "items", "updated_ms"]
    assert list(group["last_cycle"]) == CYCLE_KEYS
    assert (group["last_cycle"]["cycle_id"], group["last_cycle"]["timeframe"], group["last_cycle"]["duration_ms"],
            group["last_cycle"]["settings_version"]) == (cycle_id, "30m", 10_000, 3)
    assert (group["leverage_blocked"], group["gross_notional"], group["capital_basis"]) == (False, "350.0", "1000.0")
    assert (group["opens_today"], group["denials_today"], group["business_date"]) == (3, 2, "2026-12-02")
    assert (group["rate_limited_until_ms"], group["settings_version_seen"], group["ledger_errors"]) == (T0 + 99, 3, 1)
    assert list(group["bridge"]) == BRIDGE_GROUP_KEYS
    assert group["bridge"] == {"dir": "/run/bridge", "kernel_boot_id": "k1", "settings_written_ms": NOW,
                               "settings_version": 3, "settings_written": True, "settings_ok": True,
                               "settings_problem": None, "watchlist_written_ms": NOW, "watchlist_written": True,
                               "watchlist_valid": True, "watchlist_reason": None, "watchlist_members": 2,
                               "effective": EFFECTIVE}
    assert list(group["bridge"]["effective"]) == list(EFFECTIVE)                     # 引擎实际拿到的 11 项
    json.dumps(api_views.jsonable(fields))


def test_state_fields_when_the_engine_is_lost(reader, engine):
    populate(engine)
    fields = state_fields(snap_of(reader), T0 + 90_000)
    assert fields["engine"]["link"] == "lost" and fields["engine"]["reason"] == "引擎心跳已 90 秒没有更新"
    assert fields["engine"]["heartbeat_age_ms"] == 90_000
    assert fields["stream"] == {"known": True, "state": "interrupted", "last_frame_ms": T0,
                                "reason": "引擎心跳已 90 秒没有更新"}
    assert (fields["account"]["known"], fields["account"]["stale"], fields["account"]["equity"]) == (
        True, True, "1000.5")                                                       # 最后一次记录，标成过期
    assert (fields["limits"]["stale"], fields["risk"]["stale"], fields["risk"]["loaded"]) == (True, True, True)
    assert fields["counts"]["managed"] == 2 and fields["reconcile"]["positions"]["known"] is True


def test_state_fields_when_the_ledger_cannot_be_read():
    status = dict(good_status(), settings_ok=False, settings_problem="引擎重启了，等监视处理")
    fields = state_fields(missing("schema_mismatch"), status=status, effective=None)
    assert fields["account"] == {"known": False, "equity": None, "available": None, "wallet": None, "at_ms": None,
                                 "stale": True, "reason": "引擎还没有写过账户快照"}
    assert fields["counts"] == {"managed": 0, "unprotected": 0, "taking_over": 0, "closing": 0, "pending": 0,
                                "external": 0}
    assert fields["stream"] == {"known": True, "state": "stopped", "last_frame_ms": None,
                                "reason": "schema_mismatch"}
    assert fields["reconcile"]["positions"] == {"known": False, "last_ms": None, "status": None,
                                                "reason": "引擎还没有跑过一轮"}
    assert fields["position_mode"] == {"known": False, "dual_side": None, "reason": "引擎还没有写过自检结果"}
    assert fields["limits"] == {"used": 0, "reserved": 0, "cap": 30, "stale": True, "leverage": None,
                                "leverage_cap": 10.0}
    risk = fields["risk"]
    assert list(risk) == RISK_KEYS and (risk["loaded"], risk["stale"], risk["reasons"], risk["limits_missing"]) == (
        False, True, [], [])
    assert {key for key, value in risk.items() if value is None} == set(RISK_KEYS) - {"loaded", "stale", "reasons",
                                                                                    "limits_missing"}
    group = fields["engine"]
    assert list(group) == ENGINE_GROUP_KEYS + ENGINE_GROUP_S2_KEYS and (group["link"], group["reason"]) == (
        "missing", "schema_mismatch")
    assert group["selfcheck"] == {"ok": None, "failed": [], "items": {}, "updated_ms": None}
    untouched = {"link", "reason", "selfcheck", "bridge"}
    assert all(group[key] is None for key in ENGINE_GROUP_KEYS if key not in untouched)
    assert group["bridge"]["effective"] is None and group["bridge"]["settings_ok"] is False
    assert group["bridge"]["settings_problem"] == "引擎重启了，等监视处理" and group["bridge"]["dir"] == "/run/bridge"
    json.dumps(api_views.jsonable(fields))


def test_state_fields_before_the_first_cycle_and_with_partial_engine_state(reader, engine):
    engine.execute("DELETE FROM engine_state WHERE key IN ('selfcheck', 'slots_max', 'gate_armed', 'model')")
    engine.set_state("leverage_blocked", "1")
    fields = state_fields(snap_of(reader))
    assert fields["account"]["known"] is False and fields["account"]["stale"] is True
    assert fields["reconcile"]["positions"]["known"] is False
    assert fields["position_mode"]["known"] is False
    assert fields["limits"]["cap"] == 30                                             # 没有 slots_max：取配置的 max_symbols
    assert fields["risk"]["reasons"] == ["总杠杆闸正在拦截新开仓"] and fields["risk"]["stale"] is True
    group = fields["engine"]
    assert (group["link"], group["model"], group["model_agrees"], group["gate_armed"], group["last_cycle"]) == (
        "ok", None, None, None, None)
    assert group["leverage_blocked"] is True and group["selfcheck"]["ok"] is None


def test_state_fields_report_a_failed_selfcheck_and_a_model_disagreement(reader, engine):
    engine.set_states({"model": "m2", "gate_armed": "0", "selfcheck": json.dumps({
        "hedge_mode": {"ok": False, "detail": "账户是单向持仓"}, "bridge_dir": {"ok": True, "detail": ""}})})
    engine.add_position("EUL/USDT", "long")
    engine.add_position("EUL/USDT", "short")
    fields = state_fields(snap_of(reader), active_model=Model.M1)
    group = fields["engine"]
    assert (group["model"], group["model_agrees"], group["gate_armed"]) == ("m2", False, False)
    assert (group["selfcheck"]["ok"], group["selfcheck"]["failed"]) == (False, ["hedge_mode"])
    assert fields["position_mode"] == {"known": True, "dual_side": False}
    assert (fields["counts"]["managed"], fields["limits"]["used"]) == (2, 1)        # 已用名额按不同币种数


def test_allowed_overrides_cover_the_six_keys():
    overrides = views.engine_allowed_overrides()
    assert list(overrides) == ["takeover", "ignore", "restore", "cancel_takeover", "hand_stop_to_system", "abort"]
    for key in ("takeover", "ignore", "restore", "cancel_takeover", "hand_stop_to_system"):
        assert overrides[key] == {"allowed": False, "reason": "引擎模式不提供逐仓接管操作", "needs_live_read": False,
                                  "note": ""}
    assert overrides["abort"] == {"allowed": False, "reason": "引擎模式的一键全平不能中止", "needs_live_read": False,
                                  "note": ""}
    overrides["abort"]["allowed"] = True
    assert views.engine_allowed_overrides()["abort"]["allowed"] is False              # 每次返回新的


# ====================================================================== 「启动」的自检


def checks_of(snap: EngineSnapshot, *, now_ms: int = NOW, status: dict | None = None,
              active_model: Model = Model.M1) -> list[dict]:
    return views.engine_start_checks(snap, good_status() if status is None else status, now_ms, active_model)


def failed_names(checks: list[dict]) -> list[str]:
    return [check["name"] for check in checks if not check["ok"]]


def test_start_checks_all_pass_on_a_healthy_engine(reader, engine):
    checks = checks_of(snap_of(reader))
    assert [check["name"] for check in checks] == CHECK_NAMES
    assert all(list(check) == ["name", "ok", "detail"] and check["ok"] is True and isinstance(check["detail"], str)
               for check in checks)


def test_start_check_engine_ledger_fails_and_the_rest_cannot_pass_without_it():
    checks = checks_of(missing("pointer_mismatch"))
    assert [check["name"] for check in checks] == CHECK_NAMES                        # 每一项都评估
    assert failed_names(checks) == CHECK_NAMES[:5]
    assert checks[0]["detail"] == "读不到引擎账本（pointer_mismatch）"
    assert checks[5]["ok"] is True                                                   # 内核自己的写入和引擎无关


def test_start_check_engine_heartbeat_has_a_sixty_second_limit(reader, engine):
    snap = snap_of(reader)
    assert failed_names(checks_of(snap, now_ms=T0 + 60_000, status=good_status(T0 + 60_000))) == []
    late = checks_of(snap, now_ms=T0 + 60_001, status=good_status(T0 + 60_001))
    assert failed_names(late) == ["engine_heartbeat"] and "60 秒" in late[1]["detail"]
    engine.set_state("heartbeat_ms", None)
    assert failed_names(checks_of(snap_of(reader))) == ["engine_heartbeat"]


def test_start_check_engine_selfcheck_lists_each_failed_item(reader, engine):
    engine.set_state("selfcheck", json.dumps({
        "single_instance": {"ok": True, "detail": "pid=1"},
        "bridge_dir": {"ok": False, "detail": "settings_never_read"},
        "model_agreement": {"ok": False, "detail": "settings_never_read"}}, ensure_ascii=False))
    checks = checks_of(snap_of(reader))
    selfcheck = [check for check in checks if check["name"] == "engine_selfcheck"]
    assert selfcheck == [{"name": "engine_selfcheck", "ok": False, "detail": "bridge_dir：settings_never_read"},
                         {"name": "engine_selfcheck", "ok": False, "detail": "model_agreement：settings_never_read"}]
    assert set(failed_names(checks)) == {"engine_selfcheck"}
    for bad in (None, "not json", "[]", "{}"):
        engine.set_state("selfcheck", bad)
        checks = checks_of(snap_of(reader))
        assert failed_names(checks) == ["engine_selfcheck"], bad                    # 没有自检结果：不算通过


def test_start_check_engine_model_must_equal_the_active_model(reader, engine):
    snap = snap_of(reader)
    assert failed_names(checks_of(snap, active_model=Model.M2)) == ["engine_model"]
    engine.set_state("model", "m2")
    assert failed_names(checks_of(snap_of(reader), active_model=Model.M2)) == []
    engine.set_state("model", None)
    assert failed_names(checks_of(snap_of(reader))) == ["engine_model"]


def test_start_check_engine_armed_needs_gate_armed_one(reader, engine):
    for value in ("0", None, "true"):
        engine.set_state("gate_armed", value)
        assert failed_names(checks_of(snap_of(reader))) == ["engine_armed"], value
    engine.set_state("gate_armed", "1")
    assert failed_names(checks_of(snap_of(reader))) == []


# R24：引擎刚重启时，上一个进程留下的 gate_armed、selfcheck 不算数

RESTART_MS = T0 + 1000
STALE_ARMED = "引擎刚启动，还没有完成解锁"
STALE_SELFCHECK = "引擎刚启动，自检还没做完"


def restart_engine(bridge_dir: Path, engine, *, started_ms: int = RESTART_MS) -> None:
    """引擎重启、刚写完指向文件的那一刻：启动编号、心跳、指向文件是新的；gate_armed、selfcheck 还是上一个进程（T0）写的。"""
    engine.set_states({"boot_id": "boot-b", "pid": "4343", "started_ms": str(started_ms),
                       "heartbeat_ms": str(started_ms)}, updated_ms=started_ms)
    write_pointer(bridge_dir, boot_id="boot-b", pid=4343, started_ms=started_ms)


def detail_of(checks: list[dict], name: str) -> list[str]:
    return [check["detail"] for check in checks if check["name"] == name]


def engine_selfcheck_ok() -> str:
    return json.dumps({"hedge_mode": {"ok": True, "detail": ""}, "bridge_dir": {"ok": True, "detail": ""}})


def test_start_checks_right_after_an_engine_restart_treat_old_armed_and_selfcheck_as_unknown(bridge_dir, reader,
                                                                                            engine):
    restart_engine(bridge_dir, engine)
    snap = snap_of(reader)
    assert snap.pointer.boot_id == "boot-b" and snap.state["gate_armed"] == "1"     # 旧进程的值还在
    checks = checks_of(snap)
    assert failed_names(checks) == ["engine_selfcheck", "engine_armed"]
    assert detail_of(checks, "engine_selfcheck") == [STALE_SELFCHECK]
    assert detail_of(checks, "engine_armed") == [STALE_ARMED]

    engine.set_state("selfcheck", engine_selfcheck_ok(), updated_ms=RESTART_MS)
    checks = checks_of(snap_of(reader))                                             # 与启动同一毫秒写的：算本进程的
    assert failed_names(checks) == ["engine_armed"] and detail_of(checks, "engine_armed") == [STALE_ARMED]

    engine.set_state("gate_armed", "1", updated_ms=RESTART_MS + 500)
    assert failed_names(checks_of(snap_of(reader))) == []


def test_start_check_stale_selfcheck_is_unknown_even_when_its_items_failed(bridge_dir, reader, engine):
    engine.set_state("selfcheck", json.dumps({"hedge_mode": {"ok": False, "detail": "账户是单向持仓"}}))
    restart_engine(bridge_dir, engine)
    engine.set_state("gate_armed", "1", updated_ms=RESTART_MS + 1)
    checks = checks_of(snap_of(reader))
    assert failed_names(checks) == ["engine_selfcheck"]
    assert detail_of(checks, "engine_selfcheck") == [STALE_SELFCHECK]               # 不列上一个进程的没过项


def test_start_checks_without_an_update_time_or_a_pointer_treat_both_keys_as_unknown(reader, engine):
    engine.set_state("gate_armed", "1", updated_ms=None)
    engine.set_state("selfcheck", engine_selfcheck_ok(), updated_ms=None)
    checks = checks_of(snap_of(reader))
    assert failed_names(checks) == ["engine_selfcheck", "engine_armed"]
    assert (detail_of(checks, "engine_selfcheck"), detail_of(checks, "engine_armed")) == (
        [STALE_SELFCHECK], [STALE_ARMED])

    engine.set_state("gate_armed", "1")
    engine.set_state("selfcheck", engine_selfcheck_ok())
    fresh = snap_of(reader)
    assert failed_names(checks_of(fresh)) == []
    no_pointer = dataclasses.replace(fresh, pointer=None)
    checks = checks_of(no_pointer)
    assert failed_names(checks) == ["engine_selfcheck", "engine_armed"]
    assert (detail_of(checks, "engine_selfcheck"), detail_of(checks, "engine_armed")) == (
        [STALE_SELFCHECK], [STALE_ARMED])
    no_times = dataclasses.replace(fresh, state_updated_ms={})
    assert failed_names(checks_of(no_times)) == ["engine_selfcheck", "engine_armed"]


def test_state_fields_right_after_an_engine_restart_give_null_armed_and_selfcheck_ok(bridge_dir, reader, engine):
    restart_engine(bridge_dir, engine)
    snap = snap_of(reader)
    group = state_fields(snap)["engine"]
    assert list(group) == ENGINE_GROUP_KEYS + ENGINE_GROUP_S2_KEYS and (group["boot_id"], group["started_ms"]) == (
        "boot-b", RESTART_MS)
    assert group["gate_armed"] is None
    assert list(group["selfcheck"]) == ["ok", "failed", "items", "updated_ms"]     # 其余键的形状不变
    assert group["selfcheck"]["ok"] is None and group["selfcheck"]["updated_ms"] == T0
    for unknown in (dataclasses.replace(snap, pointer=None), dataclasses.replace(snap, state_updated_ms={})):
        group = state_fields(unknown)["engine"]
        assert group["gate_armed"] is None and group["selfcheck"]["ok"] is None

    engine.set_state("gate_armed", "0", updated_ms=RESTART_MS)
    engine.set_state("selfcheck", json.dumps({"hedge_mode": {"ok": False, "detail": "x"}}), updated_ms=RESTART_MS)
    group = state_fields(snap_of(reader))["engine"]
    assert (group["gate_armed"], group["selfcheck"]["ok"], group["selfcheck"]["failed"]) == (False, False,
                                                                                            ["hedge_mode"])
    engine.set_state("gate_armed", "1", updated_ms=RESTART_MS + 1)
    engine.set_state("selfcheck", engine_selfcheck_ok(), updated_ms=RESTART_MS + 1)
    group = state_fields(snap_of(reader))["engine"]
    assert (group["gate_armed"], group["selfcheck"]["ok"]) == (True, True)


def test_start_check_bridge_write_needs_a_good_and_recent_settings_file(reader, engine):
    snap = snap_of(reader)
    assert failed_names(checks_of(snap, status=good_status(NOW - 30_000))) == []
    assert failed_names(checks_of(snap, status=good_status(NOW - 30_001))) == ["bridge_write"]
    invalid = dict(good_status(), settings_ok=False, settings_problem="单笔金额 150 不在 6 到 100 之间")
    checks = checks_of(snap, status=invalid)
    assert failed_names(checks) == ["bridge_write"] and "单笔金额 150" in checks[-1]["detail"]
    never = dict(good_status(), settings_written_ms=None, settings_written=False, settings_ok=False,
                 settings_problem="还没有写过设置文件")
    assert failed_names(checks_of(snap, status=never)) == ["bridge_write"]
    assert failed_names(checks_of(snap, status=dict(good_status(), settings_written_ms=None))) == ["bridge_write"]
    assert failed_names(checks_of(snap, status={})) == ["bridge_write"]


# ====================================================================== 模型的按钮文字


def test_engine_models_describe_the_three_models():
    models = views.engine_models()
    assert list(models) == [Model.M1, Model.M2, Model.M3]
    for model, info in models.items():
        assert isinstance(info, views.EngineModelInfo) and info.model is model
        assert list(info.button_meanings()) == ["start", "stop", "partial_close", "close_all"]
        assert info.button_meanings()["partial_close"] == "引擎记录的任何一个持仓"
        assert info.button_meanings()["close_all"] == "平掉引擎记录的全部持仓"
    m1, m2, m3 = (models[m] for m in (Model.M1, Model.M2, Model.M3))
    assert m1.button_meanings()["start"] == "打开开仓闸：引擎对名单里的币按原策略的信号自动开仓"
    assert m1.button_meanings()["stop"] == "关上开仓闸：不再新开仓，已有持仓照常止损和平仓"
    assert m2.button_meanings()["start"] == "打开开仓闸：模型二下引擎不自动开仓，只管理接管的持仓"
    assert m2.button_meanings()["stop"] == "关上开仓闸"
    assert m3.button_meanings()["start"] == "引擎模式不支持模型 3"
    assert m3.button_meanings()["stop"] == m1.button_meanings()["stop"]
    assert (m1.start_problems({}), m2.start_problems({}), m3.start_problems({})) == ([], [], ["引擎模式不支持模型 3"])
    m3.start_problems({}).append("x")
    m1.button_meanings()["start"] = "x"
    assert m3.start_problems({}) == ["引擎模式不支持模型 3"] and m1.button_meanings()["start"].startswith("打开")


def test_engine_model_info_keeps_the_button_order_whatever_the_input_order():
    info = views.EngineModelInfo(Model.M1, {"close_all": "d", "stop": "b", "start": "a", "partial_close": "c"})
    assert info.button_meanings() == {"start": "a", "stop": "b", "partial_close": "c", "close_all": "d"}
    assert list(info.button_meanings()) == ["start", "stop", "partial_close", "close_all"]
    assert info.start_problems({"anything": 1}) == []


def test_views_module_does_not_reach_outside_its_layer():
    assert bridge.ENGINE_LOST_MS is views.ENGINE_LOST_MS                             # 只在 bridge/__init__.py 定义一次
    assert not hasattr(views, "dmr_series")                                          # 特意不叫 dmr_series


# ====================================================================== P4 K3：§4.12 双向持仓只认本次引擎进程的自检


def test_p4_position_mode_from_a_selfcheck_of_the_previous_engine_process_is_not_shown(bridge_dir, reader, engine):
    write_pointer(bridge_dir, boot_id="boot-a", started_ms=T0 + 100)           # 指向文件的启动时刻晚于自检的更新时间
    snap = snap_of(reader)
    assert snap.state_updated_ms["selfcheck"] == T0 and snap.pointer.started_ms == T0 + 100
    fields = state_fields(snap)
    assert fields["position_mode"] == {"known": False, "dual_side": None, "reason": "引擎刚启动，自检还没做完"}


def test_p4_position_mode_from_a_selfcheck_of_the_current_engine_process_is_shown(bridge_dir, reader, engine):
    write_pointer(bridge_dir, boot_id="boot-a", started_ms=T0 + 100)
    engine.set_state("selfcheck", json.dumps({"hedge_mode": {"ok": False, "detail": "账户是单向持仓"}}),
                     updated_ms=T0 + 100)                                        # 本次进程写的（不早于启动时刻）
    fields = state_fields(snap_of(reader))
    assert fields["position_mode"] == {"known": True, "dual_side": False}
    engine.set_state("selfcheck", json.dumps({"hedge_mode": {"ok": True, "detail": ""}}), updated_ms=T0 + 200)
    assert state_fields(snap_of(reader))["position_mode"] == {"known": True, "dual_side": True}


# ====================================================================== P4 K3：§4.13 平仓之后的假「外部持仓」


def with_exits(snap: EngineSnapshot, *exits: tuple) -> EngineSnapshot:
    return dataclasses.replace(snap, recent_exits=tuple(exits))


def test_p4_an_untracked_row_that_the_engine_closed_completely_after_the_cycle_began_is_not_shown():
    snap = with_exits(account_snapshot([], [ITEM_EUL_LONG, ITEM_ZK_SHORT]), ("EUL/USDT", "long", T0 + 100, 10.0))
    assert views.untracked_items(snap) == [ITEM_ZK_SHORT]
    item_exchange = {"symbol": "EUL/USDT:USDT", "side": "LONG", "contracts": 10.0, "notional": 15.0}
    snap = with_exits(account_snapshot([], [item_exchange]), ("EUL/USDT", "long", T0 + 100, 6.0),
                      ("ZK/USDT", "short", T0 + 100, 1.0))
    assert views.untracked_items(snap) == [item_exchange]                        # 6 < 10：照常显示
    snap = with_exits(account_snapshot([], [item_exchange]), ("EUL/USDT", "long", T0 + 100, 10.0))
    assert views.untracked_items(snap) == []                                     # 交易所写法、大写方向也认
    assert views.reconcile_status(snap) == "ok"
    assert state_fields(snap)["counts"]["external"] == 0


def test_p4_an_untracked_row_on_the_other_side_is_still_shown():
    snap = with_exits(account_snapshot([], [ITEM_EUL_LONG]), ("EUL/USDT", "short", T0 + 100, 10.0))
    assert views.untracked_items(snap) == [ITEM_EUL_LONG]
    assert views.reconcile_status(snap) == "mismatch"


def test_p4_an_untracked_row_larger_than_what_was_closed_is_still_shown():
    for closed, shown in ((9.0, True), (9.9999, True), (9.99999, False), (10.0, False), (12.0, False)):
        snap = with_exits(account_snapshot([], [ITEM_EUL_LONG]), ("EUL/USDT", "long", T0 + 100, closed))
        assert (views.untracked_items(snap) == [ITEM_EUL_LONG]) is shown, closed  # 允许百万分之一的相对误差
    snap = with_exits(account_snapshot([], [ITEM_EUL_LONG]), ("EUL/USDT", "long", T0 + 100, None))
    assert views.untracked_items(snap) == [ITEM_EUL_LONG]                        # 平掉的数量不知道：照常显示


@pytest.mark.parametrize("contracts", [None, "abc", "NaN", "Infinity", True])
def test_p4_an_untracked_row_without_a_usable_quantity_is_still_shown(contracts):
    item = {"symbol": "EUL/USDT", "side": "long", "contracts": contracts, "notional": 15.0}
    if contracts is None:
        item.pop("contracts")
    snap = with_exits(account_snapshot([], [item]), ("EUL/USDT", "long", T0 + 100, 10.0))
    assert views.untracked_items(snap) == [item]


def test_p4_closes_before_the_cycle_began_do_not_hide_a_row_read_through_the_reader(bridge_dir, reader, engine):
    """经真的读取器：平仓早于写出这份快照的那一轮的开始时刻 → 照常显示；不早于 → 不显示。"""
    cycle_id = engine.add_cycle(trigger_ms=T0)                                   # 这一轮 T0 + 2000 开始
    engine.add_account_snapshot(ts_ms=T0 + 20_000, cycle_id=cycle_id, untracked=[ITEM_EUL_LONG, ITEM_ZK_SHORT])
    engine.add_trade("EUL/USDT", "long", exit_ms=T0 + 1999, amount=10.0)         # 这一轮开始之前平的
    engine.add_trade("ZK/USDT", "short", exit_ms=T0 + 2000, amount=100.0)        # 这一轮里平掉的，数量相同
    snap = snap_of(reader)
    assert snap.recent_exits == (("ZK/USDT", "short", T0 + 2000, 100.0),)
    assert views.untracked_items(snap) == [ITEM_EUL_LONG]
    assert state_fields(snap)["counts"]["external"] == 1


# ---------------------------------------------------------------- P4 约定 §4.8：分数的显示写法（主控裁定 N9）

def test_p4_score_text_whole_numbers_have_no_decimals():
    from dmr_kernel.bridge import views as V
    assert V._score_text(90.0) == "90"
    assert V._score_text("90.0") == "90"
    assert V._score_text(Decimal("61.00")) == "61"
    assert V._score_text(0) == "0"


def test_p4_score_text_keeps_fractions_and_empty():
    from dmr_kernel.bridge import views as V
    assert V._score_text(90.5) == "90.5"
    assert V._score_text("70.25") == "70.25"
    assert V._score_text(None) is None



# ====================================================================== 修补轮三 FR3-K（P4 §13.0 N13 (2)，O1）
#
# 追加的用例，上面的用例一个字没动。

LINK_REFUSED = {"allowed": False, "reason": "引擎失联，不能启动或切换模型", "needs_live_read": False, "note": ""}


def test_n13_2_link_overrides_refuse_start_and_switch_unless_the_link_is_ok():
    assert views.engine_link_overrides("ok") == {}
    for link in ("lost", "missing", None, "", "OK"):
        overrides = views.engine_link_overrides(link)
        assert list(overrides) == ["start", "switch", "switch_confirm"]          # 不含 switch_cancel
        assert all(item == LINK_REFUSED for item in overrides.values())
    first, second = views.engine_link_overrides("lost"), views.engine_link_overrides("lost")
    assert first == second and first is not second and first["start"] is not second["start"]    # 每次是新的字典
    assert "engine_link_overrides" in views.__all__

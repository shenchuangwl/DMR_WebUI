"""第二阶段 S2-T-74（约定 §2.6、K-4）：引擎账本 → 记录与报文的新字段，``/state.engine`` 的 11 个新键与它们的采信规则。

- ``position_record``、``trade_record``、``trade_extras``（26 个键、``fee_known`` 判法）、``order_item``（21 个键、打码）、
  ``_avoid_reason``（``open_failed``）、``watchlist_view`` 新键（有数据 / 没数据）、``symbols_view``、``_EXIT_REASONS``。
- ``engine_state_fields``：不采信 → ``null``；引擎重启后旧的 ``capabilities`` 不采信；能力标记采信而 ``stop_missing``/
  ``exchange_orders``/``account_config`` 还是上一进程写的 → 这三个是 ``null``、``open_holds`` 照常；``ledger_ext`` 不是 ``"2"``
  时 ``open_holds`` 仍照常；``ledger_ext == "2"`` 但更新时间早于指向文件 → ``engine.ledger_ext`` 为 ``false``；
  ``ledger_ext_error`` 只在本进程所写时有值；``counts.unprotected``、``reconcile.orders``；``exposure`` 演练 / 真实。
- 形状错误一组：每种情况 ``engine_state_fields`` 都不抛、原有键逐字不变、对应的新键是 ``null``（或跳过坏项）。
"""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bridge_kit import T0, EngineLedgerKit, make_bridge_dirs, make_engine, order_row_open, write_pointer
from dmr_kernel.bridge import views
from dmr_kernel.core.types import ExitReason, Model
from dmr_kernel.ledger.engine_reader import EngineReader, EngineSnapshot

D = Decimal
NOW = T0 + 5000
CAPS = ["s2_guard", "open_holds", "clear_open_hold", "per_symbol_notional", "exchange_orders_check",
        "account_config", "kline_freshness", "margin_precheck", "cost_ledger_v2"]
S2_KEYS = ["capabilities", "ledger_ext", "ledger_ext_error", "open_holds", "stop_missing", "exchange_orders",
           "account_config", "anomalies", "backfill_pending", "exposure", "loss_limits"]
LOSS_LIMITS = {"enabled": False, "note": "原策略的日亏损、回撤、连续亏损限额在引擎里不生效（KB-01），本轮未启用"}
EXT_COLUMNS = {
    "trade": [("entry_order_id", "TEXT"), ("entry_fill_price", "REAL"), ("entry_fee", "REAL"), ("exit_fee", "REAL"),
              ("fee_asset", "TEXT"), ("funding", "REAL"), ("cost_note", "TEXT"), ("est_exit_price", "REAL"),
              ("est_gross_pnl", "REAL"), ("entry_reason", "TEXT"), ("entry_cycle_id", "INTEGER"),
              ("exit_cycle_id", "INTEGER"), ("signal_ms", "INTEGER"), ("timeframe_short", "TEXT"),
              ("timeframe_long", "TEXT"), ("notional_usdt", "REAL"), ("settings_version", "INTEGER"),
              ("entry_leverage", "INTEGER"), ("entry_margin_mode", "TEXT")],
    "position": [("entry_order_id", "TEXT"), ("entry_cycle_id", "INTEGER"), ("entry_reason", "TEXT"),
                 ("signal_ms", "INTEGER"), ("notional_usdt", "REAL"), ("settings_version", "INTEGER"),
                 ("leverage", "INTEGER"), ("margin_mode", "TEXT"), ("liquidation_price", "REAL"),
                 ("exchange_qty", "REAL"), ("exchange_seen_ms", "INTEGER"), ("qty_consistent", "INTEGER")],
    "order_event": [("sent_ms", "INTEGER"), ("exchange_status", "TEXT"), ("verify_result", "TEXT"),
                    ("verify_detail", "TEXT")],
    "account_snapshot": [("positions_ext", "TEXT"), ("exchange_orders", "TEXT"), ("holds", "TEXT")],
}


def migrate(kit: EngineLedgerKit) -> None:
    kit.begin()
    for table, columns in EXT_COLUMNS.items():
        for name, kind in columns:
            kit.conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {kind}')
    kit.commit()


@pytest.fixture
def bridge(tmp_path) -> Path:
    return make_bridge_dirs(tmp_path / "bridge")


@pytest.fixture
def engine(bridge):
    kit = make_engine(bridge, heartbeat_ms=T0)
    migrate(kit)
    yield kit
    kit.close()


def snap_of(bridge: Path) -> EngineSnapshot:
    snap = EngineReader(bridge, now_ms=lambda: NOW).snapshot()
    assert snap.available, snap.reason
    return snap


def fields(snap: EngineSnapshot, now: int = NOW) -> dict[str, Any]:
    return views.engine_state_fields(snap, now_ms=now, writer_status={}, effective=None, active_model=Model.M1,
                                     kernel_boot_id="k1", bridge_dir="/run/bridge", max_symbols=30, leverage_cap=10.0)


def put(engine: EngineLedgerKit, key: str, value: Any, *, at: int = T0 + 10) -> None:
    engine.set_state(key, value if isinstance(value, str) else json.dumps(value, ensure_ascii=False), updated_ms=at)


def hold_entry(*reasons: str, since: int = T0 + 1) -> dict:
    return {"since_ms": since, "items": [{"reason": reason, "since_ms": since + i, "detail": f"d{i} signature=abc",
                                          "cid": f"c{i}", "sent_ms": None, "ref_ids": [], "filled": False,
                                          "clean_cycles": 0, "checks": 0} for i, reason in enumerate(reasons)]}


# ====================================================================== 记录与报文


def test_position_record_takes_the_extension_columns_and_old_rows_are_unchanged(bridge, engine):
    engine.add_position("EUL/USDT", "long", leverage=5, margin_mode="cross", liquidation_price=0.9,
                        exchange_qty=10.0, exchange_seen_ms=T0 + 3, qty_consistent=0, entry_reason="signal")
    engine.add_position("ZK/USDT", "short")
    eul, zk = snap_of(bridge).positions
    rec = views.position_record(eul)
    assert (rec.leverage, rec.margin_mode, rec.liquidation_price, rec.exchange_qty, rec.exchange_seen_ms) == (
        5, "cross", D("0.9"), D("10.0"), T0 + 3)
    assert rec.consistent is False and rec.entry_reason == "signal"
    old = views.position_record(zk)
    assert (old.leverage, old.margin_mode, old.liquidation_price, old.exchange_qty, old.exchange_seen_ms,
            old.consistent, old.entry_reason) == (None, None, None, None, None, None, "")
    assert views.position_record({**zk, "qty_consistent": 1}).consistent is True
    weird = views.position_record({**zk, "leverage": "x", "liquidation_price": "nan?", "margin_mode": 3})
    assert (weird.leverage, weird.liquidation_price, weird.margin_mode) == (None, None, None)


def test_trade_record_and_trade_extras(bridge, engine):
    engine.add_trade("EUL/USDT", "long", exit_ms=T0, fee=0.03, entry_fee=0.01, exit_fee=0.02, fee_asset="USDT",
                     funding=-0.004, cost_note="actual", pnl_is_estimate=0, entry_reason="reverse",
                     entry_order_id=9001, entry_fill_price=1.5, est_exit_price=1.61, est_gross_pnl=1.1,
                     notional_usdt=10.0, timeframe_short="30m", timeframe_long="2h", signal_ms=T0 - 9,
                     entry_cycle_id=3, exit_cycle_id=4, settings_version=6, entry_leverage=5, entry_margin_mode="cross")
    engine.add_trade("ZK/USDT", "short", exit_ms=T0 - 1)
    full, old = EngineReader(bridge, now_ms=lambda: NOW).trades()[0]
    rec = views.trade_record(full)
    assert rec.entry_reason == "reverse" and rec.funding == D("-0.004")
    extras = views.trade_extras(full)
    assert len(extras) == 26
    assert extras == {"pnl_is_estimate": False, "engine_exit_reason": "signal", "mode": "dry", "program": "short",
                      "entry_reason": "reverse", "entry_order_id": "9001", "entry_fill_price": "1.5",
                      "entry_fee": "0.01", "exit_fee": "0.02", "fee_asset": "USDT", "funding": "-0.004",
                      "fee_known": True, "funding_known": True, "cost_note": "actual", "cost_basis": "actual",
                      "est_exit_price": "1.61", "est_gross_pnl": "1.1", "notional_usdt": "10.0",
                      "timeframe_short": "30m", "timeframe_long": "2h", "signal_ms": T0 - 9, "entry_cycle_id": 3,
                      "exit_cycle_id": 4, "settings_version": 6, "entry_leverage": 5, "entry_margin_mode": "cross"}
    legacy = views.trade_extras(old)
    assert (legacy["fee_known"], legacy["funding_known"], legacy["cost_basis"]) == (False, False, "estimate")
    assert all(legacy[key] is None for key in ("entry_reason", "entry_order_id", "funding", "cost_note", "signal_ms"))
    assert views.trade_record(old).funding == D("0") and views.trade_record(old).entry_reason == ""
    # fee_known：三项手续费都在、币种是 USDT 才算知道
    for change in ({"fee": None}, {"entry_fee": None}, {"exit_fee": None}, {"fee_asset": "MIXED"}, {"fee_asset": None}):
        assert views.trade_extras({**full, **change})["fee_known"] is False, change
    assert views.trade_extras({**full, "funding": None})["funding_known"] is False


def test_order_item_has_twenty_one_keys_and_redacts_the_raw_status():
    row = {**order_row_open("EUL/USDT", result="failed", error="binance GET https://x/fapi?signature=deadbeef&b=1"),
           "id": 1, "ref_price": 1.25, "exchange_order_id": 777, "exchange_status": "EXPIRED",
           "verify_result": "not_found"}
    item = views.order_item(row)
    assert len(item) == 21 and list(item)[16:] == ["ref_price", "exchange_order_id", "reason", "exchange_status",
                                                   "verify_result"]
    assert (item["ref_price"], item["exchange_order_id"], item["reason"], item["exchange_status"],
            item["verify_result"]) == ("1.25", "777", "signal", "EXPIRED", "not_found")
    assert "deadbeef" not in item["raw_status"] and "signature=***" in item["raw_status"]
    assert views.order_item({})["ref_price"] is None


def test_the_api_key_header_is_redacted_like_the_engine_does():
    """K 层修复第 1 轮 K-S-7（§10 R-16）：内核出口打码补上与引擎 ``bit/multi/redact.py`` 相同的 ``X-MBX-APIKEY`` 请求头规则。"""
    text = "NetworkError GET https://x/fapi?signature=deadbeef headers={'X-MBX-APIKEY': 'abcDEF123'} X-MBX-APIKEY: Zz9"
    shown = views._redact(text)
    assert "deadbeef" not in shown and "abcDEF123" not in shown and "Zz9" not in shown
    assert "signature=***" in shown and "'X-MBX-APIKEY': '***'" in shown and "X-MBX-APIKEY: ***" in shown
    row = {**order_row_open("EUL/USDT", result="failed", error="binance x-mbx-apikey: Q1w2E3 timestamp=1"), "id": 1}
    raw = views.order_item(row)["raw_status"]
    assert "Q1w2E3" not in raw and "timestamp=1" in raw                 # 写法不分大小写；timestamp 不打码
    assert views._redact(None) is None


def test_avoid_reason_open_failed_and_redacted_errors():
    def row(**cols):
        return {"cycle_id": 7, "symbol": "EUL/USDT", "permit": "granted", "action": "none", "error": None, **cols}

    assert views._avoid_reason(row(action="open_failed", error="code -2019"), 7) == "open_failed"
    assert views._avoid_reason(row(action="error", error="x apiKey=K123 y"), 7) == "x apiKey=*** y"
    assert views._avoid_reason(row(permit="denied", permit_reason="open_hold", action="open_failed"), 7) == "open_hold"
    assert views._avoid_reason(row(action="open_failed"), 6) is None


def test_exit_reasons_cover_the_external_breakdown():
    assert views._EXIT_REASONS["external_stop"] is ExitReason.STOP
    assert views._EXIT_REASONS["external_liquidation"] is ExitReason.LIQUIDATION
    assert views._EXIT_REASONS["external_adl"] is ExitReason.ADL
    assert views._EXIT_REASONS["external_other"] is ExitReason.EXTERNAL
    assert views._EXIT_REASONS["unrecorded"] is ExitReason.UNKNOWN


CONTENT = {"valid": True, "reason": None, "business_date": "2026-12-02", "valid_until_ms": T0 + 600_000,
           "members": [{"symbol": "EULUSDT", "first_selected_ms": T0 - 30, "direction": "LONG", "score": 70.0},
                       {"symbol": "ZKUSDT", "first_selected_ms": T0 - 20, "direction": "SHORT", "score": 61.0}],
           "_malformed": []}


def test_watchlist_view_new_keys_with_and_without_data():
    latest = [{"cycle_id": 7, "symbol": "EUL/USDT", "permit": "granted", "action": "open_failed",
               "error": "code -2019 signature=abc"}]
    view = views.watchlist_view(
        CONTENT, None, position_rows=[], latest_rows=latest, finished_cycle_id=7,
        notional_of=lambda symbol: {"EULUSDT": "20"}.get(symbol, "10"),
        account_config={"symbols": {"EUL/USDT": {"leverage": 5, "margin_mode": "cross"}}},
        holds={"ZK/USDT": hold_entry("qty_mismatch", "foreign_order")}, rules_refreshed_ms=T0 - 7,
        per_symbol_effective=True)
    assert (view["rules_refreshed_ms"], view["per_symbol_effective"]) == (T0 - 7, True)
    eul, zk = view["members"]
    assert (eul["notional_usdt"], eul["exchange_leverage"], eul["margin_mode"], eul["open_hold"]) == (
        "20", 5, "cross", None)
    assert eul["avoid_reason"] == "open_failed" and eul["avoid_detail"] == "code -2019 signature=***"
    assert (zk["notional_usdt"], zk["exchange_leverage"], zk["margin_mode"], zk["open_hold"], zk["avoid_detail"]) == (
        "10", None, None, "qty_mismatch", None)
    bare = views.watchlist_view(CONTENT, None, position_rows=[], latest_rows=[], finished_cycle_id=None)
    assert (bare["rules_refreshed_ms"], bare["per_symbol_effective"]) == (None, None)
    assert all(member[key] is None for member in bare["members"]
               for key in ("notional_usdt", "exchange_leverage", "margin_mode", "open_hold", "avoid_detail"))
    broken = views.watchlist_view(CONTENT, None, position_rows=[], latest_rows=[], finished_cycle_id=None,
                                  notional_of=lambda symbol: 1 / 0, account_config={"symbols": ["x"]},
                                  holds={"EUL/USDT": "bad"})
    assert broken["members"][0]["notional_usdt"] is None and broken["members"][0]["exchange_leverage"] is None


def test_symbols_view_has_notional_and_open_hold():
    view = views.symbols_view(CONTENT, position_rows=[], latest_rows=[], cycle=None,
                              notional_of=lambda symbol: "12", holds={"EUL/USDT": hold_entry("open_outcome_unknown")})
    eul, zk = view["items"]
    assert (eul["notional_usdt"], eul["open_hold"], zk["open_hold"]) == ("12", "open_outcome_unknown", None)
    plain = views.symbols_view(CONTENT, position_rows=[], latest_rows=[], cycle=None)
    assert (plain["items"][0]["notional_usdt"], plain["items"][0]["open_hold"]) == (None, None)


# ====================================================================== /state.engine 的新键：采信规则


def test_without_capabilities_the_new_keys_are_null(bridge, engine):
    put(engine, "open_holds", {})
    put(engine, "stop_missing", [])
    group = fields(snap_of(bridge))["engine"]
    assert list(group)[-11:] == S2_KEYS
    assert all(group[key] is None for key in ("capabilities", "open_holds", "stop_missing", "exchange_orders",
                                               "account_config"))
    assert group["ledger_ext"] is False and group["ledger_ext_error"] is None
    assert group["anomalies"] == [] and group["loss_limits"] == LOSS_LIMITS and group["backfill_pending"] is None
    unread = fields(EngineSnapshot(available=False, reason="pointer_missing", read_ms=NOW, pointer=None))["engine"]
    assert unread["ledger_ext"] is None and unread["exposure"] == {
        "long_notional": None, "short_notional": None, "net_notional": None, "margin_used_est": None,
        "margin_note": None}


def test_trusted_capabilities_show_every_key_written_by_this_process(bridge, engine):
    engine.add_position("EUL/USDT", "long", stop_order_id="7001", stop_price=1.4)
    put(engine, "capabilities", CAPS)
    put(engine, "ledger_ext", "2")
    put(engine, "open_holds", {"EUL/USDT": hold_entry("foreign_order", "qty_mismatch", since=T0 + 2),
                               "ZK/USDT": hold_entry("fill_mismatch", since=T0 + 1)})
    put(engine, "stop_missing", [{"symbol": "EUL/USDT", "side": "long", "stop_order_id": 7001, "stop_price": 1.4,
                                  "exchange_contracts": 10.0, "since_ms": T0 + 3, "mapping": "unverified"}])
    put(engine, "exchange_orders", {"checked_ms": T0 + 4, "ok_ms": T0 + 4, "read_ok": True, "algo_count": 1,
                                    "open_count": 0, "mapping": "verified", "foreign": [
                                        {"symbol": "TIA/USDT", "kind": "normal", "id": 55, "side": "BUY",
                                         "position_side": "LONG", "type": "LIMIT", "reduce_only": False,
                                         "close_position": None, "qty": 3.0, "trigger_price": None,
                                         "client_id": "web_x", "since_ms": T0 + 4}],
                                    "inflight": [{"symbol": "EUL/USDT", "id": "9"}],
                                    "stale_stops": [{"symbol": "EUL/USDT", "side": "long", "id": "6", "since_ms": T0}]})
    put(engine, "algo_id_verified", {"ms": T0 + 5, "symbol": "EUL/USDT", "id": "7001"})
    put(engine, "account_config", {"checked_ms": T0 + 4, "status": "dry_not_checked", "multi_assets": None,
                                   "symbols": {}, "expected": {"leverage_max": 10, "margin_mode": None,
                                                               "multi_assets": None}})
    group = fields(snap_of(bridge))["engine"]
    assert group["capabilities"] == CAPS and group["ledger_ext"] is True
    assert [(item["symbol"], item["reason"], item["reasons"]) for item in group["open_holds"]] == [
        ("ZKUSDT", "fill_mismatch", ["fill_mismatch"]), ("EULUSDT", "foreign_order", ["foreign_order", "qty_mismatch"])]
    assert group["open_holds"][1]["detail"] == "d0 signature=***" and group["open_holds"][1]["cid"] == "c0"
    assert group["stop_missing"] == [{"symbol": "EULUSDT", "side": "LONG", "stop_order_id": "7001", "stop_price": "1.4",
                                      "exchange_contracts": "10.0", "since_ms": T0 + 3, "mapping": "unverified"}]
    orders = group["exchange_orders"]
    assert (orders["read_ok"], orders["mapping"], orders["algo_id_verified_ms"], orders["inflight_count"]) == (
        True, "verified", T0 + 5, 1)
    assert orders["foreign"][0]["symbol"] == "TIAUSDT" and orders["foreign"][0]["qty"] == "3.0"
    assert orders["stale_stops"] == [{"symbol": "EULUSDT", "side": "LONG", "id": "6", "since_ms": T0}]
    assert group["account_config"] == {"status": "dry_not_checked", "checked_ms": T0 + 4, "multi_assets": None,
                                       "expected": {"leverage_max": 10, "margin_mode": None, "multi_assets": None}}
    state = fields(snap_of(bridge))
    assert state["counts"]["unprotected"] == 1                     # 有止损单号但在 stop_missing 里（未核实的也算）
    assert state["reconcile"]["orders"] == {"known": True, "last_ms": T0 + 4, "status": "mismatch", "reason": ""}


def test_after_an_engine_restart_the_old_capabilities_are_not_trusted(bridge, engine):
    put(engine, "capabilities", CAPS)
    put(engine, "open_holds", {"EUL/USDT": hold_entry("qty_mismatch")})
    engine.start(boot_id="boot-b", started_ms=T0 + 100, heartbeat_ms=T0 + 100)
    write_pointer(bridge, boot_id="boot-b", started_ms=T0 + 100)
    group = fields(snap_of(bridge), T0 + 200)["engine"]
    assert group["capabilities"] is None and group["open_holds"] is None and group["stop_missing"] is None


def test_trusted_but_written_by_the_previous_process_gives_null_for_three_keys(bridge, engine):
    for key, value in (("stop_missing", []), ("exchange_orders", {"read_ok": True, "foreign": []}),
                       ("account_config", {"status": "ok"})):
        put(engine, key, value, at=T0 + 10)
    engine.start(boot_id="boot-b", started_ms=T0 + 100, heartbeat_ms=T0 + 100)
    write_pointer(bridge, boot_id="boot-b", started_ms=T0 + 100)
    put(engine, "capabilities", CAPS, at=T0 + 101)
    put(engine, "open_holds", {}, at=T0 + 101)
    group = fields(snap_of(bridge), T0 + 200)["engine"]
    assert group["capabilities"] == CAPS and group["open_holds"] == []
    assert group["stop_missing"] is None and group["exchange_orders"] is None and group["account_config"] is None


def test_ledger_ext_rules(bridge, engine):
    put(engine, "capabilities", CAPS)
    put(engine, "open_holds", {"EUL/USDT": hold_entry("qty_mismatch")})
    group = fields(snap_of(bridge))["engine"]
    assert group["ledger_ext"] is False and group["open_holds"][0]["symbol"] == "EULUSDT"   # 不是 "2" 也照常显示暂停表
    put(engine, "ledger_ext", "2", at=T0 - 1)                       # 上一进程（早于指向文件）写的
    put(engine, "ledger_ext_error", "OperationalError: locked", at=T0 - 1)
    group = fields(snap_of(bridge))["engine"]
    assert group["ledger_ext"] is False and group["ledger_ext_error"] is None
    put(engine, "ledger_ext_error", "OperationalError: x signature=abc", at=T0 + 2)
    group = fields(snap_of(bridge))["engine"]
    assert group["ledger_ext_error"] == "OperationalError: x signature=***"
    put(engine, "ledger_ext", "2", at=T0 + 3)
    assert fields(snap_of(bridge))["engine"]["ledger_ext"] is True


def test_backfill_pending_anomalies_and_exposure_dry_and_live(bridge, engine):
    engine.add_position("EUL/USDT", "long", amount=10.0, mark_price=2.0)
    engine.add_position("ZK/USDT", "short", amount=100.0, mark_price=0.05)
    engine.add_account_snapshot(cycle_id=1, equity=1000.0, available=900.0,
                                anomalies=[{"symbol": "TIA/USDT", "kind": "qty"}, "junk"])
    put(engine, "backfill_pending", {"EUL/USDT": T0 - 50, "ZK/USDT": T0 - 10})
    group = fields(snap_of(bridge))["engine"]
    assert group["backfill_pending"] is None                        # 演练：null
    assert group["anomalies"] == [{"symbol": "TIAUSDT", "kind": "qty"}]
    exposure = group["exposure"]
    assert (D(exposure["long_notional"]), D(exposure["short_notional"]), D(exposure["net_notional"])) == (
        D("20"), D("5"), D("15"))                                 # 没有 positions_ext：持仓表的数量 × 标记价
    assert (exposure["margin_used_est"], exposure["margin_note"]) == (None, "dry_not_simulated")


def test_exposure_and_backfill_on_a_live_ledger(tmp_path):
    bridge = make_bridge_dirs(tmp_path / "bridge")
    kit = make_engine(bridge, mode="live", heartbeat_ms=T0)
    try:
        migrate(kit)
        kit.add_account_snapshot(cycle_id=1, equity=1000.0, available=940.0, mode="live", positions_ext=json.dumps([
            {"symbol": "EUL/USDT", "side": "long", "contracts": 10.0, "mark_price": 2.0, "notional": 20.0},
            {"symbol": "ZK/USDT", "side": "short", "contracts": 100.0, "mark_price": 0.05, "notional": -5.0},
            {"symbol": "TIA/USDT", "side": "long", "notional": "12"},                  # 金额是字符串：跳过
            "junk"]))
        kit.set_state("backfill_pending", json.dumps({"EUL/USDT": T0 - 50, "ZK/USDT": T0 - 10}), updated_ms=T0 + 1)
        group = fields(snap_of(bridge))["engine"]
        assert group["exposure"] == {"long_notional": "20.0", "short_notional": "5.0", "net_notional": "15.0",
                                     "margin_used_est": "60.0", "margin_note": ""}
        assert group["backfill_pending"] == {"symbols": 2, "oldest_ms": T0 - 50}
    finally:
        kit.close()


# ====================================================================== 形状错误


ORIGINAL_ENGINE_KEYS = 24


@pytest.mark.parametrize("key, bad, new_key, expected", [
    ("open_holds", {"EUL/USDT": {"since_ms": None, "items": [{"reason": "x"}]}}, "open_holds", []),
    ("open_holds", {"EUL/USDT": {"since_ms": T0, "items": "foreign_order"}}, "open_holds", []),
    ("open_holds", "[1, 2]", "open_holds", None),
    ("stop_missing", {"symbol": "EUL/USDT"}, "stop_missing", None),
    ("exchange_orders", {"read_ok": True, "foreign": 5}, "exchange_orders", None),
    ("account_config", {"status": "ok", "symbols": ["EUL/USDT"]}, "account_config", None),
    ("capabilities", "not json", "capabilities", None),
])
def test_bad_shapes_never_raise_and_leave_the_original_keys_alone(bridge, engine, key, bad, new_key, expected):
    engine.add_position("EUL/USDT", "long")
    put(engine, "capabilities", CAPS)
    baseline = fields(snap_of(bridge))
    put(engine, key, bad if isinstance(bad, str) else bad)
    damaged = fields(snap_of(bridge))
    assert damaged["engine"][new_key] == expected
    for group in ("account", "counts", "stream", "reconcile", "position_mode", "restrictions", "risk", "limits"):
        assert damaged[group] == baseline[group], group
    assert list(damaged["engine"])[:ORIGINAL_ENGINE_KEYS] == list(baseline["engine"])[:ORIGINAL_ENGINE_KEYS]
    for name in list(baseline["engine"])[:ORIGINAL_ENGINE_KEYS]:
        assert damaged["engine"][name] == baseline["engine"][name], name


def test_string_amounts_in_positions_ext_are_skipped(bridge, engine):
    engine.add_position("EUL/USDT", "long", amount=1.0, mark_price=3.0)
    engine.add_account_snapshot(cycle_id=1, positions_ext=json.dumps([{"symbol": "EUL/USDT", "side": "long",
                                                                       "notional": "abc"}]))
    exposure = fields(snap_of(bridge))["engine"]["exposure"]
    assert exposure["long_notional"] == "0" and exposure["short_notional"] == "0"


def test_a_failing_helper_only_nulls_its_own_key(bridge, engine, monkeypatch):
    put(engine, "capabilities", CAPS)
    put(engine, "open_holds", {})
    monkeypatch.setattr(views, "_ev_exposure", lambda snap: 1 / 0)
    group = fields(snap_of(bridge))["engine"]
    assert group["exposure"] is None and group["open_holds"] == [] and group["capabilities"] == CAPS

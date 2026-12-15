"""ledger.engine_reader：指向文件的判定、可用性原因码、每条查询的列和排序、只读、和引擎的写连接并存。

假的引擎账本由 ``bridge_kit`` 按引擎的建表语句和打开方式建在 ``tmp_path`` 里。测试不导入引擎的任何模块。
环境变量 ``DMR_ENGINE_SNAPSHOT`` 指向一份真实的引擎账本文件时，最后一组用例对它执行全部查询（先复制到
``tmp_path`` 再读）；没有这个变量就跳过。
"""
from __future__ import annotations

import ast
import logging
import os
import shutil
import sqlite3
import threading
from pathlib import Path

import pytest

from bridge_kit import (
    HALF_HOUR_MS,
    T0,
    EngineLedgerKit,
    make_bridge_dirs,
    make_engine,
    order_row_close,
    order_row_dry_error,
    order_row_open,
    order_row_stop_cancel,
    order_row_stop_place,
    write_json,
    write_pointer,
)
from dmr_kernel.bridge import EngineBridge, bridge_layout
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.ledger import engine_reader as er
from dmr_kernel.ledger.engine_reader import EngineLedgerUnavailable, EnginePointer, EngineReader, read_pointer

POSITION_COLS = ["symbol", "side", "program", "amount", "entry_price", "entry_ms", "origin", "timeframe_short",
                 "timeframe_long", "stop_price", "stop_order_id", "kline_cycle_count", "mark_price", "unrealized_pnl",
                 "in_list", "version", "updated_ms"]
TRADE_COLS = ["id", "symbol", "side", "program", "model", "origin", "amount", "entry_price", "entry_ms", "exit_price",
              "exit_ms", "exit_reason", "exit_order_id", "gross_pnl", "fee", "net_pnl", "pnl_is_estimate", "mode"]
ORDER_COLS = ["id", "ts_ms", "cycle_id", "symbol", "side", "position_side", "category", "reason", "req_amount",
              "ref_price", "client_order_id", "exchange_order_id", "result", "avg_price", "filled", "error", "mode"]
ORDER_AFTER_COLS = ["id", "ts_ms", "symbol", "position_side", "category", "client_order_id", "result", "error"]
FILL_COLS = ["id", "exchange_trade_id", "exchange_order_id", "symbol", "side", "position_side", "amount", "price",
             "fee", "fee_asset", "realized_pnl", "ts_ms"]
CYCLE_COLS = ["cycle_id", "program", "timeframe", "trigger_ms", "started_ms", "finished_ms", "symbols", "ok", "errors",
              "skipped", "opens", "closes", "settings_version", "business_date", "model", "mode", "note"]
SYMBOL_CYCLE_COLS = ["id", "cycle_id", "symbol", "program", "timeframe", "timeframe_long", "group_no", "in_list",
                     "started_ms", "fetch_delay_ms", "duration_ms", "prev_dmr", "dmr", "long_dmr", "long_trend",
                     "cross_signal", "final_signal", "signal", "source", "action", "permit", "permit_reason", "error"]
MARK_KEYS = ["cycle_id", "finished_cycle_id", "order_event_id", "trade_id", "gate_event_id", "account_snapshot_id"]
# 第二阶段（约定 §2.6）：读取器给每一行补齐的扩展列；旧账本（本文件建的账本都没迁移过）读出来是 None
POSITION_EXT = ["entry_order_id", "entry_cycle_id", "entry_reason", "signal_ms", "notional_usdt", "settings_version",
                "leverage", "margin_mode", "liquidation_price", "exchange_qty", "exchange_seen_ms", "qty_consistent"]
TRADE_EXT = ["entry_order_id", "entry_fill_price", "entry_fee", "exit_fee", "fee_asset", "funding", "cost_note",
             "est_exit_price", "est_gross_pnl", "entry_reason", "entry_cycle_id", "exit_cycle_id", "signal_ms",
             "timeframe_short", "timeframe_long", "notional_usdt", "settings_version", "entry_leverage",
             "entry_margin_mode"]
ORDER_EXT = ["sent_ms", "exchange_status", "verify_result", "verify_detail"]
STATE_KEYS_25 = {"schema_version", "boot_id", "pid", "started_ms", "heartbeat_ms", "mode", "program", "model",
                 "selfcheck", "last_cycle_id", "leverage", "leverage_blocked", "capital_basis", "gross_notional",
                 "slots_used", "slots_max", "settings_version", "business_date", "opens_today", "denials_today",
                 "tf_pair", "gate_armed", "rss_kb", "rss_peak_kb", "ledger_errors"}


@pytest.fixture
def bridge(tmp_path) -> Path:
    return make_bridge_dirs(tmp_path / "bridge")


@pytest.fixture
def engine(bridge):
    kit = make_engine(bridge)
    yield kit
    kit.close()


def reader_for(bridge: Path, *, now: int = T0 + 5000, busy_timeout_ms: int = er.BUSY_TIMEOUT_MS) -> EngineReader:
    return EngineReader(bridge, now_ms=lambda: now, busy_timeout_ms=busy_timeout_ms)


def reason_of(call) -> str:
    with pytest.raises(EngineLedgerUnavailable) as caught:
        call()
    return caught.value.reason


# ---------------------------------------------------------------- 常量


def test_constants_are_the_contract_values():
    assert er.SCHEMA_VERSION == "1" and er.BUSY_TIMEOUT_MS == 2000
    assert er.DB_FILES == {"dry": "engine_dry.sqlite", "live": "engine.sqlite"}
    assert er.RECENT_CYCLES == 4 and er.DMR_MAX_CYCLES == 4000


def test_module_contains_only_select_statements():
    """模块里的 SQL 只有 SELECT，另加读事务的 BEGIN / ROLLBACK。"""
    statements = {name: value for name, value in vars(er).items() if name.startswith("Q") and isinstance(value, str)}
    assert len(statements) >= 20
    for name, sql in statements.items():
        assert sql.startswith("SELECT "), name
        padded = f" {sql.upper()} "
        for word in (" INSERT ", " UPDATE ", " DELETE ", " CREATE ", " DROP ", " VACUUM", " PRAGMA ", " ATTACH ",
                     " REPLACE ", " ALTER "):
            assert word not in padded, (name, word)
    tree = ast.parse(Path(er.__file__).read_text(encoding="utf-8"))
    literals = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "execute":
            first = node.args[0]
            if isinstance(first, ast.Constant):
                literals.add(first.value)
            else:
                assert isinstance(first, ast.Name), ast.dump(first)      # 变量：上面那些 Q 开头的常量
    assert literals == {"BEGIN", "ROLLBACK"}
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert {m for m in imported if m and m.startswith("dmr_kernel")} == {"dmr_kernel.ledger.connect"}


# ---------------------------------------------------------------- 指向文件


def test_pointer_is_read_into_a_record(bridge):
    write_pointer(bridge, mode="live", boot_id="b-1", pid=77, started_ms=T0)
    assert read_pointer(bridge) == EnginePointer(mode="live", db_file="engine.sqlite", boot_id="b-1", pid=77,
                                                 started_ms=T0)


def test_missing_pointer_means_no_engine(bridge, tmp_path):
    assert reason_of(lambda: read_pointer(bridge)) == "pointer_missing"
    assert reason_of(lambda: read_pointer(tmp_path / "no-such-dir")) == "pointer_missing"


GOOD_POINTER = {"mode": "dry", "db_file": "engine_dry.sqlite", "boot_id": "b-1", "pid": 77, "started_ms": T0}


@pytest.mark.parametrize("pointer", [
    ["not", "an", "object"],
    {k: v for k, v in GOOD_POINTER.items() if k != "boot_id"},          # 缺键
    {**GOOD_POINTER, "pid": "77"},                                       # 类型不对
    {**GOOD_POINTER, "pid": True},
    {**GOOD_POINTER, "started_ms": 1.5},
    {**GOOD_POINTER, "boot_id": ""},
    {**GOOD_POINTER, "boot_id": 5},
    {**GOOD_POINTER, "mode": "paper"},                                   # mode 不是 dry/live
    {**GOOD_POINTER, "db_file": "other.sqlite"},                         # 不是两个文件名之一
    {**GOOD_POINTER, "db_file": "../engine_dry.sqlite"},                 # 路径穿越
    {**GOOD_POINTER, "db_file": "/etc/passwd"},
    {**GOOD_POINTER, "db_file": "engine.sqlite"},                        # 和 mode 不配对
    {**GOOD_POINTER, "mode": "live"},                                    # 同上，反过来
])
def test_malformed_pointer_content(bridge, pointer):
    write_json(bridge / "engine_current.json", pointer)
    assert reason_of(lambda: read_pointer(bridge)) == "pointer_malformed"


def test_pointer_that_is_not_json_or_not_a_file(bridge):
    (bridge / "engine_current.json").write_bytes(b"{\"mode\": \"dry\", ")
    assert reason_of(lambda: read_pointer(bridge)) == "pointer_malformed"
    (bridge / "engine_current.json").write_bytes(b"\xff\xfe\x00")
    assert reason_of(lambda: read_pointer(bridge)) == "pointer_malformed"
    (bridge / "engine_current.json").unlink()
    (bridge / "engine_current.json").mkdir()
    assert reason_of(lambda: read_pointer(bridge)) == "pointer_malformed"


# ---------------------------------------------------------------- 可用性原因码


def test_each_unavailable_reason(bridge, tmp_path):
    reader = reader_for(bridge)
    assert reason_of(reader.positions) == "pointer_missing"

    write_pointer(bridge, boot_id="boot-a")
    assert reason_of(reader.positions) == "db_missing"

    db = bridge / "engine_dry.sqlite"
    db.write_bytes(b"this is not a sqlite database, just some bytes" * 50)
    assert reason_of(reader.positions) == "db_unreadable"

    db.unlink()
    sqlite3.connect(db).close()  # 空库：表不存在
    db.touch()
    assert reason_of(reader.positions) == "db_unreadable"

    db.unlink()
    kit = EngineLedgerKit(db)
    try:
        assert reason_of(reader.positions) == "schema_mismatch"          # engine_state 还是空的
        kit.start(boot_id="boot-a", schema_version="2")
        assert reason_of(reader.positions) == "schema_mismatch"
        kit.set_state("schema_version", "1")
        assert reader.positions() == []                                   # 这时读得到了
        kit.set_state("boot_id", "boot-b")                                # 引擎正在启动的一瞬间：账本先于指向文件
        assert reason_of(reader.positions) == "pointer_mismatch"
        kit.set_state("boot_id", "boot-a")
        kit.set_state("mode", "live")
        assert reason_of(reader.positions) == "pointer_mismatch"
    finally:
        kit.close()


def test_busy_ledger_becomes_db_busy_after_the_timeout(bridge, engine):
    """引擎的连接用独占方式占着库（WAL 下只有这样才会挡住读）：读取器等过忙等待时限后报 db_busy。"""
    engine.conn.execute("PRAGMA locking_mode=EXCLUSIVE")
    engine.set_state("heartbeat_ms", T0 + 1)  # 独占方式下的第一次写之后，别的连接一律 SQLITE_BUSY
    reader = reader_for(bridge, busy_timeout_ms=150)
    assert reason_of(reader.positions) == "db_busy"
    snap = reader.snapshot()
    assert snap.available is False and snap.reason == "db_busy"


def test_every_method_raises_with_the_reason_and_snapshot_never_raises(bridge):
    reader = reader_for(bridge)
    calls = [
        reader.positions, reader.trades, reader.trades_in_window, lambda: reader.trades_for_symbol("A/USDT", since_ms=0),
        lambda: reader.stop_history("A/USDT", since_ms=0), reader.order_events,
        lambda: reader.order_events_after(0, upto_id=5), reader.fills, reader.latest_symbol_rows,
        lambda: reader.dmr_points("A/USDT", tf="30m", role="own", from_ms=0, to_ms=1),
        lambda: reader.symbol_history("A/USDT"),
    ]
    for call in calls:
        assert reason_of(call) == "pointer_missing"
    snap = reader.snapshot()
    assert snap.available is False and snap.reason == "pointer_missing" and snap.read_ms == T0 + 5000
    assert snap.pointer is None and snap.state == {} and snap.state_updated_ms == {} and snap.positions == ()
    assert snap.account is None and snap.cycle is None and snap.marks == {}

    (bridge / "engine_current.json").write_bytes(b"garbage")
    assert reader.snapshot().reason == "pointer_malformed"
    write_pointer(bridge)
    (bridge / "engine_dry.sqlite").write_bytes(b"\x00" * 4096 + b"junk" * 100)
    assert reader.snapshot().reason == "db_unreadable"


def test_reason_changes_are_logged_once_each(bridge, caplog):
    reader = reader_for(bridge)
    with caplog.at_level(logging.INFO, logger="dmr_kernel.ledger.engine_reader"):
        for _ in range(3):
            assert reader.snapshot().available is False
        kit = make_engine(bridge)
        try:
            for _ in range(3):
                assert reader.snapshot().available is True
                assert reader.positions() == []
        finally:
            kit.close()
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2, lines
    assert "pointer_missing" in lines[0] and "可以读取" in lines[1]


# ---------------------------------------------------------------- 快照


def test_snapshot_reads_state_positions_account_cycle_and_marks_together(bridge, engine):
    engine.add_position("ZK/USDT", "short", entry_ms=T0 + 5)
    engine.add_position("EUL/USDT", "long", stop_order_id="555", stop_price=1.2, version=3)
    c1 = engine.add_cycle(trigger_ms=T0, symbols=2)
    c2 = engine.add_cycle(trigger_ms=T0 + HALF_HOUR_MS, finished=False)
    engine.add_account_snapshot(ts_ms=T0 + 1, cycle_id=c1, equity=1234.5,
                                untracked=[{"symbol": "TIA/USDT", "side": "long", "contracts": 3, "notional": 12.5}],
                                anomalies=["position_mode_unknown"])
    engine.add_order(order_row_open())
    engine.add_trade("EUL/USDT")
    engine.add_gate_event(symbol="EUL/USDT")
    engine.heartbeat(T0 + 4000)

    snap = reader_for(bridge).snapshot()
    assert snap.available is True and snap.reason is None and snap.read_ms == T0 + 5000
    assert snap.pointer == EnginePointer("dry", "engine_dry.sqlite", "boot-a", 4242, T0)
    assert set(snap.state) == STATE_KEYS_25
    assert all(v is None or isinstance(v, str) for v in snap.state.values())
    assert snap.state["heartbeat_ms"] == str(T0 + 4000) and snap.state_updated_ms["heartbeat_ms"] == T0 + 4000
    assert snap.state["gate_armed"] == "1" and snap.state_updated_ms["mode"] == T0
    assert isinstance(snap.positions, tuple)
    assert [(p["symbol"], p["side"]) for p in snap.positions] == [("EUL/USDT", "long"), ("ZK/USDT", "short")]
    assert list(snap.positions[0]) == POSITION_COLS + POSITION_EXT and snap.positions[0]["version"] == 3
    assert snap.account["equity"] == 1234.5 and snap.account["ts_ms"] == T0 + 1
    assert snap.account["untracked_positions"] == [{"symbol": "TIA/USDT", "side": "long", "contracts": 3,
                                                    "notional": 12.5}]
    assert snap.account["anomalies"] == ["position_mode_unknown"]
    assert list(snap.cycle) == CYCLE_COLS and snap.cycle["cycle_id"] == c2 and snap.cycle["finished_ms"] is None
    assert list(snap.marks) == MARK_KEYS
    assert snap.marks == {"cycle_id": c2, "finished_cycle_id": c1, "order_event_id": 1, "trade_id": 1,
                          "gate_event_id": 1, "account_snapshot_id": 1}


def test_snapshot_of_a_fresh_ledger_has_empty_parts(bridge, engine):
    snap = reader_for(bridge).snapshot()
    assert snap.available is True and snap.positions == () and snap.account is None and snap.cycle is None
    assert snap.marks == dict.fromkeys(MARK_KEYS)


@pytest.mark.parametrize("text", ["not json", "{\"a\": 1}", "3", None])
def test_account_json_columns_that_are_not_lists_become_empty_lists(bridge, engine, text):
    engine.add_account_snapshot(untracked=text, anomalies=text)
    snap = reader_for(bridge).snapshot()
    assert snap.account["untracked_positions"] == [] and snap.account["anomalies"] == []


def test_snapshot_is_unavailable_when_the_pointer_changes_during_the_read(bridge, engine, monkeypatch):
    real = er.read_pointer
    calls = []

    def flipping(bridge_dir):
        calls.append(1)
        if len(calls) == 2:  # 第二次读指向文件之前，引擎「重启」了
            write_pointer(bridge_dir, boot_id="boot-b")
        return real(bridge_dir)

    monkeypatch.setattr(er, "read_pointer", flipping)
    snap = reader_for(bridge).snapshot()
    assert len(calls) == 2 and snap.available is False and snap.reason == "pointer_mismatch"


def test_live_mode_reads_the_live_file(bridge):
    kit = make_engine(bridge, mode="live", boot_id="live-1")
    try:
        kit.add_position("EUL/USDT")
        snap = reader_for(bridge).snapshot()
        assert snap.available and snap.pointer.db_file == "engine.sqlite" and snap.state["mode"] == "live"
        assert len(snap.positions) == 1
    finally:
        kit.close()


# ---------------------------------------------------------------- 只读、并存


def test_reader_connection_refuses_every_write(bridge, engine):
    reader = reader_for(bridge)
    for sql in ("INSERT INTO engine_state(key, value, updated_ms) VALUES('x', 'y', 1)",
                "UPDATE engine_state SET value = 'zzz'", "DELETE FROM engine_state",
                "CREATE TABLE intruder(a INTEGER)", "CREATE INDEX ix_x ON cycle(trigger_ms)"):
        with pytest.raises(EngineLedgerUnavailable) as caught:
            with reader._session() as session:
                session.conn.execute(sql)
        assert caught.value.reason == "db_unreadable"
    assert reader.snapshot().state["boot_id"] == "boot-a"
    names = {r[0] for r in engine.conn.execute("SELECT name FROM sqlite_master")}
    assert "intruder" not in names and "ix_x" not in names


def test_reads_work_while_the_engine_holds_a_write_transaction(bridge, engine):
    engine.add_position("EUL/USDT")
    reader = reader_for(bridge)
    engine.begin()                                   # 引擎的写事务开着，还没提交
    engine.insert("position", symbol="ZK/USDT", side="long", program="short", version=1)
    engine.set_state("heartbeat_ms", T0 + 9000)
    try:
        snap = reader.snapshot()
        assert snap.available is True
        assert [p["symbol"] for p in snap.positions] == ["EUL/USDT"]          # 只看到已提交的内容
        assert snap.state["heartbeat_ms"] == str(T0)
        assert [p["symbol"] for p in reader.positions()] == ["EUL/USDT"]
    finally:
        engine.commit()
    assert [p["symbol"] for p in reader.positions()] == ["EUL/USDT", "ZK/USDT"]
    assert reader.snapshot().state["heartbeat_ms"] == str(T0 + 9000)


def test_no_connection_is_kept_between_calls(bridge, engine):
    reader = reader_for(bridge)
    engine.add_position("EUL/USDT")
    reader.snapshot()
    reader.positions()
    # 读取器要是还开着读事务，引擎这边截断式的检查点会报忙（第一列是 1）
    busy, _log_frames, _checkpointed = engine.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    assert busy == 0
    assert reader.positions()[0]["symbol"] == "EUL/USDT"


# ---------------------------------------------------------------- 每条查询的列和排序


def test_positions_columns_and_order(bridge, engine):
    engine.add_position("ZK/USDT", "short")
    engine.add_position("EUL/USDT", "short")
    engine.add_position("EUL/USDT", "long", program="short")
    engine.add_position("EUL/USDT", "long", program="long", amount=None, entry_price=None, entry_ms=None)
    rows = reader_for(bridge).positions()
    assert all(list(r) == POSITION_COLS + POSITION_EXT for r in rows)
    assert [(r["symbol"], r["side"], r["program"]) for r in rows] == [
        ("EUL/USDT", "long", "long"), ("EUL/USDT", "long", "short"), ("EUL/USDT", "short", "short"),
        ("ZK/USDT", "short", "short")]
    assert rows[0]["amount"] is None and rows[0]["entry_ms"] is None
    assert isinstance(rows[1]["amount"], float) and isinstance(rows[1]["version"], int)


def _five_trades(engine) -> list[int]:
    return [
        engine.add_trade("EUL/USDT", "long", exit_ms=T0 + 100, model="m1", origin="strategy"),
        engine.add_trade("ZK/USDT", "short", exit_ms=T0 + 300, model="m1", origin="strategy"),
        engine.add_trade("EUL/USDT", "long", exit_ms=T0 + 300, model="m2", origin="claimed"),
        engine.add_trade("TIA/USDT", "long", exit_ms=T0 + 200, model="m1", origin="strategy"),
        engine.add_trade("ZK/USDT", "long", exit_ms=T0 + 500, model="m2", origin="claimed"),
    ]


def test_trades_columns_order_filters_and_total(bridge, engine):
    ids = _five_trades(engine)
    reader = reader_for(bridge)
    rows, total = reader.trades()
    assert total == 5 and all(list(r) == TRADE_COLS + TRADE_EXT for r in rows)
    assert [r["id"] for r in rows] == [ids[4], ids[2], ids[1], ids[3], ids[0]]      # exit_ms 降序，相同时 id 降序
    rows, total = reader.trades(order="asc")
    assert [r["id"] for r in rows] == [ids[0], ids[3], ids[1], ids[2], ids[4]]      # 升序，相同时 id 升序
    rows, total = reader.trades(limit=2)
    assert [r["id"] for r in rows] == [ids[4], ids[2]] and total == 5              # 总数不受 limit 影响

    assert [r["id"] for r in reader.trades(symbol="EUL/USDT")[0]] == [ids[2], ids[0]]
    assert reader.trades(symbol="EUL/USDT")[1] == 2
    assert [r["id"] for r in reader.trades(side="short")[0]] == [ids[1]]
    assert [r["id"] for r in reader.trades(model="m2")[0]] == [ids[4], ids[2]]
    assert [r["id"] for r in reader.trades(origin="claimed", symbol="ZK/USDT")[0]] == [ids[4]]
    rows, total = reader.trades(since_ms=T0 + 200, until_ms=T0 + 300)               # 含两端
    assert [r["id"] for r in rows] == [ids[2], ids[1], ids[3]] and total == 3
    assert reader.trades(symbol="NOPE/USDT") == ([], 0)
    assert rows[0]["fee"] is None and rows[0]["pnl_is_estimate"] == 1 and rows[0]["net_pnl"] == rows[0]["gross_pnl"]
    with pytest.raises(ValueError):
        reader.trades(order="sideways")


def test_trades_in_window_and_trades_for_symbol(bridge, engine):
    ids = _five_trades(engine)
    reader = reader_for(bridge)
    rows = reader.trades_in_window()
    assert all(list(r) == TRADE_COLS + TRADE_EXT for r in rows)
    assert [r["id"] for r in rows] == [ids[0], ids[3], ids[1], ids[2], ids[4]]      # exit_ms、id 升序
    assert [r["id"] for r in reader.trades_in_window(since_ms=T0 + 300)] == [ids[1], ids[2], ids[4]]
    assert [r["id"] for r in reader.trades_in_window(until_ms=T0 + 200)] == [ids[0], ids[3]]

    rows = reader.trades_for_symbol("EUL/USDT", since_ms=0)
    assert all(list(r) == ["id", "symbol", "side", "program", "entry_price", "entry_ms", "exit_price", "exit_ms",
                           "exit_reason"] for r in rows)
    assert [r["id"] for r in rows] == [ids[0], ids[2]]
    assert [r["id"] for r in reader.trades_for_symbol("EUL/USDT", since_ms=T0 + 300)] == [ids[2]]
    assert reader.trades_for_symbol("EUL/USDT", since_ms=T0 + 301) == []


def test_stop_history_columns_and_order(bridge, engine):
    late = engine.add_stop("EUL/USDT", ts_ms=T0 + 900, stop_price=1.45)
    early = engine.add_stop("EUL/USDT", ts_ms=T0 + 100, stop_price=1.40)
    same = engine.add_stop("EUL/USDT", ts_ms=T0 + 900, stop_price=1.46)
    engine.add_stop("ZK/USDT", ts_ms=T0 + 500)
    reader = reader_for(bridge)
    rows = reader.stop_history("EUL/USDT", since_ms=0)
    assert all(list(r) == ["id", "symbol", "side", "program", "stop_price", "ts_ms"] for r in rows)
    assert [r["id"] for r in rows] == [early, late, same]
    assert [r["id"] for r in reader.stop_history("EUL/USDT", since_ms=T0 + 900)] == [late, same]


def _order_rows(engine) -> list[int]:
    return [
        engine.add_order(order_row_open("EUL/USDT", client_order_id="o-1")),
        engine.add_order(order_row_stop_place("EUL/USDT", client_order_id="s-1")),
        engine.add_order(order_row_stop_cancel("EUL/USDT")),
        engine.add_order(order_row_stop_cancel(None)),                        # 币种也是空的变体
        engine.add_order(order_row_dry_error("ZK/USDT")),                     # result='dry' 而 error 非空
        engine.add_order(order_row_close("EUL/USDT", client_order_id="c-1")),
    ]


def test_order_events_columns_order_and_the_four_row_shapes(bridge, engine):
    ids = _order_rows(engine)
    reader = reader_for(bridge)
    rows = reader.order_events()
    assert all(list(r) == ORDER_COLS + ORDER_EXT for r in rows)
    assert [r["id"] for r in rows] == list(reversed(ids))                     # 新的在前
    by_id = {r["id"]: r for r in rows}
    opened, placed, cancelled, blank, failed, closed = (by_id[i] for i in ids)
    assert opened["category"] == "open" and opened["ref_price"] is None and opened["side"] == "buy"
    assert placed["category"] == "stop_place" and placed["ref_price"] == 1.4
    assert cancelled["category"] == "stop_cancel" and cancelled["exchange_order_id"] == "7001"
    for column in ("side", "position_side", "req_amount", "ref_price", "client_order_id"):
        assert cancelled[column] is None and blank[column] is None
    assert blank["symbol"] is None
    assert failed["result"] == "dry" and failed["error"]
    assert closed["cycle_id"] is None and closed["reason"] == "web_command"

    assert [r["id"] for r in reader.order_events(limit=2)] == [ids[5], ids[4]]
    assert [r["id"] for r in reader.order_events(symbol="EUL/USDT")] == [ids[5], ids[2], ids[1], ids[0]]
    assert reader.order_events(symbol="NOPE/USDT") == []


def test_order_events_after_bounds(bridge, engine):
    ids = _order_rows(engine)
    reader = reader_for(bridge)
    rows = reader.order_events_after(ids[1], upto_id=ids[4])
    assert all(list(r) == ORDER_AFTER_COLS + ORDER_EXT for r in rows)
    assert [r["id"] for r in rows] == [ids[2], ids[3], ids[4]]                # 下界不含，上界含，升序
    assert rows[1]["symbol"] is None and rows[1]["position_side"] is None and rows[1]["client_order_id"] is None
    assert reader.order_events_after(ids[5], upto_id=ids[5]) == []
    assert [r["id"] for r in reader.order_events_after(0, upto_id=10**9)] == ids
    assert [r["id"] for r in reader.order_events_after(0, upto_id=10**9, limit=2)] == ids[:2]
    assert [r["id"] for r in reader.order_events_after(0, upto_id=ids[0])] == [ids[0]]


def test_fills_columns_order_and_filter(bridge, engine):
    a = engine.add_fill("EUL/USDT", exchange_trade_id="t-1", ts_ms=T0 + 100)
    b = engine.add_fill("ZK/USDT", exchange_trade_id="t-2", ts_ms=T0 + 300)
    c = engine.add_fill("EUL/USDT", exchange_trade_id="t-3", ts_ms=T0 + 300)
    reader = reader_for(bridge)
    rows = reader.fills()
    assert all(list(r) == FILL_COLS for r in rows)
    assert [r["id"] for r in rows] == [c, b, a]                               # ts_ms 降序，相同时 id 降序
    assert [r["id"] for r in reader.fills(symbol="EUL/USDT")] == [c, a]
    assert [r["id"] for r in reader.fills(limit=1)] == [c]


def test_latest_symbol_rows_only_cover_the_recent_cycles(bridge, engine):
    reader = reader_for(bridge)
    assert reader.latest_symbol_rows() == ([], None)                          # 一轮都没有
    cycles = [engine.add_cycle(trigger_ms=T0 + i * HALF_HOUR_MS) for i in range(6)]
    assert cycles == [1, 2, 3, 4, 5, 6]
    engine.add_symbol_cycle(1, "OLD/USDT", dmr=0.11)                          # 只在前 2 轮出现过的币
    engine.add_symbol_cycle(2, "OLD/USDT", dmr=0.12)
    engine.add_symbol_cycle(2, "GONE/USDT", dmr=0.22)
    engine.add_symbol_cycle(3, "EDGE/USDT", dmr=0.33)                         # 正好在最近 4 轮的边上
    for cycle_id in (1, 2, 3, 4, 5, 6):
        engine.add_symbol_cycle(cycle_id, "EUL/USDT", dmr=cycle_id / 10)
    engine.add_symbol_cycle(5, "ZK/USDT", dmr=0.55, action="skipped", error="fetch_failed")
    last_zk = engine.add_symbol_cycle(5, "ZK/USDT", dmr=0.56, permit="denied", permit_reason="no_slot")

    rows, finished = reader.latest_symbol_rows()
    assert finished == 6
    assert all(list(r) == SYMBOL_CYCLE_COLS for r in rows)
    assert [r["symbol"] for r in rows] == ["EDGE/USDT", "EUL/USDT", "ZK/USDT"]   # 按币种排序；前 2 轮才有的不出现
    by = {r["symbol"]: r for r in rows}
    assert by["EUL/USDT"]["cycle_id"] == 6 and by["EUL/USDT"]["dmr"] == 0.6
    assert by["ZK/USDT"]["id"] == last_zk and by["ZK/USDT"]["permit_reason"] == "no_slot"
    assert by["EDGE/USDT"]["cycle_id"] == 3

    rows, finished = reader.latest_symbol_rows(recent_cycles=2)
    assert finished == 6 and [r["symbol"] for r in rows] == ["EUL/USDT", "ZK/USDT"]

    engine.add_cycle(trigger_ms=T0 + 6 * HALF_HOUR_MS, finished=False)        # 第 7 轮进行中：最近完成的仍是第 6 轮
    engine.add_symbol_cycle(7, "NEW/USDT")
    rows, finished = reader.latest_symbol_rows()
    assert finished == 6 and [r["symbol"] for r in rows] == ["EDGE/USDT", "EUL/USDT", "NEW/USDT", "ZK/USDT"]


def test_latest_symbol_rows_without_any_finished_cycle(bridge, engine):
    engine.add_cycle(trigger_ms=T0, finished=False)
    engine.add_symbol_cycle(1, "EUL/USDT")
    assert reader_for(bridge).latest_symbol_rows() == ([], None)


def test_symbol_history_has_three_lists_newest_first(bridge, engine):
    for i in range(1, 6):
        engine.add_cycle(trigger_ms=T0 + i * HALF_HOUR_MS)
        engine.add_symbol_cycle(i, "EUL/USDT", dmr=i / 10)
        engine.add_symbol_cycle(i, "ZK/USDT")
    o1 = engine.add_order(order_row_open("EUL/USDT"))
    engine.add_order(order_row_open("ZK/USDT", client_order_id="zk"))
    o2 = engine.add_order(order_row_stop_cancel("EUL/USDT"))
    g1 = engine.add_gate_event(symbol="EUL/USDT", reason="no_slot", ts_ms=T0 + 1)
    engine.add_gate_event(symbol=None, reason="gate_closed")
    g2 = engine.add_gate_event(symbol="EUL/USDT", reason="leverage_cap", ts_ms=T0 + 2, detail="x")

    history = reader_for(bridge).symbol_history("EUL/USDT", cycles=3)
    assert list(history) == ["cycles", "orders", "gate_events"]
    assert [r["cycle_id"] for r in history["cycles"]] == [5, 4, 3]
    assert all(list(r) == SYMBOL_CYCLE_COLS for r in history["cycles"])
    assert [r["id"] for r in history["orders"]] == [o2, o1] and list(history["orders"][0]) == ORDER_COLS + ORDER_EXT
    assert [r["id"] for r in history["gate_events"]] == [g2, g1]
    assert list(history["gate_events"][0]) == ["id", "ts_ms", "cycle_id", "reason", "symbol", "detail"]
    limited = reader_for(bridge).symbol_history("EUL/USDT", cycles=1, orders=1, gate_events=1)
    assert [len(limited[k]) for k in ("cycles", "orders", "gate_events")] == [1, 1, 1]
    empty = reader_for(bridge).symbol_history("NOPE/USDT")
    assert empty == {"cycles": [], "orders": [], "gate_events": []}


# ---------------------------------------------------------------- DMR 曲线的点


def _dmr_ledger(engine) -> None:
    """10 轮，每 30 分钟一轮，从 T0 起。EUL 每轮都有；第 4 轮的 dmr 是空；第 9、10 轮改用 15m/1h。"""
    for i in range(1, 11):
        engine.add_cycle(trigger_ms=T0 + (i - 1) * HALF_HOUR_MS)
        short, long_ = ("15m", "1h") if i >= 9 else ("30m", "2h")
        engine.add_symbol_cycle(i, "EUL/USDT", dmr=None if i == 4 else i / 100, long_dmr=i / 10, timeframe=short,
                                timeframe_long=long_)
        engine.add_symbol_cycle(i, "ZK/USDT", dmr=9.0 + i, long_dmr=90.0 + i)
    engine.add_symbol_cycle(3, "EUL/USDT", program="long", timeframe="2h", timeframe_long="2h", dmr=77.0,
                            long_dmr=88.0)                                    # 长周期程序的行：不用


def test_dmr_points_own_and_long_within_a_time_window(bridge, engine):
    _dmr_ledger(engine)
    reader = reader_for(bridge)
    window = {"from_ms": T0 + HALF_HOUR_MS, "to_ms": T0 + 7 * HALF_HOUR_MS}   # 第 2 到 7 轮；to_ms 不含
    own = reader.dmr_points("EUL/USDT", tf="30m", role="own", **window)
    assert all(list(p) == ["cycle_id", "trigger_ms", "value"] for p in own)
    assert [p["cycle_id"] for p in own] == [2, 3, 5, 6, 7]                    # 第 4 轮的 dmr 是空，不返回
    assert [p["value"] for p in own] == [0.02, 0.03, 0.05, 0.06, 0.07]
    assert [p["trigger_ms"] for p in own] == [T0 + (i - 1) * HALF_HOUR_MS for i in (2, 3, 5, 6, 7)]

    long_ = reader.dmr_points("EUL/USDT", tf="2h", role="long", **window)
    assert [p["cycle_id"] for p in long_] == [2, 3, 4, 5, 6, 7]
    assert [p["value"] for p in long_] == [0.2, 0.3, 0.4, 0.5, 0.6, 0.7]      # 取 long_dmr 列，按 timeframe_long 筛

    assert [p["value"] for p in reader.dmr_points("ZK/USDT", tf="30m", role="own", **window)] == [
        11.0, 12.0, 13.0, 14.0, 15.0, 16.0]
    assert reader.dmr_points("NOPE/USDT", tf="30m", role="own", **window) == []
    with pytest.raises(ValueError):
        reader.dmr_points("EUL/USDT", tf="30m", role="short", **window)


def test_dmr_points_drop_rows_of_another_timeframe(bridge, engine):
    _dmr_ledger(engine)
    reader = reader_for(bridge)
    everything = {"from_ms": 0, "to_ms": T0 + 100 * HALF_HOUR_MS}
    assert [p["cycle_id"] for p in reader.dmr_points("EUL/USDT", tf="30m", role="own", **everything)] == [
        1, 2, 3, 5, 6, 7, 8]                                                  # 第 9、10 轮是 15m 的行：筛掉
    assert [p["cycle_id"] for p in reader.dmr_points("EUL/USDT", tf="15m", role="own", **everything)] == [9, 10]
    assert [p["cycle_id"] for p in reader.dmr_points("EUL/USDT", tf="2h", role="long", **everything)] == [
        1, 2, 3, 4, 5, 6, 7, 8]
    assert [p["cycle_id"] for p in reader.dmr_points("EUL/USDT", tf="1h", role="long", **everything)] == [9, 10]
    assert reader.dmr_points("EUL/USDT", tf="4h", role="own", **everything) == []


def test_dmr_points_empty_window_and_max_cycles_cut(bridge, engine):
    _dmr_ledger(engine)
    reader = reader_for(bridge)
    assert reader.dmr_points("EUL/USDT", tf="30m", role="own", from_ms=0, to_ms=1000) == []       # 窗口里没有轮次
    assert reader.dmr_points("EUL/USDT", tf="30m", role="own", from_ms=T0 + 5, to_ms=T0 + 6) == []
    everything = {"from_ms": 0, "to_ms": T0 + 100 * HALF_HOUR_MS}
    cut = reader.dmr_points("EUL/USDT", tf="30m", role="own", max_cycles=4, **everything)
    assert [p["cycle_id"] for p in cut] == [7, 8]                             # 只在最后 4 轮（7 到 10）里找
    cut = reader.dmr_points("EUL/USDT", tf="2h", role="long", max_cycles=6, **everything)
    assert [p["cycle_id"] for p in cut] == [5, 6, 7, 8]
    assert reader.dmr_points("EUL/USDT", tf="30m", role="own", max_cycles=2, **everything) == []


# ---------------------------------------------------------------- 门面：EngineBridge.snapshot / read


class CountingReader(EngineReader):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.snapshots = 0

    def snapshot(self):
        self.snapshots += 1
        return super().snapshot()


def facade_for(bridge_dir: Path, clock: ManualClock) -> tuple[EngineBridge, CountingReader]:
    reader = CountingReader(bridge_dir, now_ms=clock.now_ms)
    facade = EngineBridge(layout=bridge_layout(bridge_dir), clock=clock, reader=reader, writer=None, commands=None,
                          config_get=lambda key: None, lists=None, kernel_boot_id="k1")
    return facade, reader


async def test_facade_snapshot_is_cached_for_at_most_a_second(bridge, engine):
    clock = ManualClock(T0 + 5000)
    facade, reader = facade_for(bridge, clock)
    first = await facade.snapshot()
    assert first.available is True and first.read_ms == T0 + 5000 and reader.snapshots == 1
    engine.add_position("EUL/USDT")
    clock.advance(999)
    assert await facade.snapshot() is first and reader.snapshots == 1         # 1 秒之内：同一份
    assert await facade.snapshot(max_age_ms=500) is not first                 # 调用方要更新的：现读
    assert reader.snapshots == 2
    fresh = await facade.snapshot(max_age_ms=0)                               # 0 = 必须现读
    assert reader.snapshots == 3 and len(fresh.positions) == 1
    assert await facade.snapshot() is fresh                                   # 现读的那一份成为新的缓存
    clock.advance(1000)
    later = await facade.snapshot()                                           # 满 1 秒：重读
    assert later is not fresh and reader.snapshots == 4 and later.read_ms == T0 + 5000 + 1999
    for _ in range(3):
        assert (await facade.snapshot(max_age_ms=0)).available is True
    assert reader.snapshots == 7


async def test_facade_snapshot_does_not_raise_and_caches_unavailable_too(bridge):
    clock = ManualClock(T0)
    facade, reader = facade_for(bridge, clock)
    snap = await facade.snapshot()
    assert snap.available is False and snap.reason == "pointer_missing"
    assert await facade.snapshot() is snap and reader.snapshots == 1
    kit = make_engine(bridge)
    try:
        assert (await facade.snapshot(max_age_ms=0)).available is True       # 现读：马上看到引擎来了
    finally:
        kit.close()


async def test_facade_read_calls_the_reader_method_in_a_thread(bridge, engine):
    facade, _ = facade_for(bridge, ManualClock(T0))
    engine.add_trade("EUL/USDT", exit_ms=T0 + 5)
    engine.add_trade("ZK/USDT", exit_ms=T0 + 9)
    assert await facade.read("positions") == []
    rows, total = await facade.read("trades", symbol="EUL/USDT", limit=10)
    assert total == 1 and rows[0]["symbol"] == "EUL/USDT"
    assert [r["symbol"] for r in await facade.read("trades_for_symbol", "ZK/USDT", since_ms=0)] == ["ZK/USDT"]
    main_thread = threading.get_ident()
    seen: list[int] = []
    facade.reader.positions = lambda: seen.append(threading.get_ident()) or []
    assert await facade.read("positions") == [] and seen and seen[0] != main_thread
    write_pointer(bridge, boot_id="someone-else")
    with pytest.raises(EngineLedgerUnavailable) as caught:                    # 读不到时把原因码交给调用方
        await facade.read("fills")
    assert caught.value.reason == "pointer_mismatch"


# ---------------------------------------------------------------- 对真实的引擎账本文件（有环境变量才跑）

SNAPSHOT_ENV = "DMR_ENGINE_SNAPSHOT"
needs_snapshot = pytest.mark.skipif(not os.environ.get(SNAPSHOT_ENV),
                                    reason=f"没有设置 {SNAPSHOT_ENV}（指向一份真实的引擎账本文件时才跑）")


@pytest.fixture
def real_reader(tmp_path) -> EngineReader:
    source = Path(os.environ[SNAPSHOT_ENV])
    bridge = make_bridge_dirs(tmp_path / "bridge")
    shutil.copyfile(source, bridge / "engine_dry.sqlite")        # 复制到临时目录再读，不在证据目录里留边文件
    conn = sqlite3.connect(bridge / "engine_dry.sqlite")
    try:
        state = dict(conn.execute("SELECT key, value FROM engine_state WHERE key IN ('boot_id', 'pid', 'started_ms', "
                                  "'mode')").fetchall())
    finally:
        conn.close()
    assert state["mode"] == "dry"
    write_pointer(bridge, mode="dry", boot_id=state["boot_id"], pid=int(state["pid"]),
                  started_ms=int(state["started_ms"]))
    return reader_for(bridge)


@needs_snapshot
def test_real_snapshot_every_query_runs_with_the_recorded_row_counts(real_reader):
    reader = real_reader
    snap = reader.snapshot()
    assert snap.available is True, snap.reason
    assert len(snap.state) == 25 and set(snap.state) == STATE_KEYS_25                    # Q1
    assert snap.positions == () and reader.positions() == []                             # Q2
    assert snap.account["id"] == 11 and snap.account["untracked_positions"] == []        # Q3
    rows, total = reader.trades(side="long", model="m1")                                 # Q4
    assert len(rows) == 3 and total == 3
    assert all(r["fee"] is None and r["pnl_is_estimate"] == 1 for r in rows)
    assert reader.trades(symbol="EUL/USDT")[1] == 1                                      # Q4b
    assert len(reader.trades_in_window()) == 5                                           # Q5
    assert len(reader.trades_for_symbol("EUL/USDT", since_ms=0)) == 1                    # Q6
    assert reader.stop_history("EUL/USDT", since_ms=0) == []                             # Q7
    orders = reader.order_events()                                                       # Q8
    assert len(orders) == 10 and list(orders[0]) == ORDER_COLS + ORDER_EXT
    assert any(o["cycle_id"] is None and o["ref_price"] is None for o in orders)         # 网页指令下的单
    assert [r["id"] for r in reader.order_events_after(7, upto_id=10)] == [8, 9, 10]     # Q9
    assert reader.fills() == []                                                          # Q10
    assert snap.cycle["cycle_id"] == 11                                                  # Q11
    latest, finished = reader.latest_symbol_rows()                                       # Q12
    assert finished == 11 and len(latest) == 23
    assert {r["cycle_id"] for r in latest} <= {8, 9, 10, 11}
    history = reader.symbol_history("EUL/USDT", cycles=200, orders=200, gate_events=200)  # Q13
    assert [len(history[k]) for k in ("cycles", "orders", "gate_events")] == [10, 2, 0]
    assert [snap.marks[k] for k in MARK_KEYS] == [11, 11, 10, 5, 1, 11]                  # Q14
    window = {"from_ms": 1796243400000, "to_ms": 1796259600000}                          # Q17、Q18
    own = reader.dmr_points("EUL/USDT", tf="30m", role="own", **window)
    assert len(own) == 9 and (own[0]["cycle_id"], own[-1]["cycle_id"]) == (2, 10)
    assert [p["trigger_ms"] for p in own] == [1796243400000 + i * 1800000 for i in range(9)]
    long_ = reader.dmr_points("EUL/USDT", tf="2h", role="long", **window)
    assert len(long_) == 9 and (long_[0]["cycle_id"], long_[-1]["cycle_id"]) == (2, 10)
    assert reader.dmr_points("EUL/USDT", tf="30m", role="own", from_ms=0, to_ms=1000) == []


# ---------------------------------------------------------------- P4 K3：§4.13 的 Q19（最近平掉的逐笔）


def test_p4_recent_exits_sum_the_trades_closed_since_the_snapshot_cycle_began(bridge, engine):
    c1 = engine.add_cycle(trigger_ms=T0)                                         # started_ms = T0 + 2000
    engine.add_cycle(trigger_ms=T0 + HALF_HOUR_MS, finished=False)               # 更新的一轮，不是写出快照的那一轮
    engine.add_account_snapshot(ts_ms=T0 + 30_000, cycle_id=c1)
    engine.add_trade("EUL/USDT", "long", exit_ms=T0 + 1999, amount=7.0)          # 早于那一轮开始：不算
    engine.add_trade("EUL/USDT", "long", exit_ms=T0 + 2000, amount=6.0)
    engine.add_trade("EUL/USDT", "long", exit_ms=T0 + 4000, amount=4.0)
    engine.add_trade("ZK/USDT", "short", exit_ms=T0 + 2500, amount=100.0)
    engine.add_trade("TIA/USDT", "long", exit_ms=None, amount=1.0)               # 没有平仓时间：不算

    snap = reader_for(bridge).snapshot()

    assert snap.available is True
    assert snap.recent_exits == (("EUL/USDT", "long", T0 + 4000, 10.0), ("ZK/USDT", "short", T0 + 2500, 100.0))


def test_p4_recent_exits_fall_back_to_the_snapshot_time_when_the_cycle_is_unknown(bridge, engine):
    engine.add_account_snapshot(ts_ms=T0 + 3500, cycle_id=None)
    engine.add_trade("EUL/USDT", "long", exit_ms=T0 + 3000, amount=6.0)
    engine.add_trade("EUL/USDT", "long", exit_ms=T0 + 3500, amount=4.0)
    assert reader_for(bridge).snapshot().recent_exits == (("EUL/USDT", "long", T0 + 3500, 4.0),)

    engine.add_account_snapshot(ts_ms=T0 + 3600, cycle_id=99)                    # 这一轮不在 cycle 表里：同样用快照时间
    assert reader_for(bridge).snapshot().recent_exits == ()


def test_p4_recent_exits_are_empty_without_an_account_snapshot_and_a_failing_query_keeps_the_snapshot(
        bridge, engine, monkeypatch, caplog):
    engine.add_trade("EUL/USDT", "long", exit_ms=T0 + 3000, amount=6.0)
    assert reader_for(bridge).snapshot().recent_exits == ()                      # 没有账户快照

    engine.add_account_snapshot(ts_ms=T0, cycle_id=None)
    monkeypatch.setattr(er, "Q19_RECENT_EXITS", "SELECT symbol FROM no_such_table WHERE ? IS NOT NULL")
    with caplog.at_level(logging.ERROR, logger="dmr_kernel.ledger.engine_reader"):
        snap = reader_for(bridge).snapshot()
    assert snap.available is True and snap.account is not None and snap.recent_exits == ()   # 这一条出错不连累整份快照
    assert any("Q19" in record.getMessage() for record in caplog.records)

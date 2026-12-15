"""第二阶段 S2-T-73（约定 §2.6「读取器」、K-3）：引擎账本读取器兼容旧账本，读得到新列，七个新查询与 ``expect``。

- 旧结构账本（``bridge_kit`` 按第一阶段的建表语句建）：各查询照常，扩展键全是 ``None``，``EngineSnapshot.ext`` 为假。
- 新结构（测试里照 §2.3 的列和类型补列、建 ``funding`` 表）：扩展列有值；只迁移了一部分列时缺的照样补 ``None``。
- ``gate_events_after``、``account_history``、``order_events_window``（连上 ``trigger_ms``；两表都有 ``cycle_id``、``mode`` 不报
  歧义）、``symbol_errors_recent``、``gate_event_id_before``、``order_event_id_before``、``order_events_alert_after``。
- ``Q20_COLUMNS`` 在只读连接上可用；四个方法（K 层修复第 1 轮起另加 ``symbol_errors_recent``）传 ``expect``：与当前指向文件一致照常返回，不一致（换了 ``db_file`` 或
  ``boot_id``）抛 ``EngineLedgerUnavailable("pointer_mismatch")``、不执行查询。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from bridge_kit import T0, EngineLedgerKit, make_bridge_dirs, make_engine, order_row_close, order_row_open, write_pointer
from dmr_kernel.ledger import engine_reader as er
from dmr_kernel.ledger.connect import connect_raw
from dmr_kernel.ledger.engine_reader import EngineLedgerUnavailable, EngineReader

# §2.3 的扩展列（表 → [(列, 类型)…]，按约定的顺序）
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
POSITION_EXT = [name for name, _ in EXT_COLUMNS["position"]]
TRADE_EXT = [name for name, _ in EXT_COLUMNS["trade"]]
ORDER_EXT = [name for name, _ in EXT_COLUMNS["order_event"]]


def migrate(kit: EngineLedgerKit, only: dict[str, list[str]] | None = None) -> None:
    """照 §2.3 给假账本补扩展列（``only`` 给出时只补这些列），建 ``funding`` 表，写 ``ledger_ext='2'``。"""
    kit.begin()
    for table, columns in EXT_COLUMNS.items():
        for name, kind in columns:
            if only is None or name in only.get(table, ()):
                kit.conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {kind}')
    kit.conn.execute("CREATE TABLE IF NOT EXISTS funding(id INTEGER PRIMARY KEY AUTOINCREMENT, tran_id TEXT UNIQUE, "
                     "symbol TEXT, amount REAL, asset TEXT, ts_ms INTEGER, mode TEXT)")
    kit.commit()
    kit.set_state("ledger_ext", "2", updated_ms=T0 + 1)


@pytest.fixture
def bridge(tmp_path) -> Path:
    return make_bridge_dirs(tmp_path / "bridge")


@pytest.fixture
def engine(bridge):
    kit = make_engine(bridge)
    yield kit
    kit.close()


def reader_for(bridge: Path) -> EngineReader:
    return EngineReader(bridge, now_ms=lambda: T0 + 5000)


# ====================================================================== 模块的写法


def test_the_new_constants_are_select_statements_and_the_extension_lists_are_the_contract():
    assert er.Q20_COLUMNS == "SELECT name FROM pragma_table_info(?)"
    for name in ("Q2_POSITIONS", "Q3_ACCOUNT", "Q4_TRADES_DESC", "Q4_TRADES_ASC", "Q5_TRADES_WINDOW", "Q8_ORDERS",
                 "Q9_ORDERS_AFTER", "Q21_GATE_EVENTS_AFTER", "Q22_ACCOUNT_HISTORY", "Q23_ORDERS_WINDOW",
                 "Q24_GATE_EVENT_ID_BEFORE", "Q25_ORDER_EVENT_ID_BEFORE", "Q26_ORDERS_ALERT_AFTER", "Q27_SYMBOL_ERRORS"):
        assert getattr(er, name).startswith("SELECT "), name
    assert list(er._POSITION_EXT) == POSITION_EXT and list(er._TRADE_EXT) == TRADE_EXT
    assert list(er._ORDER_EXT) == ORDER_EXT and er._ACCOUNT_EXT == ("positions_ext", "exchange_orders", "holds")
    assert er._EXT_TABLES == ("position", "trade", "order_event", "account_snapshot")


def test_q20_columns_works_on_a_read_only_connection(engine):
    with closing(connect_raw(engine.path, readonly=True, busy_timeout_ms=2000)) as conn:
        sql = er.Q20_COLUMNS
        names = [row[0] for row in conn.execute(sql, ("order_event",)).fetchall()]
        assert "client_order_id" in names and "sent_ms" not in names
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE x(a)")                             # 连接确实是只读的


def test_session_columns_only_accepts_the_whitelisted_tables(bridge, engine):
    reader = reader_for(bridge)
    with reader._session() as session:
        assert "symbol" in session.columns("position")
        assert session.columns("position") is session.columns("position")    # 同一个会话里缓存
        with pytest.raises(ValueError):
            session.columns("engine_state")


# ====================================================================== 旧账本 / 新账本


def test_an_old_ledger_reads_as_before_with_null_extension_keys(bridge, engine):
    engine.add_position("EUL/USDT", "long")
    engine.add_trade("EUL/USDT", "long", exit_ms=T0)
    engine.add_order(order_row_open("EUL/USDT"))
    engine.add_account_snapshot(cycle_id=1, untracked=[{"symbol": "TIA/USDT", "side": "long"}])
    reader = reader_for(bridge)
    snap = reader.snapshot()
    assert snap.available and snap.ext is False
    assert all(snap.positions[0][key] is None for key in POSITION_EXT)
    assert snap.account["positions_ext"] == [] and snap.account["exchange_orders"] is None
    assert snap.account["holds"] is None and snap.account["untracked_positions"] == [{"symbol": "TIA/USDT",
                                                                                       "side": "long"}]
    rows, total = reader.trades()
    assert total == 1 and all(rows[0][key] is None for key in TRADE_EXT)
    assert all(reader.trades_in_window()[0][key] is None for key in TRADE_EXT)
    assert all(reader.order_events()[0][key] is None for key in ORDER_EXT)
    assert all(reader.order_events_after(0, upto_id=10)[0][key] is None for key in ORDER_EXT)
    assert all(reader.symbol_history("EUL/USDT")["orders"][0][key] is None for key in ORDER_EXT)


def test_a_migrated_ledger_reads_the_extension_values(bridge, engine):
    migrate(engine)
    engine.add_position("EUL/USDT", "long", leverage=5, margin_mode="cross", liquidation_price=0.9, exchange_qty=10.0,
                        exchange_seen_ms=T0 + 3, qty_consistent=1, entry_reason="signal", entry_order_id="9001")
    engine.add_trade("EUL/USDT", "long", exit_ms=T0, entry_fee=0.01, exit_fee=0.02, fee_asset="USDT", funding=-0.003,
                     cost_note="actual", entry_reason="signal", exit_cycle_id=7, notional_usdt=10.0)
    engine.add_order({**order_row_open("EUL/USDT"), "sent_ms": T0 - 5, "exchange_status": "FILLED",
                      "verify_result": "filled_confirmed", "verify_detail": "ok"})
    engine.add_account_snapshot(cycle_id=1, positions_ext=json.dumps([{"symbol": "EUL/USDT", "side": "long"}]),
                                exchange_orders=json.dumps({"read_ok": True}), holds="[1, 2]")
    reader = reader_for(bridge)
    snap = reader.snapshot()
    assert snap.ext is True
    row = snap.positions[0]
    assert (row["leverage"], row["margin_mode"], row["liquidation_price"], row["qty_consistent"]) == (5, "cross", 0.9, 1)
    assert list(row) == list(er._POSITION_BASE) + POSITION_EXT
    assert snap.account["positions_ext"] == [{"symbol": "EUL/USDT", "side": "long"}]
    assert snap.account["exchange_orders"] == {"read_ok": True}
    assert snap.account["holds"] is None                                     # 不是对象：给 None
    trade = reader.trades()[0][0]
    assert (trade["entry_fee"], trade["exit_fee"], trade["fee_asset"], trade["funding"], trade["exit_cycle_id"]) == (
        0.01, 0.02, "USDT", -0.003, 7)
    order = reader.order_events()[0]
    assert (order["sent_ms"], order["exchange_status"], order["verify_result"]) == (T0 - 5, "FILLED",
                                                                                   "filled_confirmed")
    assert reader.order_events_after(0, upto_id=9)[0]["sent_ms"] == T0 - 5
    assert reader.symbol_history("EUL/USDT")["orders"][0]["verify_detail"] == "ok"


def test_a_partly_migrated_ledger_fills_the_missing_columns_with_none(bridge, engine):
    migrate(engine, only={"order_event": ["sent_ms"], "position": ["leverage"]})
    engine.add_order({**order_row_open("EUL/USDT"), "sent_ms": T0 - 1})
    engine.add_position("EUL/USDT", "long", leverage=3)
    reader = reader_for(bridge)
    order = reader.order_events()[0]
    assert order["sent_ms"] == T0 - 1 and order["exchange_status"] is None and order["verify_result"] is None
    assert list(order)[-4:] == ORDER_EXT
    position = reader.positions()[0]
    assert position["leverage"] == 3 and position["margin_mode"] is None
    assert list(position) == list(er._POSITION_BASE) + POSITION_EXT


# ====================================================================== 新查询


def test_gate_events_after_and_the_ids_before(bridge, engine):
    for index in range(5):
        engine.add_gate_event(reason=f"r{index}", symbol="EUL/USDT", ts_ms=T0 + index * 1000, cycle_id=index)
    reader = reader_for(bridge)
    rows = reader.gate_events_after(1, upto_id=4, limit=2)
    assert [row["id"] for row in rows] == [2, 3] and list(rows[0]) == ["id", "ts_ms", "cycle_id", "reason", "symbol",
                                                                       "detail"]
    assert [row["id"] for row in reader.gate_events_after(3, upto_id=4)] == [4]
    assert reader.gate_events_after(5, upto_id=5) == []
    assert reader.gate_event_id_before(T0 + 2500) == 3 and reader.gate_event_id_before(T0) == 0
    engine.add_order(order_row_open("EUL/USDT", ts_ms=T0 + 10))
    engine.add_order(order_row_close("EUL/USDT", ts_ms=T0 + 20, result="failed", error="boom"))
    assert reader.order_event_id_before(T0 + 15) == 1 and reader.order_event_id_before(T0) == 0
    alerts = reader.order_events_alert_after(0, upto_id=2)
    assert [row["id"] for row in alerts] == [1, 2]
    assert list(alerts[0]) == ["id", "ts_ms", "symbol", "position_side", "category", "client_order_id", "result",
                               "error"]


def test_account_history_is_the_window_in_time_order(bridge, engine):
    for offset, equity in ((30, 1003.0), (10, 1001.0), (20, 1002.0), (90, 1009.0)):
        engine.add_account_snapshot(ts_ms=T0 + offset, equity=equity)
    rows = reader_for(bridge).account_history(since_ms=T0 + 10, until_ms=T0 + 30)
    assert [row["equity"] for row in rows] == [1001.0, 1002.0, 1003.0]
    assert list(rows[0]) == ["id", "ts_ms", "cycle_id", "equity", "available", "gross_notional", "capital_basis",
                             "leverage"]
    assert len(reader_for(bridge).account_history(since_ms=T0, until_ms=T0 + 100, limit=2)) == 2


def test_order_events_window_joins_the_trigger_time_without_ambiguity(bridge, engine):
    migrate(engine)
    cycle = engine.add_cycle(trigger_ms=T0 - 60_000, mode="dry")              # cycle 也有 mode、cycle_id 列
    engine.add_order({**order_row_open("EUL/USDT", ts_ms=T0, cycle_id=cycle), "sent_ms": T0 - 10})
    engine.add_order(order_row_close("EUL/USDT", ts_ms=T0 + 5, cycle_id=None))
    engine.add_order({**order_row_open("ZK/USDT", ts_ms=T0 + 6), "category": "stop_place"})
    engine.add_order(order_row_open("EUL/USDT", ts_ms=T0 + 999_999))
    rows = reader_for(bridge).order_events_window(since_ms=T0, until_ms=T0 + 100)
    assert [(row["category"], row["trigger_ms"]) for row in rows] == [("open", T0 - 60_000), ("close", None)]
    assert rows[0]["sent_ms"] == T0 - 10 and rows[0]["mode"] == "dry" and rows[0]["cycle_id"] == cycle
    assert list(rows[0]) == list(er._ORDER_WINDOW_BASE) + ORDER_EXT + ["trigger_ms"]


def test_order_events_window_on_an_old_ledger(bridge, engine):
    engine.add_order(order_row_open("EUL/USDT", ts_ms=T0))
    rows = reader_for(bridge).order_events_window(since_ms=T0, until_ms=T0)
    assert len(rows) == 1 and rows[0]["sent_ms"] is None and rows[0]["trigger_ms"] is None


def test_symbol_errors_recent_counts_errors_in_the_last_finished_cycles(bridge, engine):
    for index in range(4):
        engine.add_cycle(trigger_ms=T0 + index * 1000)
    engine.add_cycle(trigger_ms=T0 + 9000, finished=False)                     # 第 5 轮还没完成
    for cycle_id in (2, 3, 4, 5):
        engine.add_symbol_cycle(cycle_id, "EUL/USDT", action="error", error="x")
    engine.add_symbol_cycle(4, "ZK/USDT", action="error", error="x")
    engine.add_symbol_cycle(4, "TIA/USDT", action="none")
    reader = reader_for(bridge)
    rows = reader.symbol_errors_recent(cycles=2, min_count=2)
    assert [(row["symbol"], row["n"]) for row in rows] == [("EUL/USDT", 3)]       # cycle_id > 4 - 2：3、4、5
    assert {row["symbol"] for row in reader.symbol_errors_recent(cycles=2, min_count=1)} == {"EUL/USDT", "ZK/USDT"}


# ====================================================================== expect


@pytest.mark.parametrize("method, args", [("gate_events_after", (0,)), ("gate_event_id_before", (T0,)),
                                          ("order_event_id_before", (T0,)), ("order_events_alert_after", (0,)),
                                          ("symbol_errors_recent", ())])      # 最后一个：K 层修复第 1 轮 K-S-6
def test_expect_matching_the_pointer_reads_and_a_mismatch_reads_nothing(bridge, engine, monkeypatch, method, args):
    engine.add_gate_event(reason="x", ts_ms=T0 - 1)
    engine.add_order(order_row_open("EUL/USDT", ts_ms=T0 - 1))
    reader = reader_for(bridge)
    extra = ({"upto_id": 5} if method.endswith("_after")
             else {"cycles": 2, "min_count": 1} if method == "symbol_errors_recent" else {})
    good = reader.__getattribute__(method)(*args, expect=("dry", "engine_dry.sqlite", "boot-a"), **extra)
    assert good in (1, [], 0) or isinstance(good, list)
    executed: list[str] = []
    original = er._Session.rows

    def recording(self, sql, params=()):
        executed.append(sql)
        return original(self, sql, params)

    monkeypatch.setattr(er._Session, "rows", recording)
    for expect in (("dry", "engine.sqlite", "boot-a"), ("dry", "engine_dry.sqlite", "boot-b"),
                   ("live", "engine_dry.sqlite", "boot-a")):
        executed.clear()
        with pytest.raises(EngineLedgerUnavailable) as caught:
            getattr(reader, method)(*args, expect=expect, **extra)
        assert caught.value.reason == "pointer_mismatch"
        assert executed == [er.Q1_STATE]                                      # 只读了状态表做可用性判定，查询没有执行


def test_expect_follows_the_pointer_file_after_a_restart(bridge, engine):
    reader = reader_for(bridge)
    assert reader.gate_event_id_before(T0, expect=("dry", "engine_dry.sqlite", "boot-a")) == 0
    engine.start(boot_id="boot-b", started_ms=T0 + 10)
    write_pointer(bridge, boot_id="boot-b", started_ms=T0 + 10)
    with pytest.raises(EngineLedgerUnavailable) as caught:
        reader.gate_event_id_before(T0, expect=("dry", "engine_dry.sqlite", "boot-a"))
    assert caught.value.reason == "pointer_mismatch"
    assert reader.gate_event_id_before(T0, expect=("dry", "engine_dry.sqlite", "boot-b")) == 0
    assert reader.gate_event_id_before(T0) == 0                               # 不传 expect：照旧

"""引擎账本的只读读取器（第 1 层 ledger；引擎模式专用）。

引擎账本（``engine.sqlite`` / ``engine_dry.sqlite``）由 bit/ 多币种引擎独占写入，内核只读打开：

- 读哪个文件由引擎每次启动写的指向文件 ``<桥接目录>/engine_current.json`` 决定；没有指向文件就是「没有引擎」，内核不猜。
- 每次调用：读指向文件 → 开只读连接（``mode=ro`` + ``query_only``，忙等待 2 秒）→ 一个读事务里做完查询 → 关连接。
  不保留长连接（账本文件会换；读事务开着会挡住引擎的检查点）。绝不用 ``immutable=1``（那样不看 WAL，会读到旧内容）。
- 本模块里只有 ``SELECT``，另加读事务的 ``BEGIN`` / ``ROLLBACK``；不建表、不写行、不改日志模式、不做检查点。
- 表和列是引擎的接口（引擎一侧的 ``engine_ledger.py``）。返回的行是普通字典：键是列名，值是 SQLite 给的原始类型。
  币种是引擎的策略写法 ``XXX/USDT``，方向是 ``long`` / ``short``；换成内核的写法是 ``bridge.views`` 的事。
- 方法都是同步、阻塞的，调用方一律 ``asyncio.to_thread``。``snapshot()`` 不抛异常；其余方法读不到时抛
  ``EngineLedgerUnavailable``，``reason`` 是下面七个原因码之一。
- 第二阶段（约定 §2.6、K-3）：引擎账本的扩展列可有可无（旧账本没迁移过）。列名用表值函数 ``pragma_table_info`` 读
  （``Q20_COLUMNS`` 仍是 ``SELECT``），持仓、逐笔、下单记录、账户快照的查询只选现存的列，缺的扩展列补成 ``None``：
  旧账本读出来和以前一样，只是多了值为 ``None`` 的键。运行时拼出的 SQL 一律先赋给变量、再经 ``_Session.rows`` 执行。

原因码：``pointer_missing``（没有指向文件）、``pointer_malformed``（指向文件读不懂）、``db_missing``（库文件不存在）、
``db_unreadable``（打不开或查询出错，含表不存在）、``db_busy``（忙等待超时）、``schema_mismatch``（``schema_version`` 不是 1）、
``pointer_mismatch``（账本里的启动编号或模式和指向文件不一致）。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dmr_kernel.ledger.connect import connect_raw

log = logging.getLogger(__name__)

__all__ = [
    "BUSY_TIMEOUT_MS", "DB_FILES", "DMR_MAX_CYCLES", "POINTER_FILE", "RECENT_CYCLES", "SCHEMA_VERSION",
    "EngineLedgerUnavailable", "EnginePointer", "EngineReader", "EngineSnapshot", "read_pointer",
]

SCHEMA_VERSION = "1"
BUSY_TIMEOUT_MS = 2000
DB_FILES = {"dry": "engine_dry.sqlite", "live": "engine.sqlite"}
RECENT_CYCLES = 4          # 「最近」= 最近完成的一轮和它之前的 3 轮
DMR_MAX_CYCLES = 4000      # /candles 的 DMR 查询最多往回看多少轮
POINTER_FILE = "engine_current.json"

# 基础列（引擎账本第一阶段的列，旧账本都有）与第二阶段的扩展列（约定 §2.3、§2.6；可能不存在，读出来补 None）
_POSITION_BASE = ("symbol", "side", "program", "amount", "entry_price", "entry_ms", "origin", "timeframe_short",
                  "timeframe_long", "stop_price", "stop_order_id", "kline_cycle_count", "mark_price", "unrealized_pnl",
                  "in_list", "version", "updated_ms")
_TRADE_BASE = ("id", "symbol", "side", "program", "model", "origin", "amount", "entry_price", "entry_ms", "exit_price",
               "exit_ms", "exit_reason", "exit_order_id", "gross_pnl", "fee", "net_pnl", "pnl_is_estimate", "mode")
_ACCOUNT_BASE = ("id", "ts_ms", "cycle_id", "equity", "available", "gross_notional", "capital_basis", "leverage",
                 "symbols_held", "untracked_positions", "anomalies", "mode")
_ORDER_BASE = ("id", "ts_ms", "cycle_id", "symbol", "side", "position_side", "category", "reason", "req_amount",
               "ref_price", "client_order_id", "exchange_order_id", "result", "avg_price", "filled", "error", "mode")
_ORDER_AFTER_BASE = ("id", "ts_ms", "symbol", "position_side", "category", "client_order_id", "result", "error")
_ORDER_WINDOW_BASE = ("id", "ts_ms", "cycle_id", "symbol", "side", "position_side", "category", "reason",
                      "req_amount", "ref_price", "avg_price", "filled", "result", "error", "mode")
_POSITION_EXT = ("entry_order_id", "entry_cycle_id", "entry_reason", "signal_ms", "notional_usdt", "settings_version",
                 "leverage", "margin_mode", "liquidation_price", "exchange_qty", "exchange_seen_ms", "qty_consistent")
_TRADE_EXT = ("entry_order_id", "entry_fill_price", "entry_fee", "exit_fee", "fee_asset", "funding", "cost_note",
              "est_exit_price", "est_gross_pnl", "entry_reason", "entry_cycle_id", "exit_cycle_id", "signal_ms",
              "timeframe_short", "timeframe_long", "notional_usdt", "settings_version", "entry_leverage",
              "entry_margin_mode")
_ORDER_EXT = ("sent_ms", "exchange_status", "verify_result", "verify_detail")
_ACCOUNT_EXT = ("positions_ext", "exchange_orders", "holds")
_EXT_TABLES = ("position", "trade", "order_event", "account_snapshot")   # Session.columns 只认这几张表（白名单）
_COLS = "{cols}"                                                         # 模板里列清单的占位，运行时由 _select 填

_TRADE_WHERE = ("(:symbol IS NULL OR symbol = :symbol) AND (:side IS NULL OR side = :side) "
                "AND (:model IS NULL OR model = :model) AND (:origin IS NULL OR origin = :origin) "
                "AND (:since IS NULL OR exit_ms >= :since) AND (:until IS NULL OR exit_ms <= :until)")

Q1_STATE = "SELECT key, value, updated_ms FROM engine_state"
Q2_POSITIONS = "SELECT {cols} FROM position ORDER BY symbol, side, program"
Q3_ACCOUNT = "SELECT {cols} FROM account_snapshot ORDER BY id DESC LIMIT 1"
Q4_TRADES_DESC = f"SELECT {_COLS} FROM trade WHERE {_TRADE_WHERE} ORDER BY exit_ms DESC, id DESC LIMIT :limit"
Q4_TRADES_ASC = f"SELECT {_COLS} FROM trade WHERE {_TRADE_WHERE} ORDER BY exit_ms ASC, id ASC LIMIT :limit"
Q4B_TRADE_COUNT = f"SELECT COUNT(*) AS n FROM trade WHERE {_TRADE_WHERE}"
Q5_TRADES_WINDOW = ("SELECT {cols} FROM trade WHERE (:since IS NULL OR exit_ms >= :since) "
                    "AND (:until IS NULL OR exit_ms <= :until) ORDER BY exit_ms, id")
Q6_TRADES_SYMBOL = ("SELECT id, symbol, side, program, entry_price, entry_ms, exit_price, exit_ms, exit_reason "
                    "FROM trade WHERE symbol = ? AND exit_ms >= ? ORDER BY exit_ms, id")
Q7_STOPS = ("SELECT id, symbol, side, program, stop_price, ts_ms FROM stop_history "
            "WHERE symbol = ? AND ts_ms >= ? ORDER BY ts_ms, id")
Q8_ORDERS = ("SELECT {cols} FROM order_event "
             "WHERE (:symbol IS NULL OR symbol = :symbol) ORDER BY id DESC LIMIT :limit")
Q9_ORDERS_AFTER = "SELECT {cols} FROM order_event WHERE id > :last_id AND id <= :upto_id ORDER BY id LIMIT :limit"
Q10_FILLS = ("SELECT id, exchange_trade_id, exchange_order_id, symbol, side, position_side, amount, price, fee, "
             "fee_asset, realized_pnl, ts_ms FROM fill WHERE (:symbol IS NULL OR symbol = :symbol) "
             "ORDER BY ts_ms DESC, id DESC LIMIT :limit")
Q11_CYCLE = ("SELECT cycle_id, program, timeframe, trigger_ms, started_ms, finished_ms, symbols, ok, errors, skipped, "
             "opens, closes, settings_version, business_date, model, mode, note FROM cycle ORDER BY cycle_id DESC LIMIT 1")
Q12_FINISHED = "SELECT MAX(cycle_id) AS finished FROM cycle WHERE finished_ms IS NOT NULL"
Q12_LATEST = ("SELECT sc.* FROM symbol_cycle sc JOIN (SELECT symbol, MAX(id) AS id FROM symbol_cycle "
              "WHERE cycle_id >= :min_cycle GROUP BY symbol) m ON m.id = sc.id ORDER BY sc.symbol")
Q13_CYCLES = "SELECT * FROM symbol_cycle WHERE symbol = ? ORDER BY id DESC LIMIT ?"
Q13_ORDERS = "SELECT * FROM order_event WHERE symbol = ? ORDER BY id DESC LIMIT ?"
Q13_GATE_EVENTS = ("SELECT id, ts_ms, cycle_id, reason, symbol, detail FROM gate_event "
                   "WHERE symbol = ? ORDER BY id DESC LIMIT ?")
Q14_MARKS = ("SELECT (SELECT MAX(cycle_id) FROM cycle) AS cycle_id, "
             "(SELECT MAX(cycle_id) FROM cycle WHERE finished_ms IS NOT NULL) AS finished_cycle_id, "
             "(SELECT MAX(id) FROM order_event) AS order_event_id, (SELECT MAX(id) FROM trade) AS trade_id, "
             "(SELECT MAX(id) FROM gate_event) AS gate_event_id, "
             "(SELECT MAX(id) FROM account_snapshot) AS account_snapshot_id")
Q17_CYCLE_RANGE = ("SELECT MIN(cycle_id) AS lo, MAX(cycle_id) AS hi FROM cycle "
                   "WHERE cycle_id > (SELECT COALESCE(MAX(cycle_id), 0) FROM cycle) - :max_cycles "
                   "AND trigger_ms >= :from_ms AND trigger_ms < :to_ms")
Q18_DMR_OWN = ("SELECT sc.cycle_id, c.trigger_ms, sc.dmr AS value FROM symbol_cycle sc "
               "JOIN cycle c ON c.cycle_id = sc.cycle_id WHERE sc.cycle_id BETWEEN :lo AND :hi AND sc.symbol = :symbol "
               "AND sc.program = 'short' AND sc.timeframe = :tf AND sc.dmr IS NOT NULL "
               "AND c.trigger_ms >= :from_ms AND c.trigger_ms < :to_ms ORDER BY sc.cycle_id, sc.id")
Q18_DMR_LONG = ("SELECT sc.cycle_id, c.trigger_ms, sc.long_dmr AS value FROM symbol_cycle sc "
                "JOIN cycle c ON c.cycle_id = sc.cycle_id WHERE sc.cycle_id BETWEEN :lo AND :hi AND sc.symbol = :symbol "
                "AND sc.program = 'short' AND sc.timeframe_long = :tf AND sc.long_dmr IS NOT NULL "
                "AND c.trigger_ms >= :from_ms AND c.trigger_ms < :to_ms ORDER BY sc.cycle_id, sc.id")
# Q19（P4 §4.13）：写出最新账户快照的那一轮从什么时候开始；从那一刻起平掉的逐笔按币种、方向合计
Q19_CYCLE_STARTED = "SELECT started_ms FROM cycle WHERE cycle_id = ?"
Q19_RECENT_EXITS = ("SELECT symbol, side, MAX(exit_ms) AS exit_ms, SUM(amount) AS amount FROM trade "
                    "WHERE exit_ms >= ? GROUP BY symbol, side")
# ---- 第二阶段（约定 §2.6）
Q20_COLUMNS = "SELECT name FROM pragma_table_info(?)"          # 表值函数：只读连接上照样能读，模块里仍只有 SELECT
Q21_GATE_EVENTS_AFTER = ("SELECT id, ts_ms, cycle_id, reason, symbol, detail FROM gate_event "
                         "WHERE id > :last_id AND id <= :upto_id ORDER BY id LIMIT :limit")
Q22_ACCOUNT_HISTORY = ("SELECT id, ts_ms, cycle_id, equity, available, gross_notional, capital_basis, leverage "
                       "FROM account_snapshot WHERE ts_ms >= :since AND ts_ms <= :until ORDER BY ts_ms, id LIMIT :limit")
Q23_ORDERS_WINDOW = ("SELECT {cols}, c.trigger_ms AS trigger_ms FROM order_event o "
                     "LEFT JOIN cycle c ON c.cycle_id = o.cycle_id "
                     "WHERE o.category IN ('open','close') AND o.ts_ms BETWEEN :since AND :until "
                     "ORDER BY o.id LIMIT :limit")
Q24_GATE_EVENT_ID_BEFORE = "SELECT COALESCE(MAX(id), 0) AS n FROM gate_event WHERE ts_ms < :ts"
Q25_ORDER_EVENT_ID_BEFORE = "SELECT COALESCE(MAX(id), 0) AS n FROM order_event WHERE ts_ms < :ts"
Q26_ORDERS_ALERT_AFTER = ("SELECT id, ts_ms, symbol, position_side, category, client_order_id, result, error "
                          "FROM order_event WHERE id > :last_id AND id <= :upto_id ORDER BY id LIMIT :limit")
Q27_SYMBOL_ERRORS = ("SELECT symbol, COUNT(*) AS n FROM symbol_cycle "
                     "WHERE cycle_id > (SELECT COALESCE(MAX(cycle_id),0) FROM cycle WHERE finished_ms IS NOT NULL) "
                     "- :cycles AND action = 'error' GROUP BY symbol HAVING COUNT(*) >= :min_count")


class EngineLedgerUnavailable(Exception):
    """读不到引擎账本。``reason`` 是模块说明里的七个原因码之一。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class EnginePointer:
    mode: str
    db_file: str
    boot_id: str
    pid: int
    started_ms: int


@dataclass(frozen=True)
class EngineSnapshot:
    available: bool
    reason: str | None                    # available 为假时是原因码
    read_ms: int                          # 读的时刻（内核时钟）
    pointer: EnginePointer | None
    state: dict[str, str | None] = field(default_factory=dict)          # engine_state：key -> value
    state_updated_ms: dict[str, int | None] = field(default_factory=dict)
    positions: tuple[dict, ...] = ()      # position 表全部行
    account: dict | None = None           # account_snapshot 最新一行；untracked_positions、anomalies 已解析成列表
    cycle: dict | None = None             # cycle 最新一行
    marks: dict[str, int | None] = field(default_factory=dict)          # 变化检测用（Q14）
    # Q19：写出最新账户快照那一轮开始之后平掉的逐笔，按（引擎写法的币种, 小写方向）合计：(币种, 方向, 最晚的 exit_ms, 数量之和)
    recent_exits: tuple[tuple[str, str, int, float], ...] = ()
    ext: bool = False                     # 第二阶段 §2.6：engine_state.ledger_ext == "2"（只是事实，采信与否由 views 判）


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _recent_exits(session: Any, account: dict | None) -> tuple[tuple[str, str, int, float], ...]:
    """Q19：最新账户快照那一轮的开始时刻（``cycle.started_ms``，取不到用快照的 ``ts_ms``）之后平掉的逐笔，按币种、小写方向
    合计 ``(币种, 方向, 最晚的 exit_ms, 数量之和)``。没有账户快照、两个时刻都取不到 → 空。

    只服务于「平仓之后的假外部持仓」这一处显示：这一条查询出错只记日志、给空（照常显示未记录仓位，和 P4 之前相同），
    不让整份快照变成读不到。"""
    if account is None:
        return ()
    try:
        since = None
        cycle_id = account.get("cycle_id")
        if _is_int(cycle_id):
            row = session.one(Q19_CYCLE_STARTED, (cycle_id,))
            since = row.get("started_ms") if row is not None else None
        if not _is_int(since):
            since = account.get("ts_ms")
        if not _is_int(since):
            return ()
        merged: dict[tuple[str, str], list[Any]] = {}
        for row in session.rows(Q19_RECENT_EXITS, (since,)):
            symbol, side, exit_ms, amount = row.get("symbol"), row.get("side"), row.get("exit_ms"), row.get("amount")
            if not isinstance(symbol, str) or not isinstance(side, str) or not _is_int(exit_ms):
                continue
            key = (symbol, side.lower())
            total = float(amount) if isinstance(amount, (int, float)) and not isinstance(amount, bool) else None
            found = merged.get(key)
            if found is None:
                merged[key] = [exit_ms, total]
            else:
                found[0] = max(found[0], exit_ms)
                found[1] = None if found[1] is None or total is None else found[1] + total
        return tuple((symbol, side, exit_ms, total) for (symbol, side), (exit_ms, total) in sorted(merged.items()))
    except sqlite3.Error:
        log.exception("读引擎账本：查最近平掉的逐笔（Q19）出错，这一次不用它")
        return ()


def read_pointer(bridge_dir: Path) -> EnginePointer:
    """读 ``<桥接目录>/engine_current.json``。读不到抛 ``EngineLedgerUnavailable``。

    ``db_file`` 只认两个文件名，并且要和 ``mode`` 配对：别的一律当作指向文件损坏（防止路径穿越）。"""
    path = Path(bridge_dir) / POINTER_FILE
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise EngineLedgerUnavailable("pointer_missing") from None
    except OSError:
        raise EngineLedgerUnavailable("pointer_malformed") from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise EngineLedgerUnavailable("pointer_malformed") from None
    if not isinstance(data, dict):
        raise EngineLedgerUnavailable("pointer_malformed")
    mode, db_file, boot_id = data.get("mode"), data.get("db_file"), data.get("boot_id")
    pid, started_ms = data.get("pid"), data.get("started_ms")
    well_formed = (isinstance(mode, str) and mode in DB_FILES and isinstance(db_file, str) and db_file == DB_FILES[mode]
                   and isinstance(boot_id, str) and bool(boot_id) and _is_int(pid) and _is_int(started_ms))
    if not well_formed:
        raise EngineLedgerUnavailable("pointer_malformed")
    return EnginePointer(mode=mode, db_file=db_file, boot_id=boot_id, pid=pid, started_ms=started_ms)


def _is_busy(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _json_list(text: Any) -> list:
    """账户快照里的 JSON 文本列 → 列表；空、解析不了、不是列表都给空表。"""
    if not isinstance(text, str):
        return []
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return []
    return value if isinstance(value, list) else []


def _json_obj(text: Any) -> dict | None:
    """第二阶段：账户快照里的 JSON 对象文本列（``exchange_orders``、``holds``）→ 字典；空、解析不了、不是对象都给 None。"""
    if not isinstance(text, str):
        return None
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


@dataclass
class _Session:
    pointer: EnginePointer
    conn: sqlite3.Connection
    state_rows: list[dict]
    column_cache: dict[str, frozenset[str]] = field(default_factory=dict)

    def rows(self, sql: str, params: Any = ()) -> list[dict]:
        cursor = self.conn.execute(sql, params)
        names = [col[0] for col in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    def one(self, sql: str, params: Any = ()) -> dict | None:
        found = self.rows(sql, params)
        return found[0] if found else None

    def columns(self, table: str) -> frozenset[str]:
        """第二阶段：这张表现存的列名（同一个会话里按表缓存）。``table`` 只能是 ``_EXT_TABLES`` 里的表名。"""
        if table not in _EXT_TABLES:
            raise ValueError(f"不认识的表：{table!r}")
        found = self.column_cache.get(table)
        if found is None:
            found = frozenset(row["name"] for row in self.rows(Q20_COLUMNS, (table,)))
            self.column_cache[table] = found
        return found


def _select(session: _Session, table: str, base: tuple[str, ...], ext: tuple[str, ...], prefix: str = "") -> str:
    """列清单文本：``base`` 加上 ``ext`` 里现存的列。``prefix`` 不为空时每一列写成 ``<prefix>.<列> AS <列>``（连表防歧义）。"""
    present = session.columns(table)
    names = [*base, *(name for name in ext if name in present)]
    if prefix:
        return ", ".join(f"{prefix}.{name} AS {name}" for name in names)
    return ", ".join(names)


def _complete(rows: list[dict], keys: tuple[str, ...]) -> list[dict]:
    """每一行都按 ``keys`` 的顺序给出全部键：查询里没有的扩展列补 ``None``。"""
    return [{key: row.get(key) for key in keys} for row in rows]


def _query(session: _Session, template: str, table: str, base: tuple[str, ...], ext: tuple[str, ...],
           params: Any = (), *, prefix: str = "", tail: tuple[str, ...] = ()) -> list[dict]:
    """按模板查一张带扩展列的表：先拼出列清单（赋给变量），再执行；结果补齐 ``base + ext + tail`` 全部键。"""
    sql = template.replace(_COLS, _select(session, table, base, ext, prefix))
    return _complete(session.rows(sql, params), (*base, *ext, *tail))


def _check_expect(session: _Session, expect: Any) -> None:
    """第二阶段 §2.6（D-S-6）：``expect = (mode, db_file, boot_id)`` 不为空时，和这个会话的指向文件逐项比；
    不一致就抛 ``EngineLedgerUnavailable("pointer_mismatch")``，不执行查询。"""
    if expect is None:
        return
    pointer = session.pointer
    if tuple(expect) != (pointer.mode, pointer.db_file, pointer.boot_id):
        raise EngineLedgerUnavailable("pointer_mismatch")


def _account_row(session: _Session) -> dict | None:
    """Q3：最新一行账户快照；JSON 列解析好（第二阶段的三列：列表 / 对象 / 对象，不是期望的类型给空）。"""
    found = _query(session, Q3_ACCOUNT, "account_snapshot", _ACCOUNT_BASE, _ACCOUNT_EXT)
    if not found:
        return None
    account = found[0]
    account["untracked_positions"] = _json_list(account.get("untracked_positions"))
    account["anomalies"] = _json_list(account.get("anomalies"))
    account["positions_ext"] = _json_list(account.get("positions_ext"))
    account["exchange_orders"] = _json_obj(account.get("exchange_orders"))
    account["holds"] = _json_obj(account.get("holds"))
    return account


def _positions(session: _Session) -> list[dict]:
    return _query(session, Q2_POSITIONS, "position", _POSITION_BASE, _POSITION_EXT)


class EngineReader:
    def __init__(self, bridge_dir: Path, *, now_ms: Callable[[], int], busy_timeout_ms: int = BUSY_TIMEOUT_MS) -> None:
        self._bridge_dir = Path(bridge_dir)
        self._now_ms = now_ms
        self._busy_timeout_ms = int(busy_timeout_ms)
        self._last_reason: str | None = None  # 只在原因变化时记一行日志，其余交给引擎监视

    # ------------------------------------------------------------ 连接与可用性

    @contextmanager
    def _session(self) -> Iterator[_Session]:
        """指向文件 → 只读连接 → 读事务 → 可用性判定（结构版本、启动编号和模式与指向文件一致）。

        任何读不到的情况都换成 ``EngineLedgerUnavailable``；退出时回滚读事务并关连接。"""
        pointer = read_pointer(self._bridge_dir)
        path = self._bridge_dir / pointer.db_file
        try:
            conn = connect_raw(path, readonly=True, busy_timeout_ms=self._busy_timeout_ms)
        except FileNotFoundError:
            raise EngineLedgerUnavailable("db_missing") from None
        except sqlite3.Error as exc:
            raise EngineLedgerUnavailable("db_busy" if _is_busy(exc) else "db_unreadable") from None
        except OSError:
            raise EngineLedgerUnavailable("db_unreadable") from None
        try:
            try:
                conn.execute("BEGIN")
                session = _Session(pointer, conn, [])
                session.state_rows = session.rows(Q1_STATE)
                state = {row["key"]: row["value"] for row in session.state_rows}
                if state.get("schema_version") != SCHEMA_VERSION:
                    raise EngineLedgerUnavailable("schema_mismatch")
                if state.get("boot_id") != pointer.boot_id or state.get("mode") != pointer.mode:
                    raise EngineLedgerUnavailable("pointer_mismatch")
                yield session
            except sqlite3.Error as exc:
                raise EngineLedgerUnavailable("db_busy" if _is_busy(exc) else "db_unreadable") from None
        finally:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            conn.close()

    def _note(self, reason: str | None) -> None:
        if reason == self._last_reason:
            return
        if reason is None:
            log.info("引擎账本可以读取了（之前：%s）", self._last_reason)
        else:
            log.warning("读不到引擎账本：%s", reason)
        self._last_reason = reason

    def _read(self, query: Callable[[_Session], Any]) -> Any:
        try:
            with self._session() as session:
                result = query(session)
        except EngineLedgerUnavailable as exc:
            self._note(exc.reason)
            raise
        self._note(None)
        return result

    # ------------------------------------------------------------ 快照

    def snapshot(self) -> EngineSnapshot:
        """一个读事务里做 Q1、Q2、Q3、Q11、Q14，再读一次指向文件核对。不抛异常。"""
        read_ms = self._now_ms()
        try:
            with self._session() as session:
                pointer = session.pointer
                state = {row["key"]: row["value"] for row in session.state_rows}
                state_updated_ms = {row["key"]: row["updated_ms"] for row in session.state_rows}
                positions = tuple(_positions(session))
                account = _account_row(session)
                cycle = session.one(Q11_CYCLE)
                marks = session.one(Q14_MARKS) or {}
                recent_exits = _recent_exits(session, account)
            if read_pointer(self._bridge_dir) != pointer:  # 读的过程中引擎重启了：这份内容对不上现在的指向文件
                raise EngineLedgerUnavailable("pointer_mismatch")
        except EngineLedgerUnavailable as exc:
            self._note(exc.reason)
            return EngineSnapshot(available=False, reason=exc.reason, read_ms=read_ms, pointer=None)
        except Exception:  # snapshot 不抛异常：意外错误按读不了处理
            log.exception("读引擎账本快照时出现意外错误")
            self._note("db_unreadable")
            return EngineSnapshot(available=False, reason="db_unreadable", read_ms=read_ms, pointer=None)
        self._note(None)
        return EngineSnapshot(available=True, reason=None, read_ms=read_ms, pointer=pointer, state=state,
                              state_updated_ms=state_updated_ms, positions=positions, account=account, cycle=cycle,
                              marks=marks, recent_exits=recent_exits, ext=state.get("ledger_ext") == "2")

    # ------------------------------------------------------------ 各条查询

    def positions(self) -> list[dict]:
        """Q2：当前持仓，按 (symbol, side, program) 排序。"""
        return self._read(_positions)

    def trades(self, *, symbol: str | None = None, side: str | None = None, model: str | None = None,
               origin: str | None = None, since_ms: int | None = None, until_ms: int | None = None,
               limit: int = 100, order: str = "desc") -> tuple[list[dict], int]:
        """Q4、Q4b：逐笔分页（按平仓时间，含两端）和同一条件下的总数。"""
        if order not in ("asc", "desc"):
            raise ValueError(f"order 只能是 asc 或 desc：{order!r}")
        params = {"symbol": symbol, "side": side, "model": model, "origin": origin, "since": since_ms,
                  "until": until_ms}
        sql = Q4_TRADES_ASC if order == "asc" else Q4_TRADES_DESC

        def query(s: _Session) -> tuple[list[dict], int]:
            rows = _query(s, sql, "trade", _TRADE_BASE, _TRADE_EXT, {**params, "limit": int(limit)})
            total = s.one(Q4B_TRADE_COUNT, params)
            return rows, int(total["n"]) if total else 0

        return self._read(query)

    def trades_in_window(self, *, since_ms: int | None = None, until_ms: int | None = None) -> list[dict]:
        """Q5：统计用的全部逐笔，按平仓时间升序。"""
        return self._read(lambda s: _query(s, Q5_TRADES_WINDOW, "trade", _TRADE_BASE, _TRADE_EXT,
                                           {"since": since_ms, "until": until_ms}))

    def trades_for_symbol(self, symbol: str, *, since_ms: int) -> list[dict]:
        """Q6：K 线上的进出场标记。"""
        return self._read(lambda s: s.rows(Q6_TRADES_SYMBOL, (symbol, int(since_ms))))

    def stop_history(self, symbol: str, *, since_ms: int) -> list[dict]:
        """Q7：K 线上的止损线。"""
        return self._read(lambda s: s.rows(Q7_STOPS, (symbol, int(since_ms))))

    def order_events(self, *, limit: int = 200, symbol: str | None = None) -> list[dict]:
        """Q8：最近的下单记录，新的在前。"""
        return self._read(lambda s: _query(s, Q8_ORDERS, "order_event", _ORDER_BASE, _ORDER_EXT,
                                           {"symbol": symbol, "limit": int(limit)}))

    def order_events_after(self, last_id: int, *, upto_id: int, limit: int = 500) -> list[dict]:
        """Q9：编号在 (last_id, upto_id] 之间的下单记录，按编号升序。"""
        return self._read(lambda s: _query(s, Q9_ORDERS_AFTER, "order_event", _ORDER_AFTER_BASE, _ORDER_EXT,
                                           {"last_id": int(last_id), "upto_id": int(upto_id), "limit": int(limit)}))

    def fills(self, *, symbol: str | None = None, limit: int = 100) -> list[dict]:
        """Q10：成交，新的在前。"""
        return self._read(lambda s: s.rows(Q10_FILLS, {"symbol": symbol, "limit": int(limit)}))

    def latest_symbol_rows(self, *, recent_cycles: int = RECENT_CYCLES) -> tuple[list[dict], int | None]:
        """Q12：每个币在最近几轮里最新的一行；第二个返回值是「最近完成的那一轮」的轮次号（一轮都没完成是 None）。"""

        def query(s: _Session) -> tuple[list[dict], int | None]:
            found = s.one(Q12_FINISHED)
            finished = found["finished"] if found else None
            if finished is None:
                return [], None
            min_cycle = int(finished) - (int(recent_cycles) - 1)
            return s.rows(Q12_LATEST, {"min_cycle": min_cycle}), int(finished)

        return self._read(query)

    def dmr_points(self, symbol: str, *, tf: str, role: str, from_ms: int, to_ms: int,
                   max_cycles: int = DMR_MAX_CYCLES) -> list[dict]:
        """Q17、Q18：/candles 的 DMR 曲线用。``role`` 是 ``own``（取 dmr 列）或 ``long``（取 long_dmr 列）。

        返回 ``[{"cycle_id", "trigger_ms", "value"}…]``，按轮次号升序；窗口里没有任何一轮时返回空表。"""
        if role not in ("own", "long"):
            raise ValueError(f"role 只能是 own 或 long：{role!r}")
        sql = Q18_DMR_OWN if role == "own" else Q18_DMR_LONG

        def query(s: _Session) -> list[dict]:
            window = {"from_ms": int(from_ms), "to_ms": int(to_ms)}
            span = s.one(Q17_CYCLE_RANGE, {**window, "max_cycles": int(max_cycles)})
            if span is None or span["lo"] is None or span["hi"] is None:
                return []
            return s.rows(sql, {**window, "lo": span["lo"], "hi": span["hi"], "symbol": symbol, "tf": tf})

        return self._read(query)

    def symbol_history(self, symbol: str, *, cycles: int = 20, orders: int = 50,
                       gate_events: int = 50) -> dict[str, list[dict]]:
        """Q13：一个币最近的轮次记录、下单记录、拦截事件，都是新的在前。下单记录（``SELECT *``）补齐第二阶段的扩展键。"""
        return self._read(lambda s: {
            "cycles": s.rows(Q13_CYCLES, (symbol, int(cycles))),
            "orders": [_with_keys(row, _ORDER_EXT) for row in s.rows(Q13_ORDERS, (symbol, int(orders)))],
            "gate_events": s.rows(Q13_GATE_EVENTS, (symbol, int(gate_events))),
        })

    # ------------------------------------------------------------ 第二阶段（约定 §2.6）的查询

    def gate_events_after(self, last_id: int, *, upto_id: int, limit: int = 500, expect: Any = None) -> list[dict]:
        """Q21：编号在 (last_id, upto_id] 之间的拦截事件，按编号升序。``expect`` 见 ``_check_expect``。"""
        def query(s: _Session) -> list[dict]:
            _check_expect(s, expect)
            return s.rows(Q21_GATE_EVENTS_AFTER, {"last_id": int(last_id), "upto_id": int(upto_id),
                                                  "limit": int(limit)})

        return self._read(query)

    def account_history(self, *, since_ms: int, until_ms: int, limit: int = 20000) -> list[dict]:
        """Q22：时间窗内的账户快照（权益、可用、名义、总资金、总杠杆），按时间升序。"""
        return self._read(lambda s: s.rows(Q22_ACCOUNT_HISTORY, {"since": int(since_ms), "until": int(until_ms),
                                                                 "limit": int(limit)}))

    def order_events_window(self, *, since_ms: int, until_ms: int, limit: int = 20000) -> list[dict]:
        """Q23：时间窗内开仓、平仓的下单记录，带上那一轮的 ``trigger_ms``（左连接；指令单是 None）。"""
        params = {"since": int(since_ms), "until": int(until_ms), "limit": int(limit)}
        return self._read(lambda s: _query(s, Q23_ORDERS_WINDOW, "order_event", _ORDER_WINDOW_BASE, _ORDER_EXT,
                                           params, prefix="o", tail=("trigger_ms",)))

    def gate_event_id_before(self, ts_ms: int, *, expect: Any = None) -> int:
        """Q24：时刻早于 ``ts_ms`` 的拦截事件的最大编号（没有是 0）。"""
        def query(s: _Session) -> int:
            _check_expect(s, expect)
            found = s.one(Q24_GATE_EVENT_ID_BEFORE, {"ts": int(ts_ms)})
            return int(found["n"]) if found and found.get("n") is not None else 0

        return self._read(query)

    def order_event_id_before(self, ts_ms: int, *, expect: Any = None) -> int:
        """Q25：时刻早于 ``ts_ms`` 的下单记录的最大编号（没有是 0）。"""
        def query(s: _Session) -> int:
            _check_expect(s, expect)
            found = s.one(Q25_ORDER_EVENT_ID_BEFORE, {"ts": int(ts_ms)})
            return int(found["n"]) if found and found.get("n") is not None else 0

        return self._read(query)

    def order_events_alert_after(self, last_id: int, *, upto_id: int, limit: int = 500,
                                 expect: Any = None) -> list[dict]:
        """Q26：同 ``order_events_after`` 的基础列，给告警用（告警水位与发帧水位互不影响）。"""
        def query(s: _Session) -> list[dict]:
            _check_expect(s, expect)
            return s.rows(Q26_ORDERS_ALERT_AFTER, {"last_id": int(last_id), "upto_id": int(upto_id),
                                                   "limit": int(limit)})

        return self._read(query)

    def symbol_errors_recent(self, *, cycles: int, min_count: int, expect: Any = None) -> list[dict]:
        """Q27：最近 ``cycles`` 轮（以最近完成的一轮为准）里出错次数不少于 ``min_count`` 的币。
        ``expect`` 见 ``_check_expect``（K 层修复第 1 轮 K-S-6：引擎监视的状态类告警也绑定快照对应的账本）。"""
        def query(s: _Session) -> list[dict]:
            _check_expect(s, expect)
            return s.rows(Q27_SYMBOL_ERRORS, {"cycles": int(cycles), "min_count": int(min_count)})

        return self._read(query)


def _with_keys(row: dict, keys: tuple[str, ...]) -> dict:
    """``SELECT *`` 读出的一行补上缺的键（值 None），原有的键和顺序不动。"""
    for key in keys:
        row.setdefault(key, None)
    return row

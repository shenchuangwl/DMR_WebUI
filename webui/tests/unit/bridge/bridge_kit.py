"""引擎模式测试的帮手：桥接目录、假的引擎账本、指向文件、假引擎（读指令、写回执）。测试里绝不联网、绝不导入 bit。

建表语句原样抄自引擎的 ``DMR_WebUI/bit/multi/engine_ledger.py:33-72``（``_DDL``），抄于 2026-12-03。
列名是引擎给内核的接口；引擎那边改了表结构，这里要跟着改。

写连接照引擎的方式打开（``engine_ledger.py:190-198``）：WAL、``synchronous=NORMAL``、``busy_timeout=5000``，
写事务用 ``BEGIN IMMEDIATE``。不这样的话，「账本被另一个连接写着的时候读得到」测到的是回滚日志模式的加锁。

指向文件 ``engine_current.json`` 的五个键照引擎的 ``write_pointer``（``engine_ledger.py:574-594``）；
写法（临时文件 + 改名）、指令和回执的处理照 ``control_reader.py``、``commands.py:244-273,372-393``。

别的目录用这里的东西时写全路径：``from tests.unit.bridge.bridge_kit import …``。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable

ENGINE_DDL = (
    """CREATE TABLE IF NOT EXISTS engine_state(key TEXT PRIMARY KEY, value TEXT, updated_ms INTEGER)""",
    """CREATE TABLE IF NOT EXISTS cycle(cycle_id INTEGER PRIMARY KEY AUTOINCREMENT, program TEXT, timeframe TEXT,
        trigger_ms INTEGER, started_ms INTEGER, finished_ms INTEGER, symbols INTEGER, ok INTEGER, errors INTEGER,
        skipped INTEGER, opens INTEGER, closes INTEGER, settings_version INTEGER, business_date TEXT, model TEXT,
        mode TEXT, note TEXT)""",
    """CREATE TABLE IF NOT EXISTS symbol_cycle(id INTEGER PRIMARY KEY AUTOINCREMENT, cycle_id INTEGER, symbol TEXT,
        program TEXT, timeframe TEXT, timeframe_long TEXT, group_no INTEGER, in_list INTEGER, started_ms INTEGER,
        fetch_delay_ms INTEGER, duration_ms INTEGER, prev_dmr REAL, dmr REAL, long_dmr REAL, long_trend TEXT,
        cross_signal TEXT, final_signal TEXT, signal TEXT, source TEXT, action TEXT, permit TEXT, permit_reason TEXT,
        error TEXT)""",
    """CREATE TABLE IF NOT EXISTS order_event(id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER, cycle_id INTEGER,
        symbol TEXT, side TEXT, position_side TEXT, category TEXT, reason TEXT, req_amount REAL, ref_price REAL,
        client_order_id TEXT, exchange_order_id TEXT, result TEXT, avg_price REAL, filled REAL, error TEXT, mode TEXT)""",
    """CREATE TABLE IF NOT EXISTS fill(id INTEGER PRIMARY KEY AUTOINCREMENT, exchange_trade_id TEXT UNIQUE,
        exchange_order_id TEXT, symbol TEXT, side TEXT, position_side TEXT, amount REAL, price REAL, fee REAL,
        fee_asset TEXT, realized_pnl REAL, ts_ms INTEGER)""",
    """CREATE TABLE IF NOT EXISTS position(symbol TEXT, side TEXT, program TEXT, amount REAL, entry_price REAL,
        entry_ms INTEGER, origin TEXT, timeframe_short TEXT, timeframe_long TEXT, stop_price REAL, stop_order_id TEXT,
        kline_cycle_count INTEGER, mark_price REAL, unrealized_pnl REAL, in_list INTEGER, version INTEGER,
        updated_ms INTEGER, PRIMARY KEY(symbol, side, program))""",
    """CREATE TABLE IF NOT EXISTS stop_history(id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, side TEXT,
        program TEXT, stop_price REAL, ts_ms INTEGER)""",
    """CREATE TABLE IF NOT EXISTS trade(id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, side TEXT, program TEXT,
        model TEXT, origin TEXT, amount REAL, entry_price REAL, entry_ms INTEGER, exit_price REAL, exit_ms INTEGER,
        exit_reason TEXT, exit_order_id TEXT, gross_pnl REAL, fee REAL, net_pnl REAL, pnl_is_estimate INTEGER,
        mode TEXT)""",
    """CREATE TABLE IF NOT EXISTS account_snapshot(id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER,
        cycle_id INTEGER, equity REAL, available REAL, gross_notional REAL, capital_basis REAL, leverage REAL,
        symbols_held INTEGER, untracked_positions TEXT, anomalies TEXT, mode TEXT)""",
    """CREATE TABLE IF NOT EXISTS gate_event(id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER, cycle_id INTEGER,
        reason TEXT, symbol TEXT, detail TEXT)""",
    """CREATE TABLE IF NOT EXISTS command_log(op_id TEXT PRIMARY KEY, kind TEXT, received_ms INTEGER, status TEXT,
        finished_ms INTEGER, detail TEXT)""",
    # 索引只为查询快，不是接口
    "CREATE INDEX IF NOT EXISTS ix_symbol_cycle_cycle ON symbol_cycle(cycle_id)",
    "CREATE INDEX IF NOT EXISTS ix_order_event_symbol_ts ON order_event(symbol, ts_ms)",
    "CREATE INDEX IF NOT EXISTS ix_fill_symbol_order ON fill(symbol, exchange_order_id)",
    "CREATE INDEX IF NOT EXISTS ix_gate_event_ts ON gate_event(ts_ms)",
)

T0 = 1_796_241_600_000              # 2026-12-02T20:00:00Z：30m 和 2h 的整数倍，测试里的「现在」
HALF_HOUR_MS = 1_800_000
DB_FILES = {"dry": "engine_dry.sqlite", "live": "engine.sqlite"}
ENGINE_BUSY_TIMEOUT_MS = 5000

# engine_state 里引擎会写的键（演练快照里看到的 25 个；值一律是文本）
DEFAULT_STATE: dict[str, str] = {
    "schema_version": "1", "program": "short", "model": "m1",
    "selfcheck": json.dumps({"hedge_mode": {"ok": True, "detail": ""}, "bridge_dir": {"ok": True, "detail": ""},
                             "model_agreement": {"ok": True, "detail": ""}}, ensure_ascii=False),
    "last_cycle_id": "0", "leverage": "0.0", "leverage_blocked": "0", "capital_basis": "1000.0",
    "gross_notional": "0.0", "slots_used": "0", "slots_max": "30", "settings_version": "1",
    "business_date": "2026-12-02", "opens_today": "0", "denials_today": "0", "tf_pair": "30m/2h", "gate_armed": "1",
    "rss_kb": "250000", "rss_peak_kb": "260000", "ledger_errors": "0",
}


# ---------------------------------------------------------------- 文件


def write_json(path: Path, obj: Any) -> None:
    """同目录临时文件 + 改名（引擎和替身内核写 JSON 的做法）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.kit.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def make_bridge_dirs(bridge_dir: Path) -> Path:
    """建出桥接目录的骨架：control/、control/commands/、control/acks/。返回桥接目录。"""
    bridge_dir = Path(bridge_dir)
    (bridge_dir / "control" / "commands").mkdir(parents=True, exist_ok=True)
    (bridge_dir / "control" / "acks").mkdir(parents=True, exist_ok=True)
    return bridge_dir


def write_pointer(bridge_dir: Path, *, mode: str = "dry", boot_id: str = "boot-a", pid: int = 4242,
                  started_ms: int = T0, db_file: str | None = None) -> dict:
    """写指向文件 engine_current.json = {mode, db_file, boot_id, pid, started_ms}。"""
    pointer = {"mode": mode, "db_file": DB_FILES[mode] if db_file is None else db_file, "boot_id": boot_id,
               "pid": pid, "started_ms": started_ms}
    write_json(Path(bridge_dir) / "engine_current.json", pointer)
    return pointer


# ---------------------------------------------------------------- 假的引擎账本


def open_engine_writer(path: Path) -> sqlite3.Connection:
    """照引擎的方式打开写连接并建表。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=ENGINE_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None,
                           check_same_thread=False)
    conn.execute(f"PRAGMA busy_timeout={ENGINE_BUSY_TIMEOUT_MS}")
    journal = conn.execute("PRAGMA journal_mode=WAL").fetchone()
    assert str(journal[0]).lower() == "wal", journal
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("BEGIN IMMEDIATE")
    for statement in ENGINE_DDL:
        conn.execute(statement)
    conn.execute("COMMIT")
    return conn


class EngineLedgerKit:
    """假的引擎账本：一条写连接，往各表插行的小函数。每次写都是一个 ``BEGIN IMMEDIATE`` 事务。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.conn = open_engine_writer(self.path)

    def close(self) -> None:
        self.conn.close()

    # ---- 事务

    def begin(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        self.conn.execute("COMMIT")

    def insert(self, table: str, **cols: Any) -> int:
        """插一行，返回行号。已经在事务里（调用方自己 begin 了）就不另开事务。"""
        own = not self.conn.in_transaction
        if own:
            self.begin()
        names = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        cursor = self.conn.execute(f"INSERT INTO {table}({names}) VALUES({marks})", tuple(cols.values()))
        if own:
            self.commit()
        return int(cursor.lastrowid or 0)

    def execute(self, sql: str, params: tuple = ()) -> None:
        own = not self.conn.in_transaction
        if own:
            self.begin()
        self.conn.execute(sql, params)
        if own:
            self.commit()

    # ---- engine_state

    def set_state(self, key: str, value: Any, *, updated_ms: int = T0) -> None:
        text = None if value is None else str(value)
        self.execute("INSERT INTO engine_state(key, value, updated_ms) VALUES(?, ?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ms=excluded.updated_ms",
                     (key, text, updated_ms))

    def set_states(self, mapping: dict[str, Any], *, updated_ms: int = T0) -> None:
        for key, value in mapping.items():
            self.set_state(key, value, updated_ms=updated_ms)

    def start(self, *, boot_id: str = "boot-a", pid: int = 4242, mode: str = "dry", started_ms: int = T0,
              heartbeat_ms: int | None = None, **extra: Any) -> None:
        """引擎启动时写的那一组状态。"""
        state = dict(DEFAULT_STATE)
        state.update({"boot_id": boot_id, "pid": str(pid), "started_ms": str(started_ms), "mode": mode,
                      "heartbeat_ms": str(started_ms if heartbeat_ms is None else heartbeat_ms)})
        state.update(extra)
        self.set_states(state, updated_ms=started_ms)

    def heartbeat(self, ms: int) -> None:
        self.set_state("heartbeat_ms", ms, updated_ms=ms)

    # ---- 轮次

    def add_cycle(self, *, trigger_ms: int, finished: bool = True, program: str = "short", timeframe: str = "30m",
                  symbols: int = 0, model: str = "m1", mode: str = "dry", **extra: Any) -> int:
        row = {"program": program, "timeframe": timeframe, "trigger_ms": trigger_ms, "started_ms": trigger_ms + 2000,
               "finished_ms": trigger_ms + 12_000 if finished else None, "symbols": symbols, "ok": symbols, "errors": 0,
               "skipped": 0, "opens": 0, "closes": 0, "settings_version": 1, "business_date": "2026-12-02",
               "model": model, "mode": mode, "note": None}
        row.update(extra)
        return self.insert("cycle", **row)

    def add_symbol_cycle(self, cycle_id: int, symbol: str, *, dmr: float | None = 0.1, long_dmr: float | None = 0.2,
                         program: str = "short", timeframe: str = "30m", timeframe_long: str = "2h",
                         **extra: Any) -> int:
        row = {"cycle_id": cycle_id, "symbol": symbol, "program": program, "timeframe": timeframe,
               "timeframe_long": timeframe_long, "group_no": 1, "in_list": 1, "started_ms": T0, "fetch_delay_ms": 10,
               "duration_ms": 300, "prev_dmr": None, "dmr": dmr, "long_dmr": long_dmr, "long_trend": "up",
               "cross_signal": None, "final_signal": None, "signal": None, "source": None, "action": "none",
               "permit": None, "permit_reason": None, "error": None}
        row.update(extra)
        return self.insert("symbol_cycle", **row)

    # ---- 持仓、逐笔、止损

    def add_position(self, symbol: str, side: str = "long", *, program: str = "short", amount: float | None = 10.0,
                     entry_price: float | None = 1.5, entry_ms: int | None = T0, origin: str = "strategy",
                     version: int = 1, **extra: Any) -> None:
        row = {"symbol": symbol, "side": side, "program": program, "amount": amount, "entry_price": entry_price,
               "entry_ms": entry_ms, "origin": origin, "timeframe_short": "30m", "timeframe_long": "2h",
               "stop_price": None, "stop_order_id": None, "kline_cycle_count": 0, "mark_price": entry_price,
               "unrealized_pnl": 0.0, "in_list": 1, "version": version, "updated_ms": entry_ms or T0}
        row.update(extra)
        self.insert("position", **row)

    def remove_position(self, symbol: str, side: str = "long", program: str = "short") -> None:
        self.execute("DELETE FROM position WHERE symbol = ? AND side = ? AND program = ?", (symbol, side, program))

    def add_trade(self, symbol: str, side: str = "long", *, exit_ms: int | None = T0, model: str = "m1",
                  origin: str = "strategy", program: str = "short", **extra: Any) -> int:
        row = {"symbol": symbol, "side": side, "program": program, "model": model, "origin": origin, "amount": 10.0,
               "entry_price": 1.5, "entry_ms": (exit_ms or T0) - HALF_HOUR_MS, "exit_price": 1.6, "exit_ms": exit_ms,
               "exit_reason": "signal", "exit_order_id": None, "gross_pnl": 1.0, "fee": None, "net_pnl": 1.0,
               "pnl_is_estimate": 1, "mode": "dry"}
        row.update(extra)
        return self.insert("trade", **row)

    def add_stop(self, symbol: str, side: str = "long", *, stop_price: float = 1.4, ts_ms: int = T0,
                 program: str = "short") -> int:
        return self.insert("stop_history", symbol=symbol, side=side, program=program, stop_price=stop_price,
                           ts_ms=ts_ms)

    # ---- 账户快照、拦截事件、成交

    def add_account_snapshot(self, *, ts_ms: int = T0, cycle_id: int | None = None, equity: float = 1000.0,
                             available: float = 900.0, untracked: Any = (), anomalies: Any = (),
                             mode: str = "dry", **extra: Any) -> int:
        """``untracked``、``anomalies`` 给列表就按 JSON 存；给字符串就原样存（造坏数据用）。"""
        def text(value: Any) -> Any:
            return value if isinstance(value, str) or value is None else json.dumps(list(value), ensure_ascii=False)

        row = {"ts_ms": ts_ms, "cycle_id": cycle_id, "equity": equity, "available": available, "gross_notional": 0.0,
               "capital_basis": equity, "leverage": 0.0, "symbols_held": 0, "untracked_positions": text(untracked),
               "anomalies": text(anomalies), "mode": mode}
        row.update(extra)
        return self.insert("account_snapshot", **row)

    def add_gate_event(self, *, reason: str = "gate_closed", symbol: str | None = None, ts_ms: int = T0,
                       cycle_id: int | None = None, detail: str | None = None) -> int:
        return self.insert("gate_event", ts_ms=ts_ms, cycle_id=cycle_id, reason=reason, symbol=symbol, detail=detail)

    def add_fill(self, symbol: str, *, exchange_trade_id: str, ts_ms: int = T0, side: str = "buy",
                 position_side: str = "LONG", **extra: Any) -> int:
        row = {"exchange_trade_id": exchange_trade_id, "exchange_order_id": "9001", "symbol": symbol, "side": side,
               "position_side": position_side, "amount": 10.0, "price": 1.5, "fee": 0.006, "fee_asset": "USDT",
               "realized_pnl": 0.0, "ts_ms": ts_ms}
        row.update(extra)
        return self.insert("fill", **row)

    # ---- 下单记录

    def add_order(self, row: dict[str, Any]) -> int:
        return self.insert("order_event", **row)


# order_event 的四种行，按引擎实际写出的形状造（exchange_pool.py:386-431）：没列出的列都是 NULL。


def order_row_open(symbol: str = "EUL/USDT", *, position_side: str = "LONG", ts_ms: int = T0, req_amount: float = 10.0,
                   client_order_id: str = "dmr-open-1", reason: str = "signal", cycle_id: int | None = 1,
                   result: str = "dry", error: str | None = None, mode: str = "dry") -> dict[str, Any]:
    """市价开仓：有 symbol、side、position_side、req_amount、client_order_id；ref_price 是空（事后由调度器补）。"""
    return {"ts_ms": ts_ms, "cycle_id": cycle_id, "symbol": symbol, "side": "buy" if position_side == "LONG" else "sell",
            "position_side": position_side, "category": "open", "reason": reason, "req_amount": req_amount,
            "ref_price": None, "client_order_id": client_order_id, "exchange_order_id": None, "result": result,
            "avg_price": None, "filled": None, "error": error, "mode": mode}


def order_row_close(symbol: str = "EUL/USDT", *, position_side: str = "LONG", ts_ms: int = T0, req_amount: float = 10.0,
                    client_order_id: str = "dmr-close-1", reason: str = "web_command", cycle_id: int | None = None,
                    result: str = "dry", error: str | None = None, mode: str = "dry") -> dict[str, Any]:
    """市价平仓：形状同开仓；网页指令下的单 cycle_id 是空。"""
    return {"ts_ms": ts_ms, "cycle_id": cycle_id, "symbol": symbol, "side": "sell" if position_side == "LONG" else "buy",
            "position_side": position_side, "category": "close", "reason": reason, "req_amount": req_amount,
            "ref_price": None, "client_order_id": client_order_id, "exchange_order_id": None, "result": result,
            "avg_price": None, "filled": None, "error": error, "mode": mode}


def order_row_stop_place(symbol: str = "EUL/USDT", *, position_side: str = "LONG", ts_ms: int = T0,
                         req_amount: float = 10.0, ref_price: float = 1.4, client_order_id: str = "dmr-stop-1",
                         result: str = "dry", error: str | None = None, mode: str = "dry") -> dict[str, Any]:
    """挂止损单：有 symbol、side、position_side、req_amount、ref_price、client_order_id。"""
    return {"ts_ms": ts_ms, "cycle_id": None, "symbol": symbol, "side": "sell" if position_side == "LONG" else "buy",
            "position_side": position_side, "category": "stop_place", "reason": "stop", "req_amount": req_amount,
            "ref_price": ref_price, "client_order_id": client_order_id, "exchange_order_id": None, "result": result,
            "avg_price": None, "filled": None, "error": error, "mode": mode}


def order_row_stop_cancel(symbol: str | None = "EUL/USDT", *, ts_ms: int = T0, exchange_order_id: str = "7001",
                          result: str = "dry", error: str | None = None, mode: str = "dry") -> dict[str, Any]:
    """撤止损单：只有 symbol、category、exchange_order_id 有值；side、position_side、req_amount、ref_price、
    client_order_id 一定是空。``symbol=None`` 是把币种也置空的变体。"""
    return {"ts_ms": ts_ms, "cycle_id": None, "symbol": symbol, "side": None, "position_side": None,
            "category": "stop_cancel", "reason": None, "req_amount": None, "ref_price": None, "client_order_id": None,
            "exchange_order_id": exchange_order_id, "result": result, "avg_price": None, "filled": None,
            "error": error, "mode": mode}


def order_row_dry_error(symbol: str = "EUL/USDT", **kwargs: Any) -> dict[str, Any]:
    """演练模式下失败的单：``result`` 仍是 ``dry``，失败只体现在 ``error`` 列。"""
    kwargs.setdefault("client_order_id", "dmr-open-err")
    return order_row_open(symbol, result="dry", error="InsufficientFunds: margin is insufficient", **kwargs)


def make_engine(bridge_dir: Path, *, mode: str = "dry", boot_id: str = "boot-a", pid: int = 4242,
                started_ms: int = T0, heartbeat_ms: int | None = None, **state: Any) -> EngineLedgerKit:
    """建出桥接目录骨架、引擎账本（带启动时的状态）和指向文件，返回账本的帮手。调用方负责 ``close()``。"""
    bridge_dir = make_bridge_dirs(bridge_dir)
    kit = EngineLedgerKit(bridge_dir / DB_FILES[mode])
    kit.start(boot_id=boot_id, pid=pid, mode=mode, started_ms=started_ms, heartbeat_ms=heartbeat_ms, **state)
    write_pointer(bridge_dir, mode=mode, boot_id=boot_id, pid=pid, started_ms=started_ms)
    return kit


# ---------------------------------------------------------------- 假引擎：读指令、写回执

_COMMAND_NAME_RE = re.compile(r"^\d+-(.+)$")
_OP_ID_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}$")
_KINDS = ("close_one", "partial_close", "close_all", "switch_model", "reset_symbol", "dry_inject_position")


class FakeEngine:
    """假引擎的指令线程：每 ``poll_s`` 秒看一次 ``control/commands/``，按脚本写回执、把指令移到 ``done/``。

    行为照引擎的 ``CommandRunner._handle``：回执已经在了只归档；同一个操作号只执行一次；解析不了的回 ``failed`` /
    ``malformed``；``expires_ms`` 不是整数回 ``malformed``，已过期回 ``expired``；其余按脚本。

    脚本 ``script``：操作号（指令文件里的 ``op_id``）或指令类型 ``kind`` → 一个字典，可以有这些键：
    ``status``（缺省 ``ok``）、``reason``、``per_position``、``warnings``、``delay_s``（晚多少秒才回）、
    ``silent``（真 = 不回，指令留在原地）。也可以给一个函数 ``(command) -> 字典``。没写的指令回 ``ok``。
    """

    def __init__(self, bridge_dir: Path, *, now_ms: Callable[[], int], script: dict[str, Any] | None = None,
                 mode: str = "dry", poll_s: float = 0.05) -> None:
        self.bridge_dir = Path(bridge_dir)
        self.commands_dir = self.bridge_dir / "control" / "commands"
        self.done_dir = self.commands_dir / "done"
        self.acks_dir = self.bridge_dir / "control" / "acks"
        self.now_ms = now_ms
        self.script: dict[str, Any] = dict(script or {})
        self.mode = mode
        self.poll_s = poll_s
        self.seen: list[dict[str, Any]] = []        # 取到并处理过的指令（含被拒绝的），按处理顺序
        self.executed: list[str] = []               # 真正「执行」了的操作号
        self.acks: dict[str, dict[str, Any]] = {}   # 写出的回执
        self._due: dict[str, float] = {}            # 要晚回的：操作号 -> 到点的时刻（事件循环时间）
        self._task: asyncio.Task | None = None

    # ---- 生命周期

    def start(self) -> "FakeEngine":
        self._task = asyncio.get_running_loop().create_task(self.run(), name="fake-engine")
        return self

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def __aenter__(self) -> "FakeEngine":
        return self.start()

    async def __aexit__(self, *exc: Any) -> None:
        await self.stop()

    async def run(self) -> None:
        while True:
            self.poll_once()
            await asyncio.sleep(self.poll_s)

    # ---- 一次轮询

    def poll_once(self) -> int:
        try:
            names = sorted(os.listdir(self.commands_dir))
        except OSError:
            return 0
        handled = 0
        for name in names:
            if name.startswith(".") or not name.endswith(".json"):
                continue
            path = self.commands_dir / name
            if not path.is_file():
                continue
            try:
                command = read_json(path)
            except (OSError, ValueError):
                command = None
            if (not isinstance(command, dict) or not isinstance(command.get("op_id"), str)
                    or not _OP_ID_RE.match(command["op_id"])):
                stem = name[: -len(".json")]
                match = _COMMAND_NAME_RE.match(stem)
                command = {"_malformed": True, "op_id": match.group(1) if match else stem}
            if self._handle(path, command):
                handled += 1
        return handled

    def _handle(self, path: Path, command: dict[str, Any]) -> bool:
        op_id = str(command.get("op_id") or "")
        if (self.acks_dir / f"{op_id}.json").exists() or op_id in self.executed:
            self._archive(path)                      # 回执已经在了，或这个操作号执行过：只归档，绝不重新执行
            return True
        if command.get("_malformed"):
            return self._deliver(path, command, "failed", "malformed")
        expires = command.get("expires_ms")
        if not isinstance(expires, int) or isinstance(expires, bool):
            return self._deliver(path, command, "failed", "malformed", warnings=["bad_field: expires_ms"])
        if self.now_ms() > expires:
            return self._deliver(path, command, "expired", "expired")
        if command.get("kind") not in _KINDS:
            return self._deliver(path, command, "failed", "malformed", warnings=["bad_field: kind"])
        plan = self.script.get(op_id, self.script.get(str(command.get("kind")), {}))
        if callable(plan):
            plan = plan(command)
        plan = dict(plan or {})
        if plan.get("silent"):
            if command not in self.seen:
                self.seen.append(command)
            return False
        delay_s = float(plan.get("delay_s") or 0.0)
        if delay_s > 0:
            loop_now = asyncio.get_running_loop().time()
            due = self._due.setdefault(op_id, loop_now + delay_s)
            if loop_now < due:
                return False
        self.executed.append(op_id)
        return self._deliver(path, command, plan.get("status", "ok"), plan.get("reason"),
                             per_position=plan.get("per_position"), warnings=plan.get("warnings"))

    def _deliver(self, path: Path, command: dict[str, Any], status: str, reason: str | None = None, *,
                 per_position: Any = None, warnings: Any = None) -> bool:
        kind = command.get("kind")
        ack = {"op_id": str(command.get("op_id") or ""), "kind": kind if isinstance(kind, str) else None,
               "status": status, "reason": reason, "per_position": list(per_position or []),
               "warnings": [str(w) for w in (warnings or [])], "finished_ms": self.now_ms(), "mode": self.mode}
        write_json(self.acks_dir / f"{ack['op_id']}.json", ack)
        self.acks[ack["op_id"]] = ack
        if command not in self.seen:
            self.seen.append(command)
        self._archive(path)
        return True

    def _archive(self, path: Path) -> None:
        self.done_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(path, self.done_dir / path.name)
        except FileNotFoundError:
            pass

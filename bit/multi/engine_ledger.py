# -*- coding: utf-8 -*-
"""BM-18 引擎账本（engine.sqlite / engine_dry.sqlite）。

只做记录，不参与任何交易判断：引擎独占写入，WebUI 内核只读打开。
- SQLite，WAL，synchronous=NORMAL；一个连接 + 一把锁（锁顺序里排在最后，持锁期间不调用外部对象）。
- 每个公开方法自带保护：出错只记日志并计入 engine_state.ledger_errors，绝不把异常抛给调用方。
- 行用字典传入，键是列名；不认识的键忽略，缺的键写 NULL。
- 本模块不导入 bit.config（修订 A1）；常量是下面的字面量，与合同 §3 一致。

第二阶段（约定 §2.3、§3 E1-9）：
- 扩展列与 funding 表放在单独的幂等迁移 _migrate_ext 里，与基础建表分开提交；迁移失败只是没有扩展列
  （ext_ready 为假），账本照常可用，绝不向外抛。schema_version 保持 '1'，扩展版本记在 engine_state.ledger_ext。
- _insert、set_order_fields、log_command 三个入口写入前对 error / detail / note / verify_detail 打码（WP-11）。

第二阶段 E3（约定 §2.3「成本口径」「净盈亏口径」、§3 E3-3；WP-09 真实成本记账）：
- external_exit_candidates / set_trade_exit / apply_costs 只处理真实模式（mode='live'）的逐笔；只记录，不影响下单与平仓。
- apply_costs 只按账本里已有的成交（fill）与资金费流水（funding）重算，一个事务；网络请求一律不在这里。
- 扩展不可用（ext_ready 为假）时这三个方法安静地返回缺省值、不计账本错误；apply_fills_to_trades 走 v1 原逻辑。
- 演练逐笔一律是估算（cost_note='dry_estimate'），apply_costs 不碰：演练成交价是模拟的，不能当真实成本。
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import sqlite3
import threading
import time

from bit.multi.redact import redact_text

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
LEDGER_EXT_VERSION = '2'                    # 第二阶段扩展列的版本（engine_state.ledger_ext）
ENGINE_POINTER = 'engine_current.json'      # 与 bit_multi_config.ENGINE_POINTER 相同
BUSY_TIMEOUT_MS = 5000
REOPEN_INTERVAL_S = 30                      # 账本打不开时，隔多久再试一次
WEEK_MS = 7 * 24 * 3600 * 1000              # 成交回补的单个时间窗上限
BACKFILL_LIMIT = 1000                       # 每次最多取多少笔成交
BACKFILL_MAX_DAYS = 30                      # 最多往回补多少天
BACKFILL_MAX_CALLS = 20                     # 一次回补最多请求多少次
DAY_MS = 24 * 3600 * 1000
FUNDING_SETTLE_MS = 60_000                  # E3-3 第 5 步：资金费要读到平仓之后这么久才算齐
EXTERNAL_MATCH_MS = 60_000                  # E3-3：外部平仓配成交时，成交时刻最多晚于记账时刻这么久
# E3-3：apply_costs 重算 cost_note 时保留的标记（不是由成交 / 资金费算出来的：外部平仓的订单类型没查到、崩溃窗口补记）
_COST_STICKY = ('exit_kind_unknown', 'unrecorded')

# 表结构：列名是给 WebUI 内核的接口，不能改
_DDL = (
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
# 第二阶段扩展列（约定 §2.3；按表、按顺序）。都可空，旧行读出来是 NULL。不加进基础的 _DDL。
_EXT_COLUMNS = (
    ('trade', (('entry_order_id', 'TEXT'), ('entry_fill_price', 'REAL'), ('entry_fee', 'REAL'), ('exit_fee', 'REAL'),
               ('fee_asset', 'TEXT'), ('funding', 'REAL'), ('cost_note', 'TEXT'), ('est_exit_price', 'REAL'),
               ('est_gross_pnl', 'REAL'), ('entry_reason', 'TEXT'), ('entry_cycle_id', 'INTEGER'),
               ('exit_cycle_id', 'INTEGER'), ('signal_ms', 'INTEGER'), ('timeframe_short', 'TEXT'),
               ('timeframe_long', 'TEXT'), ('notional_usdt', 'REAL'), ('settings_version', 'INTEGER'),
               ('entry_leverage', 'INTEGER'), ('entry_margin_mode', 'TEXT'))),
    ('position', (('entry_order_id', 'TEXT'), ('entry_cycle_id', 'INTEGER'), ('entry_reason', 'TEXT'),
                  ('signal_ms', 'INTEGER'), ('notional_usdt', 'REAL'), ('settings_version', 'INTEGER'),
                  ('leverage', 'INTEGER'), ('margin_mode', 'TEXT'), ('liquidation_price', 'REAL'),
                  ('exchange_qty', 'REAL'), ('exchange_seen_ms', 'INTEGER'), ('qty_consistent', 'INTEGER'))),
    ('order_event', (('sent_ms', 'INTEGER'), ('exchange_status', 'TEXT'), ('verify_result', 'TEXT'),
                     ('verify_detail', 'TEXT'))),
    ('account_snapshot', (('positions_ext', 'TEXT'), ('exchange_orders', 'TEXT'), ('holds', 'TEXT'))),
)
# 第二阶段新表：放在扩展迁移里（不在基础 _DDL 里），迁移失败时这张表不存在
_EXT_DDL = (
    """CREATE TABLE IF NOT EXISTS funding(id INTEGER PRIMARY KEY AUTOINCREMENT, tran_id TEXT UNIQUE, symbol TEXT,
        amount REAL, asset TEXT, ts_ms INTEGER, mode TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_funding_symbol_ts ON funding(symbol, ts_ms)",
)
_TABLES = ('engine_state', 'cycle', 'symbol_cycle', 'order_event', 'fill', 'position', 'stop_history', 'trade',
           'account_snapshot', 'gate_event', 'command_log', 'funding')   # funding 不存在时 table_info 是空列表
_AUTO_PK = {'cycle': 'cycle_id', 'symbol_cycle': 'id', 'order_event': 'id', 'fill': 'id', 'stop_history': 'id',
            'trade': 'id', 'account_snapshot': 'id', 'gate_event': 'id', 'funding': 'id'}   # 自增主键，由数据库生成
_REDACTED_COLUMNS = ('error', 'detail', 'note', 'verify_detail')      # WP-11：写入前统一打码的文本列
# 持仓行上「开仓时定下、持仓期间原样带上」的列与「本轮轮前读到的交易所值」（约定 §3 E1-9 第 2 条）
POSITION_ENTRY_KEYS = ('entry_order_id', 'entry_cycle_id', 'entry_reason', 'signal_ms', 'notional_usdt',
                       'settings_version')
POSITION_EXCHANGE_KEYS = ('leverage', 'margin_mode', 'liquidation_price', 'exchange_qty', 'exchange_seen_ms',
                          'qty_consistent')
_VERSION_FIELDS = ('amount', 'entry_price', 'stop_price', 'stop_order_id')    # 这四个值变了，position.version 加 1
_STATE_UPSERT = ("INSERT INTO engine_state(key, value, updated_ms) VALUES(?, ?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ms=excluded.updated_ms")


def _real_now_ms() -> int:
    return int(time.time() * 1000)


def _coerce(value):
    """把任意值变成 SQLite 能存的值：布尔→0/1，字典/列表→JSON，numpy 标量→Python 数，非有限小数→NULL。"""
    if value is None or isinstance(value, (str, bytes)):
        return value
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        if isinstance(value, (set, frozenset)):
            value = sorted(value, key=str)
        return json.dumps(value, ensure_ascii=False, default=str)
    item = getattr(value, 'item', None)          # numpy.int64 / numpy.bool_ 等
    if callable(item):
        try:
            plain = item()
        except Exception:
            return str(value)
        if plain is None or isinstance(plain, (str, bytes, bool, int, float)):
            return _coerce(plain)
    return str(value)


def _state_text(value):
    """engine_state.value 一律是文本：布尔→'1'/'0'，字典/列表→JSON，其他→str。"""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return '1' if value else '0'
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _same(a, b) -> bool:
    """比较持仓的旧值和新值（数字按数值比，其余按文本比）。"""
    if a is None or b is None:
        return a is None and b is None
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def _to_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _markers(text) -> list:
    """cost_note（逗号分隔的标记）→ 标记列表（去空、去重、保持顺序）。"""
    found = []
    for item in str(text or '').split(','):
        item = item.strip()
        if item and item not in found:
            found.append(item)
    return found


def _fills_summary(rows):
    """一张订单的成交 [(amount, price, fee, fee_asset, realized_pnl)] → (总数量, 均价, 已实现盈亏合计或 None, 手续费清单)。
    没有成交或总数量 ≤ 0 时返回 None。手续费为空按 0、币种为空按 USDT（与 v1 的 _apply_fills_v1 同一口径）。"""
    quantity = sum((f[0] or 0.0) for f in rows)
    if not rows or quantity <= 0:
        return None
    price = sum((f[0] or 0.0) * (f[1] or 0.0) for f in rows) / quantity
    realized = None if any(f[4] is None for f in rows) else sum(f[4] for f in rows)
    fees = [(f[2] or 0.0, f[3] or 'USDT') for f in rows]
    return quantity, price, realized, fees


def _symbol_forms(symbol) -> tuple[str, str]:
    """返回（策略写法 'XXX/USDT'，ccxt 合约写法 'XXX/USDT:USDT'）。"""
    text = str(symbol)
    strategy = text.split(':', 1)[0]
    if '/' not in strategy:
        raise ValueError('币种写法不对: %r' % (symbol,))
    return strategy, strategy + ':' + strategy.split('/', 1)[1]


def _redact_fields(data: dict) -> dict:
    """WP-11：error / detail / note / verify_detail 这几列存在且是字符串时一律打码（就地改，返回同一个字典）。"""
    for column in _REDACTED_COLUMNS:
        value = data.get(column)
        if isinstance(value, str):
            data[column] = redact_text(value)
    return data


def trade_fields_from_position(row) -> dict:
    """持仓行 → 逐笔要带上的开仓字段（约定 §3 E1-9 第 3 条）：POSITION_ENTRY_KEYS、timeframe_short、
    timeframe_long 原样，entry_leverage = leverage、entry_margin_mode = margin_mode。row 为空给空字典。"""
    if not row:
        return {}
    fields = {key: row.get(key) for key in POSITION_ENTRY_KEYS}
    fields['timeframe_short'] = row.get('timeframe_short')
    fields['timeframe_long'] = row.get('timeframe_long')
    fields['entry_leverage'] = row.get('leverage')
    fields['entry_margin_mode'] = row.get('margin_mode')
    return fields


def _fill_row(strategy_symbol, trade) -> dict:
    """ccxt 成交 → fill 表的一行（合同 §7 的字段对应）。"""
    info = trade.get('info') or {}
    fee = trade.get('fee') or {}
    trade_id, order_id = trade.get('id'), trade.get('order')
    return {
        'exchange_trade_id': None if trade_id is None else str(trade_id),
        'exchange_order_id': None if order_id is None else str(order_id),
        'symbol': strategy_symbol,
        'side': trade.get('side'),
        'position_side': info.get('positionSide'),
        'amount': trade.get('amount'),
        'price': trade.get('price'),
        'fee': fee.get('cost'),
        'fee_asset': fee.get('currency'),
        'realized_pnl': _to_float(info.get('realizedPnl')),
        'ts_ms': trade.get('timestamp'),
    }


class EngineLedger:
    """引擎账本。线程安全；公开方法都不抛异常。"""

    def __init__(self, db_path, mode, now_ms=None):
        self.db_path = str(db_path)
        self.mode = mode                             # 'dry' | 'live'
        self._now = now_ms or _real_now_ms
        self._lock = threading.RLock()               # 账本锁：锁顺序的最后一把
        self._conn = None
        self._closed = False
        self._cols = {}                              # 表名 → 列名列表（建表后从数据库读出）
        self._errors = 0                             # 本进程累计的账本错误次数
        self._errors_dirty = False
        self._next_open = 0.0
        # 第二阶段：扩展列可用与否（先置为假：账本整体打不开时这两个属性也存在，v1.2 D-I-9）
        self.ext_ready = False
        self.ext_error = None
        self._run('__init__', None, lambda: None)    # 打开数据库、建表、扩展迁移；失败也不抛

    # ------------------------------------------------------------------ 内部：连接、保护、事务

    def _open(self) -> None:
        folder = os.path.dirname(os.path.abspath(self.db_path))
        os.makedirs(folder, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None,
                               check_same_thread=False)
        try:
            conn.execute('PRAGMA busy_timeout=%d' % BUSY_TIMEOUT_MS)
            journal = conn.execute('PRAGMA journal_mode=WAL').fetchone()
            if not journal or str(journal[0]).lower() != 'wal':
                logger.warning('引擎账本没有进入 WAL 模式: %s', journal)
            conn.execute('PRAGMA synchronous=NORMAL')
            conn.execute('BEGIN IMMEDIATE')
            for statement in _DDL:
                conn.execute(statement)
            conn.execute('INSERT OR IGNORE INTO engine_state(key, value, updated_ms) VALUES(?, ?, ?)',
                         ('schema_version', str(SCHEMA_VERSION), self._now()))
            conn.execute('COMMIT')
            found = conn.execute("SELECT value FROM engine_state WHERE key='schema_version'").fetchone()
            if found and found[0] != str(SCHEMA_VERSION):
                logger.warning('引擎账本 schema_version=%s，本程序按 %s 写入', found[0], SCHEMA_VERSION)
            # 第二阶段：基础部分已单独提交；扩展迁移自己兜住所有异常，失败只是没有扩展列（v1.1 M1）
            self._migrate_ext(conn)
            # 不论迁移成败都按数据库里的实际列填（迁移成功时新列自动进入 _insert / upsert_position / list_positions）
            cols = {t: [r[1] for r in conn.execute('PRAGMA table_info("%s")' % t)] for t in _TABLES}
        except Exception:
            with contextlib.suppress(Exception):
                conn.close()
            raise
        self._conn, self._cols = conn, cols

    def _migrate_ext(self, conn) -> None:
        """第二阶段的幂等扩展迁移（约定 §2.3 第 2 步）。绝不向外抛。

        一个事务里：建 funding 表与索引；逐表补 _EXT_COLUMNS 里缺的列；写 ledger_ext='2'；删 ledger_ext_error。
        成功 → ext_ready=True。出错 → 回滚、计一次账本错误（_note_error 自己记一行日志），再复查一次：
        扩展列和 funding 表都已在 → 仍算可用（ledger_ext 由 write_ext_marker 补写），不写 ledger_ext_error；
        否则 ext_ready=False，并试着单独写 ledger_ext_error（失败就算了）。不写 ledger_ext。
        """
        try:
            conn.execute('BEGIN IMMEDIATE')
            for statement in _EXT_DDL:
                conn.execute(statement)
            for table, columns in _EXT_COLUMNS:
                present = {r[1] for r in conn.execute('PRAGMA table_info("%s")' % table)}
                for name, kind in columns:
                    if name not in present:
                        conn.execute('ALTER TABLE "%s" ADD COLUMN "%s" %s' % (table, name, kind))
            conn.execute(_STATE_UPSERT, ('ledger_ext', LEDGER_EXT_VERSION, self._now()))
            conn.execute("DELETE FROM engine_state WHERE key='ledger_ext_error'")
            conn.execute('COMMIT')
            self.ext_ready, self.ext_error = True, None
        except Exception as exc:
            with contextlib.suppress(Exception):
                if conn.in_transaction:
                    conn.execute('ROLLBACK')
            self._note_error('扩展迁移', exc)
            try:
                present = self._ext_present(conn)
            except Exception:
                present = False
            if present:
                self.ext_ready, self.ext_error = True, None
                return
            self.ext_ready = False
            self.ext_error = '%s: %s' % (type(exc).__name__, redact_text(str(exc))[:200])
            with contextlib.suppress(Exception):
                conn.execute(_STATE_UPSERT, ('ledger_ext_error', self.ext_error, self._now()))

    @staticmethod
    def _ext_present(conn) -> bool:
        """扩展列全都在、funding 表存在（列清单不空）。"""
        for table, columns in _EXT_COLUMNS:
            present = {r[1] for r in conn.execute('PRAGMA table_info("%s")' % table)}
            if any(name not in present for name, _kind in columns):
                return False
        return bool([r[1] for r in conn.execute('PRAGMA table_info("funding")')])

    def _ensure_open(self) -> None:
        if self._conn is not None:
            return
        if time.monotonic() < self._next_open:
            raise RuntimeError('引擎账本不可用（等待下次重试）')
        self._next_open = time.monotonic() + REOPEN_INTERVAL_S
        self._open()

    def _run(self, where, default, fn):
        """公开方法的统一保护：持锁执行 fn；任何异常都记一次错误并返回 default。"""
        try:
            with self._lock:
                if self._closed:
                    return default
                self._ensure_open()
                if self._conn.in_transaction:        # 上一次失败留下的事务，先撤掉
                    self._conn.execute('ROLLBACK')
                return fn()
        except Exception as exc:
            self._note_error(where, exc)
            return default

    def _note_error(self, where, exc) -> None:
        try:
            with self._lock:
                self._errors += 1
                self._errors_dirty = True
                count = self._errors
                if count <= 20 or count % 100 == 0:  # 日志限量，计数不限
                    logger.error('引擎账本出错（第 %d 次）%s: %s: %s', count, where, type(exc).__name__, exc)
                self._flush_errors()
        except Exception:
            pass

    def _flush_errors(self) -> None:
        """把错误次数写进 engine_state.ledger_errors；写不进去就留到下一次（心跳也会再写）。调用方已持锁。"""
        if not self._errors_dirty or self._conn is None or self._closed:
            return
        try:
            if self._conn.in_transaction:
                self._conn.execute('ROLLBACK')
            self._conn.execute(_STATE_UPSERT, ('ledger_errors', str(self._errors), self._now()))
            self._errors_dirty = False
        except Exception:
            pass

    @contextlib.contextmanager
    def _tx(self):
        conn = self._conn
        conn.execute('BEGIN IMMEDIATE')
        try:
            yield conn
            conn.execute('COMMIT')
        except BaseException:
            with contextlib.suppress(Exception):
                if conn.in_transaction:
                    conn.execute('ROLLBACK')
            raise

    def _insert(self, table, row, defaults=None, or_ignore=False, conn=None) -> int:
        """插入一行，返回行号；or_ignore 且被忽略时返回 0。"""
        row = dict(row or {})
        auto = _AUTO_PK.get(table)
        data = _redact_fields({c: _coerce(row[c]) for c in self._cols[table] if c != auto and c in row})
        for key, value in (defaults or {}).items():
            if data.get(key) is None:
                data[key] = value
        head = 'INSERT OR IGNORE INTO' if or_ignore else 'INSERT INTO'
        if data:
            sql = '%s "%s" (%s) VALUES (%s)' % (head, table, ', '.join('"%s"' % c for c in data),
                                                ', '.join('?' * len(data)))
        else:
            sql = '%s "%s" DEFAULT VALUES' % (head, table)
        cur = (conn or self._conn).execute(sql, tuple(data.values()))
        if or_ignore and cur.rowcount == 0:
            return 0
        return int(cur.lastrowid)

    def _update(self, table, key_col, key_values, fields) -> None:
        cols = [c for c in self._cols[table] if c != key_col and c != _AUTO_PK.get(table) and c in fields]
        keys = [k for k in key_values if k is not None]
        if not cols or not keys:
            return
        sql = 'UPDATE "%s" SET %s WHERE "%s"=?' % (table, ', '.join('"%s"=?' % c for c in cols), key_col)
        values = tuple(_coerce(fields[c]) for c in cols)
        with self._tx() as conn:
            conn.executemany(sql, [values + (k,) for k in keys])

    def _put_states(self, mapping) -> None:
        now = self._now()
        rows = [(str(k), _state_text(v), now) for k, v in dict(mapping).items()]
        if len(rows) == 1:
            self._conn.execute(_STATE_UPSERT, rows[0])
        elif rows:
            with self._tx() as conn:
                conn.executemany(_STATE_UPSERT, rows)

    # ------------------------------------------------------------------ engine_state

    @property
    def errors(self) -> int:
        """本进程累计的账本错误次数（与 engine_state.ledger_errors 相同）。"""
        return self._errors

    def start(self, boot_id, pid, program) -> None:
        """写入本次启动的身份。其他键（业务日、tf_pair、当日计数等）保留上次的值。"""
        def work():
            now = self._now()
            self._put_states({'boot_id': boot_id, 'pid': pid, 'started_ms': now, 'heartbeat_ms': now,
                              'mode': self.mode, 'program': program, 'ledger_errors': self._errors})
            self._errors_dirty = False
        self._run('start', None, work)

    def heartbeat(self) -> None:
        def work():
            self._put_states({'heartbeat_ms': self._now()})
            self._flush_errors()
        self._run('heartbeat', None, work)

    def set_state(self, key, value) -> None:
        self._run('set_state', None, lambda: self._put_states({key: value}))

    def get_state(self, key, default=None) -> str | None:
        def work():
            found = self._conn.execute('SELECT value FROM engine_state WHERE key=?', (str(key),)).fetchone()
            return default if found is None or found[0] is None else found[0]
        return self._run('get_state', default, work)

    def set_states(self, mapping: dict) -> None:
        self._run('set_states', None, lambda: self._put_states(mapping))

    def incr_state(self, key, by=1) -> None:
        def work():
            now = self._now()
            self._conn.execute(
                "INSERT INTO engine_state(key, value, updated_ms) VALUES(?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                "value=CAST(COALESCE(CAST(value AS INTEGER), 0) + ? AS TEXT), updated_ms=?",
                (str(key), str(int(by)), now, int(by), now))
        self._run('incr_state', None, work)

    # ------------------------------------------------------------------ 轮次

    def begin_cycle(self, row: dict) -> int:
        """返回 cycle_id；账本失败返回 -1。"""
        return self._run('begin_cycle', -1, lambda: self._insert(
            'cycle', row, {'mode': self.mode, 'started_ms': self._now()}))

    def end_cycle(self, cycle_id, row: dict) -> None:
        def work():
            if cycle_id is None or int(cycle_id) <= 0:       # begin_cycle 失败过：没有行可更新
                return
            fields = dict(row or {})
            if fields.get('finished_ms') is None:
                fields['finished_ms'] = self._now()
            self._update('cycle', 'cycle_id', [int(cycle_id)], fields)
        self._run('end_cycle', None, work)

    def add_symbol_cycle(self, row: dict) -> None:
        self._run('add_symbol_cycle', None, lambda: self._insert('symbol_cycle', row))

    # ------------------------------------------------------------------ 订单与成交

    def add_order_event(self, row: dict) -> int:
        """返回行号；账本失败返回 -1。"""
        return self._run('add_order_event', -1, lambda: self._insert(
            'order_event', row, {'mode': self.mode, 'ts_ms': self._now()}))

    def set_order_fields(self, ids: list[int], fields: dict) -> None:
        """只写 order_event 里现有的列（扩展列不在时安静地不写）；文本列先打码。"""
        def work():
            keys = [int(i) for i in (ids or []) if i is not None and int(i) > 0]
            self._update('order_event', 'id', keys, _redact_fields(dict(fields or {})))
        self._run('set_order_fields', None, work)

    def _insert_fill(self, row, conn=None) -> int:
        """插入一笔成交；成交号重复则忽略，返回新增行数（0 或 1）。"""
        conn = conn or self._conn
        row = dict(row or {})
        if self._insert('fill', row, or_ignore=True, conn=conn):
            return 1
        # 币安的成交号按币种各自编号：不同币种撞号时这一笔会被忽略，必须留下痕迹
        trade_id, symbol = _coerce(row.get('exchange_trade_id')), row.get('symbol')
        old = conn.execute('SELECT symbol FROM fill WHERE exchange_trade_id=?', (trade_id,)).fetchone()
        if old and symbol is not None and old[0] != symbol:
            logger.warning('成交号 %s 在 %s 和 %s 重复，后一笔没有入账', trade_id, old[0], symbol)
            self._errors += 1
            self._errors_dirty = True
        return 0

    def add_fill(self, row: dict) -> None:
        def work():
            self._insert_fill(row)
            self._flush_errors()
        self._run('add_fill', None, work)

    def backfill_fills(self, client, symbol, since_ms) -> int:
        """成交回补（只读接口，仅真实模式）。返回新增的成交行数；失败返回 -1；演练模式返回 0。不抛异常。"""
        try:
            if self.mode != 'live':
                return 0
            strategy_symbol, market_symbol = _symbol_forms(symbol)
            now = int(self._now())
            since = now - WEEK_MS if since_ms is None else int(since_ms)
            since = max(since, now - BACKFILL_MAX_DAYS * 24 * 3600 * 1000)
            added = 0
            if since > now:                                  # 起点在未来：没有可补的
                return 0
            for _ in range(BACKFILL_MAX_CALLS):
                # 网络请求在账本锁之外；ccxt 对早于 7 天的 since 自动截成 7 天窗口
                trades = client.fetch_my_trades(market_symbol, since, BACKFILL_LIMIT) or []
                rows = [_fill_row(strategy_symbol, t) for t in trades if t.get('id') is not None]
                added += self._store_fills(rows)
                if len(trades) >= BACKFILL_LIMIT:            # 这个窗口没取完：从最后一笔的时间接着取
                    last = max([int(t.get('timestamp') or 0) for t in trades])
                    since = last if last > since else since + 1
                else:
                    since += WEEK_MS
                if since >= now:                             # 窗口已经推到现在
                    break
            return added
        except Exception as exc:
            self._note_error('backfill_fills', exc)
            return -1

    def _store_fills(self, rows) -> int:
        with self._lock:
            if self._closed or not rows:
                return 0
            self._ensure_open()
            if self._conn.in_transaction:
                self._conn.execute('ROLLBACK')
            with self._tx() as conn:
                added = sum(self._insert_fill(row, conn=conn) for row in rows)
            self._flush_errors()
            return added

    def apply_fills_to_trades(self, symbol) -> int:
        """估算的交易行（pnl_is_estimate=1）按已回补的成交改成实际值。返回改了几行；失败返回 -1。

        第二阶段 E3-3：扩展可用（ext_ready）时转调 apply_costs（now_ms = 现在，funding_checked_ms = engine_state 里
        funding_checked_ms 的整数值，没有为 None）；扩展不可用时走 v1 的原逻辑（_apply_fills_v1，函数体原样保留，v1.1 M1）。
        口径变化：以前只要平仓成交对上就置 pnl_is_estimate=0，现在要开仓手续费和资金费也齐。
        """
        if self.ext_ready:
            return self.apply_costs(symbol, now_ms=self._now(), funding_checked_ms=self.funding_checked_ms())
        return self._apply_fills_v1(symbol)

    def _apply_fills_v1(self, symbol) -> int:
        """第一阶段的原逻辑（原样保留）：平仓成交对上即 pnl_is_estimate=0。

        exit_price = 成交均价；gross_pnl = Σ realized_pnl；fee = 平仓这一单的手续费（只在全部以 USDT 计时）；
        net_pnl = gross_pnl - fee。手续费不是 USDT 时 fee 和 net_pnl 写 NULL。
        """
        def work():
            strategy_symbol = _symbol_forms(symbol)[0]
            changed = 0
            with self._tx() as conn:
                trades = conn.execute(
                    "SELECT id, exit_order_id FROM trade WHERE symbol=? AND pnl_is_estimate=1 "
                    "AND exit_order_id IS NOT NULL AND exit_order_id<>''", (strategy_symbol,)).fetchall()
                for trade_id, order_id in trades:
                    fills = conn.execute(
                        'SELECT amount, price, fee, fee_asset, realized_pnl FROM fill '
                        'WHERE symbol=? AND exchange_order_id=?', (strategy_symbol, str(order_id))).fetchall()
                    quantity = sum((f[0] or 0.0) for f in fills)
                    if not fills or quantity <= 0 or any(f[4] is None for f in fills):
                        continue                                  # 查不到或不完整：保留估算值
                    exit_price = sum((f[0] or 0.0) * (f[1] or 0.0) for f in fills) / quantity
                    gross = sum(f[4] for f in fills)
                    in_usdt = all((f[3] or 'USDT') == 'USDT' for f in fills if f[2])
                    fee = sum((f[2] or 0.0) for f in fills) if in_usdt else None
                    net = None if fee is None else gross - fee
                    conn.execute('UPDATE trade SET exit_price=?, gross_pnl=?, fee=?, net_pnl=?, pnl_is_estimate=0 '
                                 'WHERE id=?', (exit_price, gross, fee, net, trade_id))
                    changed += 1
            return changed
        return self._run('apply_fills_to_trades', -1, work)

    # ------------------------------------------------------------------ 持仓、止损、交易

    def upsert_position(self, row: dict) -> None:
        """整行覆盖（缺的键写 NULL）。version 由账本维护：新行为 1，四个关键值变了加 1。"""
        def work():
            data = dict(row or {})
            key = (data.get('symbol'), data.get('side'), data.get('program'))
            if any(k is None or k == '' for k in key):
                raise ValueError('position 行缺少 symbol / side / program')
            cols = self._cols['position']
            new = {c: _coerce(data.get(c)) for c in cols}
            if new.get('updated_ms') is None:
                new['updated_ms'] = self._now()
            with self._tx() as conn:
                old = conn.execute(
                    'SELECT amount, entry_price, stop_price, stop_order_id, version FROM position '
                    'WHERE symbol=? AND side=? AND program=?', key).fetchone()
                if old is None:
                    new['version'] = 1
                else:
                    moved = any(not _same(old[i], new.get(c)) for i, c in enumerate(_VERSION_FIELDS))
                    new['version'] = int(old[4] or 0) + (1 if moved else 0)
                conn.execute('INSERT OR REPLACE INTO position (%s) VALUES (%s)' % (
                    ', '.join('"%s"' % c for c in cols), ', '.join('?' * len(cols))), tuple(new[c] for c in cols))
        self._run('upsert_position', None, work)

    def delete_position(self, symbol, side, program) -> None:
        self._run('delete_position', None, lambda: self._conn.execute(
            'DELETE FROM position WHERE symbol=? AND side=? AND program=?', (symbol, side, program)))

    def list_positions(self, program=None) -> list[dict]:
        def work():
            cols = self._cols['position']
            sql = 'SELECT %s FROM position' % ', '.join('"%s"' % c for c in cols)
            args = ()
            if program is not None:
                sql, args = sql + ' WHERE program=?', (program,)
            return [dict(zip(cols, r)) for r in self._conn.execute(sql + ' ORDER BY symbol, side, program', args)]
        found = self._run('list_positions', None, work)
        return [] if found is None else found

    def add_stop_history(self, row: dict) -> None:
        self._run('add_stop_history', None, lambda: self._insert('stop_history', row, {'ts_ms': self._now()}))

    def add_trade(self, row: dict) -> int:
        """返回行号；账本失败返回 -1。"""
        return self._run('add_trade', -1, lambda: self._insert('trade', row, {'mode': self.mode}))

    # ------------------------------------------------------------------ 账户快照、闸门事件、指令

    def add_account_snapshot(self, row: dict) -> None:
        self._run('add_account_snapshot', None, lambda: self._insert(
            'account_snapshot', row, {'mode': self.mode, 'ts_ms': self._now()}))

    def add_gate_event(self, reason, symbol=None, detail=None, cycle_id=None) -> None:
        self._run('add_gate_event', None, lambda: self._insert('gate_event', {
            'ts_ms': self._now(), 'cycle_id': cycle_id, 'reason': reason, 'symbol': symbol, 'detail': detail}))

    def command_status(self, op_id) -> str | None:
        """None = 没见过；'received' = 见过、没执行完；其他 = 最终状态。"""
        def work():
            found = self._conn.execute('SELECT status FROM command_log WHERE op_id=?', (str(op_id),)).fetchone()
            return None if found is None else found[0]
        return self._run('command_status', None, work)

    def log_command(self, op_id, kind, status='received', detail=None, finished=False) -> None:
        """第一次见到写 received_ms；之后只更新状态、细节和完成时间。"""
        def work():
            now = self._now()
            text = _coerce(detail)
            if isinstance(text, str):
                text = redact_text(text)            # WP-11：不经 _insert 的第三个入口，同样打码
            self._conn.execute(
                "INSERT INTO command_log(op_id, kind, received_ms, status, finished_ms, detail) "
                "VALUES(?, ?, ?, ?, ?, ?) ON CONFLICT(op_id) DO UPDATE SET kind=COALESCE(excluded.kind, kind), "
                "status=excluded.status, finished_ms=COALESCE(excluded.finished_ms, finished_ms), "
                "detail=COALESCE(excluded.detail, detail)",
                (str(op_id), _coerce(kind), now, _coerce(status), now if finished else None, text))
        self._run('log_command', None, work)

    # ------------------------------------------------------------------ 第二阶段（约定 §3 E1-9）

    def get_position(self, symbol, side, program) -> dict | None:
        """一行持仓（全部现有列）；没有或账本出错是 None。"""
        def work():
            cols = self._cols['position']
            found = self._conn.execute(
                'SELECT %s FROM position WHERE symbol=? AND side=? AND program=?' % ', '.join('"%s"' % c for c in cols),
                (symbol, side, program)).fetchone()
            return None if found is None else dict(zip(cols, found))
        return self._run('get_position', None, work)

    def has_trade(self, symbol, side, program, entry_ms, since_ms) -> bool:
        """有没有已记的逐笔：entry_ms 不为空 → 同币、同方向、同程序、同 entry_ms；为空 → 同币、同方向、同程序、
        exit_ms >= since_ms。账本出错返回 True（宁可不补记，也不重复记）。"""
        def work():
            if entry_ms is not None:
                found = self._conn.execute(
                    'SELECT 1 FROM trade WHERE symbol=? AND side=? AND program=? AND entry_ms=? LIMIT 1',
                    (symbol, side, program, int(entry_ms))).fetchone()
            else:
                found = self._conn.execute(
                    'SELECT 1 FROM trade WHERE symbol=? AND side=? AND program=? AND exit_ms >= ? LIMIT 1',
                    (symbol, side, program, int(since_ms or 0))).fetchone()
            return found is not None
        return self._run('has_trade', True, work)

    def last_close_event(self, symbol, position_side, since_ms) -> dict | None:
        """since_ms 以来这个币、这个方向最后一笔成功的平仓订单事件（有成交均价的）；没有是 None。"""
        def work():
            found = self._conn.execute(
                "SELECT id, ts_ms, exchange_order_id, avg_price FROM order_event WHERE symbol=? AND position_side=? "
                "AND category='close' AND result IN ('ok','dry') AND avg_price IS NOT NULL AND ts_ms >= ? "
                "ORDER BY id DESC LIMIT 1", (symbol, position_side, int(since_ms or 0))).fetchone()
            if found is None:
                return None
            return {'id': found[0], 'ts_ms': found[1], 'exchange_order_id': found[2], 'avg_price': found[3]}
        return self._run('last_close_event', None, work)

    def open_failure_text(self, ids) -> str | None:
        """这些订单事件里最后一条失败的开仓单的错误文字；没有是 None。"""
        def work():
            keys = [int(i) for i in (ids or []) if i is not None and int(i) > 0]
            if not keys:
                return None
            found = self._conn.execute(
                "SELECT error FROM order_event WHERE id IN (%s) AND category='open' AND error IS NOT NULL "
                "ORDER BY id DESC LIMIT 1" % ', '.join('?' * len(keys)), tuple(keys)).fetchone()
            return None if found is None else found[0]
        return self._run('open_failure_text', None, work)

    def add_funding_rows(self, rows) -> int:
        """资金费流水入库（INSERT OR IGNORE，按 tran_id 去重）。返回新增行数；扩展不可用时安静地返回 0（不计错）。"""
        if not self.ext_ready:
            return 0

        def work():
            items = [dict(row) for row in (rows or []) if isinstance(row, dict)]
            if not items:
                return 0
            with self._tx() as conn:
                return sum(1 for row in items if self._insert('funding', row, {'mode': self.mode}, or_ignore=True,
                                                              conn=conn))
        return self._run('add_funding_rows', 0, work)

    def max_funding_ts(self) -> int | None:
        """已入库的资金费流水的最大时刻；没有或扩展不可用是 None（扩展不可用时不计错）。"""
        if not self.ext_ready:
            return None

        def work():
            found = self._conn.execute('SELECT MAX(ts_ms) FROM funding').fetchone()
            return None if found is None or found[0] is None else int(found[0])
        return self._run('max_funding_ts', None, work)

    def write_ext_marker(self) -> None:
        """按 ext_ready 重写 ledger_ext 或 ledger_ext_error（更新时间 = 现在；v1.2 D-S-2）。

        由引擎在 write_pointer 之后调用一次（E2-11），使内核按「本进程所写」采信；应急通道、迁移核对脚本不调用。
        """
        def work():
            now = self._now()
            if self.ext_ready:
                with self._tx() as conn:
                    conn.execute(_STATE_UPSERT, ('ledger_ext', LEDGER_EXT_VERSION, now))
                    conn.execute("DELETE FROM engine_state WHERE key='ledger_ext_error'")
            else:
                self._conn.execute(_STATE_UPSERT, (
                    'ledger_ext_error', self.ext_error or 'RuntimeError: 扩展迁移没有执行', now))
        self._run('write_ext_marker', None, work)

    # ------------------------------------------------------------------ 第二阶段 E3-3：真实成本记账（WP-09）

    def funding_checked_ms(self) -> int | None:
        """engine_state.funding_checked_ms 的整数值（最近一次资金费读完的时刻）；没有或不是整数是 None。"""
        value = self.get_state('funding_checked_ms')
        try:
            return None if value is None else int(str(value).strip())
        except (TypeError, ValueError):
            return None

    def external_exit_candidates(self, symbol) -> list[dict]:
        """在外部被平掉、还没配上平仓订单的真实逐笔 → [{'trade_id', 'order_id'}]（约定 §3 E3-3）。

        对本币 pnl_is_estimate=1、exit_reason='external'、没有 exit_order_id、mode='live' 的每笔逐笔：在 fill 表里找
        同币、position_side = 方向大写、side = 'sell'（多头）/ 'buy'（空头）、ts_ms 在 [entry_ms（为空用 exit_ms − 7 天），
        exit_ms + 60000] 之间、订单号不是任何逐笔的 exit_order_id 或 entry_order_id 的成交，按订单号归组，取组内最大时刻
        最晚的那一组。找不到的不返回。同一次调用里已经配给前一笔的订单号不再配给后一笔。扩展不可用时返回 []（不计错）。
        """
        if not self.ext_ready:
            return []

        def work():
            strategy_symbol = _symbol_forms(symbol)[0]
            conn = self._conn
            trades = conn.execute(
                "SELECT id, side, entry_ms, exit_ms FROM trade WHERE symbol=? AND pnl_is_estimate=1 "
                "AND exit_reason='external' AND (exit_order_id IS NULL OR exit_order_id='') AND mode='live' "
                "ORDER BY id", (strategy_symbol,)).fetchall()
            if not trades:
                return []
            used = {str(r[0]) for r in conn.execute(
                "SELECT exit_order_id FROM trade WHERE exit_order_id IS NOT NULL AND exit_order_id<>'' "
                "UNION SELECT entry_order_id FROM trade WHERE entry_order_id IS NOT NULL AND entry_order_id<>''")}
            found = []
            for trade_id, side, entry_ms, exit_ms in trades:
                if exit_ms is None or side not in ('long', 'short'):
                    continue
                low = int(entry_ms) if entry_ms is not None else int(exit_ms) - WEEK_MS
                high = int(exit_ms) + EXTERNAL_MATCH_MS
                groups = {}
                for order_id, ts_ms in conn.execute(
                        'SELECT exchange_order_id, ts_ms FROM fill WHERE symbol=? AND position_side=? AND side=? '
                        'AND ts_ms >= ? AND ts_ms <= ? AND exchange_order_id IS NOT NULL',
                        (strategy_symbol, side.upper(), 'sell' if side == 'long' else 'buy', low, high)):
                    key = str(order_id)
                    if key in used or key == '':
                        continue
                    groups[key] = max(groups.get(key, ts_ms), ts_ms)
                if not groups:
                    continue
                best = max(groups.items(), key=lambda kv: (kv[1], kv[0]))[0]
                used.add(best)
                found.append({'trade_id': int(trade_id), 'order_id': best})
            return found
        found = self._run('external_exit_candidates', [], work)
        return [] if found is None else found

    def set_trade_exit(self, trade_id, order_id, exit_reason, note=None) -> None:
        """写一笔逐笔的 exit_order_id、exit_reason；note 不为空时并进 cost_note（约定 §3 E3-3）。扩展不可用时不做（不计错）。"""
        if not self.ext_ready:
            return None

        def work():
            with self._tx() as conn:
                found = conn.execute('SELECT cost_note FROM trade WHERE id=?', (int(trade_id),)).fetchone()
                if found is None:
                    return
                cost_note = found[0]
                if note:
                    marks = _markers(cost_note)
                    if str(note) not in marks:
                        marks.append(str(note))
                    cost_note = ','.join(marks)
                conn.execute('UPDATE trade SET exit_order_id=?, exit_reason=?, cost_note=? WHERE id=?',
                             (None if order_id is None else str(order_id), _coerce(exit_reason), cost_note,
                              int(trade_id)))
        self._run('set_trade_exit', None, work)
        return None

    def apply_costs(self, symbol=None, *, now_ms, funding_checked_ms, retry_days=3) -> int:
        """真实成本记账（约定 §2.3「成本口径」「净盈亏口径」、§3 E3-3）。返回改过的行数；出错返回 -1。

        retry_days 由调用方传 bit_multi_config.COST_RETRY_DAYS；缺省 3 与 bit_multi_config.COST_RETRY_DAYS 相同（本模块
        不导入 bit.config）。扩展不可用时直接返回 0（不计错）。一个事务里，对 pnl_is_estimate=1、mode='live'、
        exit_ms >= now_ms − retry_days 天（symbol 不为空再加币种条件）的每笔逐笔按账本里的成交与资金费流水重算
        （第 1–6 步，见 _cost_update）；值没变的行不写。symbol 为空（整账本那一遍）时，另把超过截止时刻仍是估算、
        cost_note 不含 stale 的真实逐笔在 cost_note 末尾加 stale（第 7 步）。
        """
        if not self.ext_ready:
            return 0

        def work():
            strategy_symbol = None if symbol is None else _symbol_forms(symbol)[0]
            cutoff = int(now_ms) - int(retry_days) * DAY_MS
            checked = None if funding_checked_ms is None else int(funding_checked_ms)
            columns = ('id', 'symbol', 'side', 'program', 'entry_ms', 'exit_ms', 'exit_price', 'gross_pnl', 'fee',
                       'net_pnl', 'pnl_is_estimate', 'exit_order_id', 'entry_order_id', 'entry_fill_price',
                       'entry_fee', 'exit_fee', 'fee_asset', 'funding', 'cost_note', 'est_exit_price', 'est_gross_pnl')
            sql = "SELECT %s FROM trade WHERE pnl_is_estimate=1 AND mode='live' AND exit_ms >= ?" % ', '.join(
                '"%s"' % c for c in columns)
            args = [cutoff]
            if strategy_symbol is not None:
                sql, args = sql + ' AND symbol=?', args + [strategy_symbol]
            changed = 0
            with self._tx() as conn:
                for found in conn.execute(sql + ' ORDER BY id', args).fetchall():
                    row = dict(zip(columns, found))
                    new = self._cost_update(conn, row, checked)
                    diff = {k: v for k, v in new.items() if not _same(row.get(k), v)}
                    if diff:
                        conn.execute('UPDATE trade SET %s WHERE id=?' % ', '.join('"%s"=?' % k for k in diff),
                                     tuple(_coerce(v) for v in diff.values()) + (row['id'],))
                        changed += 1
                if strategy_symbol is None:
                    stale = conn.execute(
                        "SELECT id, cost_note FROM trade WHERE pnl_is_estimate=1 AND mode='live' AND exit_ms < ? "
                        "AND (cost_note IS NULL OR (',' || cost_note || ',') NOT LIKE '%,stale,%')",
                        (cutoff,)).fetchall()
                    for trade_id, cost_note in stale:
                        marks = _markers(cost_note)
                        if 'stale' in marks:
                            continue
                        text = 'stale' if not cost_note else '%s,stale' % cost_note
                        conn.execute('UPDATE trade SET cost_note=? WHERE id=?', (text, trade_id))
                        changed += 1
            return changed
        return self._run('apply_costs', -1, work)

    @staticmethod
    def _cost_update(conn, row, checked) -> dict:
        """一笔真实逐笔的成本重算（约定 §3 E3-3 第 1–6 步）→ 要写的列（调用方只写变了的）。不改 amount、entry_price。"""
        update, marks = {}, []
        # 1. 迁移前的旧行（从没被成本记账处理过：est_* 和 cost_note 都为空）：先把现有估算抄进 est_*
        #    （cost_note 也为空才抄：E3 写入的逐笔插入时就有 est_* 和 cost_note，估算值本身为空的不会被之后的实际值顶替）
        if row['est_exit_price'] is None and row['est_gross_pnl'] is None and row['cost_note'] is None:
            update['est_exit_price'] = row['exit_price']
            update['est_gross_pnl'] = row['gross_pnl']
        symbol = row['symbol']

        def fills_of(order_id):
            if order_id is None or str(order_id) == '':
                return None
            return _fills_summary(conn.execute(
                'SELECT amount, price, fee, fee_asset, realized_pnl FROM fill WHERE symbol=? AND exchange_order_id=?',
                (symbol, str(order_id))).fetchall())

        # 2. 平仓成交
        gross = row['gross_pnl']
        exit_fees = None
        closing = fills_of(row['exit_order_id'])
        if closing is None or closing[2] is None:
            marks.append('missing:exit_fill')
        else:
            update['exit_price'] = closing[1]
            gross = update['gross_pnl'] = closing[2]
            exit_fees = closing[3]
        # 3. 开仓成交
        entry_fees = None
        update['entry_fill_price'] = None
        if row['entry_order_id'] is None or str(row['entry_order_id']) == '':
            marks.append('missing:entry_order')
        else:
            opening = fills_of(row['entry_order_id'])
            if opening is None:
                marks.append('missing:entry_fill')
            else:
                update['entry_fill_price'] = opening[1]
                entry_fees = opening[3]
        # 4. 手续费币种：两份清单里手续费不为 0 的币种
        known = [fees for fees in (entry_fees, exit_fees) if fees is not None]
        assets = []
        for fees in known:
            for fee, asset in fees:
                if fee and asset not in assets:
                    assets.append(asset)

        def total(fees, asset=None):
            if fees is None:
                return None
            return float(sum(fee for fee, fee_asset in fees if asset is None or fee_asset == asset))

        if len(assets) > 1:
            update.update(fee_asset='MIXED', entry_fee=None, exit_fee=None)
            marks.append('fee_not_usdt')
        elif len(assets) == 1 and assets[0] != 'USDT':
            update.update(fee_asset=assets[0], entry_fee=total(entry_fees, assets[0]),
                          exit_fee=total(exit_fees, assets[0]))
            marks.append('fee_not_usdt')
        else:
            # 全部是 USDT（或手续费全为 0）；两份清单都不知道时币种也不写（没有任何依据）
            update.update(fee_asset='USDT' if known else None, entry_fee=total(entry_fees),
                          exit_fee=total(exit_fees))
        # 5. 资金费
        entry_ms, exit_ms = row['entry_ms'], row['exit_ms']
        funding = None
        if checked is None or checked < int(exit_ms) + FUNDING_SETTLE_MS or entry_ms is None:
            marks.append('missing:funding')
        else:
            entry_ms, exit_ms = int(entry_ms), int(exit_ms)
            overlap = conn.execute(
                'SELECT 1 FROM trade WHERE symbol=? AND id<>? AND (entry_ms IS NULL OR entry_ms <= ?) '
                'AND (exit_ms IS NULL OR exit_ms >= ?) LIMIT 1', (symbol, row['id'], exit_ms, entry_ms)).fetchone()
            if overlap is None:
                overlap = conn.execute(
                    'SELECT 1 FROM position WHERE symbol=? AND program=? AND (entry_ms IS NULL OR entry_ms <= ?) '
                    'LIMIT 1', (symbol, row['program'], exit_ms)).fetchone()
            flows = conn.execute('SELECT amount, asset FROM funding WHERE symbol=? AND ts_ms >= ? AND ts_ms <= ?',
                                 (symbol, entry_ms, exit_ms)).fetchall()
            if overlap is not None or any(asset != 'USDT' for _amount, asset in flows):
                marks.append('funding_ambiguous')
            else:
                funding = float(sum((amount or 0.0) for amount, _asset in flows))
        update['funding'] = funding
        # 6. 结论；外部平仓的订单类型没查到、崩溃窗口补记这两个标记原样留着（不是由成交 / 资金费算出来的）
        sticky = [m for m in _markers(row['cost_note']) if m in _COST_STICKY]
        if not marks:
            fee = update['entry_fee'] + update['exit_fee']
            update.update(cost_note=','.join(['actual'] + sticky), fee=fee, net_pnl=gross - fee + funding,
                          pnl_is_estimate=0)
        else:
            update.update(cost_note=','.join(marks + sticky), fee=None, net_pnl=gross, pnl_is_estimate=1)
        return update

    # ------------------------------------------------------------------ 关闭

    def close(self) -> None:
        """关闭后所有方法都变成空操作（返回各自的失败值），不再计错。"""
        try:
            with self._lock:
                if self._closed:
                    return
                self._flush_errors()
                self._closed = True
                conn, self._conn = self._conn, None
                if conn is not None:
                    conn.close()
        except Exception as exc:
            logger.error('引擎账本关闭出错: %s: %s', type(exc).__name__, exc)


def write_pointer(bridge_dir, mode, db_file, boot_id, pid, now_ms) -> None:
    """写 <bridge>/engine_current.json = {mode, db_file, boot_id, pid, started_ms}（合同 D9）。不抛异常。

    db_file 只记文件名（账本文件总在桥接目录里）；now_ms 可以是毫秒数，也可以是返回毫秒数的函数。
    """
    try:
        # 规则 9：引擎写的 JSON 都走这一个函数；延迟导入，本模块导入时不碰其他项目代码（A1）
        from bit.multi.control_reader import atomic_write_json
        started = now_ms() if callable(now_ms) else now_ms
        if started is None:
            started = _real_now_ms()
        os.makedirs(str(bridge_dir), exist_ok=True)
        atomic_write_json(os.path.join(str(bridge_dir), ENGINE_POINTER), {
            'mode': mode,
            'db_file': os.path.basename(str(db_file)),
            'boot_id': boot_id,
            'pid': pid,
            'started_ms': int(started),
        })
    except Exception as exc:
        logger.error('写 %s 失败: %s: %s', ENGINE_POINTER, type(exc).__name__, exc)

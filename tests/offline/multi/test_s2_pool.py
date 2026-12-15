# -*- coding: utf-8 -*-
"""第二阶段 E1 层的引擎测试：池、账本、配置、演练账簿（约定 §4.2 S2-T-01..18）。

只经 tests/offline/run_multi.py --only test_s2_pool 运行（隔离树 isolated_p2：引擎副本、禁网、生产路径禁读）。
真实模式的对象只用假交易所（sim_multi.MultiSim，真实 ccxt 之上只换传输层）和假密钥；从不起引擎入口。

各类（按类名顺序运行；类内各用例按名字顺序）：
  S2P01Redact            S2-T-01 redact_text 各种写法、写请求失败时 order_event.error 已打码；
                         S2-T-02 _install_redaction 后 print / traceback.print_exc / logger.exception 打码、卸载后恢复
  S2P03ReadWrappers      S2-T-03 六个只读包装：真实各发一次正确的 GET、权重按 REQUEST_WEIGHTS；演练不发请求
  S2P04Klines            S2-T-04 K 线新鲜度登记：单元（直接传 now_ms）+ 经 fetch_ohlcv（墙上时间、kline_lag_ms）
  S2P05PositionFallback  S2-T-05 读持仓失败改用本轮快照；没有快照照原样抛出并写 positions_read_failed
  S2P06Classify          S2-T-06 classify_open_error 五步逐项
  S2P07OpenVerify        S2-T-07..10 开仓结果核实、保证金停开、成交复核、sent_ms / exchange_status / -4061
  S2P11DryBook           S2-T-11 演练账簿 minQty、条件单形状、按 cid / 订单号查单
  S2P12Migration         S2-T-12 旧账本迁移、幂等、文本列打码；E1-9 新方法
  S2P13Settings          S2-T-13 settings.json 新键
  S2P14Numpy             S2-T-14 numpy.float64 数量经真实 ccxt 得到正确的数量字符串（外包层那一半在 E2）
  S2P15DryBookSelfcheck  S2-T-15 WS/p2/scratch/L1-pool_drybook_selfcheck.py 的断言（逐条搬进来）
  S2P16MigrationFailure  S2-T-16 迁移失败账本照常可用、应急通道照常平仓、D-S-10、write_ext_marker、_open 整体失败
  S2P17MarketsLock       S2-T-17 市场信息锁：取数据不持锁、换数据持锁、等不到不换
  S2P18Imports           S2-T-18 导入 bit.multi.redact 不带入 bit.config；exchange_pool.redact_text 是同一个对象
"""
import contextlib
import copy
import io
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, ROUND_DOWN
from unittest import mock

import p1_harness as H

H.assert_sandbox()

import test_p2_bridge_commands as B  # noqa: E402  只用夹具：它的 TestCase 不会从这里加载

import sim_multi  # noqa: E402
import ccxt  # noqa: E402
import numpy as np  # noqa: E402
from bit import bit_multi_main as M  # noqa: E402
from bit.config import bit_multi_config as multi_cfg  # noqa: E402
from bit.multi import dry_run as DR  # noqa: E402
from bit.multi import engine_ledger as EL  # noqa: E402
from bit.multi import exchange_pool as EP  # noqa: E402
from bit.multi import redact as REDACT  # noqa: E402
from bit.multi.control_reader import ControlReader  # noqa: E402
from bit.multi.engine_ledger import EngineLedger  # noqa: E402
from bit.multi.exchange_pool import ExchangePool, KlineFreshness, PoolHooks, classify_open_error  # noqa: E402
from bit.multi.tools import control_stub  # noqa: E402

TREE = B.TREE
EV = os.path.join(H.E, 'p2_tvb', 'test_s2_pool')
B.EV = EV                                           # 共用的 Engine 夹具写在本标签的目录下
now_ms = B.now_ms
DUMMY_KEY, DUMMY_SECRET = 'DUMMYKEYDUMMYKEY', 'DUMMYSECRETDUMMYSECRET'      # sim_multi 给带密钥客户端的假密钥
DELAYS = list(multi_cfg.POSITION_READ_RETRY_DELAYS_S)
REAL_CONNECT = sqlite3.connect

# 第一阶段的基础表结构（engine_ledger.py 改动前的 _DDL 原文，用来造 v1 账本；S2-T-12 / S2-T-16）
OLD_DDL = (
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
    "CREATE INDEX IF NOT EXISTS ix_symbol_cycle_cycle ON symbol_cycle(cycle_id)",
    "CREATE INDEX IF NOT EXISTS ix_order_event_symbol_ts ON order_event(symbol, ts_ms)",
    "CREATE INDEX IF NOT EXISTS ix_fill_symbol_order ON fill(symbol, exchange_order_id)",
    "CREATE INDEX IF NOT EXISTS ix_gate_event_ts ON gate_event(ts_ms)",
)
OLD_TABLES = ('engine_state', 'cycle', 'symbol_cycle', 'order_event', 'fill', 'position', 'stop_history', 'trade',
              'account_snapshot', 'gate_event', 'command_log')
OLD_SAMPLES = (
    ('engine_state', {'key': 'boot_id', 'value': 'v1-boot', 'updated_ms': 1000}),
    ('engine_state', {'key': 'model', 'value': 'm1', 'updated_ms': 1000}),
    ('cycle', {'program': 'short', 'timeframe': '30m', 'trigger_ms': 1000, 'started_ms': 1001, 'finished_ms': 1002,
               'symbols': 3, 'ok': 3, 'errors': 0, 'skipped': 0, 'opens': 1, 'closes': 0, 'settings_version': 4,
               'business_date': '2026-12-01', 'model': 'm1', 'mode': 'dry', 'note': None}),
    ('symbol_cycle', {'cycle_id': 1, 'symbol': 'OLD/USDT', 'program': 'short', 'timeframe': '30m', 'action': 'open',
                      'permit': 'granted', 'error': None}),
    ('order_event', {'ts_ms': 1001, 'cycle_id': 1, 'symbol': 'OLD/USDT', 'side': 'buy', 'position_side': 'LONG',
                     'category': 'open', 'reason': 'signal', 'req_amount': 0.5, 'client_order_id': 'DMR12_SHORT_old',
                     'exchange_order_id': '9000000001', 'result': 'dry', 'avg_price': 100.0, 'filled': 0.5,
                     'mode': 'dry'}),
    ('fill', {'exchange_trade_id': 't-old-1', 'exchange_order_id': '9000000001', 'symbol': 'OLD/USDT', 'side': 'buy',
              'position_side': 'LONG', 'amount': 0.5, 'price': 100.0, 'fee': 0.01, 'fee_asset': 'USDT',
              'realized_pnl': 0.0, 'ts_ms': 1001}),
    ('position', {'symbol': 'OLD/USDT', 'side': 'long', 'program': 'short', 'amount': 0.5, 'entry_price': 100.0,
                  'entry_ms': 1001, 'origin': 'strategy', 'timeframe_short': '30m', 'timeframe_long': '2h',
                  'stop_price': 95.0, 'stop_order_id': '9000000002', 'kline_cycle_count': 1, 'mark_price': 100.0,
                  'unrealized_pnl': 0.0, 'in_list': 1, 'version': 3, 'updated_ms': 1002}),
    ('stop_history', {'symbol': 'OLD/USDT', 'side': 'long', 'program': 'short', 'stop_price': 95.0, 'ts_ms': 1002}),
    ('trade', {'symbol': 'OLD/USDT', 'side': 'short', 'program': 'short', 'model': 'm1', 'origin': 'strategy',
               'amount': 0.2, 'entry_price': 101.0, 'entry_ms': 900, 'exit_price': 100.0, 'exit_ms': 950,
               'exit_reason': 'signal', 'exit_order_id': '9000000000', 'gross_pnl': 0.2, 'fee': None, 'net_pnl': 0.2,
               'pnl_is_estimate': 1, 'mode': 'dry'}),
    ('account_snapshot', {'ts_ms': 1002, 'cycle_id': 1, 'equity': 1000.0, 'available': 1000.0,
                          'gross_notional': 50.0, 'capital_basis': 1000.0, 'leverage': 0.05, 'symbols_held': 1,
                          'untracked_positions': '[]', 'anomalies': '[]', 'mode': 'dry'}),
    ('gate_event', {'ts_ms': 1002, 'cycle_id': 1, 'reason': 'day_roll', 'symbol': None, 'detail': 'old'}),
    ('command_log', {'op_id': 'op-old', 'kind': 'close_one', 'received_ms': 1003, 'status': 'ok',
                     'finished_ms': 1004, 'detail': None}),
)


# ---------------------------------------------------------------- 小工具
def ro_rows(db_path, sql, args=()):
    uri = 'file:%s?mode=ro' % urllib.parse.quote(db_path)
    conn = REAL_CONNECT(uri, uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def table_columns(db_path, table):
    return [r['name'] for r in ro_rows(db_path, 'SELECT name FROM pragma_table_info(?)', (table,))]


def state_row(db_path, key):
    found = ro_rows(db_path, 'SELECT value, updated_ms FROM engine_state WHERE key = ?', (key,))
    return found[0] if found else None


def make_v1_ledger(path):
    """用第一阶段的基础表结构造一本 v1 账本，并写入样本行。返回 {表: [行]}（迁移前的原样）。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = REAL_CONNECT(path, isolation_level=None)
    try:
        conn.execute('BEGIN')
        for statement in OLD_DDL:
            conn.execute(statement)
        conn.execute("INSERT INTO engine_state(key, value, updated_ms) VALUES('schema_version', '1', 1000)")
        for table, row in OLD_SAMPLES:
            conn.execute('INSERT INTO "%s" (%s) VALUES (%s)' % (table, ', '.join('"%s"' % c for c in row),
                                                                ', '.join('?' * len(row))), tuple(row.values()))
        conn.execute('COMMIT')
    finally:
        conn.close()
    return {t: ro_rows(path, 'SELECT * FROM "%s" ORDER BY rowid' % t) for t in OLD_TABLES}


class Clock:
    """注入时钟（毫秒）；调用一次返回当前值，测试自己拨。"""

    def __init__(self, start=None):
        self.ms = int(start if start is not None else now_ms())

    def __call__(self):
        return self.ms


class FailingAlter(sqlite3.Connection):
    """S2-T-16 / 迁移失败演示的注入（约定 §4.1 (1)）：SQL 以 ALTER TABLE 开头时抛 OperationalError（文字里放一个
    签名，用来核对 ledger_ext_error 已打码）。"""

    def execute(self, sql, *args, **kwargs):
        if isinstance(sql, str) and sql.lstrip().upper().startswith('ALTER TABLE'):
            raise sqlite3.OperationalError('injected ALTER failure ?signature=SECRETSIGNATURE0123456789')
        return super().execute(sql, *args, **kwargs)


class FailingExtMarker(sqlite3.Connection):
    """S2-T-16（v1.2 D-S-10）：只对写 ledger_ext 的那一句 INSERT INTO engine_state 抛。"""

    def execute(self, sql, *args, **kwargs):
        params = args[0] if args else kwargs.get('parameters')
        if (isinstance(sql, str) and sql.lstrip().upper().startswith('INSERT INTO ENGINE_STATE')
                and isinstance(params, (tuple, list)) and params and params[0] == 'ledger_ext'):
            raise sqlite3.OperationalError('injected: database is locked (ledger_ext)')
        return super().execute(sql, *args, **kwargs)


class CountingConnection(sqlite3.Connection):
    """数 ALTER TABLE 语句（S2-T-12：第二次打开不再 ALTER）。"""
    alters = []

    def execute(self, sql, *args, **kwargs):
        if isinstance(sql, str) and sql.lstrip().upper().startswith('ALTER TABLE'):
            CountingConnection.alters.append(sql)
        return super().execute(sql, *args, **kwargs)


@contextlib.contextmanager
def connection_factory(factory):
    """engine_ledger 里 sqlite3.connect 建的连接换成 factory 类（约定 §4.1「迁移失败演示」(1)）。"""
    def connect(*args, **kwargs):
        kwargs.setdefault('factory', factory)
        return REAL_CONNECT(*args, **kwargs)
    with mock.patch('bit.multi.engine_ledger.sqlite3.connect', side_effect=connect):
        yield


class LogCapture(logging.Handler):
    """收集某个日志器的记录（S2-T-16：日志只多一行）。"""

    def __init__(self, name, level=logging.ERROR):
        super().__init__(level)
        self.name_ = name
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def __enter__(self):
        logging.getLogger(self.name_).addHandler(self)
        return self

    def __exit__(self, *exc):
        logging.getLogger(self.name_).removeHandler(self)
        return False


class Recorder:
    """暂停表钩子与保证金通知的记录（E2 装上的真实对象在 E1 还不存在）。"""

    def __init__(self):
        self.holds = []
        self.margins = []

    def hold(self, symbol, reason, detail, cid, sent_ms, filled=False):
        self.holds.append({'symbol': symbol, 'reason': reason, 'detail': detail, 'cid': cid, 'sent_ms': sent_ms,
                           'filled': filled})

    def margin(self, symbol, cid):
        self.margins.append((symbol, cid))

    def install(self, pool):
        pool.hooks.hold_sink = self.hold
        pool.hooks.margin_listener = self.margin
        return self


class S2Sim(sim_multi.MultiSim):
    """MultiSim + 按路径排好的一次性动作（第二阶段用例要的几种交易所行为）。动作在模拟器锁里执行。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.plans = []

    def plan(self, path_suffix, action, method=None, times=1):
        entry = {'path': path_suffix, 'method': method, 'times': times, 'hits': 0, 'action': action}
        with self.lock:
            self.plans.append(entry)
        return entry

    def note_request(self, method, path, q):
        """和基类收到请求时一样地计数（动作不经基类时用）。"""
        signed = 'signature' in q
        self.counts['%s %s' % (method, path)] += 1
        self.requests.append({'method': method, 'path': path, 'symbol': q.get('symbol'),
                              'interval': q.get('interval'), 'signed': signed})
        if signed:
            self.signed += 1
        if method != 'GET':
            self.writes.append({'kind': 'other', 'method': method, 'path': path, 'symbol': q.get('symbol'),
                                'side': q.get('side'), 'positionSide': q.get('positionSide'), 'type': q.get('type'),
                                'params': {k: v for k, v in q.items() if k not in sim_multi._STRIP},
                                'result': 'PLANNED'})

    def handle(self, client, method, path, q, url, headers, body):
        with self.lock:
            for entry in self.plans:
                if entry['times'] > 0 and path.endswith(entry['path']) and entry['method'] in (None, method):
                    entry['times'] -= 1
                    entry['hits'] += 1
                    return entry['action'](self, client, method, path, q, url, headers, body)
        return super().handle(client, method, path, q, url, headers, body)


def base_handle(sim, client, method, path, q, url, headers, body):
    return sim_multi.MultiSim.handle(sim, client, method, path, q, url, headers, body)


def executed_then_error(code, msg):
    """交易所执行了这笔单，但回的是错误返回体（例如 -1007：执行状态未知）。"""
    def action(sim, client, method, path, q, url, headers, body):
        base_handle(sim, client, method, path, q, url, headers, body)
        sim._err(client, code, msg, url, method, headers, body)
    return action


def recorded_then_error(code, msg, status='CANCELED', executed='0'):
    """交易所只登记了这张单（状态 status、成交 executed），没有改持仓，回的是错误返回体。"""
    def action(sim, client, method, path, q, url, headers, body):
        sim.note_request(method, path, q)
        sym = q.get('symbol')
        oid = sim.next_order
        sim.next_order += 1
        sim.orders.setdefault(sym, []).append({
            'orderId': oid, 'symbol': sym, 'status': status, 'clientOrderId': q.get('newClientOrderId'),
            'avgPrice': '0', 'origQty': q.get('quantity'), 'executedQty': executed, 'type': 'MARKET',
            'side': q.get('side'), 'positionSide': q.get('positionSide'), 'origType': 'MARKET',
            'time': now_ms(), 'updateTime': now_ms()})
        sim._err(client, code, msg, url, method, headers, body)
    return action


def answered_as_new(stored_status='FILLED', stored_executed=None):
    """交易所执行了这笔单，但回报里的状态是 NEW、成交 0；交易所里记下的是 stored_status / stored_executed。"""
    def action(sim, client, method, path, q, url, headers, body):
        order = base_handle(sim, client, method, path, q, url, headers, body)
        order['status'] = stored_status
        if stored_executed is not None:
            order['executedQty'] = stored_executed
        answer = dict(order)
        answer.update(status='NEW', executedQty='0', cumQty='0', avgPrice='0')
        return answer
    return action


def answer_with(payload):
    """GET 的回答换成 payload（照常计数）。"""
    def action(sim, client, method, path, q, url, headers, body):
        sim.note_request(method, path, q)
        return copy.deepcopy(payload)
    return action


def child_python(code):
    """在全新子进程里跑一段代码（同一个隔离树、同样禁网），返回 (退出码, 标准输出, 标准错误)。"""
    done = subprocess.run([sys.executable, '-c', code], cwd=TREE, env=dict(os.environ), capture_output=True,
                          text=True, timeout=120)
    return done.returncode, done.stdout, done.stderr


def write_evidence(name, obj):
    B.write_json(os.path.join(EV, name), obj)


# ====================================================================================================== S2-T-01/02
class S2P01Redact(unittest.TestCase):
    maxDiff = None

    def test_01_redact_text_patterns(self):
        url = ('https://fapi.binance.com/fapi/v1/order?symbol=XAUSDT&side=BUY&timestamp=1700000000000'
               '&recvWindow=10000&signature=0123456789abcdef0123456789abcdef')
        self.assertEqual(REDACT.redact_text(url),
                         'https://fapi.binance.com/fapi/v1/order?symbol=XAUSDT&side=BUY&timestamp=1700000000000'
                         '&recvWindow=10000&signature=***')
        cases = {
            'apiKey=AKEY123&x=1': 'apiKey=***&x=1',
            'api_key=BKEY456 next': 'api_key=*** next',
            'listenKey=LKEY789': 'listenKey=***',
            'listen_key=LKEY000': 'listen_key=***',
            'secret=SSS111&y': 'secret=***&y',
            'SIGNATURE=UPPER222': 'SIGNATURE=***',
            "{'X-MBX-APIKEY': 'HDRKEY333'}": "{'X-MBX-APIKEY': '***'}",
            'X-MBX-APIKEY: HDRKEY444': 'X-MBX-APIKEY: ***',
            'x-mbx-apikey=HDRKEY555': 'x-mbx-apikey=***',
            "u='https://x/y?signature=abc' t": "u='https://x/y?signature=***' t",
            'timestamp=1700000000000&recvWindow=5000': 'timestamp=1700000000000&recvWindow=5000',
            '': '',
        }
        for text, expected in cases.items():
            self.assertEqual(REDACT.redact_text(text), expected, text)
            self.assertEqual(REDACT.redact_text(REDACT.redact_text(text)), expected, 'idempotent: ' + text)
        self.assertEqual(REDACT.redact_text(12345), '12345')
        self.assertEqual(REDACT.redact_text(None), 'None')

        class Broken:
            def __str__(self):
                raise RuntimeError('no text')
        self.assertIsInstance(REDACT.redact_text(Broken()), str)          # 不抛异常

    def test_02_failed_write_records_no_signature(self):
        d = os.path.join(EV, 'redact')
        os.makedirs(d, exist_ok=True)
        clock = Clock()
        db = os.path.join(d, 'engine.sqlite')
        ledger = EngineLedger(db, 'live', clock)
        try:
            sim = S2Sim(('XA',))
            pool = ExchangePool('live', 1, ledger, lambda: 0.0, clock, sim.client_factory)
            pool.start()
            client = pool.client_for_thread()
            client.set_context('XA/USDT', 7, 'signal')
            secret_sig = 'f00dfacecafebeef0123456789abcdef'

            def raise_signed(s, cl, method, path, q, url, headers, body):
                s.note_request(method, path, q)
                raise ccxt.NetworkError('binance POST https://fapi.binance.com/fapi/v1/order?symbol=XAUSDT'
                                        '&timestamp=1&signature=%s X-MBX-APIKEY: HEADERKEY999 listenKey=LK123'
                                        % secret_sig)
            sim.plan('/fapi/v1/order', raise_signed, method='POST')
            with self.assertRaises(ccxt.NetworkError) as caught:
                client.create_market_order('XA/USDT', 'sell', 0.5, None, {'positionSide': 'LONG'})
            self.assertIn(secret_sig, str(caught.exception))                 # 原策略拿到的是原异常（不改）
            row = ro_rows(db, 'SELECT * FROM order_event ORDER BY id DESC LIMIT 1')[0]
            self.assertEqual((row['result'], row['category']), ('failed', 'close'))
            for raw in (secret_sig, 'HEADERKEY999', 'LK123', DUMMY_KEY, DUMMY_SECRET):
                self.assertNotIn(raw, row['error'])
            self.assertIn('signature=***', row['error'])
            self.assertIn('X-MBX-APIKEY: ***', row['error'])
            self.assertTrue(row['error'].startswith('NetworkError: '))
            self.assertLessEqual(len(row['error']), 500)
            # 其他文本列经 _insert 统一打码
            ledger.add_gate_event('test_redact', symbol='XA/USDT', detail='GET /x?signature=%s' % secret_sig)
            detail = ro_rows(db, "SELECT detail FROM gate_event WHERE reason = 'test_redact'")[0]['detail']
            self.assertEqual(detail, 'GET /x?signature=***')
        finally:
            ledger.close()

    def test_03_install_redaction_covers_print_traceback_and_logging(self):
        out, err, log_out = io.StringIO(), io.StringIO(), io.StringIO()
        old_out, old_err, old_factory = sys.stdout, sys.stderr, logging.getLogRecordFactory()
        logger = logging.getLogger('test_s2_pool.redaction')
        handler = logging.StreamHandler(log_out)
        handler.setFormatter(logging.Formatter('%(levelname)s %(message)s'))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        try:
            sys.stdout, sys.stderr = out, err
            saved = M._install_redaction()
            try:
                self.assertIsInstance(sys.stdout, M.RedactingStream)
                self.assertIsInstance(sys.stderr, M.RedactingStream)
                self.assertIsNot(logging.getLogRecordFactory(), old_factory)
                print('order url ?symbol=A&signature=PRINTSIG111 apiKey=PRINTKEY222')
                sys.stdout.writelines(['a secret=WL333\n'])
                try:
                    raise ValueError('boom ?signature=TRACEBACKSIG444')
                except ValueError:
                    traceback.print_exc()
                try:
                    raise RuntimeError('inner ?signature=EXCSIG555')
                except RuntimeError:
                    logger.exception('request failed %s', 'listenKey=ARGLK666')
                logger.info('plain %s', 'timestamp=1700000000000')
                self.assertEqual(sys.stdout.encoding, out.encoding)          # 其余属性转给原流
            finally:
                M._uninstall_redaction(saved)
            self.assertIs(sys.stdout, out)
            self.assertIs(sys.stderr, err)
            self.assertIs(logging.getLogRecordFactory(), old_factory)
            print('after uninstall signature=RAWAFTER777')                  # 卸载后不再打码
        finally:
            sys.stdout, sys.stderr = old_out, old_err
            logging.setLogRecordFactory(old_factory)
            logger.removeHandler(handler)
        text_out, text_err, text_log = out.getvalue(), err.getvalue(), log_out.getvalue()
        for raw in ('PRINTSIG111', 'PRINTKEY222', 'WL333', 'TRACEBACKSIG444', 'EXCSIG555', 'ARGLK666'):
            self.assertNotIn(raw, text_out + text_err + text_log, raw)
        self.assertIn('signature=***', text_out)
        self.assertIn('secret=***', text_out)
        self.assertIn('ValueError: boom ?signature=***', text_err)
        self.assertIn('ERROR request failed listenKey=***', text_log)
        self.assertIn('RuntimeError: inner ?signature=***', text_log)
        self.assertIn('INFO plain timestamp=1700000000000', text_log)
        self.assertIn('RAWAFTER777', text_out)


# ====================================================================================================== S2-T-03
class S2P03ReadWrappers(unittest.TestCase):
    maxDiff = None
    PATHS = {'read_open_algo_orders': '/fapi/v1/openAlgoOrders', 'read_open_orders': '/fapi/v1/openOrders',
             'read_position_risk': '/fapi/v2/positionRisk', 'read_multi_assets': '/fapi/v1/multiAssetsMargin',
             'read_order': '/fapi/v1/order', 'read_income': '/fapi/v1/income'}

    @classmethod
    def setUpClass(cls):
        cls.dir = os.path.join(EV, 'wrappers')
        os.makedirs(cls.dir, exist_ok=True)

    def test_01_live_each_wrapper_sends_one_get_and_spends_its_weight(self):
        clock = Clock()
        ledger = EngineLedger(os.path.join(self.dir, 'engine.sqlite'), 'live', clock)
        try:
            sim = S2Sim(('RA', 'RB'))
            sim.set_position('RAUSDT', 'LONG', 0.5, 100.0)
            sim.leverage['RAUSDT'] = '7'
            sim.margin_type['RAUSDT'] = 'isolated'
            sim.algo['4000000099'] = {'status': 'NEW', 'symbol': 'RAUSDT', 'side': 'SELL', 'positionSide': 'LONG',
                                      'triggerPrice': '95', 'quantity': '0.5', 'type': 'STOP_MARKET',
                                      'clientAlgoId': None, 'createTime': 1}
            sim.algo['4000000100'] = dict(sim.algo['4000000099'], status='CANCELED')
            sim.open_orders = [{'orderId': 55, 'symbol': 'RBUSDT', 'type': 'LIMIT', 'side': 'BUY',
                                'positionSide': 'LONG', 'clientOrderId': 'manual-1'}]
            sim.multi_assets = True
            sim.income = [{'symbol': 'RAUSDT', 'incomeType': 'FUNDING_FEE', 'income': '-0.01', 'asset': 'USDT',
                           'time': 2000, 'tranId': 11},
                          {'symbol': 'RAUSDT', 'incomeType': 'REALIZED_PNL', 'income': '1', 'asset': 'USDT',
                           'time': 2001, 'tranId': 12},
                          {'symbol': 'RBUSDT', 'incomeType': 'FUNDING_FEE', 'income': '0.02', 'asset': 'USDT',
                           'time': 500, 'tranId': 13}]
            sim.orders['RAUSDT'] = [{'orderId': 7000000123, 'symbol': 'RAUSDT', 'status': 'FILLED',
                                     'clientOrderId': 'DMR12_SHORT_ra', 'executedQty': '0.5', 'origQty': '0.5',
                                     'avgPrice': '100', 'type': 'MARKET'}]
            pool = ExchangePool('live', 2, ledger, lambda: 0.0, clock, sim.client_factory)
            pool.start()
            client = pool.client_for_thread()
            got = {}
            calls = [('read_open_algo_orders', lambda: client.read_open_algo_orders()),
                     ('read_open_orders', lambda: client.read_open_orders()),
                     ('read_position_risk', lambda: client.read_position_risk()),
                     ('read_multi_assets', lambda: client.read_multi_assets()),
                     ('read_order', lambda: client.read_order('RA/USDT', client_order_id='DMR12_SHORT_ra')),
                     ('read_income', lambda: client.read_income('FUNDING_FEE', 1000, 1000))]
            for name, call in calls:
                before, used = len(sim.requests), pool.budget.used(clock())
                got[name] = call()
                new = sim.requests[before:]
                self.assertEqual([(r['method'], r['path'], r['signed']) for r in new],
                                 [('GET', self.PATHS[name], True)], name)
                self.assertEqual(pool.budget.used(clock()) - used, multi_cfg.REQUEST_WEIGHTS[name], name)
            self.assertEqual([(r['algoId'], r['symbol'], r['orderType'], r['algoStatus'])
                              for r in got['read_open_algo_orders']], [('4000000099', 'RAUSDT', 'STOP_MARKET', 'NEW')])
            self.assertEqual(got['read_open_orders'], sim.open_orders)
            risk = {r['symbol']: r for r in got['read_position_risk']}
            self.assertEqual((risk['RAUSDT']['leverage'], risk['RAUSDT']['marginType']), ('7', 'isolated'))
            self.assertIs(got['read_multi_assets'], True)
            self.assertEqual((got['read_order']['status'], got['read_order']['executedQty']), ('FILLED', '0.5'))
            self.assertEqual([r['tranId'] for r in got['read_income']], [11])
            order_req = [r for r in sim.requests if r['path'] == '/fapi/v1/order'][0]
            self.assertEqual(order_req['symbol'], 'RAUSDT')
            # 按订单号查；查不到 → OrderNotFound（-2013）
            self.assertEqual(client.read_order('RA/USDT:USDT', order_id=7000000123)['clientOrderId'], 'DMR12_SHORT_ra')
            with self.assertRaises(ccxt.OrderNotFound) as caught:
                client.read_order('RA/USDT', client_order_id='nope')
            self.assertIn('-2013', str(caught.exception))
            # 参数不是恰好一个：不发请求
            before = len(sim.requests)
            for kwargs in ({}, {'client_order_id': 'a', 'order_id': 1}):
                with self.assertRaises(ValueError):
                    client.read_order('RA/USDT', **kwargs)
            self.assertEqual(len(sim.requests), before)
            # 条件单回答是字典时取 orders / data；联合保证金没有这个键 → ExchangeError
            sim.plan('/fapi/v1/openAlgoOrders', answer_with({'orders': [{'algoId': 1}]}), method='GET')
            self.assertEqual(client.read_open_algo_orders(), [{'algoId': 1}])
            sim.plan('/fapi/v1/openAlgoOrders', answer_with({'data': [{'algoId': 2}]}), method='GET')
            self.assertEqual(client.read_open_algo_orders(), [{'algoId': 2}])
            sim.plan('/fapi/v1/openAlgoOrders', answer_with({'total': 0}), method='GET')
            self.assertEqual(client.read_open_algo_orders(), [])
            sim.plan('/fapi/v1/multiAssetsMargin', answer_with({}), method='GET')
            with self.assertRaises(ccxt.ExchangeError) as caught:
                client.read_multi_assets()
            self.assertIn('multiAssetsMargin missing', str(caught.exception))
            sim.multi_assets = False
            self.assertIs(client.read_multi_assets(), False)
            self.assertEqual(sim.writes, [])
            self.assertEqual(sim.unhandled, [])
        finally:
            ledger.close()

    def test_02_dry_book_answers_algo_orders_and_nothing_else_is_sent(self):
        clock = Clock()
        ledger = EngineLedger(os.path.join(self.dir, 'engine_dry.sqlite'), 'dry', clock)
        try:
            sim = S2Sim(('RC',))
            pool = ExchangePool('dry', 1, ledger, lambda: 1000.0, clock, sim.client_factory)
            pool.dry_book = DR.DryBook(os.path.join(self.dir, 'dry_book.json'), lambda: 1000.0, pool.price,
                                       pool._amount_precision, pool._market_min_cost,
                                       market_min_amount=pool._market_min_amount)
            pool.start()
            client = pool.client_for_thread()
            book = pool.dry_book
            self.assertIsNotNone(client._dry_book)
            opened = client.create_market_order('RC/USDT', 'buy', 0.5, None, {'positionSide': 'LONG',
                                                                              'clientOrderId': 'DMR12_SHORT_rc'})
            stop = client.create_order(symbol='RC/USDT', type='STOP_MARKET', side='sell', amount=0.5,
                                       params={'stopPrice': 95.0, 'type': 'STOP_MARKET', 'positionSide': 'LONG'})
            requests_before, used = len(sim.requests), pool.budget.used(clock())
            rows = client.read_open_algo_orders()
            self.assertEqual([(r['algoId'], r['symbol'], r['dry']) for r in rows], [(stop['id'], 'RCUSDT', True)])
            self.assertEqual(pool.budget.used(clock()) - used, multi_cfg.REQUEST_WEIGHTS['read_open_algo_orders'])
            used = pool.budget.used(clock())
            self.assertEqual(client.read_open_orders(), [])
            self.assertIsNone(client.read_position_risk())
            self.assertIsNone(client.read_multi_assets())
            self.assertEqual(client.read_income('FUNDING_FEE', 0), [])
            found = client.read_order('RC/USDT', client_order_id='DMR12_SHORT_rc')
            self.assertEqual((found['orderId'], found['status'], found['dry']), (opened['id'], 'FILLED', True))
            self.assertEqual(client.read_order('RC/USDT', order_id=opened['id'])['clientOrderId'], 'DMR12_SHORT_rc')
            with self.assertRaises(ccxt.OrderNotFound):
                client.read_order('RC/USDT', client_order_id='not-there')
            self.assertEqual(len(sim.requests), requests_before)             # 演练：没有任何请求
            self.assertEqual(pool.budget.used(clock()), used)                # 其余五个不记权重
            self.assertIs(book, pool.dry_book)
            self.assertEqual(sim.writes, [])
        finally:
            ledger.close()


# ====================================================================================================== S2-T-04
class S2P04Klines(unittest.TestCase):
    maxDiff = None

    def test_01_unit_freshness_rules(self):
        k = KlineFreshness()
        tf_ms = 30 * 60000
        now = 1_800_000_000_000
        k.note('KA/USDT:USDT', '30m', [[now - tf_ms // 2, '1']], now)                 # 滞后 0.5 个周期
        entry = k.state('KA/USDT')['30m']
        self.assertEqual((entry['fresh'], entry['lag_min'], entry['limit_min'], entry['last_open_ms'], entry['checked_ms']),
                         (True, 15.0, 30, now - tf_ms // 2, now))
        k.note('KA/USDT', '30m', [[0, '1'], [now - tf_ms * 3 // 2, '1']], now)       # 滞后 1.5 个周期
        self.assertEqual((k.state('KA/USDT')['30m']['fresh'], k.state('KA/USDT')['30m']['lag_min']), (False, 45.0))
        k.note('KA/USDT', '30m', [(now - tf_ms, '1')], now)                             # 正好 1 个周期：新鲜（<=）
        self.assertTrue(k.state('KA/USDT')['30m']['fresh'])
        k.note('KA/USDT', '30m', [[now - 2 * tf_ms]], now)
        k.note('KA/USDT', '30m', [[now - 60000]], now)                                  # 重试后变新鲜：后一次覆盖
        self.assertTrue(k.state('KA/USDT:USDT')['30m']['fresh'])
        k.note('KA/USDT', '2h', [], now)                                                # 空行：过期
        self.assertEqual(k.state('KA/USDT')['2h'], {'fresh': False, 'lag_min': None, 'limit_min': 120,
                                                    'last_open_ms': None, 'checked_ms': now})
        k.note('KA/USDT', '2h', None, now)
        self.assertFalse(k.state('KA/USDT')['2h']['fresh'])
        k.note('KA/USDT', '7m', [[now - 10 ** 9]], now)                                 # 表里没有的周期：不判
        self.assertEqual((k.state('KA/USDT')['7m']['fresh'], k.state('KA/USDT')['7m']['limit_min']), (True, None))
        k.note('KB/USDT', '30m', 'not rows', now)                                       # 形状不对：过期，不抛
        self.assertFalse(k.state('KB/USDT')['30m']['fresh'])
        copy_ = k.state('KA/USDT')
        copy_['30m']['fresh'] = False
        self.assertTrue(k.state('KA/USDT')['30m']['fresh'])                             # 给的是副本
        self.assertEqual(sorted(k.state('KA/USDT')), ['2h', '30m', '7m'])
        k.clear()
        self.assertEqual((k.state('KA/USDT'), k.state('KB/USDT')), ({}, {}))
        self.assertIsInstance(PoolHooks().klines, KlineFreshness)

    def test_02_fetch_ohlcv_returns_the_same_object_and_uses_the_wall_clock(self):
        clock = Clock(now_ms() + 24 * 3600 * 1000)          # 池的注入时钟拨快 24 小时
        ledger = EngineLedger(os.path.join(EV, 'klines', 'engine_dry.sqlite'), 'dry', clock)
        try:
            sim = S2Sim(('KC', 'KD'))
            pool = ExchangePool('dry', 1, ledger, lambda: 1000.0, clock, sim.client_factory)
            pool.dry_book = None
            pool.start()
            client = pool.client_for_thread()
            sentinel = [[now_ms(), '1', '1', '1', '1', '1']]
            original = client.raw.fetch_ohlcv
            client.raw.fetch_ohlcv = lambda *a, **k: sentinel
            try:
                self.assertIs(client.fetch_ohlcv('KC/USDT', '30m', limit=5), sentinel)
            finally:
                client.raw.fetch_ohlcv = original
            self.assertEqual(sentinel, [[sentinel[0][0], '1', '1', '1', '1', '1']])        # 内容没被改
            self.assertTrue(pool.kline_state('KC/USDT')['30m']['fresh'])
            # 假交易所：KC 不滞后，KD 滞后 1.5 个周期
            sim.kline_lag_ms['KDUSDT'] = int(1.5 * 30 * 60000)
            rows_c = client.fetch_ohlcv('KC/USDT', '30m', limit=5)
            rows_d = client.fetch_ohlcv('KD/USDT:USDT', '30m', limit=5)
            self.assertEqual((len(rows_c), len(rows_d)), (5, 5))
            c, d = pool.kline_state('KC/USDT')['30m'], pool.kline_state('KD/USDT')['30m']
            self.assertTrue(c['fresh'], c)                     # 注入时钟快 24 小时，登记用的仍是墙上时间
            self.assertLess(c['lag_min'], 30)
            self.assertFalse(d['fresh'], d)
            self.assertGreaterEqual(d['lag_min'], 45)
            self.assertLess(abs(c['checked_ms'] - now_ms()), 60000)
            pool.clear_kline_state()
            self.assertEqual(pool.kline_state('KC/USDT'), {})
        finally:
            ledger.close()


# ====================================================================================================== S2-T-05
class S2P05PositionFallback(unittest.TestCase):
    maxDiff = None
    BASES = ('PA', 'PB')

    @classmethod
    def setUpClass(cls):
        cls.dir = os.path.join(EV, 'positions')
        os.makedirs(cls.dir, exist_ok=True)
        cls.clock = Clock()
        cls.db = os.path.join(cls.dir, 'engine.sqlite')
        cls.ledger = EngineLedger(cls.db, 'live', cls.clock)
        cls.sim = S2Sim(cls.BASES)
        cls.sim.set_position('PAUSDT', 'LONG', 0.5, 100.0)
        cls.sim.set_position('PBUSDT', 'SHORT', 0.2, 100.0)
        cls.pool = ExchangePool('live', 3, cls.ledger, lambda: 0.0, cls.clock, cls.sim.client_factory)
        cls.pool.start()
        cls.worker = cls.pool.client_for_thread()
        with ThreadPoolExecutor(max_workers=1) as other:
            cls.command = other.submit(cls.pool.client_for_thread).result()
        cls.sleeps = []
        cls.worker._sleep = cls.command._sleep = cls.sleeps.append

    @classmethod
    def tearDownClass(cls):
        try:
            write_evidence('positions_gate_events.json', ro_rows(cls.db, 'SELECT * FROM gate_event ORDER BY id'))
        finally:
            cls.ledger.close()

    def sent(self):
        return self.sim.count('GET', '/positionRisk')

    def events_since(self, first_id):
        return ro_rows(self.db, 'SELECT reason, symbol, cycle_id, detail FROM gate_event WHERE id >= ? ORDER BY id',
                       (first_id,))

    def next_id(self):
        return (ro_rows(self.db, 'SELECT MAX(id) AS n FROM gate_event')[0]['n'] or 0) + 1

    def arm(self, kind):
        sim = self.sim
        if kind == '503':
            sim.inject_http('/positionRisk', status=503, times=None)
        elif kind == '-1001':
            sim.inject_http('/positionRisk', status=400, times=None, code=-1001,
                            msg='Internal error; unable to process your request. Please try again.')
        elif kind == 'unregistered':
            sim.inject_http('/positionRisk', status=400, times=None, code=-9999, msg='SIM: not a registered code')
        elif kind == '-2015':
            sim.inject_http('/positionRisk', status=400, times=None, code=-2015,
                            msg='Invalid API-key, IP, or permissions for action.')
        elif kind == '429':
            sim.inject_http('/positionRisk', status=429, times=1)

    CASES = (('503', ccxt.ExchangeNotAvailable, 3, DELAYS), ('-1001', ccxt.OperationFailed, 1, []),
             ('unregistered', ccxt.ExchangeError, 1, []), ('-2015', ccxt.AuthenticationError, 1, []))

    def test_01_with_a_snapshot_every_non_rate_failure_is_answered_from_it(self):
        worker, pool = self.worker, self.pool
        worker.set_context('PA/USDT', 51, 'unknown')
        rows = worker.fetch_positions()
        wanted = [r for r in rows if r['symbol'] == 'PA/USDT:USDT']
        self.assertEqual(len(wanted), 1)
        for kind, exc_class, n_requests, waits in self.CASES:
            pool.set_cycle_positions(rows, self.clock())           # 新的一轮快照：每轮第一次用快照写一条事件
            first_id = self.next_id()
            self.arm(kind)
            try:
                before, slept = self.sent(), len(self.sleeps)
                answer = worker.fetch_positions(['PA/USDT'])
            finally:
                self.sim.clear_faults()
            self.assertEqual(answer, wanted, kind)
            self.assertEqual((self.sent() - before, self.sleeps[slept:]), (n_requests, waits), kind)
            self.assertEqual(self.events_since(first_id), [
                {'reason': 'positions_from_snapshot', 'symbol': 'PA/USDT', 'cycle_id': 51,
                 'detail': 'fetch_positions fallback:%s' % exc_class.__name__}], kind)
        # 同一轮里第二次失败：快照照样回答，不再写事件（每轮一条，D20 原样）
        first_id = self.next_id()
        self.arm('-2015')
        try:
            self.assertEqual(worker.fetch_positions(['PA/USDT']), wanted)
        finally:
            self.sim.clear_faults()
        self.assertEqual(self.events_since(first_id), [])
        # 限频路径（D20）原样：明细是限频的类名
        pool.set_cycle_positions(rows, self.clock())
        first_id = self.next_id()
        self.arm('429')
        try:
            self.assertEqual(worker.fetch_positions(['PA/USDT']), wanted)
        finally:
            self.sim.clear_faults()
        noted = [e for e in self.events_since(first_id) if e['reason'] == 'positions_from_snapshot']
        self.assertEqual([e['detail'] for e in noted], ['fetch_positions DDoSProtection'])
        self.clock.ms = pool.rate.until_ms + 1                      # 冷却期结束
        pool.clear_cycle_positions()

    def test_02_without_a_snapshot_the_original_error_is_raised(self):
        worker, command, pool = self.worker, self.command, self.pool
        pool.clear_cycle_positions()
        self.assertFalse(pool.rate.limited(self.clock()))
        worker.set_context('PB/USDT', 52, 'unknown')
        for kind, exc_class, n_requests, waits in self.CASES:
            first_id = self.next_id()
            self.arm(kind)
            try:
                before, slept = self.sent(), len(self.sleeps)
                with self.assertRaises(exc_class) as caught:
                    worker.fetch_positions(['PB/USDT'])
            finally:
                self.sim.clear_faults()
            self.assertIs(type(caught.exception), exc_class, kind)           # 原类型原样抛出
            self.assertEqual((self.sent() - before, self.sleeps[slept:]), (n_requests, waits), kind)
            self.assertEqual(self.events_since(first_id), [
                {'reason': 'positions_read_failed', 'symbol': 'PB/USDT', 'cycle_id': 52,
                 'detail': '%s no_snapshot' % exc_class.__name__}], kind)
        # 轮前检查（没有币种上下文）：照样抛出，不写事件
        worker.set_context(None, 53, 'unknown')
        first_id = self.next_id()
        self.arm('503')
        try:
            with self.assertRaises(ccxt.ExchangeNotAvailable):
                worker.fetch_positions()
        finally:
            self.sim.clear_faults()
        self.assertEqual(self.events_since(first_id), [])
        # 指令客户端：有快照也不用，照旧抛出，不写事件
        rows = worker.fetch_positions()
        pool.set_cycle_positions(rows, self.clock())
        command.set_context('PB/USDT', None, 'web_command', non_blocking=True)
        first_id = self.next_id()
        for kind in ('503', '-2015'):
            self.arm(kind)
            try:
                with self.assertRaises(ccxt.BaseError):
                    command.fetch_positions(['PB/USDT'])
            finally:
                self.sim.clear_faults()
        self.assertEqual(self.events_since(first_id), [])
        # 没有快照时的限频：照原样抛出限频异常（D20），不写 positions_read_failed
        pool.clear_cycle_positions()
        worker.set_context('PB/USDT', 54, 'unknown')
        first_id = self.next_id()
        self.arm('429')
        try:
            with self.assertRaises(ccxt.DDoSProtection):
                worker.fetch_positions(['PB/USDT'])
        finally:
            self.sim.clear_faults()
        self.assertEqual([e['reason'] for e in self.events_since(first_id)], ['rate_limit_hit'])
        self.clock.ms = pool.rate.until_ms + 1
        self.assertEqual(self.sim.writes, [])

    def test_03_dry_position_reads_never_use_the_fallback(self):
        clock = Clock()
        ledger = EngineLedger(os.path.join(self.dir, 'engine_dry.sqlite'), 'dry', clock)
        try:
            sim = S2Sim(('PC',))
            pool = ExchangePool('dry', 1, ledger, lambda: 1000.0, clock, sim.client_factory)
            pool.dry_book = DR.DryBook(os.path.join(self.dir, 'dry_book.json'), lambda: 1000.0, pool.price,
                                       pool._amount_precision, pool._market_min_cost)
            pool.start()
            client = pool.client_for_thread()
            client.set_context('PC/USDT', 1, 'unknown')
            sim.inject_http('/positionRisk', status=503, times=None)
            try:
                self.assertEqual(client.fetch_positions(['PC/USDT']), [])          # 演练账簿回答，从不抛
            finally:
                sim.clear_faults()
            self.assertEqual(sim.count('GET', '/positionRisk'), 0)
            self.assertEqual(ro_rows(ledger.db_path, 'SELECT COUNT(*) AS n FROM gate_event')[0]['n'], 0)
        finally:
            ledger.close()


# ====================================================================================================== S2-T-06
class S2P06Classify(unittest.TestCase):
    def test_01_each_step_of_the_classification(self):
        cases = [
            # 第 1 步：错误码优先
            (ccxt.ExchangeError('binance {"code":-1007,"msg":"Timeout waiting for response from backend server."}'),
             ('unknown', -1007)),
            (ccxt.InvalidOrder('binance {"code":-1000,"msg":"An unknown error occured"}'), ('unknown', -1000)),
            (ccxt.InsufficientFunds('binance {"code":-2019,"msg":"Margin is insufficient."}'), ('rejected', -2019)),
            (ccxt.InvalidOrder('binance {"code":-4164,"msg":"Order\'s notional must be no smaller than 5"}'),
             ('rejected', -4164)),
            (ccxt.NetworkError('binance {"code" : -2015, "msg":"x"}'), ('rejected', -2015)),
            # 第 2 步：限频（没有码）
            (ccxt.RateLimitExceeded('binance 429 Too Many Requests'), ('rejected', None)),
            (ccxt.DDoSProtection('binance 418'), ('rejected', None)),
            # 第 3 步：其余网络错误
            (ccxt.RequestTimeout('binance POST https://fapi.binance.com/fapi/v1/order timed out'), ('unknown', None)),
            (ccxt.ExchangeNotAvailable('binance 503'), ('unknown', None)),
            (ccxt.NetworkError('connection reset'), ('unknown', None)),
            # 第 4 步：确定被拒的类别（含子类）
            (ccxt.InvalidOrder('amount must be greater than minimum amount precision'), ('rejected', None)),
            (ccxt.InsufficientFunds('no code'), ('rejected', None)),
            (ccxt.BadRequest('bad'), ('rejected', None)),
            (ccxt.AuthenticationError('bad key'), ('rejected', None)),
            (ccxt.BadSymbol('no market'), ('rejected', None)),
            (ccxt.OrderNotFound('gone'), ('rejected', None)),
            (ccxt.PermissionDenied('denied'), ('rejected', None)),
            # 码不在两张表里：按类别走
            (ccxt.InvalidOrder('binance {"code":-9999,"msg":"x"}'), ('rejected', -9999)),
            (ccxt.ExchangeError('binance {"code":-9999,"msg":"x"}'), ('unknown', -9999)),
            # 第 5 步：其余
            (ccxt.BadResponse('binance unexpected answer'), ('unknown', None)),
            (ccxt.OperationFailed('binance failed'), ('unknown', None)),
            (ccxt.ExchangeError('binance no code at all'), ('unknown', None)),
            (ValueError('not ccxt'), ('unknown', None)),
        ]
        for exc, expected in cases:
            self.assertEqual(classify_open_error(exc), expected, '%s: %s' % (type(exc).__name__, exc))
        self.assertTrue(set(multi_cfg.UNKNOWN_OUTCOME_CODES).isdisjoint(multi_cfg.REJECTED_CODES))


# ====================================================================================================== S2-T-07..10
class S2P07OpenVerify(unittest.TestCase):
    """真实模式的池（假交易所、假密钥）装上记录用的钩子；各用例是同一场景里的步骤。"""
    maxDiff = None
    BASES = ('VA', 'VB')

    @classmethod
    def setUpClass(cls):
        cls.dir = os.path.join(EV, 'open_verify')
        os.makedirs(cls.dir, exist_ok=True)
        cls.clock = Clock()
        cls.db = os.path.join(cls.dir, 'engine.sqlite')
        cls.ledger = EngineLedger(cls.db, 'live', cls.clock)
        cls.sim = S2Sim(cls.BASES)
        cls.pool = ExchangePool('live', 2, cls.ledger, lambda: 0.0, cls.clock, cls.sim.client_factory)
        cls.pool.start()
        cls.rec = Recorder().install(cls.pool)
        cls.client = cls.pool.client_for_thread()
        cls.sleeps = []
        cls.client._sleep = cls.sleeps.append
        cls.seq = [0]

    @classmethod
    def tearDownClass(cls):
        try:
            write_evidence('open_verify.json', {
                'order_events': ro_rows(cls.db, 'SELECT * FROM order_event ORDER BY id'),
                'gate_events': ro_rows(cls.db, 'SELECT * FROM gate_event ORDER BY id'),
                'holds': cls.rec.holds, 'margins': cls.rec.margins, 'sim': cls.sim.summary()})
        finally:
            cls.ledger.close()

    def cid(self):
        self.seq[0] += 1
        return 'DMR12_SHORT_s2_%d' % self.seq[0]

    def last_event(self):
        return ro_rows(self.db, 'SELECT * FROM order_event ORDER BY id DESC LIMIT 1')[0]

    def gate_since(self, first_id):
        return ro_rows(self.db, 'SELECT reason, symbol, cycle_id, detail FROM gate_event WHERE id >= ? ORDER BY id',
                       (first_id,))

    def next_gate_id(self):
        return (ro_rows(self.db, 'SELECT MAX(id) AS n FROM gate_event')[0]['n'] or 0) + 1

    def order_gets(self):
        return self.sim.count('GET', '/fapi/v1/order')

    @contextlib.contextmanager
    def capture_raw_exception(self):
        """记下 ccxt 抛给池的那个异常对象（核对原策略拿到的是同一个对象）。"""
        box = {}
        original = self.client.raw.create_market_order

        def wrapped(*args, **kwargs):
            try:
                return original(*args, **kwargs)
            except Exception as exc:
                box['exc'] = exc
                raise
        self.client.raw.create_market_order = wrapped
        try:
            yield box
        finally:
            del self.client.raw.create_market_order

    def open(self, base='VA', amount=0.5, cid=None, cycle=101):
        self.clock.ms += 1000
        self.client.set_context(base + '/USDT', cycle, 'signal')
        params = {'positionSide': 'LONG'}
        if cid is not None:
            params['clientOrderId'] = cid
        return self.client.create_market_order(base + '/USDT', 'buy', amount, None, params)

    # ------------------------------------------------------------------ S2-T-07
    def test_01_unknown_outcome_that_was_executed_is_verified_filled_and_held(self):
        cid = self.cid()
        self.sim.plan('/fapi/v1/order', executed_then_error(-1007, 'Timeout waiting for response from backend '
                                                                   'server. Send status unknown.'), method='POST')
        first, gets, holds = self.next_gate_id(), self.order_gets(), len(self.rec.holds)
        writes = len(self.sim.writes)
        with self.capture_raw_exception() as box, self.assertRaises(ccxt.BaseError) as caught:
            self.open(cid=cid)
        sent = self.clock()
        self.assertIs(caught.exception, box['exc'])                      # 原异常对象原样抛回原策略
        self.assertRegex(str(caught.exception), r'"code"\s*:\s*-1007')
        cls_name = type(caught.exception).__name__
        self.assertEqual(len(self.sim.writes) - writes, 1)                # 写请求只发了一次
        self.assertEqual(self.order_gets() - gets, 1)                     # 只读查了一次
        row = self.last_event()
        self.assertEqual((row['category'], row['result'], row['client_order_id'], row['sent_ms'], row['verify_result']),
                         ('open', 'failed', cid, sent, 'filled'))
        detail = 'cid=%s exc=%s code=-1007 verify=filled filled=0.5 status=FILLED' % (cid, cls_name)
        self.assertEqual(row['verify_detail'], detail)
        self.assertEqual(self.gate_since(first), [{'reason': 'open_outcome_unknown', 'symbol': 'VA/USDT',
                                                   'cycle_id': 101, 'detail': detail}])
        self.assertEqual(self.rec.holds[holds:], [{'symbol': 'VA/USDT', 'reason': 'open_outcome_unknown',
                                                   'detail': detail, 'cid': cid, 'sent_ms': sent, 'filled': True}])
        self.assertEqual(self.sleeps, [])

    def test_02_unknown_outcome_not_found_is_held(self):
        cid = self.cid()
        self.sim.inject_http('/fapi/v1/order', status=400, times=1, method='POST', code=-1007,
                             msg='Timeout waiting for response from backend server.')
        first, holds = self.next_gate_id(), len(self.rec.holds)
        with self.assertRaises(ccxt.BaseError) as caught:
            self.open(cid=cid)
        cls_name = type(caught.exception).__name__
        row = self.last_event()
        detail = 'cid=%s exc=%s code=-1007 verify=not_found filled=- status=-' % (cid, cls_name)
        self.assertEqual((row['verify_result'], row['verify_detail']), ('not_found', detail))
        self.assertEqual([e['detail'] for e in self.gate_since(first)], [detail])
        self.assertEqual([(h['reason'], h['cid'], h['filled']) for h in self.rec.holds[holds:]],
                         [('open_outcome_unknown', cid, False)])

    def test_03_unknown_outcome_read_failed_is_held(self):
        cid = self.cid()
        self.sim.inject_http('/fapi/v1/order', status=400, times=1, method='POST', code=-1001,
                             msg='Internal error; unable to process your request.')
        self.sim.inject_http('/fapi/v1/order', status=503, times=1, method='GET')
        first, holds = self.next_gate_id(), len(self.rec.holds)
        with self.assertRaises(ccxt.BaseError) as caught:
            self.open(cid=cid)
        self.sim.clear_faults()
        row = self.last_event()
        detail = 'cid=%s exc=%s code=-1001 verify=read_failed filled=- status=-' % (cid, type(caught.exception).__name__)
        self.assertEqual(row['verify_result'], 'read_failed')
        self.assertEqual(row['verify_detail'], detail + ' read_error=ExchangeNotAvailable')
        self.assertEqual([e['detail'] for e in self.gate_since(first)], [detail])
        self.assertEqual([(h['reason'], h['filled']) for h in self.rec.holds[holds:]],
                         [('open_outcome_unknown', False)])

    def test_04_canceled_with_zero_fill_is_not_held(self):
        cid = self.cid()
        self.sim.plan('/fapi/v1/order', recorded_then_error(-1006, 'An unexpected response was received.'),
                      method='POST')
        first, holds = self.next_gate_id(), len(self.rec.holds)
        with self.assertRaises(ccxt.BaseError) as caught:
            self.open(cid=cid)
        row = self.last_event()
        detail = 'cid=%s exc=%s code=-1006 verify=not_filled filled=0 status=CANCELED' % (
            cid, type(caught.exception).__name__)
        self.assertEqual((row['verify_result'], row['verify_detail']), ('not_filled', detail))
        self.assertEqual([e['detail'] for e in self.gate_since(first)], [detail])
        self.assertEqual(self.rec.holds[holds:], [])                      # not_filled：不进暂停表

    def test_05_no_client_order_id_without_hook_rescue_guard_and_dry_send_no_query(self):
        # 没有 clientOrderId：不查单，结论 no_client_order_id，仍进暂停表
        self.sim.inject_http('/fapi/v1/order', status=400, times=1, method='POST', code=-1007, msg='Timeout')
        gets, first, holds = self.order_gets(), self.next_gate_id(), len(self.rec.holds)
        with self.assertRaises(ccxt.BaseError):
            self.open(cid=None)
        self.assertEqual(self.order_gets(), gets)
        self.assertEqual(self.last_event()['verify_result'], 'no_client_order_id')
        self.assertEqual([e['reason'] for e in self.gate_since(first)], ['open_outcome_unknown'])
        self.assertEqual([(h['reason'], h['cid'], h['filled']) for h in self.rec.holds[holds:]],
                         [('open_outcome_unknown', None, False)])
        # 没装钩子的池（应急通道、没装外包层）：不查、不写
        bare = ExchangePool('live', 1, self.ledger, lambda: 0.0, self.clock, self.sim.client_factory)
        bare.start()
        self.assertIsNone(bare.hooks.hold_sink)
        with ThreadPoolExecutor(max_workers=1) as other:
            def attempt():
                c = bare.client_for_thread()
                c.set_context('VB/USDT', 102, 'signal')
                self.sim.inject_http('/fapi/v1/order', status=400, times=1, method='POST', code=-1007, msg='Timeout')
                try:
                    c.create_market_order('VB/USDT', 'buy', 0.5, None, {'positionSide': 'LONG',
                                                                        'clientOrderId': 'DMR12_SHORT_bare'})
                except ccxt.BaseError as exc:
                    return exc
            exc = other.submit(attempt).result()
        self.assertIsNotNone(exc)
        self.assertEqual(self.order_gets(), gets)
        self.assertEqual(self.gate_since(first + 1), [])
        self.assertIsNone(self.last_event()['verify_result'])
        # 挡板异常 RescueGuardError：不查、不写，原样抛出
        class RescueGuardError(RuntimeError):
            pass
        guard_exc = RescueGuardError('应急平仓通道只许减仓')

        def refuse(*args, **kwargs):
            raise guard_exc
        self.client.raw.create_market_order = refuse
        try:
            with self.assertRaises(RescueGuardError) as caught:
                self.open(cid=self.cid())
        finally:
            del self.client.raw.create_market_order
        self.assertIs(caught.exception, guard_exc)
        self.assertEqual(self.order_gets(), gets)
        self.assertEqual(self.gate_since(first + 1), [])
        self.assertEqual(len(self.rec.holds), holds + 1)
        # 演练：不触发（不发查询、不写事件），即使装了钩子
        clock = Clock()
        dry_ledger = EngineLedger(os.path.join(self.dir, 'engine_dry.sqlite'), 'dry', clock)
        try:
            sim = S2Sim(('VD',))
            pool = ExchangePool('dry', 1, dry_ledger, lambda: 1000.0, clock, sim.client_factory)
            pool.dry_book = DR.DryBook(os.path.join(self.dir, 'dry_book.json'), lambda: 1000.0, pool.price,
                                       pool._amount_precision, pool._market_min_cost)
            rec = Recorder().install(pool)
            with ThreadPoolExecutor(max_workers=1) as other:
                def dry_attempt():
                    pool.start()
                    c = pool.client_for_thread()
                    c.set_context('VD/USDT', 1, 'signal')

                    def unknown(*args, **kwargs):
                        raise ccxt.ExchangeError('binance {"code":-1007,"msg":"Timeout"}')
                    pool.dry_book.create_market_order = unknown
                    try:
                        c.create_market_order('VD/USDT', 'buy', 0.5, None, {'positionSide': 'LONG',
                                                                            'clientOrderId': 'DMR12_SHORT_dry'})
                    except ccxt.ExchangeError:
                        return True
                    return False
                self.assertTrue(other.submit(dry_attempt).result())
            self.assertEqual(sim.count('GET', '/fapi/v1/order'), 0)
            self.assertEqual((rec.holds, rec.margins), ([], []))
            self.assertEqual(ro_rows(dry_ledger.db_path, 'SELECT COUNT(*) AS n FROM gate_event')[0]['n'], 0)
            self.assertIsNone(ro_rows(dry_ledger.db_path, 'SELECT verify_result FROM order_event')[0]['verify_result'])
        finally:
            dry_ledger.close()

    # ------------------------------------------------------------------ S2-T-08
    def test_06_margin_insufficient_halts_and_notifies_without_hold(self):
        cid = self.cid()
        self.sim.inject_http('/fapi/v1/order', status=400, times=1, method='POST', code=-2019,
                             msg='Margin is insufficient.')
        first, gets, holds, margins = self.next_gate_id(), self.order_gets(), len(self.rec.holds), len(self.rec.margins)
        with self.assertRaises(ccxt.InsufficientFunds):
            self.open(cid=cid, cycle=103)
        self.assertEqual(self.gate_since(first), [{'reason': 'margin_halt', 'symbol': 'VA/USDT', 'cycle_id': 103,
                                                   'detail': 'symbol=VA/USDT cid=%s code=-2019' % cid}])
        self.assertEqual(self.rec.margins[margins:], [('VA/USDT', cid)])
        self.assertEqual(self.rec.holds[holds:], [])
        self.assertEqual(self.order_gets(), gets)
        self.assertIsNone(self.last_event()['verify_result'])
        # 其余拒单：什么都不做
        first = self.next_gate_id()
        self.sim.inject_http('/fapi/v1/order', status=400, times=1, method='POST', code=-4164,
                             msg="Order's notional must be no smaller than 5")
        with self.assertRaises(ccxt.BaseError):
            self.open(cid=self.cid())
        self.assertEqual(self.gate_since(first), [])
        self.assertEqual((len(self.rec.holds), len(self.rec.margins)), (holds, margins + 1))

    # ------------------------------------------------------------------ S2-T-09
    def write_checked(self, cid, amount=0.5):
        """开一笔仓；核对写路径里没有 sleep、原策略拿到的 result 是同一个对象且内容没变。"""
        box = {}
        original = self.client.raw.create_market_order

        def wrapped(*args, **kwargs):
            result = original(*args, **kwargs)
            box['result'], box['copy'] = result, copy.deepcopy(result)
            return result
        self.client.raw.create_market_order = wrapped
        slept = []
        try:
            with mock.patch('time.sleep', side_effect=lambda s: slept.append(s)):
                returned = self.open(cid=cid, amount=amount, cycle=104)
        finally:
            del self.client.raw.create_market_order
        self.assertIs(returned, box['result'])
        self.assertEqual(returned, box['copy'])
        self.assertEqual((slept, self.sleeps), ([], []))
        return returned

    def test_07_fill_check_consistent_confirmed_mismatch_and_pending(self):
        holds = len(self.rec.holds)
        # (a) 成交 = 截断后数量：不复查
        gets, first = self.order_gets(), self.next_gate_id()
        self.write_checked(self.cid())
        self.assertEqual(self.order_gets(), gets)
        self.assertEqual((self.last_event()['verify_result'], self.last_event()['exchange_status']), (None, 'FILLED'))
        # (b) 回报状态 NEW → 复查 FILLED 且一致 → filled_confirmed
        self.sim.plan('/fapi/v1/order', answered_as_new('FILLED'), method='POST')
        result = self.write_checked(self.cid())
        self.assertEqual(result['status'], 'open')
        self.assertEqual(self.order_gets(), gets + 1)
        row = self.last_event()
        self.assertEqual((row['verify_result'], row['verify_detail'], row['exchange_status']),
                         ('filled_confirmed', None, 'NEW'))
        self.assertEqual(self.gate_since(first), [])
        # (c) 复查终态但数量不符 → fill_mismatch 事件 + 暂停表
        cid = self.cid()
        self.sim.plan('/fapi/v1/order', answered_as_new('FILLED', '0.25'), method='POST')
        self.write_checked(cid)
        sent = self.clock()
        detail = 'cid=%s req=0.5 trunc=0.5 filled=0.25 status=FILLED step=0.001' % cid
        row = self.last_event()
        self.assertEqual((row['verify_result'], row['verify_detail']), ('fill_mismatch', detail))
        self.assertEqual(self.gate_since(first), [{'reason': 'fill_mismatch', 'symbol': 'VA/USDT', 'cycle_id': 104,
                                                   'detail': detail}])
        self.assertEqual(self.rec.holds[holds:], [{'symbol': 'VA/USDT', 'reason': 'fill_mismatch', 'detail': detail,
                                                   'cid': cid, 'sent_ms': sent, 'filled': True}])
        # (c2) 复查 CANCELED（零成交）也是终态不符
        first = self.next_gate_id()
        self.sim.plan('/fapi/v1/order', answered_as_new('CANCELED', '0'), method='POST')
        self.write_checked(self.cid())
        self.assertEqual(self.last_event()['verify_result'], 'fill_mismatch')
        self.assertEqual([e['reason'] for e in self.gate_since(first)], ['fill_mismatch'])
        holds = len(self.rec.holds)
        # (d) 复查仍是 NEW / PARTIALLY_FILLED、或复查失败 → pending，不写事件、不进暂停表
        first = self.next_gate_id()
        for stored, executed, expect in (('NEW', '0', 'status=NEW executed=0'),
                                         ('PARTIALLY_FILLED', '0.2', 'status=PARTIALLY_FILLED executed=0.2')):
            self.sim.plan('/fapi/v1/order', answered_as_new(stored, executed), method='POST')
            self.write_checked(self.cid())
            row = self.last_event()
            self.assertEqual((row['verify_result'], row['verify_detail']), ('pending', expect))
        self.sim.plan('/fapi/v1/order', answered_as_new('FILLED'), method='POST')
        self.sim.inject_http('/fapi/v1/order', status=503, times=1, method='GET')
        self.write_checked(self.cid())
        self.sim.clear_faults()
        row = self.last_event()
        self.assertEqual((row['verify_result'], row['verify_detail']),
                         ('pending', 'status=read_failed:ExchangeNotAvailable executed=-'))
        self.assertEqual(self.gate_since(first), [])
        self.assertEqual(self.rec.holds[holds:], [])
        # 平仓单不复核
        gets = self.order_gets()
        self.client.set_context('VA/USDT', 105, 'signal')
        self.client.create_market_order('VA/USDT', 'sell', 0.5, None, {'positionSide': 'LONG'})
        self.assertEqual((self.order_gets(), self.last_event()['verify_result']), (gets, None))

    # ------------------------------------------------------------------ S2-T-10
    def test_08_sent_ms_exchange_status_and_position_mode_mismatch(self):
        self.clock.ms += 5000
        t_open = self.clock.ms + 1000
        self.open(base='VB', amount=0.3, cid=self.cid(), cycle=106)
        row = self.last_event()
        self.assertEqual((row['sent_ms'], row['ts_ms'], row['exchange_status']), (t_open, t_open, 'FILLED'))
        self.client.set_context('VB/USDT', 106, 'stop')
        self.clock.ms += 10
        stop = self.client.create_order(symbol='VB/USDT', type='STOP_MARKET', side='sell', amount=0.3,
                                        params={'stopPrice': 95.0, 'type': 'STOP_MARKET', 'positionSide': 'LONG'})
        row = self.last_event()
        self.assertEqual((row['category'], row['sent_ms']), ('stop_place', self.clock.ms))
        self.clock.ms += 10
        self.client.cancel_order(id=stop['id'], symbol='VB/USDT', params={'trigger': True})
        self.assertEqual((self.last_event()['category'], self.last_event()['sent_ms']), ('stop_cancel', self.clock.ms))
        # -4061：另写 position_mode_mismatch（开仓、平仓都写）
        first, holds = self.next_gate_id(), len(self.rec.holds)
        cid = self.cid()
        self.sim.inject_http('/fapi/v1/order', status=400, times=1, method='POST', code=-4061,
                             msg="Order's position side does not match user's setting.")
        with self.assertRaises(ccxt.BaseError):
            self.open(base='VB', cid=cid, cycle=107)
        self.client.set_context('VB/USDT', 107, 'signal')
        self.sim.inject_http('/fapi/v1/order', status=400, times=1, method='POST', code=-4061,
                             msg="Order's position side does not match user's setting.")
        with self.assertRaises(ccxt.BaseError):
            self.client.create_market_order('VB/USDT', 'sell', 0.3, None, {'positionSide': 'LONG'})
        self.assertEqual(self.gate_since(first), [
            {'reason': 'position_mode_mismatch', 'symbol': 'VB/USDT', 'cycle_id': 107,
             'detail': 'category=open cid=%s' % cid},
            {'reason': 'position_mode_mismatch', 'symbol': 'VB/USDT', 'cycle_id': 107,
             'detail': 'category=close cid=-'}])
        self.assertEqual(self.rec.holds[holds:], [])                       # -4061 是拒单：不进暂停表
        # 演练：演练账簿的 -4061（没给 positionSide）不写这个事件
        clock = Clock()
        dry_ledger = EngineLedger(os.path.join(self.dir, 'engine_dry_4061.sqlite'), 'dry', clock)
        try:
            sim = S2Sim(('VE',))
            pool = ExchangePool('dry', 1, dry_ledger, lambda: 1000.0, clock, sim.client_factory)
            pool.dry_book = DR.DryBook(os.path.join(self.dir, 'dry_book_4061.json'), lambda: 1000.0, pool.price,
                                       pool._amount_precision, pool._market_min_cost)
            with ThreadPoolExecutor(max_workers=1) as other:
                def dry_attempt():
                    pool.start()
                    c = pool.client_for_thread()
                    c.set_context('VE/USDT', 1, 'signal')
                    try:
                        c.create_market_order('VE/USDT', 'buy', 0.5, None, {})
                    except ccxt.InvalidOrder as exc:
                        return str(exc)
                self.assertIn('-4061', other.submit(dry_attempt).result())
            ev = ro_rows(dry_ledger.db_path, 'SELECT * FROM order_event')[0]
            self.assertEqual((ev['result'], ev['sent_ms']), ('dry', clock.ms))
            self.assertEqual(ro_rows(dry_ledger.db_path, 'SELECT COUNT(*) AS n FROM gate_event')[0]['n'], 0)
        finally:
            dry_ledger.close()


# ====================================================================================================== S2-T-11
class S2P11DryBook(unittest.TestCase):
    maxDiff = None

    def book(self, name, min_amount=None):
        d = os.path.join(EV, 'drybook')
        os.makedirs(d, exist_ok=True)
        steps = {'DA/USDT:USDT': Decimal('0.1')}

        def precision(sym, amount):
            step = steps.get(sym, Decimal('0.001'))
            return float((Decimal(str(float(amount))) / step).to_integral_value(rounding=ROUND_DOWN) * step)
        return DR.DryBook(os.path.join(d, name + '.json'), lambda: 1000.0, lambda sym: 10.0, precision,
                          lambda sym: 5.0, market_min_amount=min_amount)

    def test_01_open_below_min_qty_is_rejected_close_is_not_checked(self):
        mins = {'DA/USDT:USDT': 1.0}
        book = self.book('minqty', lambda sym: mins.get(sym))
        with self.assertRaises(ccxt.InvalidOrder) as caught:
            book.create_market_order('DA/USDT', 'buy', 0.95, None, {'positionSide': 'LONG'})   # 截断后 0.9 < 1
        text = str(caught.exception)
        self.assertIn('"code":-1013', text)
        self.assertIn('minQty', text)
        self.assertIn('quantity 0.9 below minQty 1.0', text)
        self.assertEqual(book.fetch_positions(), [])
        book.create_market_order('DA/USDT', 'buy', 2.0, None, {'positionSide': 'LONG'})
        closed = book.create_market_order('DA/USDT', 'sell', 0.5, None, {'positionSide': 'LONG'})  # 平仓不判
        self.assertEqual(closed['amount'], 0.5)
        self.assertEqual([r['contracts'] for r in book.fetch_positions(['DA/USDT'])], [1.5])
        # 没有最小值（None）或没给函数：不查
        book.create_market_order('DB/USDT', 'buy', 0.6, None, {'positionSide': 'LONG'})
        self.book('no_function').create_market_order('DA/USDT', 'buy', 0.6, None, {'positionSide': 'LONG'})

    def test_02_open_algo_orders_shape_and_order_lookup(self):
        book = self.book('algo')
        stop = book.create_stop_order(symbol='DA/USDT', type='STOP_MARKET', side='sell', amount=1.0,
                                      params={'stopPrice': 9.5, 'type': 'STOP_MARKET', 'positionSide': 'LONG'})
        rows = book.open_algo_orders()
        self.assertEqual(rows, [{'algoId': stop['id'], 'clientAlgoId': None, 'algoType': 'CONDITIONAL',
                                 'orderType': 'STOP_MARKET', 'symbol': 'DAUSDT', 'side': 'SELL', 'positionSide': 'LONG',
                                 'quantity': '1.0', 'triggerPrice': '9.5', 'reduceOnly': False, 'closePosition': False,
                                 'algoStatus': 'NEW', 'createTime': stop['timestamp'], 'dry': True}])
        rows[0]['algoId'] = 'changed'
        self.assertEqual(book.open_algo_orders()[0]['algoId'], stop['id'])          # 副本
        book.cancel_order(stop['id'], 'DA/USDT')
        self.assertEqual(book.open_algo_orders(), [])
        order = book.create_market_order('DA/USDT:USDT', 'buy', 2.0, None, {'positionSide': 'LONG',
                                                                             'clientOrderId': 'DMR12_SHORT_da'})
        expected = {'orderId': order['id'], 'clientOrderId': 'DMR12_SHORT_da', 'status': 'FILLED', 'executedQty': '2.0',
                    'origQty': '2.0', 'avgPrice': '10.0', 'type': 'MARKET', 'origType': 'MARKET',
                    'updateTime': order['timestamp'], 'dry': True}
        self.assertEqual(book.order_by_client_id('DA/USDT', 'DMR12_SHORT_da'), expected)
        self.assertEqual(book.order_by_client_id('DA/USDT:USDT', 'DMR12_SHORT_da'), expected)
        self.assertEqual(book.order_by_id('DA/USDT', order['id']), expected)
        self.assertEqual(book.order_by_id('DA/USDT', int(order['id'])), expected)
        for call in (lambda: book.order_by_client_id('DA/USDT', 'missing'),
                     lambda: book.order_by_client_id('DB/USDT', 'DMR12_SHORT_da'),       # 别的币
                     lambda: book.order_by_id('DA/USDT', '1')):
            with self.assertRaises(ccxt.OrderNotFound) as caught:
                call()
            self.assertEqual(str(caught.exception), 'binance {"code":-2013,"msg":"Order does not exist."}')


# ====================================================================================================== S2-T-12
class S2P12Migration(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.dir = os.path.join(EV, 'migration')
        os.makedirs(cls.dir, exist_ok=True)

    def test_01_v1_ledger_is_upgraded_in_place_and_old_rows_are_kept(self):
        path = os.path.join(self.dir, 'v1.sqlite')
        before = make_v1_ledger(path)
        clock = Clock(5000)
        ledger = EngineLedger(path, 'dry', clock)
        try:
            self.assertTrue(ledger.ext_ready)
            self.assertIsNone(ledger.ext_error)
            self.assertEqual(ledger.errors, 0)
            self.assertEqual((ledger.get_state('ledger_ext'), ledger.get_state('schema_version')), ('2', '1'))
            self.assertIsNone(ledger.get_state('ledger_ext_error'))
            for table, columns in EL._EXT_COLUMNS:
                present = table_columns(path, table)
                old = [c for c in present if c not in dict(columns)]
                self.assertEqual(present, old + [name for name, _ in columns], table)    # 末尾追加、按顺序
                self.assertEqual(ledger._cols[table], present)
            self.assertEqual(table_columns(path, 'funding'), ['id', 'tran_id', 'symbol', 'amount', 'asset', 'ts_ms', 'mode'])
            self.assertEqual([r['name'] for r in ro_rows(path, "SELECT name FROM sqlite_master WHERE type='index' "
                                                               "AND tbl_name='funding' AND name LIKE 'ix_%'")],
                             ['ix_funding_symbol_ts'])
            for table in OLD_TABLES:                    # 旧行不变；新列读出来是 NULL
                after = ro_rows(path, 'SELECT * FROM "%s" ORDER BY rowid' % table)
                old_cols = list(before[table][0]) if before[table] else []
                if table == 'engine_state':
                    after = [r for r in after if r['key'] != 'ledger_ext']
                self.assertEqual([{c: r[c] for c in old_cols} for r in after], before[table], table)
                new_cols = [c for c in (after[0] if after else {}) if c not in old_cols]
                self.assertTrue(all(r[c] is None for r in after for c in new_cols), table)
            # 只给旧键的写入照常
            ledger.upsert_position({'symbol': 'NEW/USDT', 'side': 'long', 'program': 'short', 'amount': 1.0,
                                    'entry_price': 10.0, 'entry_ms': 4000, 'origin': 'strategy'})
            row = [p for p in ledger.list_positions() if p['symbol'] == 'NEW/USDT'][0]
            self.assertEqual((row['amount'], row['version'], row['leverage'], row['entry_reason']), (1.0, 1, None, None))
            self.assertGreater(ledger.add_trade({'symbol': 'NEW/USDT', 'side': 'long', 'program': 'short',
                                                 'amount': 1.0, 'entry_price': 10.0, 'exit_price': 11.0,
                                                 'pnl_is_estimate': 1}), 0)
            # 新列也能写
            ledger.upsert_position({'symbol': 'NEW/USDT', 'side': 'long', 'program': 'short', 'amount': 1.0,
                                    'entry_price': 10.0, 'entry_reason': 'signal', 'leverage': 20,
                                    'qty_consistent': True})
            row = [p for p in ledger.list_positions() if p['symbol'] == 'NEW/USDT'][0]
            self.assertEqual((row['entry_reason'], row['leverage'], row['qty_consistent']), ('signal', 20, 1))
            self.assertEqual(ledger.errors, 0)
        finally:
            ledger.close()
        # 再开一次：不再 ALTER、不报错；ledger_ext 重写
        CountingConnection.alters = []
        clock2 = Clock(6000)
        with connection_factory(CountingConnection):
            again = EngineLedger(path, 'dry', clock2)
        try:
            self.assertEqual(CountingConnection.alters, [])
            self.assertTrue(again.ext_ready)
            self.assertEqual(again.errors, 0)
            self.assertEqual(state_row(path, 'ledger_ext'), {'value': '2', 'updated_ms': 6000})
        finally:
            again.close()

    def test_02_text_columns_are_redacted_on_every_entry_point(self):
        path = os.path.join(self.dir, 'redact.sqlite')
        ledger = EngineLedger(path, 'live', Clock())
        try:
            sig = 'signature=0123456789abcdef'
            event_id = ledger.add_order_event({'symbol': 'R/USDT', 'category': 'open', 'error': 'E: x?' + sig,
                                               'verify_detail': 'apiKey=APIKEYRAW1'})
            ledger.set_order_fields([event_id], {'verify_detail': 'listenKey=LISTENRAW2 ' + sig,
                                                 'error': 'later secret=SECRETRAW3'})
            ledger.add_gate_event('x', detail='?' + sig)
            cycle_id = ledger.begin_cycle({'program': 'short', 'note': 'n apiKey=APIKEYRAW4'})
            ledger.add_symbol_cycle({'cycle_id': cycle_id, 'symbol': 'R/USDT', 'error': 'sc ' + sig})
            ledger.log_command('op-r', 'close_one', 'ok', detail={'warnings': ['w ' + sig]}, finished=True)
            ledger.log_command('op-s', 'close_one', 'ok', detail='plain ' + sig, finished=True)
            dump = json.dumps({t: ro_rows(path, 'SELECT * FROM "%s"' % t)
                               for t in ('order_event', 'gate_event', 'cycle', 'symbol_cycle', 'command_log')})
            for raw in ('0123456789abcdef', 'APIKEYRAW1', 'LISTENRAW2', 'SECRETRAW3', 'APIKEYRAW4'):
                self.assertNotIn(raw, dump, raw)
            ev = ro_rows(path, 'SELECT error, verify_detail FROM order_event')[0]
            self.assertEqual(ev, {'error': 'later secret=***', 'verify_detail': 'listenKey=*** signature=***'})
            self.assertEqual(ro_rows(path, 'SELECT detail FROM command_log WHERE op_id = ?', ('op-s',))[0]['detail'],
                             'plain signature=***')
            self.assertEqual(ledger.errors, 0)
        finally:
            ledger.close()

    def test_03_new_ledger_methods(self):
        path = os.path.join(self.dir, 'methods.sqlite')
        clock = Clock(10_000)
        ledger = EngineLedger(path, 'live', clock)
        try:
            self.assertEqual(EL.POSITION_ENTRY_KEYS, ('entry_order_id', 'entry_cycle_id', 'entry_reason', 'signal_ms',
                                                      'notional_usdt', 'settings_version'))
            self.assertEqual(EL.POSITION_EXCHANGE_KEYS, ('leverage', 'margin_mode', 'liquidation_price', 'exchange_qty',
                                                         'exchange_seen_ms', 'qty_consistent'))
            self.assertEqual(EL.LEDGER_EXT_VERSION, '2')
            position = {'symbol': 'M/USDT', 'side': 'long', 'program': 'short', 'amount': 2.0, 'entry_price': 5.0,
                        'entry_ms': 9000, 'timeframe_short': '30m', 'timeframe_long': '2h', 'entry_order_id': '77',
                        'entry_cycle_id': 3, 'entry_reason': 'signal', 'signal_ms': 8999, 'notional_usdt': 10.0,
                        'settings_version': 4, 'leverage': 20, 'margin_mode': 'cross', 'updated_ms': 9500}
            ledger.upsert_position(position)
            got = ledger.get_position('M/USDT', 'long', 'short')
            self.assertEqual({k: got[k] for k in position}, position)
            self.assertIsNone(ledger.get_position('M/USDT', 'short', 'short'))
            self.assertEqual(EL.trade_fields_from_position(got), {
                'entry_order_id': '77', 'entry_cycle_id': 3, 'entry_reason': 'signal', 'signal_ms': 8999,
                'notional_usdt': 10.0, 'settings_version': 4, 'timeframe_short': '30m', 'timeframe_long': '2h',
                'entry_leverage': 20, 'entry_margin_mode': 'cross'})
            self.assertEqual((EL.trade_fields_from_position(None), EL.trade_fields_from_position({})), ({}, {}))
            ledger.add_trade({'symbol': 'M/USDT', 'side': 'long', 'program': 'short', 'entry_ms': 9000, 'exit_ms': 9900})
            self.assertTrue(ledger.has_trade('M/USDT', 'long', 'short', 9000, None))
            self.assertFalse(ledger.has_trade('M/USDT', 'long', 'short', 9001, None))
            self.assertTrue(ledger.has_trade('M/USDT', 'long', 'short', None, 9900))
            self.assertFalse(ledger.has_trade('M/USDT', 'long', 'short', None, 9901))
            self.assertFalse(ledger.has_trade('M/USDT', 'long', 'long', 9000, None))
            ids = [ledger.add_order_event({'symbol': 'M/USDT', 'position_side': 'LONG', 'category': 'close',
                                           'result': 'ok', 'avg_price': p, 'ts_ms': t, 'exchange_order_id': o})
                   for p, t, o in ((5.1, 9100, 'c1'), (5.2, 9200, 'c2'), (None, 9300, 'c3'))]
            ledger.add_order_event({'symbol': 'M/USDT', 'position_side': 'LONG', 'category': 'close', 'result': 'failed',
                                    'avg_price': 9.9, 'ts_ms': 9400})
            self.assertEqual(ledger.last_close_event('M/USDT', 'LONG', 9000),
                             {'id': ids[1], 'ts_ms': 9200, 'exchange_order_id': 'c2', 'avg_price': 5.2})
            self.assertIsNone(ledger.last_close_event('M/USDT', 'LONG', 9201))
            self.assertIsNone(ledger.last_close_event('M/USDT', 'SHORT', 0))
            opens = [ledger.add_order_event({'symbol': 'M/USDT', 'category': 'open', 'error': e})
                     for e in ('first failure', None, 'second failure')]
            self.assertEqual(ledger.open_failure_text(opens), 'second failure')
            self.assertEqual(ledger.open_failure_text(opens[:2]), 'first failure')
            self.assertIsNone(ledger.open_failure_text([opens[1]]))
            self.assertIsNone(ledger.open_failure_text([]))
            self.assertIsNone(ledger.max_funding_ts())
            rows = [{'tran_id': 't1', 'symbol': 'M/USDT', 'amount': -0.01, 'asset': 'USDT', 'ts_ms': 100},
                    {'tran_id': 't2', 'symbol': 'M/USDT', 'amount': 0.02, 'asset': 'USDT', 'ts_ms': 200, 'mode': 'live'}]
            self.assertEqual(ledger.add_funding_rows(rows), 2)
            self.assertEqual(ledger.add_funding_rows(rows + [{'tran_id': 't3', 'symbol': 'M/USDT', 'amount': 0.0,
                                                               'asset': 'USDT', 'ts_ms': 150}]), 1)    # 按 tran_id 去重
            self.assertEqual(ledger.add_funding_rows([]), 0)
            self.assertEqual(ledger.max_funding_ts(), 200)
            self.assertEqual([r['mode'] for r in ro_rows(path, 'SELECT mode FROM funding ORDER BY id')], ['live'] * 3)
            # write_ext_marker（扩展可用）：重写 ledger_ext、删掉 ledger_ext_error
            ledger.set_state('ledger_ext_error', 'old error')
            clock.ms = 20_000
            ledger.write_ext_marker()
            self.assertEqual(state_row(path, 'ledger_ext'), {'value': '2', 'updated_ms': 20_000})
            self.assertIsNone(state_row(path, 'ledger_ext_error'))
            self.assertEqual(ledger.errors, 0)
        finally:
            ledger.close()


# ====================================================================================================== S2-T-13
class S2P13Settings(unittest.TestCase):
    maxDiff = None

    def reader(self, doc):
        bridge = os.path.join(EV, 'settings', 'bridge')
        B.write_json(os.path.join(bridge, 'control', 'settings.json'), doc)
        return ControlReader(bridge, None, settings_stale_s=60, watchlist_stale_s=60, clock_skew_s=5,
                             hard_max_symbols=35, hard_leverage_cap=10).read_settings()

    def test_01_without_new_keys_defaults(self):
        s = self.reader(B.settings_doc('running', 3))
        self.assertTrue(s.ok)
        self.assertEqual((s.notional_by_symbol, s.expected_leverage_max, s.expected_margin_mode,
                          s.expected_multi_assets, s.s2_keys), ((), None, None, None, False))
        self.assertEqual(s.notional_for('LTC/USDT:USDT'), 10.0)
        hash(s)                                                   # frozen、字段可哈希

    def test_02_four_valid_keys_are_parsed(self):
        s = self.reader(B.settings_doc('running', 4, trade_notional_by_symbol={'UNIUSDT': 12.5, 'LTCUSDT': 20},
                                       expected_leverage_max=10, expected_margin_mode='cross',
                                       expected_multi_assets=False))
        self.assertTrue(s.ok)
        self.assertEqual(s.notional_by_symbol, (('LTC/USDT', 20.0), ('UNI/USDT', 12.5)))
        self.assertIsInstance(s.notional_by_symbol[0][1], float)
        self.assertEqual((s.expected_leverage_max, s.expected_margin_mode, s.expected_multi_assets, s.s2_keys),
                         (10, 'cross', False, True))
        self.assertEqual((s.notional_for('LTC/USDT'), s.notional_for('LTC/USDT:USDT'), s.notional_for('UNI/USDT'),
                          s.notional_for('BTC/USDT')), (20.0, 20.0, 12.5, 10.0))
        hash(s)
        empty = self.reader(B.settings_doc('running', 5, trade_notional_by_symbol={}, expected_leverage_max=None,
                                           expected_margin_mode=None, expected_multi_assets=None))
        self.assertEqual((empty.ok, empty.notional_by_symbol, empty.s2_keys), (True, (), True))
        partial = self.reader(B.settings_doc('running', 6, expected_margin_mode='isolated'))
        self.assertEqual((partial.ok, partial.expected_margin_mode, partial.expected_multi_assets, partial.s2_keys),
                         (True, 'isolated', None, False))
        self.assertEqual(self.reader(B.settings_doc('running', 7, expected_leverage_max=125)).expected_leverage_max, 125)
        self.assertEqual(self.reader(B.settings_doc('running', 8, expected_leverage_max=1)).expected_leverage_max, 1)
        big = {('C%03dUSDT' % i): 6 for i in range(200)}
        self.assertEqual(len(self.reader(B.settings_doc('running', 9, trade_notional_by_symbol=big)).notional_by_symbol),
                         200)

    def test_03_any_bad_new_key_makes_the_whole_file_malformed(self):
        bad = [
            {'trade_notional_by_symbol': ['LTCUSDT', 20]},
            {'trade_notional_by_symbol': None},
            {'trade_notional_by_symbol': {('C%03dUSDT' % i): 6 for i in range(201)}},
            {'trade_notional_by_symbol': {'LTC-USDT': 20}},
            {'trade_notional_by_symbol': {'LTCBUSD': 20}},
            {'trade_notional_by_symbol': {'USDT': 20}},
            {'trade_notional_by_symbol': {'LTCUSDT': 0}},
            {'trade_notional_by_symbol': {'LTCUSDT': -1}},
            {'trade_notional_by_symbol': {'LTCUSDT': True}},
            {'trade_notional_by_symbol': {'LTCUSDT': '20'}},
            {'trade_notional_by_symbol': {'LTCUSDT': float('nan')}},
            {'expected_leverage_max': 0},
            {'expected_leverage_max': 126},
            {'expected_leverage_max': 10.5},
            {'expected_leverage_max': True},
            {'expected_leverage_max': '10'},
            {'expected_margin_mode': 'CROSS'},
            {'expected_margin_mode': 'crossed'},
            {'expected_margin_mode': 1},
            {'expected_margin_mode': ['cross']},
            {'expected_multi_assets': 'true'},
            {'expected_multi_assets': 1},
            {'expected_multi_assets': 0},
        ]
        for i, fields in enumerate(bad):
            doc = B.settings_doc('running', 10 + i, **fields)
            s = self.reader(doc)
            self.assertEqual((s.ok, s.problem, s.gate), (False, 'malformed', 'stopped'), fields)
            self.assertEqual(s.written_ms, doc['written_ms'], fields)
            self.assertTrue(s.fresh, fields)


# ====================================================================================================== S2-T-14
class S2P14Numpy(unittest.TestCase):
    def test_01_numpy_amount_through_real_ccxt(self):
        sim = S2Sim(('NA',))
        client = sim.make_client(True)
        raw_amount = np.float64(10.0) / np.float64(0.123)                 # 81.30081...
        expected = format(Decimal(str(float(raw_amount))).quantize(Decimal('0.001'), rounding=ROUND_DOWN).normalize(), 'f')
        self.assertEqual(expected, '81.3')
        request = client.create_order_request('NA/USDT:USDT', 'market', 'buy', raw_amount, None, {'positionSide': 'LONG'})
        self.assertEqual(request['quantity'], expected)
        self.assertEqual(request['quantity'], client.amount_to_precision('NA/USDT:USDT', float(raw_amount)))
        # 经池的写请求：交易所收到的数量字符串相同，账本里的申请数量是 float
        clock = Clock()
        ledger = EngineLedger(os.path.join(EV, 'numpy', 'engine.sqlite'), 'live', clock)
        try:
            pool = ExchangePool('live', 1, ledger, lambda: 0.0, clock, sim.client_factory)
            pool.start()
            pooled = pool.client_for_thread()
            pooled.set_context('NA/USDT', 1, 'signal')
            pooled.create_market_order('NA/USDT', 'buy', raw_amount, None, {'positionSide': 'LONG'})
            self.assertEqual(sim.writes[-1]['params']['quantity'], expected)
            req = ro_rows(ledger.db_path, 'SELECT req_amount, filled FROM order_event')[0]
            self.assertAlmostEqual(req['req_amount'], float(raw_amount), places=9)
            self.assertEqual(req['filled'], 81.3)
        finally:
            ledger.close()


# ====================================================================================================== S2-T-15
class S2P15DryBookSelfcheck(unittest.TestCase):
    """WS/p2/scratch/L1-pool_drybook_selfcheck.py 的 53 条检查，逐条搬进来（编号与名字照原文）。

    改写之处：演练账簿用本树的 bit.multi.dry_run（原文按路径加载 REPO 的文件、用替身 atomic_write_json）；
    第 53 条的「bit.config 没被导入」在本进程里不成立（本文件别处导入了引擎），改为在全新子进程里核对。"""
    maxDiff = None

    def test_01_all_53_checks(self):
        import re as _re
        from common.balance_helper import extract_usdt_balance
        tmp = H.fresh_dir('s2t15-drybook')
        prices = {'AAA/USDT:USDT': 0.123, 'BBB/USDT:USDT': 50.0}
        steps = {'AAA/USDT:USDT': '0.1', 'BBB/USDT:USDT': '0.001'}
        calls = {'price': 0}

        def price_provider(sym):
            calls['price'] += 1
            value = prices[sym]
            if isinstance(value, Exception):
                raise value
            return value

        def amount_precision(sym, amount):
            step = Decimal(steps.get(sym, '0.001'))
            return float((Decimal(str(float(amount))) / step).to_integral_value(rounding=ROUND_DOWN) * step)

        def market_min_cost(sym):
            return 5.0
        balance = [1000.0]

        def balance_provider():
            if balance[0] is None:
                raise RuntimeError('settings unreadable')
            return balance[0]
        path = os.path.join(tmp, 'dry_book.json')

        def new_book():
            return DR.DryBook(path, balance_provider, price_provider, amount_precision, market_min_cost)
        results = []

        def check(name, cond, detail=''):
            results.append({'check': name, 'ok': bool(cond), 'detail': '' if cond else str(detail)[:300]})

        def raises(exc_type, fn):
            try:
                fn()
            except exc_type as e:
                return e
            except Exception:
                return None
            return None

        def is_missing_order_error(error):   # 抄自 bit/common/trailing_stop_manager.py:_is_missing_order_error
            message = str(error).lower()
            match = _re.search(r'\bcode[\"\s\x27:]*(-\d+)\b', message)
            if match is None:
                match = _re.search(r'(?<!\d)(-\d{4,5})(?!\d)', message)
            if match is not None:
                return int(match.group(1)) in (-2011, -2013, -20124)
            return any(text in message for text in ('unknown order', 'order does not exist', 'invalid algo id'))

        book = new_book()
        check('01 empty book: fetch_positions [] for both forms',
              book.fetch_positions(['AAA/USDT']) == [] and book.fetch_positions(['AAA/USDT:USDT']) == []
              and book.fetch_positions() == [])
        raw_amount = np.float64(10.0) / np.float64(0.123)
        o = book.create_market_order('AAA/USDT', 'buy', raw_amount, None,
                                     {'positionSide': 'LONG', 'clientOrderId': 'DMR12_SHORT_buy_LONG_1'})
        check('02 open long: truncated to step', o['amount'] == 81.3 and o['filled'] == 81.3, o)
        check('03 order shape', o['id'].isdigit() and isinstance(o['id'], str)
              and o['clientOrderId'] == 'DMR12_SHORT_buy_LONG_1' and o['symbol'] == 'AAA/USDT:USDT'
              and o['side'] == 'buy' and o['type'] == 'market' and o['price'] == 0.123 and o['average'] == 0.123
              and o['status'] == 'closed' and isinstance(o['timestamp'], int) and isinstance(o['lastTradeTimestamp'], int)
              and o['info']['updateTime'] == o['lastTradeTimestamp'] and o['info']['positionSide'] == 'LONG'
              and o['info']['dry'] is True, o)
        check('04 order time is real time', abs(o['lastTradeTimestamp'] - time.time() * 1000) < 5000)
        prices['AAA/USDT:USDT'] = 0.125
        o2 = book.create_market_order('AAA/USDT', 'sell', 100.07, None, {'positionSide': 'SHORT', 'clientOrderId': 'x'})
        check('05 open short in hedge mode', o2['amount'] == 100.0 and o2['price'] == 0.125)
        rows_a = book.fetch_positions(['AAA/USDT'])
        rows_b = book.fetch_positions(['AAA/USDT:USDT'])
        check('06 fetch_positions same result for X/USDT and X/USDT:USDT, two rows',
              rows_a == rows_b and len(rows_a) == 2, rows_a)
        by_side = {r['side']: r for r in rows_a}
        L, S = by_side.get('long'), by_side.get('short')
        check('07 position row shape (long)', L and L['symbol'] == 'AAA/USDT:USDT' and L['contracts'] == 81.3
              and isinstance(L['contracts'], float) and L['entryPrice'] == 0.123 and L['markPrice'] == 0.125
              and abs(L['notional'] - 81.3 * 0.125) < 1e-9 and abs(L['unrealizedPnl'] - 81.3 * 0.002) < 1e-9
              and isinstance(L['timestamp'], int)
              and L['info'] == {'positionSide': 'LONG', 'positionAmt': '81.3', 'dry': True}
              and 'positionSide' not in L, L)
        check('08 position row shape (short)', S and S['contracts'] == 100.0 and S['side'] == 'short'
              and S['entryPrice'] == 0.125 and S['unrealizedPnl'] == 0.0 and S['info']['positionAmt'] == '-100.0'
              and 'positionSide' not in S, S)
        check('09 other symbol not returned', book.fetch_positions(['BBB/USDT']) == []
              and len(book.fetch_positions(None)) == 2)
        pm = [p for p in rows_a if float(p.get('contracts', 0)) != 0]
        check('10 strategy readers work', len(pm) == 2 and any(p.get('side') == 'long' for p in pm)
              and rows_a[0].get('positionSide', '').upper() == '' and rows_a[0].get('info', {}).get('clientOrderId', '') == '')
        b = book.fetch_balance()
        exp = 1000.0 + 0.0 + 81.3 * 0.002 + 0.0
        check('11 balance = base + unrealised', abs(b['USDT']['total'] - exp) < 1e-9
              and b['USDT']['free'] == b['USDT']['total'] and b['USDT']['used'] == 0.0
              and b['total']['USDT'] == b['USDT']['total'] and b['free']['USDT'] == b['USDT']['total']
              and b['used']['USDT'] == 0.0 and b['info'] == {'dry': True}, b)
        check('12 extract_usdt_balance accepts the shape', abs(extract_usdt_balance(b)['total'] - exp) < 1e-9)
        st = book.create_stop_order(symbol='AAA/USDT', type='STOP_MARKET', side='sell', amount=float(81.30081),
                                    params={'stopPrice': 0.11, 'type': 'STOP_MARKET', 'positionSide': 'LONG'})
        check('13 stop create: digit-only str id, open', isinstance(st['id'], str) and st['id'].isdigit()
              and st.get('status') == 'open' and st['info']['dry'] is True and st['amount'] == 81.3
              and (st.get('id') or st.get('orderId')), st)
        check('14 stop is not a position / not in order history', len(book.fetch_positions(['AAA/USDT'])) == 2
              and all(x['id'] != st['id'] for x in book.fetch_orders(symbol='AAA/USDT', limit=50))
              and book.snapshot()['open_stops'] == 1)
        c = book.cancel_order(id=st['id'], symbol='AAA/USDT', params={'trigger': True})
        check('15 stop cancel ok', isinstance(c, dict) and book.snapshot()['open_stops'] == 0)
        e1 = raises(ccxt.OrderNotFound, lambda: book.cancel_order(id=st['id'], symbol='AAA/USDT', params={'trigger': True}))
        e2 = raises(ccxt.OrderNotFound, lambda: book.cancel_order(id='123456', symbol='AAA/USDT'))
        check('16 unknown cancel: exact text, both call forms', e1 is not None and e2 is not None
              and str(e1) == 'binance {"code":-2011,"msg":"Unknown order sent."}' and str(e2) == str(e1), (e1, e2))
        check('17 unknown cancel text detected by the strategy regex', e1 is not None and is_missing_order_error(e1)
              and is_missing_order_error(e2))
        e = raises(ccxt.InvalidOrder, lambda: book.create_market_order('AAA/USDT', 'buy', 10.0, None, {'positionSide': 'LONG'}))
        check('18 min cost rejects a small OPEN', e is not None and not isinstance(e, ccxt.OrderNotFound), e)
        check('19 rejected open changed nothing', book.fetch_positions(['AAA/USDT']) == rows_a)
        pc = book.create_market_order('AAA/USDT', 'sell', 10.04, None, {'positionSide': 'LONG'})
        check('20 min cost NOT applied to a close (partial close 10.0)', pc['amount'] == 10.0)
        L2 = [r for r in book.fetch_positions(['AAA/USDT']) if r['side'] == 'long'][0]
        check('21 partial close leaves exact remainder 71.3', L2['contracts'] == 71.3 and L2['entryPrice'] == 0.123, L2)
        realized = (0.125 - 0.123) * 10.0
        check('22 realised P&L after partial close', abs(book.snapshot()['realized_pnl'] - realized) < 1e-12)
        e = raises(ccxt.InvalidOrder, lambda: book.create_market_order('AAA/USDT', 'buy', 0.04, None, {'positionSide': 'LONG'}))
        check('23 amount truncating to zero -> InvalidOrder', e is not None, e)
        e = raises(ccxt.InvalidOrder, lambda: book.create_market_order('AAA/USDT', 'sell', 71.4, None, {'positionSide': 'LONG'}))
        check('24 over-close -> InvalidOrder with -2022 text', e is not None
              and str(e) == 'binance {"code":-2022,"msg":"ReduceOnly Order is rejected."}' and '"code":-2022' in str(e), e)
        e = raises(ccxt.InvalidOrder, lambda: book.create_market_order('BBB/USDT', 'buy', 1.0, None, {'positionSide': 'SHORT'}))
        check('25 close with no position -> -2022', e is not None and '-2022' in str(e))
        e = raises(ccxt.InvalidOrder, lambda: book.create_market_order('AAA/USDT', 'buy', 100.0, None, {}))
        check('26 order without positionSide rejected (hedge account)', e is not None and '-4061' in str(e))
        prices['AAA/USDT:USDT'] = 0.120
        cl = book.create_market_order('AAA/USDT', 'sell', 71.30081, None, {'positionSide': 'LONG'})
        realized += (0.120 - 0.123) * 71.3
        check('27 close long with the un-rounded amount -> flat on that side', cl['amount'] == 71.3
              and [r['side'] for r in book.fetch_positions(['AAA/USDT'])] == ['short'])
        book.create_market_order('AAA/USDT', 'buy', 100.0, None, {'positionSide': 'SHORT'})
        realized += (0.125 - 0.120) * 100.0
        check('28 close short -> flat, [] (never a zero row)', book.fetch_positions(['AAA/USDT']) == []
              and book.fetch_positions() == [])
        b = book.fetch_balance()
        check('29 balance = base + realised when flat', abs(b['USDT']['total'] - (1000.0 + realized)) < 1e-9,
              (b['USDT']['total'], 1000.0 + realized))
        hist = book.fetch_orders(symbol='AAA/USDT', limit=50)
        check('30 fetch_orders: oldest first, required keys', len(hist) == 5
              and [h['id'] for h in hist] == sorted(h['id'] for h in hist)
              and all(h['status'] == 'closed' and h['side'] in ('buy', 'sell') and float(h['amount']) > 0
                      and float(h['price']) > 0 and h['id'] and h.get('lastTradeTimestamp') for h in hist), hist)
        check('31 fetch_orders: limit and symbol filter', len(book.fetch_orders(symbol='AAA/USDT', limit=2)) == 2
              and book.fetch_orders(symbol='AAA/USDT', limit=2)[-1]['id'] == hist[-1]['id']
              and book.fetch_orders(symbol='BBB/USDT', limit=50) == [])
        book.inject_position('BBB/USDT', 'short', 0.20049)
        book.inject_position('AAA/USDT:USDT', 'long', 50, 0.1)
        r = book.fetch_positions(['BBB/USDT'])
        check('32 inject (entry None -> price_provider)', len(r) == 1 and r[0]['side'] == 'short'
              and r[0]['contracts'] == 0.2 and r[0]['entryPrice'] == 50.0 and r[0]['entryPrice'] is not None)
        ra = book.fetch_positions(['AAA/USDT'])
        check('33 inject with entry price; mark falls back to entry price', len(ra) == 1 and ra[0]['entryPrice'] == 0.1
              and ra[0]['contracts'] == 50.0 and ra[0]['markPrice'] in (0.1, 0.12))
        ts_before = r[0]['timestamp']
        prices['BBB/USDT:USDT'] = 40.0
        prices['AAA/USDT:USDT'] = RuntimeError('ticker failed')
        n_before = calls['price']
        r1 = book.fetch_positions(['BBB/USDT'])
        check('34 fetch_positions makes no price request and uses the cached price', calls['price'] == n_before
              and r1[0]['markPrice'] == 50.0)
        book.refresh_prices()
        r2 = book.fetch_positions(['BBB/USDT'])[0]
        ra2 = book.fetch_positions(['AAA/USDT'])[0]
        check('35 refresh_prices updates; a failed symbol keeps its old value; no exception', r2['markPrice'] == 40.0
              and abs(r2['unrealizedPnl'] - (50.0 - 40.0) * 0.2) < 1e-9 and ra2['markPrice'] == ra[0]['markPrice'])
        check('36 position timestamp stable across reads', r2['timestamp'] == ts_before)
        e = raises(RuntimeError, lambda: book.create_market_order('AAA/USDT', 'buy', 100.0, None, {'positionSide': 'LONG'}))
        check('37 price failure -> order fails with the provider exception, book unchanged', e is not None
              and book.fetch_positions(['AAA/USDT']) == [ra2])
        balance[0] = None
        bal_fail = book.fetch_balance()
        balance[0] = 1000.0
        bal_ok = book.fetch_balance()
        check('38 balance_provider failure -> last good value, no exception', bal_fail == bal_ok)
        unreal = (50.0 - 40.0) * 0.2 + (ra2['markPrice'] - 0.1) * 50.0
        check('39 balance with realised + unrealised P&L', abs(bal_ok['USDT']['total'] - (1000.0 + realized + unreal)) < 1e-9,
              (bal_ok['USDT']['total'], 1000.0 + realized + unreal))
        snap = book.snapshot()
        check('40 snapshot shape', set(snap) == {'positions', 'balance', 'realized_pnl', 'open_stops'}
              and len(snap['positions']) == 2 and abs(snap['balance'] - bal_ok['USDT']['total']) < 1e-9
              and abs(snap['realized_pnl'] - realized) < 1e-9 and snap['open_stops'] == 0)
        inj = [h for h in book.fetch_orders(symbol='BBB/USDT', limit=50)]
        check('41 injected position has a matching order in the history (claim by ORDER_HISTORY)', len(inj) == 1
              and inj[0]['side'] == 'sell' and abs(float(inj[0]['amount']) - 0.2) < 0.01 and float(inj[0]['price']) == 50.0
              and inj[0]['status'] == 'closed')
        prices['AAA/USDT:USDT'] = 0.12
        st2 = book.create_stop_order(symbol='BBB/USDT', type='STOP_MARKET', side='buy', amount=0.2,
                                     params={'stopPrice': 55.0, 'type': 'STOP_MARKET', 'positionSide': 'SHORT'})
        before = (book.fetch_positions(), book.snapshot(), book.fetch_orders())
        with open(path, encoding='utf-8') as f:
            json.load(f)
        book2 = new_book()
        after = (book2.fetch_positions(), book2.snapshot(), book2.fetch_orders())
        check('42 persistence: positions, P&L, stops, orders identical after re-open', before == after,
              (before[1], after[1]))
        book2.cancel_order(id=st2['id'], symbol='BBB/USDT', params={'trigger': True})
        st3 = book2.create_stop_order(symbol='BBB/USDT', type='STOP_MARKET', side='buy', amount=0.2,
                                      params={'stopPrice': 56.0, 'type': 'STOP_MARKET', 'positionSide': 'SHORT'})
        check('43 persistence: stop known after re-open, ids keep increasing', int(st3['id']) > int(st2['id']))
        check('44 no temp files left', sorted(os.listdir(tmp)) == ['dry_book.json'], os.listdir(tmp))
        holder = {}

        def reentrant_price(sym):
            holder['book'].fetch_positions()
            holder['book'].fetch_balance()
            return 0.12
        holder['book'] = DR.DryBook(os.path.join(tmp, 'reentrant.json'), balance_provider, reentrant_price,
                                    amount_precision, market_min_cost)
        done = []

        def reentrant_run():
            book3 = holder['book']
            book3.create_market_order('AAA/USDT', 'buy', 100.0, None, {'positionSide': 'LONG'})
            book3.refresh_prices()
            book3.inject_position('AAA/USDT', 'short', 100.0)
            book3.create_market_order('AAA/USDT', 'sell', 100.0, None, {'positionSide': 'LONG'})
            done.append(1)
        t = threading.Thread(target=reentrant_run, daemon=True)
        t.start()
        t.join(10)
        check('45 price_provider is called outside the book lock', done == [1])
        prices.update({'T%d/USDT:USDT' % i: 2.0 + i for i in range(8)})
        prices['SHARED/USDT:USDT'] = 1.0
        steps['SHARED/USDT:USDT'] = '1'
        book4 = DR.DryBook(os.path.join(tmp, 'threads.json'), balance_provider, price_provider, amount_precision,
                           market_min_cost)
        errors = []
        n = 25

        def worker(i):
            try:
                own = 'T%d/USDT' % i
                for k in range(n):
                    book4.create_market_order(own, 'buy', 10.0, None, {'positionSide': 'LONG', 'clientOrderId': 'c%d_%d' % (i, k)})
                    book4.create_market_order('SHARED/USDT', 'sell', 7, None, {'positionSide': 'SHORT'})
                    s = book4.create_stop_order(symbol=own, type='STOP_MARKET', side='sell', amount=10.0,
                                                params={'stopPrice': 1.0, 'type': 'STOP_MARKET', 'positionSide': 'LONG'})
                    rows = book4.fetch_positions([own])
                    assert len(rows) == 1 and rows[0]['contracts'] == 10.0, rows
                    book4.fetch_balance()
                    book4.snapshot()
                    book4.cancel_order(id=s['id'], symbol=own, params={'trigger': True})
                    if k < n - 1:
                        book4.create_market_order(own, 'sell', 10.0, None, {'positionSide': 'LONG'})
            except Exception as exc:
                errors.append(repr(exc))
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        t0 = time.time()
        for th in threads:
            th.start()
        for th in threads:
            th.join(120)
        elapsed = time.time() - t0
        final = book4.fetch_positions()
        shared = [r for r in final if r['symbol'] == 'SHARED/USDT:USDT']
        own_rows = [r for r in final if r['symbol'] != 'SHARED/USDT:USDT']
        ids = [o['id'] for o in book4.fetch_orders()]
        check('46 8 threads: no error', errors == [] and not any(th.is_alive() for th in threads), errors[:3])
        check('47 8 threads: shared position adds up exactly', len(shared) == 1
              and shared[0]['contracts'] == float(8 * n * 7) and shared[0]['side'] == 'short', shared)
        check('48 8 threads: each own symbol ends with exactly one 10.0 long', len(own_rows) == 8
              and all(r['contracts'] == 10.0 for r in own_rows))
        check('49 8 threads: order ids unique, history capped', len(ids) == len(set(ids)) and len(ids) == DR.ORDER_HISTORY_MAX)
        check('50 8 threads: no open stops left, realised P&L zero (flat prices)', book4.snapshot()['open_stops'] == 0
              and abs(book4.snapshot()['realized_pnl']) < 1e-9)
        book5 = DR.DryBook(os.path.join(tmp, 'threads.json'), balance_provider, price_provider, amount_precision,
                           market_min_cost)
        check('51 8 threads: file on disk equals the final state', book5.fetch_positions() == final)
        with open(os.path.join(tmp, 'broken.json'), 'w') as f:
            f.write('{"positions": ')
        book6 = DR.DryBook(os.path.join(tmp, 'broken.json'), balance_provider, price_provider, amount_precision,
                           market_min_cost)
        check('52 corrupt file -> empty book, file kept as .corrupt', book6.fetch_positions() == []
              and os.path.exists(os.path.join(tmp, 'broken.json.corrupt')))
        code, out, err = child_python("import sys, json\nimport bit.multi.dry_run as dr\nimport ccxt\n"
                                      "print(json.dumps({'bit_config': 'bit.config' in sys.modules, 'client': any("
                                      "isinstance(v, ccxt.Exchange) for v in vars(dr).values())}))")
        facts = json.loads(out.strip().splitlines()[-1]) if code == 0 and out.strip() else None
        check('53 bit.config never imported; no ccxt client in dry_run (fresh child process)',
              facts == {'bit_config': False, 'client': False}
              and not any(isinstance(v, ccxt.Exchange) for v in vars(DR).values()), (code, out, err[-300:]))
        write_evidence('s2t15_checks.json', {'checks': results, 'eight_thread_seconds': round(elapsed, 2)})
        self.assertEqual(len(results), 53)
        self.assertEqual([r['check'] for r in results if not r['ok']], [], [r for r in results if not r['ok']])


# ====================================================================================================== S2-T-16
class S2P16MigrationFailure(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.dir = os.path.join(EV, 'migration_failure')
        os.makedirs(cls.dir, exist_ok=True)

    def test_01_alter_failure_keeps_the_ledger_usable(self):
        path = os.path.join(self.dir, 'fail.sqlite')
        make_v1_ledger(path)
        clock = Clock(7000)
        with LogCapture('bit.multi.engine_ledger') as log, connection_factory(FailingAlter):
            ledger = EngineLedger(path, 'dry', clock)
            lines_after_open = len(log.records)
        try:
            self.assertFalse(ledger.ext_ready)
            self.assertEqual(ledger.errors, 1)                                    # 账本错误次数只加 1
            self.assertEqual(lines_after_open, 1)                                 # 日志只多一行
            self.assertIsNone(ledger.get_state('ledger_ext'))
            self.assertTrue(ledger.ext_error.startswith('OperationalError: injected ALTER failure'))
            self.assertNotIn('SECRETSIGNATURE', ledger.ext_error)
            self.assertIn('signature=***', ledger.ext_error)
            self.assertEqual(state_row(path, 'ledger_ext_error'), {'value': ledger.ext_error, 'updated_ms': 7000})
            self.assertNotIn('entry_reason', table_columns(path, 'trade'))       # 同一事务回滚：没有扩展列
            self.assertEqual(table_columns(path, 'funding'), [])
            self.assertEqual(ledger._cols['funding'], [])
            # 账本照常可用
            ledger.start('boot-fail', 1234, 'short')
            self.assertEqual(ledger.get_state('ledger_errors'), '1')
            self.assertGreater(ledger.add_order_event({'symbol': 'F/USDT', 'category': 'open', 'sent_ms': 1,
                                                       'verify_result': 'filled'}), 0)
            ledger.log_command('op-fail', 'close_all')
            self.assertEqual(ledger.command_status('op-fail'), 'received')
            ledger.add_gate_event('test_event', symbol='F/USDT', detail='d')
            ledger.set_state('some_key', 'v')
            self.assertEqual(ledger.get_state('some_key'), 'v')
            ledger.upsert_position({'symbol': 'F/USDT', 'side': 'long', 'program': 'short', 'amount': 1.0,
                                    'entry_reason': 'signal'})
            self.assertEqual([p['symbol'] for p in ledger.list_positions()], ['F/USDT', 'OLD/USDT'])
            event_id = ledger.add_order_event({'symbol': 'F/USDT', 'category': 'open'})
            ledger.set_order_fields([event_id], {'verify_result': 'pending', 'error': 'x'})   # 只写现有的列
            self.assertEqual(ro_rows(path, 'SELECT error FROM order_event WHERE id = ?', (event_id,))[0]['error'], 'x')
            self.assertEqual(ledger.errors, 1)
            # 依赖扩展的方法安静地返回缺省值、不计错
            self.assertEqual(ledger.add_funding_rows([{'tran_id': 't', 'symbol': 'F/USDT', 'amount': 1.0}]), 0)
            self.assertIsNone(ledger.max_funding_ts())
            self.assertEqual(ledger.errors, 1)
            # apply_fills_to_trades 走 v1：平仓成交对上即 pnl_is_estimate=0
            trade_id = ledger.add_trade({'symbol': 'F/USDT', 'side': 'long', 'program': 'short', 'amount': 1.0,
                                         'entry_price': 10.0, 'exit_price': 10.0, 'exit_order_id': 'X1',
                                         'gross_pnl': 0.0, 'net_pnl': 0.0, 'pnl_is_estimate': 1})
            ledger.add_fill({'exchange_trade_id': 'ft1', 'exchange_order_id': 'X1', 'symbol': 'F/USDT', 'amount': 1.0,
                             'price': 11.0, 'fee': 0.01, 'fee_asset': 'USDT', 'realized_pnl': 1.0})
            self.assertEqual(ledger.apply_fills_to_trades('F/USDT'), 1)
            trade = ro_rows(path, 'SELECT * FROM trade WHERE id = ?', (trade_id,))[0]
            self.assertEqual((trade['pnl_is_estimate'], trade['exit_price'], trade['gross_pnl'], trade['fee']),
                             (0, 11.0, 1.0, 0.01))
            self.assertAlmostEqual(trade['net_pnl'], 0.99, places=9)
            # write_ext_marker（扩展不可用）：重写 ledger_ext_error，更新时间是调用时刻
            clock.ms = 8000
            ledger.write_ext_marker()
            self.assertEqual(state_row(path, 'ledger_ext_error'), {'value': ledger.ext_error, 'updated_ms': 8000})
            self.assertIsNone(state_row(path, 'ledger_ext'))
            self.assertEqual(ledger.errors, 1)
        finally:
            ledger.close()
        # 下次（不注入）再打开：迁移成功、ledger_ext_error 被删
        healed = EngineLedger(path, 'dry', Clock(9000))
        try:
            self.assertTrue(healed.ext_ready)
            self.assertEqual(healed.errors, 0)
            self.assertEqual(state_row(path, 'ledger_ext'), {'value': '2', 'updated_ms': 9000})
            self.assertIsNone(state_row(path, 'ledger_ext_error'))
            self.assertIn('entry_reason', table_columns(path, 'trade'))
            self.assertEqual(healed.command_status('op-fail'), 'received')
        finally:
            healed.close()

    def test_02_columns_present_but_marker_write_fails_still_ready(self):
        path = os.path.join(self.dir, 'marker.sqlite')
        make_v1_ledger(path)
        first = EngineLedger(path, 'dry', Clock(1000))
        self.assertTrue(first.ext_ready)
        first.close()
        with LogCapture('bit.multi.engine_ledger') as log, connection_factory(FailingExtMarker):
            ledger = EngineLedger(path, 'dry', Clock(2000))
        try:
            self.assertTrue(ledger.ext_ready)                    # 复查：扩展列和 funding 表都在
            self.assertIsNone(ledger.ext_error)
            self.assertEqual(ledger.errors, 1)                   # 错误仍计一次
            self.assertEqual(len(log.records), 1)
            self.assertIsNone(state_row(path, 'ledger_ext_error'))
            self.assertEqual(state_row(path, 'ledger_ext'), {'value': '2', 'updated_ms': 1000})   # 旧值没动
        finally:
            ledger.close()

    def test_03_open_failing_entirely_keeps_the_attributes(self):
        locked = os.path.join(self.dir, 'readonly_dir')
        os.makedirs(locked, exist_ok=True)
        os.chmod(locked, 0o500)
        try:
            ledger = EngineLedger(os.path.join(locked, 'engine.sqlite'), 'dry', Clock())
            try:
                self.assertEqual(ledger.errors, 1)
                self.assertIs(ledger.ext_ready, False)
                self.assertIsNone(ledger.ext_error)
                self.assertEqual(ledger.add_funding_rows([{'tran_id': 'x'}]), 0)     # 不抛 AttributeError
                self.assertIsNone(ledger.max_funding_ts())
                self.assertEqual(ledger.errors, 1)
            finally:
                ledger.close()
        finally:
            os.chmod(locked, 0o700)

    def test_04_rescue_channel_close_all_on_a_ledger_whose_migration_fails(self):
        """同样注入下用 test_x1_rescue 的夹具起应急通道：close_all 照常执行、回执 ok（不是 rescue_ledger_unwritable）。"""
        import test_x1_rescue as X           # 导入时它把 B.EV 改成自己的目录：下面改回本标签
        B.EV = EV
        X.EV = os.path.join(EV, 'rescue')
        bases = ('RSA', 'RSB')
        sim = sim_multi.MultiSim(bases)
        with connection_factory(FailingAlter):
            eng = B.Engine('rescue_mig_fail', bases, sim=sim)
            eng.start()
            try:
                self.assertFalse(eng.ledger.ext_ready)
                eng.arm_and_seed()
                eng.cross_up(*bases)
                opened = eng.cycle('running')
            finally:
                eng.close()
            self.assertEqual((opened['opens'], opened['errors']), (2, 0), opened)
            self.assertNotIn('entry_reason', table_columns(eng.db_path, 'trade'))
            clock = X.Clock()
            op_id, _path = control_stub.write_command(eng.bridge, 'close_all', now_ms=clock.now_ms)
            code, text = X.run_rescue(eng.bridge, clock, X.CountingFactory(sim), '--idle-exit', 30)
        self.assertEqual(code, 0, text)
        ack = H.read_json(os.path.join(eng.paths['acks'], op_id + '.json'))
        self.assertEqual((ack['kind'], ack['status'], ack['reason'], ack['mode']), ('close_all', 'ok', None, 'dry'), ack)
        self.assertEqual(sorted((e['symbol'], e['side'], e['result']) for e in ack['per_position']),
                         [('RSAUSDT', 'long', 'closed'), ('RSBUSDT', 'long', 'closed')])
        self.assertEqual(ro_rows(eng.db_path, 'SELECT status FROM command_log WHERE op_id = ?', (op_id,)),
                         [{'status': 'ok'}])
        self.assertIsNone(state_row(eng.db_path, 'ledger_ext'))
        self.assertIsNotNone(state_row(eng.db_path, 'ledger_ext_error'))
        self.assertEqual(ro_rows(eng.db_path, 'SELECT * FROM position'), [])
        self.assertEqual(sim.writes, [])
        write_evidence('rescue_migration_failure.json', {'ack': ack, 'exit_code': code, 'text': text[-2000:]})


# ====================================================================================================== S2-T-17
class LockSpy:
    def __init__(self, lock):
        self.lock = lock
        self.acquires = 0

    def acquire(self, *args, **kwargs):
        self.acquires += 1
        return self.lock.acquire(*args, **kwargs)

    def release(self):
        return self.lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


class S2P17MarketsLock(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.clock = Clock()
        self.ledger = EngineLedger(os.path.join(EV, 'markets', 'engine_dry.sqlite'), 'dry', self.clock)
        self.sim = S2Sim(('MA', 'MB'))
        self.pool = ExchangePool('dry', 3, self.ledger, lambda: 1000.0, self.clock, self.sim.client_factory)
        self.pool.dry_book = None
        self.pool.start()
        self.first = self.pool._clients[0]
        self.fetches = []
        self.calls = []
        original_call = self.first._call

        def spy_call(name, func, write=False):
            self.calls.append(name)
            return original_call(name, func, write)
        self.first._call = spy_call
        new_markets = self.sim.markets() + [sim_multi.market('MC')]

        def fetch_markets(params={}):
            self.fetches.append('markets')
            return copy.deepcopy(new_markets)
        self.first.raw.fetch_markets = fetch_markets
        self.first.raw.fetch_currencies = lambda params={}: {}

    def tearDown(self):
        self.ledger.close()

    def markets(self):
        return self.first.raw.markets, self.first.raw.markets_by_id

    def test_01_fetch_happens_without_the_lock_and_swap_gives_up_after_the_wait(self):
        held, release = threading.Event(), threading.Event()

        def hold():
            with self.pool.markets_lock:
                held.set()
                release.wait(10)
        holder = threading.Thread(target=hold)
        holder.start()
        try:
            self.assertTrue(held.wait(5))
            before = self.markets()
            with mock.patch.object(multi_cfg, 'MARKETS_LOCK_WAIT_S', 0.2):
                t0 = time.monotonic()
                self.assertFalse(self.pool.refresh_markets())
                waited = time.monotonic() - t0
        finally:
            release.set()
            holder.join(10)
        self.assertEqual(self.fetches, ['markets'])                       # 取数据的请求照样发出
        self.assertGreaterEqual(waited, 0.19)
        self.assertLess(waited, 5)
        self.assertIs(self.markets()[0], before[0])                       # 市场信息没动（原来的对象）
        self.assertIs(self.markets()[1], before[1])
        self.assertNotIn('MC/USDT:USDT', self.first.raw.markets)
        self.assertFalse(self.pool.has_market('MC/USDT'))
        self.assertEqual(self.calls, ['load_markets'])

    def test_02_fetch_failure_never_takes_the_lock(self):
        spy = LockSpy(self.pool.markets_lock)
        self.pool.markets_lock = spy

        def broken(params={}):
            self.fetches.append('broken')
            raise ccxt.ExchangeNotAvailable('SIM: exchangeInfo down')
        self.first.raw.fetch_markets = broken
        before = self.markets()
        self.assertFalse(self.pool.refresh_markets())
        self.assertEqual((self.fetches, spy.acquires), (['broken'], 0))
        self.assertIs(self.markets()[0], before[0])
        self.assertIs(self.markets()[1], before[1])
        self.assertNotIn('cachedCurrencies', self.first.raw.options)       # 辅助键已删
        # 限频冷却期内：不取数据、不取锁
        self.pool.rate.note_limit(self.clock(), 60)
        self.assertFalse(self.pool.refresh_markets())
        self.assertEqual((self.fetches, spy.acquires), (['broken'], 0))

    def test_03_free_lock_refreshes_all_clients_and_releases(self):
        spy = LockSpy(self.pool.markets_lock)
        self.pool.markets_lock = spy
        used = self.pool.budget.used(self.clock())
        self.assertTrue(self.pool.refresh_markets())
        self.assertEqual((self.fetches, spy.acquires, self.calls), (['markets'], 1, ['load_markets']))
        self.assertEqual(multi_cfg.REQUEST_WEIGHTS['load_markets'], 0)
        self.assertEqual(self.pool.budget.used(self.clock()), used)        # 权重名与权重都与改动前相同
        self.assertIn('MC/USDT:USDT', self.first.raw.markets)
        for other in self.pool._clients[1:]:
            self.assertIs(other.raw.markets, self.first.raw.markets)
            self.assertIs(other.raw.markets_by_id, self.first.raw.markets_by_id)
        self.assertTrue(self.pool.has_market('MC/USDT'))
        self.assertEqual(self.pool.market_step('MC/USDT'), 0.001)
        self.assertIsNone(self.pool.market_step('ZZ/USDT'))
        self.assertNotIn('cachedCurrencies', self.first.raw.options)
        with ThreadPoolExecutor(max_workers=1) as other:                   # 锁已释放：别的线程能立刻拿到
            def try_lock():
                if spy.lock.acquire(blocking=False):
                    spy.lock.release()
                    return True
                return False
            self.assertTrue(other.submit(try_lock).result())
        self.assertEqual(self.sim.requests, [])


# ====================================================================================================== S2-T-18
class S2P18Imports(unittest.TestCase):
    def facts(self, module):
        code, out, err = child_python("import sys, json\nimport %s\nprint(json.dumps({'bit_config': 'bit.config' in "
                                      "sys.modules, 'bit_modules': sorted(m for m in sys.modules if m == 'bit' or "
                                      "m.startswith('bit.'))}))" % module)
        self.assertEqual(code, 0, err[-1000:])
        return json.loads(out.strip().splitlines()[-1])

    def test_01_redact_imports_no_config_and_is_the_one_function(self):
        facts = self.facts('bit.multi.redact')
        self.assertFalse(facts['bit_config'], facts)
        self.assertEqual(facts['bit_modules'], ['bit', 'bit.multi', 'bit.multi.redact'])
        self.assertIs(EP.redact_text, REDACT.redact_text)
        self.assertIs(EL.redact_text, REDACT.redact_text)
        self.assertIs(M.redact_text, REDACT.redact_text)
        self.assertEqual(EP.redact_text.__module__, 'bit.multi.redact')      # exchange_pool 自己不定义

    def test_02_open_guard_imports_no_config(self):
        if not os.path.isfile(os.path.join(TREE, 'bit', 'multi', 'open_guard.py')):
            self.skipTest('bit/multi/open_guard.py 由 E2 层新建；E1 时还不存在（存在时本用例自动生效）')
        facts = self.facts('bit.multi.open_guard')
        self.assertFalse(facts['bit_config'], facts)


if __name__ == '__main__':
    H.main(__file__)

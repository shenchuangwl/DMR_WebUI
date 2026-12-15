# -*- coding: utf-8 -*-
"""P2 smoke test: ONE end-to-end dry-run flow of the multi-coin engine, offline.

Run only through tests/offline/run_multi.py (tree isolated_p2: staged engine + real config modules with an
empty bit/config/__init__.py, no network, production paths denied). Never start it from the repository.

What is real: every module of bit/multi, bit/bit_multi_main.py (SelfCheck, resolve_mode, balance provider),
the original strategy classes reached through the ORIGINAL entry run_short_term_strategy, the real config
module's make_symbol_config, real ccxt above the transport. What is faked: only the HTTP transport
(sim_multi.MultiSim). The engine objects are built in the order of bit_multi_main._run (which has no
separate wiring function), in DRY mode, without the scheduler loop and without the two background threads;
cycles are started with Dispatcher.run_cycle, commands with CommandRunner.poll_once on one dedicated thread.

Steps of class P2Smoke (ordered; a later step needs the earlier ones):
  01 wiring and start-up self-check            06b open short, then reverse to long (both through the strategy)
  02 first cycle, 3 symbols, gate closed       06c close_all command
  03 crossing with the gate closed -> denial   06d switch_model command: memory only in dry mode
  04 gate running -> the crossing opens        07 no write reached the transport; nothing written elsewhere
  05 the held symbol is managed, not wiped     08/09 fault injection (klines of one symbol down, HTTP 429)
  05b the original stop order -> dry book      10 a second start is refused while the lock is held
  06 close_one command closes it, writes ack
Class P2SimSelfTest checks the simulator itself, also through a key-carrying ccxt client (the surface the
live-mode tests will use). Class P2SmokeZEntry runs the staged bit_multi_main.main(): --run-once, live mode
refused, the real main loop with --max-cycles for the short and the long program (opens after D15 arming,
closed by the engine's own command thread), and the staged entry started as a script without network.
Class P2SmokeZZSelfCheckRerun: D25 (contract section 19) - the main loop re-runs and publishes the self-check
when the bridge files are first read and when the kernel_boot_id changes, without a cycle.

Known limit: a run that crosses 00:00 UTC between two steps can fail on the opens_today counter (day roll).
"""
import contextlib
import json
import logging
import math
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import p1_harness as H

H.assert_sandbox()

# ---------------------------------------------------------------- audit recorder (installed before bit.*)
# The guard (guard/sitecustomize.py) already DENIES opens / mkdir / remove / rename outside the evidence root.
# This recorder adds what the guard does not look at (sqlite3.connect, chmod, truncate, links, utime) and
# every socket connection attempt, so the test can state "nothing was written outside" as an assertion.
_E = H.E + os.sep
OUTSIDE = []          # (event, path) touching a path outside the evidence root
NETWORK = []          # (event, address) of every connection attempt
_RECORDING = {'on': False}


def _outside(path):
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    if not isinstance(path, str) or path in ('', ':memory:', '/dev/null'):
        return None
    if path.startswith('file:'):
        path = urllib.parse.unquote(urllib.parse.urlsplit(path).path)
    real = os.path.realpath(path)
    return None if (real + os.sep).startswith(_E) else real


def _audit(event, args):
    if not _RECORDING['on']:
        return
    try:
        if event == 'open':
            path, mode, flags = args
            writing = (isinstance(mode, str) and any(x in mode for x in 'wax+')) or (
                isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
            if writing and isinstance(path, (str, bytes)) and _outside(path):
                OUTSIDE.append((event, _outside(path)))
        elif event == 'sqlite3.connect':
            if _outside(args[0]):
                OUTSIDE.append((event, _outside(args[0])))
        elif event in ('os.chmod', 'os.truncate', 'os.utime', 'os.chown', 'os.mkdir', 'os.remove', 'os.rmdir',
                       'os.symlink', 'os.link', 'os.rename'):
            for path in args[:2] if event in ('os.rename', 'os.symlink', 'os.link') else args[:1]:
                if isinstance(path, (str, bytes)) and _outside(path):
                    OUTSIDE.append((event, _outside(path)))
        elif event in ('socket.connect', 'socket.sendto', 'socket.getaddrinfo', 'socket.gethostbyname'):
            NETWORK.append((event, repr(args[1:] if event.startswith('socket.c') or event.endswith('sendto')
                                        else args[:2])[:120]))
    except Exception:       # a recorder must never disturb the code under test
        pass


sys.addaudithook(_audit)

import sim_multi  # noqa: E402

import bit.multi  # noqa: E402,F401  first, as the entry does: pins the root `common` package
import common  # noqa: E402
from common import atomic_state  # noqa: E402
from common.atomic_state import single_instance  # noqa: E402
from bit import bit_multi_main as M  # noqa: E402  imported, never run: main() is not called
from bit.config import bit_multi_config as multi_cfg  # noqa: E402
from bit.config import feature_switches as fs  # noqa: E402
from bit.multi import dispatcher as dispatcher_module  # noqa: E402
from bit.multi.commands import CommandRunner  # noqa: E402
from bit.multi.control_reader import ControlReader  # noqa: E402
from bit.multi.daily_reset import DailyReset  # noqa: E402
from bit.multi.engine_ledger import EngineLedger, write_pointer  # noqa: E402
from bit.multi.exchange_pool import ExchangePool  # noqa: E402
from bit.multi.open_arbiter import OpenArbiter  # noqa: E402
from bit.multi.tools import control_stub  # noqa: E402
from bit.utils.logger import setup_logger  # noqa: E402

TREE = os.path.join(H.E, 'isolated_p2')
EV = os.path.join(H.E, 'p2_smoke')                 # everything this test creates on purpose
BRIDGE = os.path.join(EV, 'bridge')
BASES = ('AAA', 'BBB', 'CCC')
SYMBOLS = tuple(b + '/USDT' for b in BASES)
TF_SHORT, TF_LONG = '30m', '2h'
PROGRAM, WORKERS = 'short', multi_cfg.WORKERS
NOTIONAL = 10


class _Capture(logging.Handler):
    """Keeps WARNING+ records of every logger (the strategy and the engine swallow many exceptions)."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.records = []

    def emit(self, record):
        try:
            self.records.append((record.levelno, record.name, record.getMessage()[:600]))
        except Exception:
            pass


CAPTURE = _Capture()
logging.getLogger().addHandler(CAPTURE)


def _write_json(path, obj):
    """Plain writer of the test (temp file + rename): the control files are written directly, not via the engine."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.smoke.tmp'
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(obj, handle)
    os.replace(tmp, path)


def _tree_snapshot():
    snap = {}
    for dirpath, _dirs, files in os.walk(TREE):
        for name in files:
            path = os.path.join(dirpath, name)
            st = os.lstat(path)
            snap[os.path.relpath(path, TREE)] = (st.st_size, st.st_mtime_ns)
    return snap


def _now_ms():
    return int(time.time() * 1000)


class P2SimSelfTest(unittest.TestCase):
    """The simulator itself, below a real ccxt client: every answer the engine tests rely on, the request
    counters, the write record and the two fault injections. Uses its own MultiSim (not the smoke's)."""

    def test_01_public_reads_counters_and_scripted_path(self):
        sim = sim_multi.MultiSim(BASES, inactive=('CCC',))
        client = sim.make_client(with_keys=False)
        self.assertEqual(sorted(client.markets), ['AAA/USDT:USDT', 'BBB/USDT:USDT', 'CCC/USDT:USDT'])
        self.assertTrue(client.markets['AAA/USDT:USDT']['active'])
        self.assertFalse(client.markets['CCC/USDT:USDT']['active'])
        self.assertLess(abs(client.fetch_time() - _now_ms()), 5000)
        before = _now_ms()
        candles = client.fetch_ohlcv('AAA/USDT', '30m', limit=40)
        after = _now_ms()
        self.assertEqual(len(candles), 40)
        self.assertIn(candles[-1][0], {before // 1800000 * 1800000, after // 1800000 * 1800000})  # the open candle
        self.assertEqual({b[0] - a[0] for a, b in zip(candles, candles[1:])}, {1800000})
        self.assertLess(candles[-2][4], candles[-1][4])              # default path 'up'
        sim.set_path('AAAUSDT', '30m', 'cross_down')
        closes = [c[4] for c in client.fetch_ohlcv('AAA/USDT', '30m', limit=40)]
        self.assertAlmostEqual(closes[-1], closes[-2] * 0.98, places=6)
        sim.set_path('BBBUSDT', '2h', lambda limit: [50.0 + i for i in range(limit)])   # per symbol and interval
        self.assertEqual([c[4] for c in client.fetch_ohlcv('BBB/USDT', '2h', limit=3)], [50.0, 51.0, 52.0])
        self.assertEqual(client.fetch_ticker('AAA/USDT')['last'], sim_multi.DEFAULT_PRICE)
        sim.set_price('BBBUSDT', 7.5)
        self.assertEqual(client.fetch_ticker('BBB/USDT')['last'], 7.5)
        self.assertEqual(sim.count('GET', '/klines'), 3)
        self.assertEqual(sim.symbol_count('GET', '/klines', 'AAAUSDT'), 2)
        self.assertEqual(sim.symbol_count('GET', '/klines', 'BBBUSDT'), 1)
        self.assertEqual(sim.count('GET', '/ticker/24hr'), 2)
        self.assertEqual(sim.count('GET', '/fapi/v1/time'), 1)
        # a key-less client cannot reach the transport with a private call or a write (D2)
        requests_before = len(sim.requests)
        for call in (lambda: client.fetch_balance(), lambda: client.fetch_positions(['AAA/USDT']),
                     lambda: client.create_market_order('AAA/USDT', 'buy', 0.5, None, {'positionSide': 'LONG'})):
            with self.assertRaises(sim_multi.ccxt.AuthenticationError):
                call()
        self.assertEqual(len(sim.requests), requests_before)
        self.assertEqual((sim.writes, sim.signed, sim.unhandled), ([], 0, []))

    def test_02_private_reads_and_every_write_is_recorded(self):
        sim = sim_multi.MultiSim(BASES, equity=5000.0)
        client = sim.make_client(with_keys=True)
        self.assertEqual(client.fetch_balance()['USDT']['total'], 5000.0)
        self.assertEqual(client.fetch_positions(['AAA/USDT']), [])
        self.assertTrue(client.fetch_position_mode('AAA/USDT')['hedged'])
        self.assertEqual(sim.writes, [])
        self.assertGreater(sim.signed, 0)
        # the strategy's exact call forms (contract section 8)
        order = client.create_market_order('AAA/USDT', 'buy', 0.5, None, {'positionSide': 'LONG', 'clientOrderId': 'smoke1'})
        self.assertEqual((order['status'], order['filled'], order['average']), ('closed', 0.5, sim_multi.DEFAULT_PRICE))
        held = client.fetch_positions(['AAA/USDT'])
        self.assertEqual([(p['symbol'], p['side'], p['contracts'], p['info']['positionSide']) for p in held],
                         [('AAA/USDT:USDT', 'long', 0.5, 'LONG')])
        self.assertEqual(client.fetch_positions(['BBB/USDT']), [])      # per symbol
        stop = client.create_order(symbol='AAA/USDT', type='STOP_MARKET', side='sell', amount=0.5,
                                   params={'stopPrice': 95.0, 'type': 'STOP_MARKET', 'positionSide': 'LONG'})
        self.assertTrue(str(stop['id']).isdigit())
        client.cancel_order(id=stop['id'], symbol='AAA/USDT', params={'trigger': True})
        with self.assertRaises(sim_multi.ccxt.ExchangeError):               # already cancelled
            client.cancel_order(id=stop['id'], symbol='AAA/USDT', params={'trigger': True})
        with self.assertRaises(sim_multi.ccxt.OrderNotFound):               # plain order id the exchange never had
            client.cancel_order(id='123', symbol='AAA/USDT')
        with self.assertRaises(sim_multi.ccxt.ExchangeError):               # closing more than is held: -2022
            client.create_market_order('AAA/USDT', 'sell', 0.9, None, {'positionSide': 'LONG'})
        client.create_market_order('AAA/USDT', 'sell', 0.5, None, {'positionSide': 'LONG'})
        self.assertEqual(client.fetch_positions(['AAA/USDT']), [])
        trades = client.fetch_my_trades('AAA/USDT:USDT', since=_now_ms() - 60000, limit=100)
        self.assertEqual([(t['side'], t['amount'], t['info']['positionSide']) for t in trades],
                         [('buy', 0.5, 'LONG'), ('sell', 0.5, 'LONG')])
        self.assertEqual(client.fetch_my_trades('BBB/USDT:USDT', since=_now_ms() - 60000, limit=100), [])
        self.assertEqual(len(client.fetch_orders(symbol='AAA/USDT', limit=50)), 2)
        self.assertTrue(client.fetch_leverage_tiers(['AAA/USDT:USDT']))
        self.assertGreater(sim.count('GET', '/leverageBracket'), 0)
        # EVERY non-GET request is in sim.writes, the rejected ones too, in arrival order
        self.assertEqual([(w['kind'], w['method'], w['symbol'], w['result']) for w in sim.writes], [
            ('open', 'POST', 'AAAUSDT', 'FILLED'), ('algo_create', 'POST', 'AAAUSDT', 'NEW'),
            ('algo_cancel', 'DELETE', 'AAAUSDT', 'CANCELED'), ('algo_cancel', 'DELETE', 'AAAUSDT', '-20124'),
            ('order_cancel', 'DELETE', 'AAAUSDT', '-2011'), ('close', 'POST', 'AAAUSDT', 'REJECTED -2022'),
            ('close', 'POST', 'AAAUSDT', 'FILLED')])
        self.assertEqual(sim.count('POST', '/fapi/v1/order'), 3)
        self.assertEqual(sim.count('POST', '/fapi/v1/algoOrder'), 1)
        self.assertEqual(sim.count('DELETE', '/fapi/v1/algoOrder'), 2)
        self.assertEqual(sim.count('DELETE', '/fapi/v1/order'), 1)
        self.assertEqual(sim.unhandled, [])

    def test_03_fault_injection(self):
        sim = sim_multi.MultiSim(BASES)
        client = sim.make_client(with_keys=True)
        # one symbol's klines down: that symbol fails, the others answer
        sim.fail_klines('CCCUSDT')
        with self.assertRaises(sim_multi.ccxt.NetworkError):
            client.fetch_ohlcv('CCC/USDT', '30m', limit=5)
        self.assertEqual(len(client.fetch_ohlcv('AAA/USDT', '30m', limit=5)), 5)
        sim.clear_faults()
        self.assertEqual(len(client.fetch_ohlcv('CCC/USDT', '30m', limit=5)), 5)
        # HTTP 429 on a chosen path, once, with Retry-After: ccxt's own mapping -> DDoSProtection
        fault = sim.inject_http('/klines', status=429, times=1, retry_after=7)
        with self.assertRaises(sim_multi.ccxt.DDoSProtection):
            client.fetch_ohlcv('AAA/USDT', '30m', limit=5)
        self.assertEqual(fault['hits'], 1)
        self.assertEqual(client.last_response_headers.get('Retry-After'), '7')
        self.assertEqual(len(client.fetch_ohlcv('AAA/USDT', '30m', limit=5)), 5)     # used up
        self.assertEqual(client.fetch_ticker('AAA/USDT')['last'], sim_multi.DEFAULT_PRICE)   # other paths unaffected
        # 429 on a write path, one symbol only; body code -1003 -> RateLimitExceeded
        sim.inject_http('/fapi/v1/order', status=429, times=1, method='POST', symbol='BBBUSDT')
        client.create_market_order('AAA/USDT', 'buy', 0.5, None, {'positionSide': 'LONG'})
        with self.assertRaises(sim_multi.ccxt.DDoSProtection):
            client.create_market_order('BBB/USDT', 'buy', 0.5, None, {'positionSide': 'LONG'})
        self.assertEqual([(w['symbol'], w['result']) for w in sim.writes],
                         [('AAAUSDT', 'FILLED'), ('BBBUSDT', 'INJECTED HTTP 429')])
        self.assertEqual(client.fetch_positions(['BBB/USDT']), [])
        sim.inject_http('/positionRisk', status=400, times=1, code=-1003, msg='Too many requests')
        with self.assertRaises(sim_multi.ccxt.RateLimitExceeded):
            client.fetch_positions(['AAA/USDT'])
        self.assertEqual(sim.unhandled, [])


class P2Smoke(unittest.TestCase):
    maxDiff = None

    # ------------------------------------------------------------------ control files (contract section 4)
    @classmethod
    def write_settings(cls, gate):
        if gate != cls.gate:
            cls.settings_version += 1
            cls.gate = gate
        _write_json(os.path.join(BRIDGE, 'control', 'settings.json'), {
            'written_ms': _now_ms(), 'settings_version': cls.settings_version, 'gate': gate, 'model': 'm1',
            'trade_notional_usdt': NOTIONAL, 'capital_usdt': None, 'timeframe_short': TF_SHORT,
            'timeframe_long': TF_LONG, 'max_symbols': 30, 'leverage_cap': 10, 'live_confirm': False,
            'long_program': False, 'kernel_boot_id': 'stub-smoke-%d' % os.getpid()})

    @classmethod
    def write_watchlist(cls):
        now = _now_ms()
        today = datetime.fromtimestamp(now / 1000, tz=timezone.utc)
        end_of_day = int(today.replace(hour=23, minute=59, second=59, microsecond=0).timestamp() * 1000)
        # BBB is listed with direction SHORT on purpose: the engine must not use the list's direction (DV-02)
        members = [{'symbol': base + 'USDT', 'first_selected_ms': cls.t0 + i,
                    'direction': 'SHORT' if base == 'BBB' else 'LONG', 'score': 1.0}
                   for i, base in enumerate(BASES)]
        _write_json(os.path.join(BRIDGE, 'control', 'watchlist.json'), {
            'written_ms': now, 'valid': True, 'reason': None, 'business_date': today.strftime('%Y-%m-%d'),
            'valid_until_ms': end_of_day, 'members': members})

    @classmethod
    def refresh_control(cls, gate):
        cls.write_settings(gate)
        cls.write_watchlist()

    # ------------------------------------------------------------------ ledger, read as the WebUI kernel will
    @classmethod
    def rows(cls, sql, args=()):
        uri = 'file:%s?mode=ro' % urllib.parse.quote(cls.db_path)
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    @classmethod
    def state(cls, key):
        found = cls.rows('SELECT value FROM engine_state WHERE key = ?', (key,))
        return found[0]['value'] if found else None

    def cycle(self, gate):
        """One cycle the way the main loop triggers it: fresh control files, settings shown to the arbiter (D15)."""
        self.refresh_control(gate)
        self.arbiter.note_settings(self.control_reader.read_settings())
        summary = self.dispatcher.run_cycle(TF_SHORT)
        type(self).summaries.append(summary)
        return summary

    def symbol_rows(self, cycle_id):
        return {r['symbol']: r for r in self.rows('SELECT * FROM symbol_cycle WHERE cycle_id = ?', (cycle_id,))}

    def assert_no_write(self):
        self.assertEqual(self.sim.writes, [], 'a write request reached the transport in dry mode')
        self.assertEqual(self.sim.signed, 0, 'a signed (private) request reached the transport in dry mode')

    # ------------------------------------------------------------------ wiring, in the order of bit_multi_main._run
    @classmethod
    def setUpClass(cls):
        for path in (multi_cfg.DRY_DATA_ROOT, multi_cfg.BRIDGE_DIR, str(atomic_state.STATE_ROOT),
                     str(fs.MODEL_STATE_FILE), EV):
            if not H.inside_sandbox(path):
                raise AssertionError('path outside the evidence root: %s' % path)
        cls.stack = contextlib.ExitStack()
        cls.summaries, cls.gate, cls.settings_version, cls.t0 = [], None, 0, _now_ms() - 3600_000
        cls.model_state_file = str(fs.MODEL_STATE_FILE)
        cls.model_state_before = (H.read_text(cls.model_state_file), os.stat(cls.model_state_file).st_mtime_ns)
        cls.memory_model_at_import = fs.FEATURE_SWITCHES['running_model']['mode']
        cls.tree_before = _tree_snapshot()
        del OUTSIDE[:], NETWORK[:]
        _RECORDING['on'] = True

        cls.sim = sim_multi.MultiSim(BASES)
        for base in BASES:                                  # start: short DMR below zero, long trend up
            cls.sim.set_path(base + 'USDT', TF_SHORT, 'down')
            cls.sim.set_path(base + 'USDT', TF_LONG, 'up')
        cls.refresh_control('stopped')                      # the control files exist before the engine starts

        os.chdir(multi_cfg.PROJECT_ROOT)                    # main() does this once (D19)
        cls.stack.enter_context(single_instance(multi_cfg.LOCK_NAME))
        cls.control_reader = ControlReader(BRIDGE, None)
        settings = cls.control_reader.read_settings()
        cls.start_settings = settings
        cls.mode, cls.refusal = M.resolve_mode('dry', settings)
        dry = cls.mode == 'dry'
        own_log, other_log = multi_cfg.multi_log_file('short', dry), multi_cfg.multi_log_file('long', dry)
        cls.own_log = own_log
        for path in (own_log, other_log):
            os.makedirs(os.path.dirname(path), exist_ok=True)
        setup_logger('bit.multi', own_log, rotate=True)
        setup_logger('BitMultiLog[long]', other_log, rotate=True)
        paths = cls.control_reader.paths
        for key in ('root', 'control', 'commands', 'commands_done', 'acks'):
            os.makedirs(paths[key], exist_ok=True)
        cls.db_path = paths['db_dry']
        cls.ledger = EngineLedger(cls.db_path, cls.mode, None)
        cls.boot_id = 'smoke%027d' % os.getpid()
        cls.ledger.start(cls.boot_id, os.getpid(), PROGRAM)
        write_pointer(paths['root'], cls.mode, cls.db_path, cls.boot_id, os.getpid(), None)
        if settings.ok is True and settings.model in M._MODEL_ENUMS:        # D4: memory only
            fs.load_model_preset(M._MODEL_ENUMS[settings.model], persist=False)
        cls.ledger.set_state('model', dispatcher_module.engine_model())
        cls.pool = ExchangePool(cls.mode, WORKERS + multi_cfg.POOL_EXTRA_CLIENTS, cls.ledger,
                                M._balance_provider(cls.control_reader), None, cls.sim.client_factory)
        cls.pool.start()
        cls.selfcheck = M.SelfCheck(cls.mode, PROGRAM, cls.pool, cls.ledger, cls.control_reader, None)
        cls.startup_items = cls.selfcheck.run_startup()
        cls.data_root = multi_cfg.DRY_DATA_ROOT if dry else None
        data_root = cls.data_root
        cls.arbiter = OpenArbiter(cls.mode, cls.control_reader, cls.pool.rate, cls.ledger,
                                  lambda: dispatcher_module.held_symbols(data_root, PROGRAM), None)
        cls.daily_reset = DailyReset(cls.ledger, None)
        cls.dispatcher = dispatcher_module.Dispatcher(PROGRAM, cls.mode, cls.pool, cls.ledger, cls.arbiter,
                                                      cls.control_reader, cls.daily_reset, cls.selfcheck,
                                                      now_ms=None, workers=WORKERS)
        cls.stack.callback(cls.dispatcher.shutdown)
        cls.runner = CommandRunner(cls.mode, cls.dispatcher, cls.pool, cls.ledger, cls.control_reader, None)
        cls.arbiter.note_settings(settings)
        # the command thread of the engine, without its polling loop: one thread, one pool client
        cls.command_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bit-multi-commands')
        cls.stack.callback(cls.command_thread.shutdown)

    @classmethod
    def tearDownClass(cls):
        _RECORDING['on'] = False
        evidence = {'summaries': getattr(cls, 'summaries', None), 'startup_selfcheck': getattr(cls, 'startup_items', None),
                    'outside_events': OUTSIDE, 'network_events': NETWORK,
                    'log_records_warning_and_above': [list(r) for r in CAPTURE.records]}
        try:
            evidence['sim'] = cls.sim.summary()
            evidence['ledger_counts'] = {t: cls.rows('SELECT COUNT(*) AS n FROM %s' % t)[0]['n'] for t in (
                'cycle', 'symbol_cycle', 'order_event', 'position', 'trade', 'gate_event', 'command_log',
                'account_snapshot', 'stop_history', 'fill')}
            evidence['engine_state'] = {r['key']: r['value'] for r in cls.rows('SELECT key, value FROM engine_state')}
            evidence['gate_events'] = cls.rows('SELECT cycle_id, reason, symbol, detail FROM gate_event')
            evidence['order_events'] = cls.rows('SELECT * FROM order_event')
            evidence['symbol_cycles'] = cls.rows(
                'SELECT cycle_id, symbol, group_no, action, permit, permit_reason, error, signal, source, '
                'prev_dmr, dmr, long_trend FROM symbol_cycle')
            after = _tree_snapshot()
            evidence['staged_tree_changes'] = sorted(k for k in set(after) | set(cls.tree_before)
                                                     if after.get(k) != cls.tree_before.get(k))
        except Exception as exc:
            evidence['evidence_error'] = '%s: %s' % (type(exc).__name__, exc)
        try:
            cls.stack.close()
            cls.ledger.close()
        finally:
            _write_json(os.path.join(EV, 'summary.json'), evidence)

    # ------------------------------------------------------------------ 01
    def test_01_wiring_and_selfcheck(self):
        self.assertEqual((self.mode, self.refusal), ('dry', None))
        self.assertTrue(self.start_settings.ok and self.start_settings.fresh and self.start_settings.timeframes_valid)
        self.assertEqual(self.start_settings.gate, 'stopped')
        # the root `common` package, not bit/common (bit/multi/__init__.py pins it)
        self.assertEqual(os.path.realpath(os.path.dirname(common.__file__)), os.path.join(TREE, 'common'))
        # D4: the staged model_state.json says model 2; the settings say m1 -> memory m1, file untouched
        self.assertEqual(self.memory_model_at_import, 'NEW')
        self.assertEqual(dispatcher_module.engine_model(), 'm1')
        self.assertEqual((H.read_text(self.model_state_file), os.stat(self.model_state_file).st_mtime_ns),
                         self.model_state_before)
        self.assertFalse(fs.SAFE_FALLBACK_ACTIVE)
        # D2: key-less clients, one per thread, markets loaded without a request
        self.assertEqual(self.sim.factory_calls, [False] * (WORKERS + multi_cfg.POOL_EXTRA_CLIENTS))
        self.assertTrue(all(not c.apiKey and not c.secret for c in self.sim.clients))
        for symbol in SYMBOLS:
            self.assertTrue(self.pool.has_market(symbol), symbol)
        self.assertFalse(self.pool.has_market('NOPE/USDT'))
        self.assertIsNotNone(self.pool.dry_book)
        # ledger + pointer file (D9)
        pointer = H.read_json(self.control_reader.paths['pointer'])
        self.assertEqual((pointer['mode'], pointer['boot_id'], pointer['pid']), ('dry', self.boot_id, os.getpid()))
        self.assertEqual(pointer['db_file'], 'engine_dry.sqlite')
        self.assertEqual(self.state('schema_version'), '1')
        self.assertEqual((self.state('mode'), self.state('program'), self.state('model')), ('dry', 'short', 'm1'))
        # start-up self-check: every item passes
        failing = {k: v for k, v in self.startup_items.items() if not v['ok']}
        self.assertEqual(failing, {})
        self.assertEqual(sorted(self.startup_items), sorted(M.SelfCheck.ITEMS))
        self.assertTrue(self.selfcheck.ok)
        self.assertEqual(self.selfcheck.detail, '')
        # what the main loop does between cycles: the timeframes to schedule, registered with the P1 table function
        self.assertEqual(self.dispatcher.active_timeframes(), {TF_SHORT})
        fired = []
        try:
            M._register_schedule(PROGRAM, {TF_SHORT}, fired.append)
            jobs = list(M.schedule.jobs)
            self.assertGreater(len(jobs), 0)
            jobs[0].job_func()                                      # the job calls trigger(<timeframe>)
            self.assertEqual(fired, [TF_SHORT])
        finally:
            M.schedule.clear()
        self.assert_no_write()

    # ------------------------------------------------------------------ 02
    def test_02_first_cycle_three_symbols_gate_closed(self):
        summary = self.cycle('stopped')
        self.assertGreater(summary['cycle_id'], 0)
        self.assertEqual({k: summary[k] for k in ('symbols', 'ok', 'errors', 'skipped', 'opens', 'closes', 'note')},
                         {'symbols': 3, 'ok': 3, 'errors': 0, 'skipped': 0, 'opens': 0, 'closes': 0, 'note': None})
        self.assertEqual((summary['mode'], summary['model'], summary['timeframe']), ('dry', 'm1', TF_SHORT))
        cycles = self.rows('SELECT * FROM cycle WHERE cycle_id = ?', (summary['cycle_id'],))
        self.assertEqual(len(cycles), 1)
        self.assertEqual((cycles[0]['symbols'], cycles[0]['ok'], cycles[0]['mode'], cycles[0]['program']),
                         (3, 3, 'dry', 'short'))
        self.assertIsNotNone(cycles[0]['finished_ms'])
        per_symbol = self.symbol_rows(summary['cycle_id'])
        self.assertEqual(sorted(per_symbol), sorted(SYMBOLS))
        for symbol, row in per_symbol.items():
            self.assertEqual((row['action'], row['error'], row['group_no'], row['in_list']), ('none', None, 2, 1), symbol)
            self.assertIsNone(row['prev_dmr'], symbol)              # first run: no previous value
            self.assertLess(row['dmr'], 0, symbol)                  # scripted path 'down'
            self.assertEqual(row['long_trend'], 'BULLISH', symbol)  # scripted path 'up' on 2h
            self.assertIsNone(row['signal'], symbol)
            self.assertIsNotNone(row['fetch_delay_ms'], symbol)
            # the original code saved its DMR previous value under the DRY root
            self.assertTrue(os.path.isfile(dispatcher_module.dmr_state_path(self.data_root, 'short', symbol)), symbol)
        for base in BASES:                                          # klines of every symbol, both timeframes
            self.assertGreaterEqual(self.sim.symbol_count('GET', '/klines', base + 'USDT'), 2, base)
        self.assertEqual(self.state('gate_armed'), '1')             # D15: a fresh 'stopped' was seen
        self.assertEqual(self.state('last_cycle_id'), str(summary['cycle_id']))
        self.assertEqual(len(self.rows('SELECT * FROM account_snapshot WHERE cycle_id = ?', (summary['cycle_id'],))), 1)
        self.assertEqual(self.pool.dry_book.snapshot()['positions'], [])
        self.assert_no_write()

    # ------------------------------------------------------------------ 03
    def test_03_crossing_with_gate_closed_is_denied(self):
        self.sim.set_path('AAAUSDT', TF_SHORT, 'cross_up')          # DMR12 below zero -> above zero
        self.sim.set_price('AAAUSDT', self.sim.last_close('AAAUSDT', TF_SHORT))
        summary = self.cycle('stopped')
        self.assertEqual((summary['symbols'], summary['ok'], summary['errors'], summary['opens']), (3, 3, 0, 0))
        row = self.symbol_rows(summary['cycle_id'])['AAA/USDT']
        self.assertLess(row['prev_dmr'], 0)
        self.assertGreater(row['dmr'], 0)
        self.assertEqual((row['cross_signal'], row['signal'], row['source']), ('LONG', 'LONG', 'cross'))
        self.assertEqual((row['action'], row['permit'], row['permit_reason']), ('none', 'denied', 'gate_closed'))
        denials = self.rows("SELECT * FROM gate_event WHERE reason = 'gate_closed'")
        self.assertEqual([(d['symbol'], d['cycle_id']) for d in denials], [('AAA/USDT', summary['cycle_id'])])
        self.assertEqual(self.state('denials_today'), '1')
        # nothing opened anywhere
        self.assertIsNone(dispatcher_module.read_position_record(self.data_root, 'short', 'AAA/USDT'))
        self.assertEqual(dispatcher_module.held_symbols(self.data_root, 'short'), set())
        self.assertEqual(self.rows('SELECT * FROM order_event'), [])
        self.assertEqual(self.rows('SELECT * FROM position'), [])
        self.assertEqual(self.pool.dry_book.snapshot()['positions'], [])
        self.assert_no_write()

    # ------------------------------------------------------------------ 04
    def test_04_gate_running_crossing_opens_through_original_path(self):
        self.sim.set_path('BBBUSDT', TF_SHORT, 'cross_up')
        price = self.sim.last_close('BBBUSDT', TF_SHORT)
        self.sim.set_price('BBBUSDT', price)
        summary = self.cycle('running')
        self.assertEqual({k: summary[k] for k in ('symbols', 'ok', 'errors', 'skipped', 'opens', 'closes')},
                         {'symbols': 3, 'ok': 3, 'errors': 0, 'skipped': 0, 'opens': 1, 'closes': 0})
        per_symbol = self.symbol_rows(summary['cycle_id'])
        row = per_symbol['BBB/USDT']
        self.assertEqual((row['signal'], row['source'], row['action'], row['permit'], row['error']),
                         ('LONG', 'cross', 'open', 'granted', None))
        self.assertEqual((per_symbol['AAA/USDT']['action'], per_symbol['AAA/USDT']['signal']), ('none', None))
        self.assertEqual((per_symbol['CCC/USDT']['action'], per_symbol['CCC/USDT']['signal']), ('none', None))
        # position record written by the ORIGINAL engine, under the dry root
        record_path = dispatcher_module.position_record_path(self.data_root, 'short', 'BBB/USDT')
        self.assertEqual(record_path, os.path.join(multi_cfg.DRY_DATA_ROOT, 'bit_positions',
                                                   'bit_short_term_position_BBB_USDT.json'))
        record = H.read_json(record_path)
        self.assertEqual(record['side'], 'long')
        self.assertEqual((record.get('timeframe_short'), record.get('timeframe_long')), (TF_SHORT, TF_LONG))
        self.assertGreater(record['amount'], 0)
        self.assertAlmostEqual(record['amount'] * price, NOTIONAL, delta=0.2)
        self.assertEqual(dispatcher_module.held_symbols(self.data_root, 'short'), {'BBB/USDT'})
        # the original trailing-stop record of this coin and timeframe
        trailing = H.read_json(dispatcher_module.trailing_record_path(self.data_root, 'BBB/USDT', TF_SHORT))
        self.assertTrue(trailing.get('has_position'))
        # the original strategy logged the open under its per-coin logger name, in the dry log
        log_text = H.read_text(self.own_log)
        self.assertIn('ShortTermStrategy[BBB/USDT]', log_text)
        self.assertIn('短周期策略：执行开多操作', log_text)
        # ledger: order_event result 'dry', position row
        orders = self.rows('SELECT * FROM order_event')
        self.assertEqual(len(orders), 1, orders)
        order = orders[0]
        self.assertEqual((order['symbol'], order['side'], order['position_side'], order['category'], order['result'],
                          order['error'], order['mode'], order['reason'], order['cycle_id']),
                         ('BBB/USDT', 'buy', 'LONG', 'open', 'dry', None, 'dry', 'signal', summary['cycle_id']))
        self.assertTrue(order['exchange_order_id'])
        self.assertAlmostEqual(order['avg_price'], price, places=6)
        # the original strategy records the amount it asked for; the simulated fill is cut to the market's
        # amount precision (0.001), as ccxt does before sending a real order
        self.assertAlmostEqual(order['req_amount'], record['amount'], places=12)
        self.assertAlmostEqual(order['filled'], math.floor(record['amount'] * 1000) / 1000, places=9)
        positions = self.rows('SELECT * FROM position')
        self.assertEqual(len(positions), 1, positions)
        position = positions[0]
        self.assertEqual((position['symbol'], position['side'], position['program'], position['origin'],
                          position['timeframe_short'], position['timeframe_long'], position['in_list']),
                         ('BBB/USDT', 'long', 'short', 'strategy', TF_SHORT, TF_LONG, 1))
        self.assertAlmostEqual(position['amount'], record['amount'], places=9)
        self.assertEqual(self.state('opens_today'), '1')
        # the simulated account of the dry book holds it; the transport saw no write
        book = self.pool.dry_book.snapshot()['positions']
        self.assertEqual(len(book), 1, book)
        self.assertAlmostEqual(float(book[0]['contracts']), order['filled'], places=9)
        self.assertEqual(self.rows("SELECT * FROM gate_event WHERE cycle_id = ?", (summary['cycle_id'],)), [])
        self.assert_no_write()

    # ------------------------------------------------------------------ 05
    def test_05_held_symbol_is_managed_and_kept(self):
        summary = self.cycle('running')
        self.assertEqual({k: summary[k] for k in ('symbols', 'ok', 'errors', 'skipped', 'opens', 'closes')},
                         {'symbols': 3, 'ok': 3, 'errors': 0, 'skipped': 0, 'opens': 0, 'closes': 0})
        per_symbol = self.symbol_rows(summary['cycle_id'])
        self.assertEqual((per_symbol['BBB/USDT']['group_no'], per_symbol['BBB/USDT']['action']), (1, 'none'))
        self.assertEqual(per_symbol['AAA/USDT']['group_no'], 2)
        record = dispatcher_module.read_position_record(self.data_root, 'short', 'BBB/USDT')
        self.assertIsNotNone(record, 'the position record was wiped by a managing cycle')
        self.assertEqual(record['side'], 'long')
        self.assertEqual(len(self.rows('SELECT * FROM position')), 1)
        self.assertEqual(len(self.pool.dry_book.snapshot()['positions']), 1)
        self.assertEqual(self.state('slots_used'), '1')
        self.assert_no_write()

    # ------------------------------------------------------------------ 05b
    def test_05b_trailing_stop_order_goes_to_the_dry_book(self):
        """The original trailing-stop code places its exchange stop order once candles after the entry exist.
        Fixture (as in the P1 tests): the entry time in the coin's trailing-stop record is moved three days
        back. Nothing else is touched; the stop price is computed and the order is placed by the original code."""
        trailing_path = dispatcher_module.trailing_record_path(self.data_root, 'BBB/USDT', TF_SHORT)
        trailing = H.read_json(trailing_path)
        self.assertTrue(trailing['has_position'])
        self.assertIsNone(trailing.get('binance_stop_order_id'))
        trailing['entry_time'] = (datetime.now() - timedelta(days=3)).isoformat()
        _write_json(trailing_path, trailing)
        summary = self.cycle('running')
        self.assertEqual((summary['symbols'], summary['ok'], summary['errors'], summary['opens'], summary['closes']),
                         (3, 3, 0, 0, 0))
        row = self.symbol_rows(summary['cycle_id'])['BBB/USDT']
        self.assertEqual((row['group_no'], row['action'], row['error']), (1, 'none', None))
        trailing = H.read_json(trailing_path)
        self.assertTrue(trailing['has_position'])
        stop_id, stop_price = trailing.get('binance_stop_order_id'), trailing.get('current_stop_loss')
        self.assertTrue(stop_id, 'the original code did not record a stop order id')
        self.assertTrue(str(stop_id).isdigit())
        self.assertLess(stop_price, self.sim.last_price('BBBUSDT'))
        stops = self.rows("SELECT * FROM order_event WHERE category = 'stop_place'")
        self.assertEqual([(o['symbol'], o['side'], o['position_side'], o['reason'], o['result'], o['error'],
                           o['cycle_id'], str(o['exchange_order_id'])) for o in stops],
                         [('BBB/USDT', 'sell', 'LONG', 'stop', 'dry', None, summary['cycle_id'], str(stop_id))])
        self.assertAlmostEqual(stops[0]['ref_price'], stop_price, places=6)
        position = self.rows("SELECT * FROM position WHERE symbol = 'BBB/USDT'")[0]
        self.assertAlmostEqual(position['stop_price'], stop_price, places=6)
        self.assertEqual(str(position['stop_order_id']), str(stop_id))
        self.assertGreaterEqual(position['version'], 2)
        history = self.rows("SELECT * FROM stop_history WHERE symbol = 'BBB/USDT'")
        self.assertEqual([(h['side'], h['program']) for h in history], [('long', 'short')])
        self.assertAlmostEqual(history[0]['stop_price'], stop_price, places=6)
        self.assertEqual(self.pool.dry_book.snapshot()['open_stops'], 1)
        self.assert_no_write()

    # ------------------------------------------------------------------ 06
    def test_06_close_one_command_closes_and_acks(self):
        self.refresh_control('running')
        op_id, path = control_stub.write_command(BRIDGE, 'close_one', symbol='BBB/USDT', side='long')
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(H.read_json(path)['symbol'], 'BBBUSDT')
        finished = self.command_thread.submit(self.runner.poll_once).result(timeout=120)
        self.assertEqual(finished, 1)
        ack_path = os.path.join(self.control_reader.paths['acks'], op_id + '.json')
        self.assertTrue(os.path.isfile(ack_path), 'no ack file was written')
        ack = H.read_json(ack_path)
        self.assertEqual((ack['op_id'], ack['kind'], ack['status'], ack['reason'], ack['mode']),
                         (op_id, 'close_one', 'ok', None, 'dry'))
        self.assertEqual(len(ack['per_position']), 1, ack)
        entry = ack['per_position'][0]
        self.assertEqual((entry['symbol'], entry['side'], entry['result']), ('BBBUSDT', 'long', 'closed'))
        self.assertTrue(entry['order_id'])
        self.assertIsInstance(ack['finished_ms'], int)
        self.assertIsInstance(ack['warnings'], list)
        # the command file was archived
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.isfile(os.path.join(self.control_reader.paths['commands_done'], os.path.basename(path))))
        log = self.rows('SELECT * FROM command_log WHERE op_id = ?', (op_id,))
        self.assertEqual([(r['kind'], r['status']) for r in log], [('close_one', 'ok')])
        # state: flat everywhere
        self.assertIsNone(dispatcher_module.read_position_record(self.data_root, 'short', 'BBB/USDT'))
        self.assertEqual(dispatcher_module.held_symbols(self.data_root, 'short'), set())
        self.assertEqual(self.pool.dry_book.snapshot()['positions'], [])
        self.assertEqual(self.rows('SELECT * FROM position'), [])
        closes = self.rows("SELECT * FROM order_event WHERE category = 'close'")
        self.assertEqual(len(closes), 1, closes)
        self.assertEqual((closes[0]['symbol'], closes[0]['side'], closes[0]['position_side'], closes[0]['result'],
                          closes[0]['error'], closes[0]['reason']),
                         ('BBB/USDT', 'sell', 'LONG', 'dry', None, 'web_command'))
        self.assertEqual(str(closes[0]['exchange_order_id']), str(entry['order_id']))
        # the stop order placed in step 05b went with the position (original clean-up, answered by the dry book)
        cancels = self.rows("SELECT * FROM order_event WHERE category = 'stop_cancel'")
        self.assertEqual([(c['symbol'], c['result'], c['error'], c['reason']) for c in cancels],
                         [('BBB/USDT', 'dry', None, 'web_command')])
        self.assertEqual(self.pool.dry_book.snapshot()['open_stops'], 0)
        trades = self.rows('SELECT * FROM trade')
        self.assertEqual(len(trades), 1, trades)
        self.assertEqual((trades[0]['symbol'], trades[0]['side'], trades[0]['program'], trades[0]['exit_reason'],
                          trades[0]['mode'], trades[0]['pnl_is_estimate']),
                         ('BBB/USDT', 'long', 'short', 'web_command', 'dry', 1))
        # a second poll finds nothing; the same op_id is never executed twice
        self.assertEqual(self.command_thread.submit(self.runner.poll_once).result(timeout=120), 0)
        self.assert_no_write()

    # ------------------------------------------------------------------ 06b
    def test_06b_short_open_then_reverse_to_long(self):
        orders_before = len(self.rows('SELECT id FROM order_event'))
        trades_before = len(self.rows('SELECT id FROM trade'))
        # AAA: long trend down, short DMR +0.00075 -> -0.00075: a SHORT crossing in a bearish trend
        self.sim.set_path('AAAUSDT', TF_LONG, 'down')
        self.sim.set_path('AAAUSDT', TF_SHORT, 'cross_down')
        price_short = self.sim.last_close('AAAUSDT', TF_SHORT)
        self.sim.set_price('AAAUSDT', price_short)
        first = self.cycle('running')
        self.assertEqual((first['symbols'], first['ok'], first['errors'], first['opens'], first['closes']), (3, 3, 0, 1, 0))
        row = self.symbol_rows(first['cycle_id'])['AAA/USDT']
        self.assertEqual((row['signal'], row['long_trend'], row['action'], row['permit'], row['error']),
                         ('SHORT', 'BEARISH', 'open', 'granted', None))
        record = dispatcher_module.read_position_record(self.data_root, 'short', 'AAA/USDT')
        self.assertEqual(record['side'], 'short')
        position = self.rows("SELECT * FROM position WHERE symbol = 'AAA/USDT'")
        self.assertEqual([(p['side'], p['program'], p['origin']) for p in position], [('short', 'short', 'strategy')])
        self.assertAlmostEqual(position[0]['entry_price'], price_short, places=6)
        # reverse: long trend up, short DMR -0.00075 -> +0.00075 while the short is held
        self.sim.set_path('AAAUSDT', TF_LONG, 'up')
        self.sim.set_path('AAAUSDT', TF_SHORT, 'cross_up')
        price_long = self.sim.last_close('AAAUSDT', TF_SHORT)
        self.sim.set_price('AAAUSDT', price_long)
        second = self.cycle('running')
        self.assertEqual((second['symbols'], second['ok'], second['errors'], second['opens'], second['closes']),
                         (3, 3, 0, 1, 1))
        row = self.symbol_rows(second['cycle_id'])['AAA/USDT']
        self.assertEqual((row['group_no'], row['signal'], row['action'], row['permit'], row['error']),
                         (1, 'LONG', 'reverse', 'granted', None))
        record = dispatcher_module.read_position_record(self.data_root, 'short', 'AAA/USDT')
        self.assertEqual(record['side'], 'long')
        self.assertEqual(dispatcher_module.held_symbols(self.data_root, 'short'), {'AAA/USDT'})
        orders = self.rows('SELECT * FROM order_event ORDER BY id')[orders_before:]
        self.assertEqual([(o['symbol'], o['category'], o['side'], o['position_side'], o['reason'], o['result'],
                           o['error'], o['cycle_id']) for o in orders], [
            ('AAA/USDT', 'open', 'sell', 'SHORT', 'signal', 'dry', None, first['cycle_id']),
            ('AAA/USDT', 'close', 'buy', 'SHORT', 'reverse', 'dry', None, second['cycle_id']),
            ('AAA/USDT', 'open', 'buy', 'LONG', 'reverse', 'dry', None, second['cycle_id'])])
        trades = self.rows('SELECT * FROM trade ORDER BY id')[trades_before:]
        self.assertEqual([(t['symbol'], t['side'], t['program'], t['model'], t['origin'], t['exit_reason'], t['mode'],
                           t['pnl_is_estimate']) for t in trades],
                         [('AAA/USDT', 'short', 'short', 'm1', 'strategy', 'reverse', 'dry', 1)])
        self.assertAlmostEqual(trades[0]['entry_price'], price_short, places=6)
        self.assertAlmostEqual(trades[0]['exit_price'], price_long, places=6)
        self.assertAlmostEqual(trades[0]['gross_pnl'], (price_short - price_long) * trades[0]['amount'], places=6)
        self.assertEqual(str(trades[0]['exit_order_id']), str(orders[1]['exchange_order_id']))
        position = self.rows("SELECT * FROM position")
        self.assertEqual([(p['symbol'], p['side']) for p in position], [('AAA/USDT', 'long')])
        book = self.pool.dry_book.snapshot()['positions']
        self.assertEqual([(b['symbol'], b['side']) for b in book], [('AAA/USDT:USDT', 'long')])
        self.assertEqual(self.state('opens_today'), '3')
        self.assert_no_write()

    # ------------------------------------------------------------------ 06c
    def test_06c_close_all_command(self):
        self.refresh_control('running')
        op_id, path = control_stub.write_command(BRIDGE, 'close_all')
        self.assertEqual(self.command_thread.submit(self.runner.poll_once).result(timeout=120), 1)
        ack = H.read_json(os.path.join(self.control_reader.paths['acks'], op_id + '.json'))
        self.assertEqual((ack['kind'], ack['status'], ack['reason'], ack['mode']), ('close_all', 'ok', None, 'dry'))
        self.assertEqual([(e['symbol'], e['side'], e['result']) for e in ack['per_position']],
                         [('AAAUSDT', 'long', 'closed')])
        self.assertFalse(os.path.exists(path))
        self.assertEqual(dispatcher_module.held_symbols(self.data_root, 'short'), set())
        self.assertEqual(self.pool.dry_book.snapshot()['positions'], [])
        self.assertEqual(self.rows('SELECT * FROM position'), [])
        last_order = self.rows('SELECT * FROM order_event ORDER BY id DESC LIMIT 1')[0]
        self.assertEqual((last_order['symbol'], last_order['category'], last_order['side'], last_order['position_side'],
                          last_order['reason'], last_order['result'], last_order['error']),
                         ('AAA/USDT', 'close', 'sell', 'LONG', 'close_all', 'dry', None))
        last_trade = self.rows('SELECT * FROM trade ORDER BY id DESC LIMIT 1')[0]
        self.assertEqual((last_trade['symbol'], last_trade['side'], last_trade['exit_reason']),
                         ('AAA/USDT', 'long', 'close_all'))
        self.assert_no_write()

    # ------------------------------------------------------------------ 06d
    def test_06d_switch_model_command_changes_memory_only(self):
        for target, mode_name in (('m2', 'NEW'), ('m1', 'ORIGINAL')):
            op_id, path = control_stub.write_command(BRIDGE, 'switch_model', model=target)
            self.assertEqual(self.command_thread.submit(self.runner.poll_once).result(timeout=120), 1, target)
            ack = H.read_json(os.path.join(self.control_reader.paths['acks'], op_id + '.json'))
            self.assertEqual((ack['kind'], ack['status'], ack['reason']), ('switch_model', 'ok', None), ack)
            self.assertEqual(dispatcher_module.engine_model(), target)
            self.assertEqual(fs.FEATURE_SWITCHES['running_model']['mode'], mode_name)
            self.assertEqual(self.state('model'), target)
            # D4 / contract section 11: persist=False in dry mode, the model file is not touched
            self.assertEqual((H.read_text(self.model_state_file), os.stat(self.model_state_file).st_mtime_ns),
                             self.model_state_before)
        self.assert_no_write()

    # ------------------------------------------------------------------ 07
    def test_07_no_write_reached_transport_and_nothing_written_elsewhere(self):
        self.assert_no_write()                                      # TV-28
        self.assertEqual(self.sim.unhandled, [])
        counts = self.sim.summary()['counts']
        self.assertEqual({key.split(' ')[0] for key in counts}, {'GET'}, counts)
        self.assertGreater(self.sim.count('GET', '/klines'), 0)
        self.assertGreater(self.sim.count('GET', '/ticker/24hr'), 0)   # dry fills and marks use the public ticker
        # nothing outside the evidence root: no recorded event, no connection attempt, no guard denial
        self.assertEqual(OUTSIDE, [])
        self.assertEqual(NETWORK, [])
        denied = [r for r in CAPTURE.records if 'OFFLINE:' in r[2]]
        self.assertEqual(denied, [])
        for name in os.listdir(os.path.dirname(self.own_log)):
            self.assertNotIn('OFFLINE:', H.read_text(os.path.join(os.path.dirname(self.own_log), name)), name)
        # inside the staged tree (TV-29 in the sandbox): only the dry root and the two kinds of runtime-state files
        after = _tree_snapshot()
        changed = sorted(k for k in set(after) | set(self.tree_before) if after.get(k) != self.tree_before.get(k))
        allowed = ('bit/data/dry/', 'data/runtime_state/instance_bit_multi.lock',
                   'data/runtime_state/risk_ledger_bit_multi_dry_')
        self.assertEqual([k for k in changed if not k.startswith(allowed)], [])
        self.assertTrue(any(k.startswith('bit/data/dry/bit_positions/') for k in changed))
        self.assertEqual((H.read_text(self.model_state_file), os.stat(self.model_state_file).st_mtime_ns),
                         self.model_state_before)                    # D4: persist=False
        self.assertEqual(json.loads(self.model_state_before[0])['running_model'], 'NEW')
        self.assertEqual(dispatcher_module.engine_model(), 'm1')
        # everything else the engine wrote is the bridge directory given to it
        for name in ('engine_dry.sqlite', 'engine_current.json', 'control'):
            self.assertTrue(os.path.exists(os.path.join(BRIDGE, name)), name)
        self.assertFalse(os.path.exists(multi_cfg.BRIDGE_DIR), 'the default bridge directory was created')
        # no engine module logged an error during the steps above
        engine_errors = [r for r in CAPTURE.records if r[0] >= logging.ERROR and r[1].startswith('bit.multi')]
        self.assertEqual(engine_errors, [])
        self.assertEqual(self.state('ledger_errors') or '0', '0')

    # ------------------------------------------------------------------ 08
    def test_08_one_symbol_klines_down_others_finish(self):
        self.sim.fail_klines('CCCUSDT')
        try:
            summary = self.cycle('running')
        finally:
            self.sim.clear_faults()
        self.assertEqual((summary['symbols'], summary['ok'], summary['errors'], summary['skipped']), (3, 2, 1, 0))
        per_symbol = self.symbol_rows(summary['cycle_id'])
        self.assertEqual((per_symbol['CCC/USDT']['action'], per_symbol['CCC/USDT']['error']), ('error', 'fetch_failed'))
        self.assertEqual((per_symbol['AAA/USDT']['action'], per_symbol['BBB/USDT']['action']), ('none', 'none'))
        self.assert_no_write()

    # ------------------------------------------------------------------ 09
    def test_09_http_429_starts_cooldown_and_next_cycle_skips(self):
        fault = self.sim.inject_http('/klines', status=429, times=1, retry_after=7)
        summary = self.cycle('running')
        self.assertEqual(fault['hits'], 1)
        self.assertTrue(self.pool.rate.limited(_now_ms()))
        self.assertGreaterEqual(summary['errors'] + summary['skipped'], 1)
        hits = self.rows("SELECT * FROM gate_event WHERE reason = 'rate_limit_hit'")
        self.assertEqual(len(hits), 1, hits)
        self.assertIn('DDoSProtection', hits[0]['detail'])
        self.assertEqual(self.state('rate_limited_until_ms'), str(self.pool.rate.until_ms))
        self.assertGreaterEqual(self.pool.rate.until_ms - _now_ms(), 50_000)    # max(60 s, Retry-After 7 s)
        before = self.sim.count('GET', '/klines')
        following = self.cycle('running')                           # D5: nothing is "managed" during the cooldown
        self.assertEqual((following['symbols'], following['skipped'], following['errors']), (3, 3, 0))
        rows = self.symbol_rows(following['cycle_id'])
        self.assertEqual({r['error'] for r in rows.values()}, {'rate_limited'})
        self.assertEqual(self.sim.count('GET', '/klines'), before)
        self.assert_no_write()

    # ------------------------------------------------------------------ 10
    def test_10_second_start_is_refused_while_lock_is_held(self):
        other = sim_multi.MultiSim(BASES)
        code = M.main(['--run-once', '--bridge-dir', os.path.join(EV, 'bridge_locked')], client_factory=other.client_factory)
        self.assertEqual(code, M.EXIT_LOCKED)                       # D3: this class holds the bit_multi lock
        self.assertEqual(other.factory_calls, [])
        self.assertFalse(os.path.exists(os.path.join(EV, 'bridge_locked')))


class P2SmokeZEntry(unittest.TestCase):
    """The start-up code of bit_multi_main itself (main -> _run), after the class above released the lock.

    main() is called in-process on the staged copy with the simulator's key-less client factory. The control
    files come from the stub (tick), so stub -> reader is covered too. Tests 01/02 use --run-once (no scheduler
    loop). Tests 03/04 use --max-cycles with the real main loop, heartbeat thread and command thread; only the
    loop's one-second sleep is replaced (see run_main_loop), so no test waits for a schedule time.
    """

    @classmethod
    def setUpClass(cls):
        cls.bridge = os.path.join(EV, 'bridge_entry')
        cls.sim = sim_multi.MultiSim(BASES)
        for base in BASES:
            cls.sim.set_path(base + 'USDT', TF_SHORT, 'down' if base == 'CCC' else 'cross_up')
            cls.sim.set_path(base + 'USDT', TF_LONG, 'up')
        cls.notices = []
        cls.stub = control_stub.StubServer(cls.bridge, symbols=[b + 'USDT' for b in BASES], log=cls.notices.append)
        del OUTSIDE[:], NETWORK[:]
        _RECORDING['on'] = True

    @classmethod
    def tearDownClass(cls):
        _RECORDING['on'] = False
        _write_json(os.path.join(EV, 'summary_entry.json'), {
            'sim': cls.sim.summary(), 'stub_notices': cls.notices, 'outside_events': OUTSIDE,
            'network_events': NETWORK})

    def rows(self, sql, args=()):
        uri = 'file:%s?mode=ro' % urllib.parse.quote(os.path.join(self.bridge, 'engine_dry.sqlite'))
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    @staticmethod
    def db_rows(bridge, sql, args=()):
        uri = 'file:%s?mode=ro' % urllib.parse.quote(os.path.join(bridge, 'engine_dry.sqlite'))
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    def run_main_loop(self, argv, steps, sim):
        """main() with its real scheduler loop. bit_multi_main's own reference to the `time` module is replaced
        for the call: each `time.sleep(1)` of the main loop runs the next scripted step instead of sleeping.
        A step fires the registered schedule jobs with schedule.run_all() - the jobs, the trigger closure and
        everything behind them are the engine's. If the loop is still running after the last step it is
        stopped with SIGTERM (the engine's own stop path) and the test fails."""
        pending, errors, calls = list(steps), [], [0]

        class LoopTime:
            def __getattr__(self, name):
                return getattr(time, name)

            def sleep(self, seconds):
                calls[0] += 1
                if pending and not errors:
                    step = pending.pop(0)
                    try:
                        step()
                    except Exception as exc:
                        errors.append(exc)
                        os.kill(os.getpid(), signal.SIGTERM)
                elif calls[0] > len(steps) + 2:
                    if not errors:
                        errors.append(AssertionError('the main loop did not end after the scripted steps'))
                    os.kill(os.getpid(), signal.SIGTERM)

        threads_before = set(threading.enumerate())
        real_time = M.time
        M.time = LoopTime()
        try:
            code = M.main(argv, client_factory=sim.client_factory)
        finally:
            M.time = real_time
        if errors:
            raise errors[0]
        self.assertEqual([t.name for t in set(threading.enumerate()) - threads_before if t.is_alive()], [])
        self.assertEqual(M.schedule.jobs, [])
        return code

    def test_01_live_mode_is_refused_with_stub_settings(self):
        written = self.stub.tick()
        self.assertEqual(written['settings']['gate'], 'stopped')
        self.assertFalse(written['settings']['live_confirm'])
        code = M.main(['--mode', 'live', '--bridge-dir', self.bridge], client_factory=self.sim.client_factory)
        self.assertEqual(code, M.EXIT_REFUSED)                      # D1
        self.assertEqual(self.sim.factory_calls, [], 'a client was built although live mode was refused')
        self.assertFalse(os.path.exists(os.path.join(self.bridge, 'engine.sqlite')))
        self.assertFalse(os.path.exists(os.path.join(self.bridge, 'engine_current.json')))
        code = M.main(['--mode', 'live', '--run-once', '--bridge-dir', self.bridge],
                      client_factory=self.sim.client_factory)
        self.assertEqual(code, M.EXIT_REFUSED)                      # D1: --run-once is dry only
        self.assertEqual(self.sim.factory_calls, [])

    def test_02_main_run_once_dry(self):
        self.stub.tick()
        cwd, threads_before = os.getcwd(), set(threading.enumerate())
        code = M.main(['--run-once', '--timeframe', TF_SHORT, '--bridge-dir', self.bridge],
                      client_factory=self.sim.client_factory)
        self.assertEqual(code, M.EXIT_OK)
        self.assertEqual(os.getcwd(), cwd)
        left = [t.name for t in set(threading.enumerate()) - threads_before if t.is_alive()]
        self.assertEqual(left, [], 'engine threads still alive after main() returned')
        self.assertEqual(self.sim.factory_calls, [False] * (multi_cfg.WORKERS + multi_cfg.POOL_EXTRA_CLIENTS))
        pointer = H.read_json(os.path.join(self.bridge, 'engine_current.json'))
        self.assertEqual((pointer['mode'], pointer['db_file'], pointer['pid']), ('dry', 'engine_dry.sqlite', os.getpid()))
        state = {r['key']: r['value'] for r in self.rows('SELECT key, value FROM engine_state')}
        self.assertEqual(state['boot_id'], pointer['boot_id'])
        selfcheck = json.loads(state['selfcheck'])
        self.assertEqual({k: v for k, v in selfcheck.items() if not v['ok']}, {})
        self.assertEqual(sorted(selfcheck), sorted(M.SelfCheck.ITEMS))
        cycles = self.rows('SELECT * FROM cycle')
        self.assertEqual(len(cycles), 1, cycles)
        self.assertEqual((cycles[0]['symbols'], cycles[0]['ok'], cycles[0]['errors'], cycles[0]['skipped'],
                          cycles[0]['opens'], cycles[0]['timeframe'], cycles[0]['mode'], cycles[0]['note']),
                         (3, 3, 0, 0, 0, TF_SHORT, 'dry', None))
        self.assertEqual(sorted(r['symbol'] for r in self.rows('SELECT symbol FROM symbol_cycle')), sorted(SYMBOLS))
        self.assertEqual(self.rows('SELECT * FROM order_event'), [])
        self.assertEqual(state.get('gate_armed'), '1')              # the stub's 'stopped' was seen at start (D15)
        self.assertEqual(self.sim.writes, [])
        self.assertEqual(self.sim.signed, 0)
        self.assertEqual(self.sim.unhandled, [])
        self.assertEqual(OUTSIDE, [])
        self.assertEqual(NETWORK, [])
        # the lock was released: this process can take it again
        with single_instance(multi_cfg.LOCK_NAME):
            pass
        # TV-27 stand-in: the stub's next tick sees the engine's boot id and writes gate=stopped; only a later
        # `set gate=running` reopens it
        self.assertEqual(self.stub.tick()['settings']['gate'], 'stopped')
        control_stub.update_overrides(self.bridge, control_stub.parse_assignments(['gate=running']))
        self.assertEqual(self.stub.tick()['settings']['gate'], 'running')
        # D15: a restarted engine that only ever sees 'running' must not open. CCC now crosses upward
        # (its previous value was saved below zero by the first run).
        self.sim.set_path('CCCUSDT', TF_SHORT, 'cross_up')
        self.sim.set_price('CCCUSDT', self.sim.last_close('CCCUSDT', TF_SHORT))
        code = M.main(['--run-once', '--timeframe', TF_SHORT, '--bridge-dir', self.bridge],
                      client_factory=self.sim.client_factory)
        self.assertEqual(code, M.EXIT_OK)
        cycles = self.rows('SELECT * FROM cycle ORDER BY cycle_id')
        self.assertEqual(len(cycles), 2)
        crossing = self.rows("SELECT * FROM symbol_cycle WHERE cycle_id = ? AND symbol = 'CCC/USDT'",
                             (cycles[1]['cycle_id'],))
        self.assertEqual([(r['signal'], r['action'], r['permit'], r['permit_reason']) for r in crossing],
                         [('LONG', 'none', 'denied', 'gate_closed')])
        self.assertEqual(self.rows('SELECT * FROM order_event'), [])
        self.assertEqual(self.rows('SELECT * FROM position'), [])
        state = {r['key']: r['value'] for r in self.rows('SELECT key, value FROM engine_state')}
        self.assertEqual(state.get('gate_armed'), '0')
        self.assertNotEqual(state['boot_id'], pointer['boot_id'])
        self.assertEqual(self.stub.tick()['settings']['gate'], 'stopped')      # new boot id seen again
        self.assertEqual(self.sim.writes, [])
        self.assertEqual(self.sim.signed, 0)
        self.assertEqual(OUTSIDE, [])

    def test_03_main_loop_scheduled_cycle_opens_then_command_thread_closes(self):
        """The whole entry: schedule job -> trigger -> run_cycle -> original strategy opens (after D15 arming),
        then the engine's own command thread executes a close_all written by the stub."""
        bridge = self.bridge
        self.assertEqual(self.stub.tick()['settings']['gate'], 'stopped')   # what this start will read: arms (D15)
        cycles_before = len(self.db_rows(bridge, 'SELECT cycle_id FROM cycle'))
        orders_before = len(self.db_rows(bridge, 'SELECT id FROM order_event'))
        # CCC: previous value above zero (saved by test_02), now below, long trend down -> SHORT crossing
        self.sim.set_path('CCCUSDT', TF_LONG, 'down')
        self.sim.set_path('CCCUSDT', TF_SHORT, 'cross_down')
        price = self.sim.last_close('CCCUSDT', TF_SHORT)
        self.sim.set_price('CCCUSDT', price)
        seen = {}

        def open_gate_fire_and_close():
            seen['jobs'] = len(M.schedule.jobs)
            self.assertEqual(self.stub.tick()['settings']['gate'], 'stopped')       # stub saw this boot id
            control_stub.update_overrides(bridge, control_stub.parse_assignments(['gate=running']))
            self.assertEqual(self.stub.tick()['settings']['gate'], 'running')
            M.schedule.run_all()                                                    # the scheduled moment
            seen['record'] = dispatcher_module.read_position_record(multi_cfg.DRY_DATA_ROOT, 'short', 'CCC/USDT')
            seen['orders'] = self.db_rows(bridge, 'SELECT * FROM order_event ORDER BY id')[orders_before:]
            seen['positions'] = self.db_rows(bridge, 'SELECT * FROM position')
            self.stub.tick()
            op_id, _path = control_stub.write_command(bridge, 'close_all')
            seen['ack'] = control_stub.wait_for_ack(bridge, op_id, 30)              # the command thread polls every 2 s

        code = self.run_main_loop(['--max-cycles', '1', '--bridge-dir', bridge], [open_gate_fire_and_close], self.sim)
        self.assertEqual(code, M.EXIT_OK)
        self.assertGreater(seen['jobs'], 0)
        cycles = self.db_rows(bridge, 'SELECT * FROM cycle ORDER BY cycle_id')
        self.assertEqual(len(cycles), cycles_before + 1)
        cycle = cycles[-1]
        self.assertEqual((cycle['program'], cycle['timeframe'], cycle['symbols'], cycle['ok'], cycle['errors'],
                          cycle['opens'], cycle['closes'], cycle['mode']), ('short', TF_SHORT, 3, 3, 0, 1, 0, 'dry'))
        row = self.db_rows(bridge, "SELECT * FROM symbol_cycle WHERE cycle_id = ? AND symbol = 'CCC/USDT'",
                           (cycle['cycle_id'],))[0]
        self.assertEqual((row['signal'], row['action'], row['permit'], row['error']), ('SHORT', 'open', 'granted', None))
        self.assertEqual(seen['record']['side'], 'short')
        self.assertEqual([(o['symbol'], o['category'], o['side'], o['position_side'], o['reason'], o['result'],
                           o['error']) for o in seen['orders']],
                         [('CCC/USDT', 'open', 'sell', 'SHORT', 'signal', 'dry', None)])
        self.assertAlmostEqual(seen['orders'][0]['avg_price'], price, places=6)
        self.assertEqual([(p['symbol'], p['side'], p['program']) for p in seen['positions']],
                         [('CCC/USDT', 'short', 'short')])
        # the command thread of the running engine closed it
        self.assertIsNotNone(seen['ack'], 'no ack from the engine command thread within 30 s')
        self.assertEqual((seen['ack']['kind'], seen['ack']['status'], seen['ack']['mode']), ('close_all', 'ok', 'dry'))
        self.assertEqual([(e['symbol'], e['side'], e['result']) for e in seen['ack']['per_position']],
                         [('CCCUSDT', 'short', 'closed')])
        self.assertEqual(dispatcher_module.held_symbols(multi_cfg.DRY_DATA_ROOT, 'short'), set())
        self.assertEqual(self.db_rows(bridge, 'SELECT * FROM position'), [])
        state = {r['key']: r['value'] for r in self.db_rows(bridge, 'SELECT key, value FROM engine_state')}
        self.assertEqual((state.get('gate_armed'), state.get('mode'), state.get('program')), ('1', 'dry', 'short'))
        self.assertEqual((self.sim.writes, self.sim.signed, self.sim.unhandled), ([], 0, []))
        self.assertEqual((OUTSIDE, NETWORK), ([], []))

    def test_04_long_program_one_cycle_through_main_loop(self):
        """--program long (D8): the long entry run_long_term_strategy per symbol, on the long timeframe."""
        bridge = os.path.join(EV, 'bridge_long')
        sim = sim_multi.MultiSim(BASES)
        for base in BASES:
            sim.set_path(base + 'USDT', TF_LONG, 'down')
            sim.set_path(base + 'USDT', TF_SHORT, 'down')
        notices = []
        stub = control_stub.StubServer(bridge, symbols=[b + 'USDT' for b in BASES], log=notices.append)
        control_stub.update_overrides(bridge, control_stub.parse_assignments(['long_program=true']))
        first = stub.tick()['settings']
        self.assertEqual((first['gate'], first['long_program']), ('stopped', True))
        seen = {}

        def open_gate_fire_and_close():
            self.assertEqual(stub.tick()['settings']['gate'], 'stopped')
            control_stub.update_overrides(bridge, control_stub.parse_assignments(['gate=running']))
            self.assertEqual(stub.tick()['settings']['gate'], 'running')
            # the long engine compares the last two candles: one candle 2 % up turns DMR6 from below to above zero
            sim.set_path('AAAUSDT', TF_LONG, 'cross_up')
            sim.set_price('AAAUSDT', sim.last_close('AAAUSDT', TF_LONG))
            M.schedule.run_all()
            seen['record'] = dispatcher_module.read_position_record(multi_cfg.DRY_DATA_ROOT, 'long', 'AAA/USDT')
            seen['held'] = dispatcher_module.held_symbols(multi_cfg.DRY_DATA_ROOT, 'long')
            stub.tick()
            op_id, _path = control_stub.write_command(bridge, 'close_all')
            seen['ack'] = control_stub.wait_for_ack(bridge, op_id, 30)

        try:
            code = self.run_main_loop(['--program', 'long', '--max-cycles', '1', '--bridge-dir', bridge],
                                      [open_gate_fire_and_close], sim)
        finally:
            _write_json(os.path.join(EV, 'summary_long.json'), {'sim': sim.summary(), 'stub_notices': notices,
                                                                'ack': seen.get('ack')})
        self.assertEqual(code, M.EXIT_OK)
        state = {r['key']: r['value'] for r in self.db_rows(bridge, 'SELECT key, value FROM engine_state')}
        self.assertEqual((state.get('program'), state.get('mode'), state.get('gate_armed')), ('long', 'dry', '1'))
        selfcheck = json.loads(state['selfcheck'])
        self.assertEqual({k: v for k, v in selfcheck.items() if not v['ok']}, {})
        cycles = self.db_rows(bridge, 'SELECT * FROM cycle')
        self.assertEqual([(c['program'], c['timeframe'], c['symbols'], c['ok'], c['errors'], c['skipped'], c['mode'])
                          for c in cycles], [('long', TF_LONG, 3, 3, 0, 0, 'dry')])
        rows = {r['symbol']: r for r in self.db_rows(bridge, 'SELECT * FROM symbol_cycle')}
        self.assertEqual(sorted(rows), sorted(SYMBOLS))
        for symbol, row in rows.items():
            self.assertEqual((row['program'], row['timeframe'], row['error']), ('long', TF_LONG, None), symbol)
            self.assertIsNotNone(row['dmr'], symbol)
        aaa = rows['AAA/USDT']
        self.assertEqual((aaa['signal'], aaa['action'], aaa['permit']), ('LONG', 'open', 'granted'))
        self.assertLess(aaa['prev_dmr'], 0)
        self.assertGreater(aaa['dmr'], 0)
        self.assertEqual(seen['record']['side'], 'long')
        self.assertIn('AAA/USDT', seen['held'])
        orders = self.db_rows(bridge, 'SELECT * FROM order_event ORDER BY id')
        self.assertEqual((orders[0]['symbol'], orders[0]['category'], orders[0]['side'], orders[0]['position_side'],
                          orders[0]['reason'], orders[0]['result'], orders[0]['error']),
                         ('AAA/USDT', 'open', 'buy', 'LONG', 'signal', 'dry', None))
        self.assertEqual({o['result'] for o in orders}, {'dry'})
        self.assertIsNotNone(seen['ack'], 'no ack from the engine command thread within 30 s')
        self.assertEqual((seen['ack']['kind'], seen['ack']['status']), ('close_all', 'ok'), seen['ack'])
        self.assertIn(('AAAUSDT', 'long', 'closed'),
                      [(e['symbol'], e['side'], e['result']) for e in seen['ack']['per_position']])
        self.assertEqual(dispatcher_module.held_symbols(multi_cfg.DRY_DATA_ROOT, 'long'), set())
        self.assertEqual(self.db_rows(bridge, 'SELECT * FROM position'), [])
        self.assertTrue(os.path.isfile(multi_cfg.multi_log_file('long', True)))
        self.assertEqual((sim.writes, sim.signed, sim.unhandled), ([], 0, []))
        self.assertEqual((OUTSIDE, NETWORK), ([], []))

    def test_05_staged_entry_started_as_a_script(self):
        """Script mode, the way bit/start_bit_multi.sh starts the entry: `python bit/bit_multi_main.py ...`
        (module __main__, sys.path[0] = <tree>/bit). Always the STAGED copy, as a child of this sandboxed
        process: the kernel network block and the path guard are inherited. With no network the default
        client factory's load_markets fails, so the engine must stop with exit code 1 before any cycle."""
        script = os.path.join(TREE, 'bit', 'bit_multi_main.py')
        self.assertTrue(H.inside_sandbox(script))

        def start(*args):
            return subprocess.run([sys.executable, script] + list(args), cwd=TREE, env=dict(os.environ),
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=300)

        out = start('--help')
        self.assertEqual(out.returncode, M.EXIT_OK, out.stdout[-3000:])
        self.assertIn('--max-cycles', out.stdout)
        out = start('--mode', 'live', '--run-once')
        self.assertEqual(out.returncode, M.EXIT_REFUSED, out.stdout[-3000:])
        bridge = os.path.join(EV, 'bridge_script')          # new, empty: no settings file (allowed in dry mode)
        out = start('--run-once', '--timeframe', TF_SHORT, '--bridge-dir', bridge)
        with open(os.path.join(EV, 'script_run_once.log'), 'w', encoding='utf-8') as handle:
            handle.write(out.stdout)
        self.assertEqual(out.returncode, M.EXIT_ERROR, out.stdout[-3000:])
        self.assertNotIn('ModuleNotFoundError', out.stdout)
        self.assertNotIn('ImportError', out.stdout)
        self.assertNotIn('OFFLINE:', out.stdout)                    # the path guard denied nothing
        self.assertIn('exchangeInfo', out.stdout)                   # it failed where expected: load_markets
        pointer = H.read_json(os.path.join(bridge, 'engine_current.json'))
        self.assertEqual((pointer['mode'], pointer['db_file']), ('dry', 'engine_dry.sqlite'))
        self.assertNotEqual(pointer['pid'], os.getpid())
        self.assertEqual(self.db_rows(bridge, 'SELECT * FROM cycle'), [])
        self.assertEqual(self.db_rows(bridge, 'SELECT * FROM order_event'), [])
        state = {r['key']: r['value'] for r in self.db_rows(bridge, 'SELECT key, value FROM engine_state')}
        self.assertEqual((state.get('mode'), state.get('program')), ('dry', 'short'))
        self.assertFalse(os.path.exists(multi_cfg.BRIDGE_DIR))
        with single_instance(multi_cfg.LOCK_NAME):                  # the child released the lock
            pass


class P2SmokeZZSelfCheckRerun(unittest.TestCase):
    """D25 (contract section 19): the main loop re-runs the self-check and publishes it (engine_state.selfcheck)
    without waiting for a cycle, (a) once when settings AND watchlist have first been read, (b) once per
    kernel_boot_id not seen before. Runs after P2SmokeZEntry (class name order).

    Tests 01-03 run the staged main() with its real main loop, heartbeat thread and command thread, in dry mode
    (see P2SmokeZEntry.run_main_loop: each one-second sleep of the loop runs the next scripted step). For the
    duration of a test the scheduler's run_pending is replaced by a counter, so NO cycle can start even if the
    wall clock passes a schedule time: every SelfCheck.refresh call seen here is a D25 re-run, and one
    run_pending call is one pass of the main loop (= one second of a real engine). Test 04 calls
    SelfCheck.poll directly on a SelfCheck object with a real reader and ledger.
    """
    maxDiff = None
    LIST = [b + 'USDT' for b in BASES]
    run_main_loop = P2SmokeZEntry.run_main_loop
    db_rows = staticmethod(P2SmokeZEntry.db_rows)

    @classmethod
    def setUpClass(cls):
        cls.sim = sim_multi.MultiSim(BASES)
        cls.evidence = {}
        del OUTSIDE[:], NETWORK[:]
        _RECORDING['on'] = True

    @classmethod
    def tearDownClass(cls):
        _RECORDING['on'] = False
        _write_json(os.path.join(EV, 'summary_d25.json'), {
            'tests': cls.evidence, 'sim': cls.sim.summary(), 'outside_events': OUTSIDE, 'network_events': NETWORK})

    @contextlib.contextmanager
    def observed(self, fail_first=False):
        """seen = {'refresh': [kernel_boot_id of every SelfCheck.refresh call], 'log': [(level, text, has
        traceback) of bit.multi.main], 'loops': passes of the main loop}. fail_first: the first refresh call raises."""
        seen = {'refresh': [], 'log': [], 'loops': 0}
        real_refresh, real_schedule = M.SelfCheck.refresh, M.schedule

        def refresh(selfcheck, settings, watchlist):
            seen['refresh'].append(getattr(settings, 'kernel_boot_id', None))
            if fail_first and len(seen['refresh']) == 1:
                raise RuntimeError('D25 test: failure injected inside the re-run')
            return real_refresh(selfcheck, settings, watchlist)

        class NoCycle:
            def __getattr__(self, name):
                return getattr(real_schedule, name)

            def run_pending(self):
                seen['loops'] += 1

        handler = logging.Handler(level=logging.INFO)
        handler.emit = lambda record: seen['log'].append(
            (record.levelno, record.getMessage()[:300], bool(record.exc_info)))
        logger = logging.getLogger('bit.multi.main')
        M.SelfCheck.refresh, M.schedule = refresh, NoCycle()
        logger.addHandler(handler)
        try:
            yield seen
        finally:
            logger.removeHandler(handler)
            M.SelfCheck.refresh, M.schedule = real_refresh, real_schedule

    def published(self, bridge):
        """(items, updated_ms) of engine_state.selfcheck, read the way the WebUI kernel reads the ledger."""
        rows = self.db_rows(bridge, "SELECT value, updated_ms FROM engine_state WHERE key = 'selfcheck'")
        self.assertEqual(len(rows), 1)
        return json.loads(rows[0]['value']), rows[0]['updated_ms']

    @staticmethod
    def failing(items):
        return {name: item['detail'] for name, item in items.items() if not item['ok']}

    @staticmethod
    def d25_lines(seen, level=logging.INFO):
        return [text for lvl, text, _tb in seen['log'] if lvl == level and 'D25' in text]

    def new_kernel(self, bridge, model, *others):
        """A stub 'kernel' with a kernel_boot_id different from the given ones (the id carries the start ms)."""
        while True:
            stub = control_stub.StubServer(bridge, model=model, symbols=self.LIST, log=lambda text: None)
            if all(stub.boot_id != other.boot_id for other in others):
                return stub
            time.sleep(0.002)

    @staticmethod
    def stop_engine():
        os.kill(os.getpid(), signal.SIGTERM)        # the engine's own stop path: the loop ends after this pass

    def assert_clean(self, bridge):
        self.assertEqual(self.db_rows(bridge, 'SELECT * FROM cycle'), [], 'a cycle started')
        self.assertEqual(self.db_rows(bridge, 'SELECT * FROM order_event'), [])
        self.assertEqual((self.sim.writes, self.sim.signed, self.sim.unhandled), ([], 0, []))
        self.assertEqual((OUTSIDE, NETWORK), ([], []))

    # ------------------------------------------------------------------ 01  trigger (a)
    def test_01_bridge_files_appear_after_start(self):
        """Engine started before the kernel: bridge_dir and model_agreement fail. The files appear -> after ONE
        pass of the main loop, with no cycle, the published self-check passes. Identical reads: nothing more."""
        bridge = os.path.join(EV, 'bridge_d25_first')
        self.assertFalse(os.path.exists(bridge))
        model = dispatcher_module.engine_model()    # no settings at start: the dry engine keeps this model (D4)
        self.assertIn(model, ('m1', 'm2'))
        kernel = self.new_kernel(bridge, model)
        self.assertFalse(os.path.exists(os.path.join(bridge, 'control')))       # the stub has written nothing yet
        got = {}
        with self.observed() as seen:
            def bridge_appears():
                got['before'], got['stamp_before'] = self.published(bridge)
                self.assertEqual(seen['refresh'], [])
                got['loops'], got['t0'] = seen['loops'], time.monotonic()
                kernel.tick()                                                   # settings.json + watchlist.json

            def after_one_pass():
                got['passes'], got['seconds'] = seen['loops'] - got['loops'], time.monotonic() - got['t0']
                got['after'], got['stamp_after'] = self.published(bridge)
                self.assertEqual(seen['refresh'], [kernel.boot_id])
                kernel.tick()                                                   # same kernel, rewritten files

            def same_again():
                self.assertEqual(seen['refresh'], [kernel.boot_id])
                kernel.tick()

            def stop():
                got['end'], got['stamp_end'] = self.published(bridge)
                self.stop_engine()

            code = self.run_main_loop(['--bridge-dir', bridge],
                                      [bridge_appears, after_one_pass, same_again, same_again, stop], self.sim)
        type(self).evidence['test_01'] = {'got': got, 'seen': seen}
        self.assertEqual(code, M.EXIT_OK)
        self.assertEqual(self.failing(got['before']),
                         {'bridge_dir': 'settings_never_read,watchlist_never_read',
                          'model_agreement': 'settings_never_read'})
        self.assertEqual(self.failing(got['after']), {})
        self.assertEqual(sorted(got['after']), sorted(M.SelfCheck.ITEMS))
        self.assertEqual(got['passes'], 1)                          # the very next pass = the next second
        self.assertLess(got['seconds'], 5.0)
        self.assertGreaterEqual(got['stamp_after'], got['stamp_before'])
        self.assertEqual(seen['refresh'], [kernel.boot_id])         # exactly one re-run in the engine's life so far
        self.assertEqual((got['end'], got['stamp_end']), (got['after'], got['stamp_after']))   # nothing republished
        self.assertEqual(len(self.d25_lines(seen)), 1, seen['log'])
        self.assertIn('first_read', self.d25_lines(seen)[0])
        self.assertEqual(self.d25_lines(seen, logging.ERROR), [])
        self.assertGreaterEqual(seen['loops'], 5)
        self.assert_clean(bridge)

    # ------------------------------------------------------------------ 02  trigger (b)
    def test_02_kernel_boot_id_change_reruns_exactly_once(self):
        """Bridge present at start (trigger (a) never fires). A new kernel_boot_id -> exactly one re-run; the same
        id again, and flapping back to ids already seen, -> none; a third id -> one more."""
        bridge = os.path.join(EV, 'bridge_d25_boot')
        first = self.new_kernel(bridge, 'm1')
        first.tick()
        made, got = {}, {}
        with self.observed() as seen:
            def same_kernel():
                got['start'], got['stamp_start'] = self.published(bridge)
                self.assertEqual(seen['refresh'], [])
                first.tick()

            def kernel_restarts():
                self.assertEqual(seen['refresh'], [])               # identical reads: no re-run, (a) not needed
                made['second'] = self.new_kernel(bridge, 'm1', first)
                made['second'].tick()

            def second_again():
                self.assertEqual(seen['refresh'], [made['second'].boot_id])
                got['restart'], got['stamp_restart'] = self.published(bridge)
                made['second'].tick()

            def flap_to_first():
                self.assertEqual(seen['refresh'], [made['second'].boot_id])
                first.tick()

            def flap_to_second():
                self.assertEqual(seen['refresh'], [made['second'].boot_id])
                made['second'].tick()

            def third_kernel():
                self.assertEqual(seen['refresh'], [made['second'].boot_id])
                made['third'] = self.new_kernel(bridge, 'm1', first, made['second'])
                made['third'].tick()

            def stop():
                self.assertEqual(seen['refresh'], [made['second'].boot_id, made['third'].boot_id])
                self.stop_engine()

            code = self.run_main_loop(['--bridge-dir', bridge],
                                      [same_kernel, kernel_restarts, second_again, flap_to_first, flap_to_second,
                                       flap_to_first, flap_to_second, third_kernel, stop], self.sim)
        type(self).evidence['test_02'] = {'got': got, 'seen': seen,
                                          'boot_ids': [first.boot_id] + [made[k].boot_id for k in sorted(made)]}
        self.assertEqual(code, M.EXIT_OK)
        self.assertEqual(self.failing(got['start']), {})
        self.assertEqual(self.failing(got['restart']), {})
        self.assertGreaterEqual(got['stamp_restart'], got['stamp_start'])
        self.assertEqual(seen['refresh'], [made['second'].boot_id, made['third'].boot_id])
        lines = self.d25_lines(seen)
        self.assertEqual(len(lines), 2, seen['log'])
        self.assertTrue(all('kernel_boot_id' in line and 'first_read' not in line for line in lines), lines)
        self.assertEqual(self.d25_lines(seen, logging.ERROR), [])
        self.assert_clean(bridge)

    # ------------------------------------------------------------------ 03  a failure inside the re-run
    def test_03_failure_inside_the_rerun_is_swallowed_and_logged(self):
        """The re-run raises: logged with its traceback, not retried, the main loop and the command thread go on;
        the next trigger (a kernel restart) re-runs normally and the published self-check passes."""
        bridge = os.path.join(EV, 'bridge_d25_error')
        self.assertFalse(os.path.exists(bridge))
        model = dispatcher_module.engine_model()
        kernel = self.new_kernel(bridge, model)
        made, got = {}, {}
        with self.observed(fail_first=True) as seen:
            def bridge_appears():
                got['before'], got['stamp_before'] = self.published(bridge)
                kernel.tick()

            def after_the_failure():
                self.assertEqual(seen['refresh'], [kernel.boot_id])         # tried once; it raised
                got['failed'], got['stamp_failed'] = self.published(bridge)
                got['threads'] = sorted(t.name for t in threading.enumerate()
                                        if t.is_alive() and t.name.startswith('bit-multi-'))
                op_id, _path = control_stub.write_command(bridge, 'close_all')
                got['ack'] = control_stub.wait_for_ack(bridge, op_id, 30)   # the command thread still works
                kernel.tick()

            def not_retried():
                self.assertEqual(seen['refresh'], [kernel.boot_id])
                kernel.tick()

            def kernel_restarts():
                self.assertEqual(seen['refresh'], [kernel.boot_id])
                made['second'] = self.new_kernel(bridge, model, kernel)
                made['second'].tick()

            def stop():
                got['end'], got['stamp_end'] = self.published(bridge)
                self.stop_engine()

            code = self.run_main_loop(['--bridge-dir', bridge],
                                      [bridge_appears, after_the_failure, not_retried, not_retried, kernel_restarts,
                                       stop], self.sim)
        type(self).evidence['test_03'] = {'got': got, 'seen': seen}
        self.assertEqual(code, M.EXIT_OK)                           # the engine ran on and stopped normally
        self.assertEqual(sorted(self.failing(got['before'])), ['bridge_dir', 'model_agreement'])
        self.assertEqual((got['failed'], got['stamp_failed']), (got['before'], got['stamp_before']))  # not published
        errors = [(text, tb) for lvl, text, tb in seen['log'] if lvl == logging.ERROR and 'D25' in text]
        self.assertEqual(len(errors), 1, seen['log'])
        self.assertTrue(errors[0][1], 'the failure was logged without its traceback')
        self.assertEqual(got['threads'], ['bit-multi-commands', 'bit-multi-heartbeat'])
        self.assertIsNotNone(got['ack'], 'no ack from the engine command thread within 30 s')
        self.assertEqual((got['ack']['kind'], got['ack']['status'], got['ack']['mode']), ('close_all', 'ok', 'dry'))
        self.assertEqual(seen['refresh'], [kernel.boot_id, made['second'].boot_id])
        self.assertEqual(self.failing(got['end']), {})
        self.assertEqual(len(self.d25_lines(seen)), 1, seen['log'])  # only the second re-run reported a result
        self.assert_clean(bridge)

    # ------------------------------------------------------------------ 04  the rules, on the object
    def test_04_poll_rules_on_the_selfcheck_object(self):
        reader = ControlReader(os.path.join(EV, 'd25_unit', 'bridge'), None)
        for key in ('root', 'control', 'commands', 'commands_done', 'acks'):    # as bit_multi_main._run does
            os.makedirs(reader.paths[key], exist_ok=True)
        ledger = EngineLedger(reader.paths['db_dry'], 'dry', None)
        self.addCleanup(ledger.close)
        ledger.start('d25unit', os.getpid(), 'short')
        write_pointer(reader.paths['root'], 'dry', reader.paths['db_dry'], 'd25unit', os.getpid(), None)
        model = dispatcher_module.engine_model()
        settings_file, watchlist_file = reader.paths['settings'], reader.paths['watchlist']

        def write_settings(boot_id, **fields):
            doc = {'written_ms': _now_ms(), 'settings_version': 1, 'gate': 'stopped', 'model': model,
                   'trade_notional_usdt': NOTIONAL, 'capital_usdt': None, 'timeframe_short': TF_SHORT,
                   'timeframe_long': TF_LONG, 'max_symbols': 30, 'leverage_cap': 10, 'live_confirm': False,
                   'long_program': False, 'kernel_boot_id': boot_id}
            doc.update(fields)
            _write_json(settings_file, doc)
            return reader.read_settings()

        def write_watchlist():
            now = _now_ms()
            _write_json(watchlist_file, {
                'written_ms': now, 'valid': True, 'reason': None,
                'business_date': datetime.fromtimestamp(now / 1000, tz=timezone.utc).strftime('%Y-%m-%d'),
                'valid_until_ms': now + 3600_000,
                'members': [{'symbol': 'AAAUSDT', 'first_selected_ms': now, 'direction': 'LONG', 'score': 1.0}]})

        def new_check():
            # dry mode: no item touches the pool. single_instance fails here (this test does not hold the engine
            # lock), which is why the assertions below look at the two items D25 is about.
            return M.SelfCheck('dry', 'short', None, ledger, reader, None)

        def two(check):
            return {name: check.items[name] for name in ('bridge_dir', 'model_agreement')}

        # ---- nothing readable: no trigger; a malformed settings file: no trigger
        check = new_check()
        check.run_startup()
        self.assertEqual(two(check), {'bridge_dir': {'ok': False, 'detail': 'settings_never_read,watchlist_never_read'},
                                      'model_agreement': {'ok': False, 'detail': 'settings_never_read'}})
        self.assertFalse(check.poll(reader.read_settings()))
        self.assertFalse(check.poll(write_settings('k1', gate='half-open')))
        self.assertEqual(check.reruns, 0)
        # ---- settings alone: the first id is only remembered (not a change), (a) waits for the watchlist
        for _ in range(3):
            self.assertFalse(check.poll(write_settings('k1')))
        self.assertEqual((check.reruns, check.ok), (0, False))
        # ---- kernel restart while the watchlist is still missing: (b) fires once; bridge_dir keeps failing
        self.assertTrue(check.poll(write_settings('k2')))
        self.assertFalse(check.poll(write_settings('k2')))
        self.assertEqual(check.reruns, 1)
        self.assertEqual(two(check), {'bridge_dir': {'ok': False, 'detail': 'watchlist_never_read'},
                                      'model_agreement': {'ok': True, 'detail': ''}})
        # ---- the watchlist appears: (a) fires once, both items pass and are in the ledger
        write_watchlist()
        self.assertTrue(check.poll(write_settings('k2')))
        self.assertEqual(check.reruns, 2)
        self.assertEqual(two(check), {'bridge_dir': {'ok': True, 'detail': ''},
                                      'model_agreement': {'ok': True, 'detail': ''}})
        stored = json.loads(ledger.get_state('selfcheck'))
        self.assertEqual({name: stored[name] for name in two(check)}, two(check))
        # ---- identical reads, and ids seen before (k1, k2 flapping): never again
        for boot_id in ('k2', 'k2', 'k1', 'k2', 'k1', 'k2'):
            self.assertFalse(check.poll(write_settings(boot_id)), boot_id)
        self.assertEqual(check.reruns, 2)

        # ---- bridge read at start-up: (a) is not needed; a cycle that already saw the new id leaves nothing to do
        check = new_check()
        check.run_startup()
        self.assertFalse(check.poll(write_settings('k2')))
        check.refresh(write_settings('k3'), reader.read_watchlist())            # what a cycle start does
        self.assertFalse(check.poll(reader.read_settings()))
        self.assertTrue(check.poll(write_settings('k4')))                       # the next unseen id: once
        self.assertFalse(check.poll(write_settings('k3')))
        self.assertEqual(check.reruns, 1)

        # ---- engine_lock busy (a switch_model command is changing the model): nothing consumed, done next second
        check, lock = new_check(), threading.Lock()
        settings = write_settings('k4')
        lock.acquire()
        try:
            for _ in range(3):
                self.assertFalse(check.poll(settings, lock))
            self.assertEqual((check.reruns, check.items), (0, {}))
        finally:
            lock.release()
        self.assertTrue(check.poll(settings, lock))
        self.assertTrue(lock.acquire(blocking=False), 'poll left engine_lock held')
        lock.release()
        self.assertFalse(check.poll(settings, lock))
        self.assertEqual((check.reruns, two(check)['bridge_dir']['ok']), (1, True))

        # ---- hard bound: at most _BOOT_IDS_MAX ids are remembered; after that no id change re-runs anything
        check, real_max = new_check(), M._BOOT_IDS_MAX
        check.run_startup()                                                     # sees k4
        M._BOOT_IDS_MAX = 3
        try:
            fired = [check.poll(write_settings('n%d' % i)) for i in range(10)]
        finally:
            M._BOOT_IDS_MAX = real_max
        self.assertEqual(fired, [True, True] + [False] * 8)                     # k4 + 2 new ids = 3 remembered
        self.assertEqual((check.reruns, len(check._boot_ids)), (2, 3))

        # ---- a failure inside the re-run: swallowed, logged with traceback, not retried; lock released
        records = []
        handler = logging.Handler(level=logging.ERROR)
        handler.emit = lambda record: records.append((record.getMessage()[:200], bool(record.exc_info)))
        logger = logging.getLogger('bit.multi.main')
        logger.addHandler(handler)
        try:
            check, lock = new_check(), threading.Lock()

            def broken_refresh(settings, watchlist):
                raise RuntimeError('D25 test: failure injected inside the re-run')

            check.refresh = broken_refresh
            settings = write_settings('k9')
            self.assertFalse(check.poll(settings, lock))
            self.assertFalse(check.poll(settings, lock))
            self.assertEqual(check.reruns, 1)                                   # tried once, never again
            self.assertTrue(lock.acquire(blocking=False), 'poll left engine_lock held after a failure')
            lock.release()
            self.assertEqual(len(records), 1, records)
            # the reader itself failing (cannot happen with the real reader, which never raises)
            check = new_check()
            check.control_reader = type('BrokenReader', (), {
                'read_watchlist': lambda self: (_ for _ in ()).throw(OSError('D25 test: reader failure'))})()
            self.assertFalse(check.poll(settings, lock))
            self.assertEqual((check.reruns, len(records)), (0, 2))
            self.assertTrue(all('D25' in text and tb for text, tb in records), records)
        finally:
            logger.removeHandler(handler)
        self.assertEqual((OUTSIDE, NETWORK), ([], []))


if __name__ == '__main__':
    H.main(__file__)

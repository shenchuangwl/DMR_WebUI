# -*- coding: utf-8 -*-
"""P2 tests of the LIVE-mode code paths, against the offline simulator only.

Nothing here starts the engine entry in live mode. The engine OBJECTS are built with mode='live' and a client
factory that returns simulator-backed ccxt clients carrying DUMMY keys (sim_multi.MultiSim.client_factory);
the kernel-level network block of the sandbox applies as always. The only calls of the staged
bit_multi_main.main() are starts that must be REFUSED (exit 3), with a client factory that raises.

Run only through tests/offline/run_multi.py (tree isolated_p2). Fixtures come from test_p2_bridge_commands.py.

Classes (run in name order; inside a class the tests are steps of one scenario):
  P2L1PooledClientLive   pool + wrapper below the strategy: writes forwarded and recorded ok / failed, never
                         retried; fill back-fill + apply_fills_to_trades; D16 retry of position reads; rate-limit
                         detection (cooldown, one rate_limit_hit event); D20 (a rate-limited position read of a
                         worker client is answered from the cycle snapshot, never for the command client, never
                         without a snapshot); WeightBudget never delays writes or the command client
  P2L2LiveEngine         live engine objects with the ORIGINAL strategy: self-check items hedge_mode / equity /
                         legacy_locks, D25 (the self-check re-run after a kernel restart sends only what a cycle
                         start sends), permit check live_not_confirmed, forwarded open, failed open, D6
                         pre-flight, command close + back-fill of the estimated trade, section 17 C3 / D19
                         (a close whose answer was lost is settled by reading the position), D20 in a real
                         cycle (the held symbol's record survives a 429 on its position read), D5 / D18
  P2L3LegacyLockEntry    D3: legacy_lock_holder + the staged entry refuses a live start (exit 3) while a legacy
                         entry's lock is held by another process
"""
import contextlib
import datetime
import io
import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import p1_harness as H

H.assert_sandbox()

import test_p2_bridge_commands as B  # noqa: E402  fixtures only: its TestCase classes are not loaded from here

import sim_multi  # noqa: E402
import ccxt  # noqa: E402
from common import atomic_state  # noqa: E402
from common.atomic_state import single_instance  # noqa: E402
from bit import bit_multi_main as M  # noqa: E402
from bit.config import bit_multi_config as multi_cfg  # noqa: E402
from bit.config import feature_switches as fs  # noqa: E402
from bit.multi import dispatcher as D  # noqa: E402
from bit.multi.engine_ledger import EngineLedger  # noqa: E402
from bit.multi.exchange_pool import ExchangePool, WeightBudget  # noqa: E402

TREE = B.TREE
EV = os.path.join(H.E, 'p2_tvb', 'test_p2_live_paths')
B.EV = EV                                           # the shared Engine fixture writes below this label's directory
TF_SHORT, TF_LONG = B.TF_SHORT, B.TF_LONG
now_ms = B.now_ms
DUMMY_KEY, DUMMY_SECRET = 'DUMMYKEYDUMMYKEY', 'DUMMYSECRETDUMMYSECRET'      # what sim_multi puts into a keyed client
MODEL_STATE_BEFORE = B.file_state(B.MODEL_STATE_FILE)


class LiveSim(sim_multi.MultiSim):
    """MultiSim + two things the live tests need: an exception raised at the transport for a chosen path
    (ccxt.RequestTimeout = a request that never got an answer) and a one-way-mode account."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.raise_plan = []
        self.lost_plan = []
        self.arm_plan = []
        self.dual = True

    def lose_answer(self, path_suffix, method='POST', times=1):
        """The exchange EXECUTES the next matching request, but its answer never arrives
        (ccxt.RequestTimeout): the "outcome unknown" case of a write."""
        plan = {'path': path_suffix, 'method': method, 'times': times, 'hits': 0}
        with self.lock:
            self.lost_plan.append(plan)
        return plan

    def inject_after(self, path_suffix, skip, **fault):
        """Let `skip` matching requests pass, then inject_http(path_suffix, **fault) for the following ones."""
        plan = {'path': path_suffix, 'skip': int(skip), 'fault': fault, 'armed': None}
        with self.lock:
            self.arm_plan.append(plan)
        return plan

    def raise_next(self, path_suffix, exc_class, times=1, method=None, then=None):
        """`then` (optional) is called at the moment the exception is raised, e.g. to arm a following fault."""
        plan = {'path': path_suffix, 'exc': exc_class, 'times': times, 'method': method, 'hits': 0, 'then': then}
        with self.lock:
            self.raise_plan.append(plan)
        return plan

    def handle(self, client, method, path, q, url, headers, body):
        with self.lock:
            for plan in self.raise_plan:
                if plan['times'] > 0 and path.endswith(plan['path']) and plan['method'] in (None, method):
                    plan['times'] -= 1
                    plan['hits'] += 1
                    # counted exactly like a request the base class received
                    self.counts['%s %s' % (method, path)] += 1
                    self.requests.append({'method': method, 'path': path, 'symbol': q.get('symbol'),
                                          'interval': q.get('interval'), 'signed': 'signature' in q,
                                          'result': 'RAISED ' + plan['exc'].__name__})
                    if 'signature' in q:
                        self.signed += 1
                    if method != 'GET':
                        self.writes.append({'kind': 'other', 'method': method, 'path': path, 'symbol': q.get('symbol'),
                                            'result': 'RAISED ' + plan['exc'].__name__})
                    if plan.get('then') is not None:
                        plan['then']()
                    raise plan['exc']('SIM: no answer for %s %s' % (method, path))
            for plan in self.arm_plan:
                if plan['armed'] is None and path.endswith(plan['path']):
                    if plan['skip'] > 0:
                        plan['skip'] -= 1
                    else:
                        plan['armed'] = self.inject_http(plan['path'], **plan['fault'])
            lost = None
            for plan in self.lost_plan:
                if plan['times'] > 0 and path.endswith(plan['path']) and plan['method'] in (None, method):
                    plan['times'] -= 1
                    plan['hits'] += 1
                    lost = plan
                    break
            if lost is not None:
                super().handle(client, method, path, q, url, headers, body)     # executed by the exchange ...
                self.requests[-1]['result'] = 'ANSWER LOST'
                raise ccxt.RequestTimeout('SIM: the answer to %s %s was lost' % (method, path))   # ... answer lost
        return super().handle(client, method, path, q, url, headers, body)

    def _get(self, client, path, q, sym, now_ms, url, headers, body):
        if path.endswith('/positionSide/dual') and not self.dual:
            return {'dualSidePosition': False}
        return super()._get(client, path, q, sym, now_ms, url, headers, body)


def ro_rows(db_path, sql, args=()):
    uri = 'file:%s?mode=ro' % urllib.parse.quote(db_path)
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


LOCK_HOLDER = r'''
import fcntl, sys
handle = open(sys.argv[1], 'a+')
fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
sys.stdout.write('held\n')
sys.stdout.flush()
sys.stdin.read()
'''


def legacy_lock_path(name):
    """The lock file of a trading entry, as common.atomic_state.single_instance names it (staged tree)."""
    return os.path.join(str(atomic_state.STATE_ROOT), 'instance_%s.lock' % name)


@contextlib.contextmanager
def lock_held_by_child(name):
    """Another process (a child of this sandboxed test) holds the entry lock `name` with flock, the way a
    running trading entry does."""
    path = legacy_lock_path(name)
    if not H.inside_sandbox(path):
        raise AssertionError('lock file outside the evidence root: %s' % path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    child = subprocess.Popen([sys.executable, '-c', LOCK_HOLDER, path], cwd=TREE, env=dict(os.environ),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        line = child.stdout.readline().strip()
        if line != 'held':
            raise AssertionError('the child could not take the lock: %r' % line)
        yield child
    finally:
        try:
            child.stdin.close()
        except OSError:
            pass
        child.wait(30)
        child.stdout.close()


# ====================================================================================================== client level
class P2L1PooledClientLive(unittest.TestCase):
    """ExchangePool('live') + PooledClient on a simulator-backed keyed client. The clock given to the pool and
    the ledger is a value the test moves; the retry delays of D16 are recorded instead of slept."""
    maxDiff = None
    BASES = ('LA', 'LB', 'LC')

    @classmethod
    def setUpClass(cls):
        cls.dir = os.path.join(EV, 'client')
        os.makedirs(cls.dir, exist_ok=True)
        cls.clock = [now_ms()]
        cls.now = staticmethod(lambda: cls.clock[0])
        cls.db_path = os.path.join(cls.dir, 'engine.sqlite')
        cls.ledger = EngineLedger(cls.db_path, 'live', cls.now)
        cls.ledger.start('boot-live-client', os.getpid(), 'short')
        cls.sim = LiveSim(cls.BASES, equity=5000.0)
        cls.pool = ExchangePool('live', 3, cls.ledger, lambda: 0.0, cls.now, cls.sim.client_factory)
        cls.pool.start()
        cls.client = cls.pool.client_for_thread()
        cls.retry_sleeps = []
        cls.client._sleep = cls.retry_sleeps.append         # D16 delays: recorded, not waited
        cls.ids = {}
        cls.measured = {}

    @classmethod
    def tearDownClass(cls):
        try:
            evidence = {'sim': cls.sim.summary(), 'measured': cls.measured,
                        'order_events': ro_rows(cls.db_path, 'SELECT * FROM order_event'),
                        'gate_events': ro_rows(cls.db_path, 'SELECT * FROM gate_event'),
                        'fills': ro_rows(cls.db_path, 'SELECT * FROM fill'),
                        'trades': ro_rows(cls.db_path, 'SELECT * FROM trade')}
        finally:
            cls.ledger.close()
        B.write_json(os.path.join(cls.dir, 'summary.json'), evidence)

    def rows(self, sql, args=()):
        return ro_rows(self.db_path, sql, args)

    def last_order_event(self):
        return self.rows('SELECT * FROM order_event ORDER BY id DESC LIMIT 1')[0]

    def count_requests(self, method, suffix):
        return self.sim.count(method, suffix)

    # ------------------------------------------------------------------ 01
    def test_01_live_pool_builds_keyed_clients_without_a_request(self):
        self.assertEqual(self.sim.factory_calls, [True, True, True])        # live: with_keys=True for every client
        self.assertTrue(all(c.apiKey == DUMMY_KEY and c.secret == DUMMY_SECRET for c in self.sim.clients))
        self.assertIsNone(self.pool.dry_book)
        self.assertEqual((self.client.mode, self.pool.mode), ('live', 'live'))
        self.assertTrue(self.client)                                        # the strategy tests `if exchange`
        self.assertTrue(self.pool.has_market('LA/USDT'))
        self.assertFalse(self.pool.has_market('ZZ/USDT'))
        self.assertEqual(self.sim.requests, [])                             # markets were injected: no request yet
        self.assertEqual(self.client.fetch_positions(['LA/USDT']), [])
        self.assertEqual(self.client.fetch_balance()['USDT']['total'], 5000.0)
        self.assertTrue(self.client.fetch_position_mode()['hedged'])
        # private reads are forwarded, each one signed (ccxt adds one leverage-bracket read per client)
        self.assertEqual(sorted({r['path'].rsplit('/fapi/', 1)[-1] for r in self.sim.requests}),
                         ['v1/leverageBracket', 'v1/positionSide/dual', 'v3/account', 'v3/positionRisk'])
        self.assertTrue(all(r['signed'] and r['method'] == 'GET' for r in self.sim.requests))
        self.assertEqual(self.sim.signed, len(self.sim.requests))
        self.assertEqual(self.sim.writes, [])
        self.assertEqual(self.rows('SELECT * FROM order_event'), [])        # reads leave no order event

    # ------------------------------------------------------------------ 02
    def test_02_writes_are_forwarded_and_recorded_ok(self):
        client, sim = self.client, self.sim
        client.set_context('LA/USDT', 77, 'signal')
        client.pop_order_event_ids()
        self.clock[0] += 1000
        order = client.create_market_order('LA/USDT', 'buy', 0.5, None, {'positionSide': 'LONG', 'clientOrderId': 'tvb-open-1'})
        self.assertEqual([(w['kind'], w['method'], w['symbol'], w['result']) for w in sim.writes],
                         [('open', 'POST', 'LAUSDT', 'FILLED')])
        self.assertEqual(sim.writes[0]['params'].get('newClientOrderId'), 'tvb-open-1')
        self.assertEqual(str(order['id']), sim.writes[0]['order_id'])
        row = self.last_order_event()
        self.assertEqual({k: row[k] for k in ('ts_ms', 'cycle_id', 'symbol', 'side', 'position_side', 'category', 'reason',
                                              'req_amount', 'ref_price', 'client_order_id', 'exchange_order_id',
                                              'result', 'avg_price', 'filled', 'error', 'mode')},
                         {'ts_ms': self.clock[0], 'cycle_id': 77, 'symbol': 'LA/USDT', 'side': 'buy',
                          'position_side': 'LONG', 'category': 'open', 'reason': 'signal', 'req_amount': 0.5,
                          'ref_price': None, 'client_order_id': 'tvb-open-1', 'exchange_order_id': str(order['id']),
                          'result': 'ok', 'avg_price': 100.0, 'filled': 0.5, 'error': None, 'mode': 'live'})
        self.assertEqual(client.pop_order_event_ids(), [row['id']])
        self.assertEqual(client.pop_order_event_ids(), [])
        self.assertEqual([(p['symbol'], p['side'], p['contracts']) for p in client.fetch_positions(['LA/USDT'])],
                         [('LA/USDT:USDT', 'long', 0.5)])
        # the original stop order call form (keywords, no price)
        client.set_context('LA/USDT', 78, 'stop')
        stop = client.create_order(symbol='LA/USDT', type='STOP_MARKET', side='sell', amount=0.5,
                                   params={'stopPrice': 95.0, 'type': 'STOP_MARKET', 'positionSide': 'LONG'})
        self.assertEqual((sim.writes[-1]['kind'], sim.writes[-1]['result']), ('algo_create', 'NEW'))
        row = self.last_order_event()
        self.assertEqual((row['category'], row['side'], row['position_side'], row['reason'], row['cycle_id'],
                          row['req_amount'], row['ref_price'], row['result'], row['error'], row['exchange_order_id']),
                         ('stop_place', 'sell', 'LONG', 'stop', 78, 0.5, 95.0, 'ok', None, str(stop['id'])))
        client.cancel_order(id=stop['id'], symbol='LA/USDT', params={'trigger': True})
        self.assertEqual((sim.writes[-1]['kind'], sim.writes[-1]['result']), ('algo_cancel', 'CANCELED'))
        row = self.last_order_event()
        self.assertEqual((row['category'], row['symbol'], row['result'], row['error'], row['exchange_order_id']),
                         ('stop_cancel', 'LA/USDT', 'ok', None, str(stop['id'])))
        # close leg; without a context the reason is 'unknown' and there is no cycle
        client.set_context(None, None, None)
        close = client.create_market_order('LA/USDT', 'sell', 0.5, None, {'positionSide': 'LONG'})
        row = self.last_order_event()
        self.assertEqual((row['category'], row['side'], row['position_side'], row['reason'], row['cycle_id'],
                          row['result'], row['exchange_order_id']),
                         ('close', 'sell', 'LONG', 'unknown', None, 'ok', str(close['id'])))
        self.assertEqual(client.fetch_positions(['LA/USDT']), [])
        self.assertEqual(len(sim.writes), 4)                                # each write reached the transport once
        self.assertEqual(self.rows('SELECT COUNT(*) AS n FROM order_event')[0]['n'], 4)
        self.ids.update(open_order=str(order['id']), close_order=str(close['id']))

    # ------------------------------------------------------------------ 03
    def test_03_failed_writes_are_recorded_failed_and_never_retried(self):
        client, sim = self.client, self.sim
        client.set_context('LB/USDT', 80, 'signal')
        client.pop_order_event_ids()                                        # leftovers of step 02
        cases = [
            # (what is injected / done, the call, expected ccxt class, expected category)
            ('margin', lambda: client.create_market_order('LB/USDT', 'buy', 0.5, None, {'positionSide': 'LONG'}),
             ccxt.InsufficientFunds, 'open'),
            ('http503', lambda: client.create_market_order('LB/USDT', 'buy', 0.5, None, {'positionSide': 'LONG'}),
             ccxt.NetworkError, 'open'),
            ('timeout', lambda: client.create_market_order('LB/USDT', 'buy', 0.5, None, {'positionSide': 'LONG'}),
             ccxt.RequestTimeout, 'open'),
            ('reduce_only', lambda: client.create_market_order('LB/USDT', 'sell', 0.9, None, {'positionSide': 'LONG'}),
             ccxt.ExchangeError, 'close'),
            ('unknown_stop', lambda: client.cancel_order(id='4999999999', symbol='LB/USDT', params={'trigger': True}),
             ccxt.ExchangeError, 'stop_cancel'),
            ('stop503', lambda: client.create_order(symbol='LB/USDT', type='STOP_MARKET', side='sell', amount=0.5,
                                                    params={'stopPrice': 95.0, 'type': 'STOP_MARKET', 'positionSide': 'LONG'}),
             ccxt.NetworkError, 'stop_place'),
        ]
        for name, call, expected, category in cases:
            if name == 'margin':
                sim.inject_http('/fapi/v1/order', status=400, times=1, method='POST', code=-2019, msg='Margin is insufficient.')
            elif name == 'http503':
                sim.inject_http('/fapi/v1/order', status=503, times=1, method='POST')
            elif name == 'timeout':
                sim.raise_next('/fapi/v1/order', ccxt.RequestTimeout, times=1, method='POST')
            elif name == 'stop503':
                sim.inject_http('/fapi/v1/algoOrder', status=503, times=1, method='POST')
            writes_before, events_before = len(sim.writes), self.rows('SELECT COUNT(*) AS n FROM order_event')[0]['n']
            sleeps_before = len(self.retry_sleeps)
            with self.assertRaises(expected, msg=name) as caught:
                call()
            self.assertEqual(len(sim.writes) - writes_before, 1, '%s: a write must reach the transport exactly once' % name)
            self.assertEqual(self.rows('SELECT COUNT(*) AS n FROM order_event')[0]['n'] - events_before, 1, name)
            self.assertEqual(len(self.retry_sleeps), sleeps_before, '%s: a write was retried' % name)
            row = self.last_order_event()
            self.assertEqual((row['symbol'], row['category'], row['result'], row['mode'], row['reason'], row['cycle_id']),
                             ('LB/USDT', category, 'failed', 'live', 'signal', 80), name)
            self.assertIn(type(caught.exception).__name__, row['error'], name)
            self.assertNotIn(DUMMY_KEY, row['error'])
            self.assertNotIn(DUMMY_SECRET, row['error'])
            self.assertIsNone(row['filled'], name)
        self.assertIn('-2019', self.rows("SELECT error FROM order_event WHERE result = 'failed' ORDER BY id LIMIT 1")[0]['error'])
        self.assertEqual(client.fetch_positions(['LB/USDT']), [])           # nothing was opened
        self.assertFalse(self.pool.rate.limited(self.now()))                # none of these is a rate limit
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM gate_event")[0]['n'], 0)
        self.assertEqual(len(client.pop_order_event_ids()), len(cases))

    # ------------------------------------------------------------------ 04
    def test_04_fill_backfill_turns_an_estimated_trade_into_actual_values(self):
        client, sim, ledger = self.client, self.sim, self.ledger
        self.assertIn('close_order', self.ids, 'scenario step missing: test_02')
        # what the exchange finally reports for the close of test_02 (set on the simulator's trade list)
        closing = [t for t in sim.trades['LAUSDT'] if str(t['orderId']) == self.ids['close_order']]
        self.assertEqual(len(closing), 1)
        closing[0].update(price='98.5', realizedPnl='-0.75', commission='0.0246', commissionAsset='USDT')
        # the estimate the engine wrote when the position disappeared
        # (第二阶段 E3-3：成本记账只补算平仓时刻在 3 天以内的真实逐笔，所以两笔都带开仓 / 平仓时刻，持仓时段不重叠；
        #  estimated 另带开仓单号 = test_02 的开仓单，开仓成交回补之后开仓手续费就齐了。约定 §4.4 test_p2_live_paths.py:358-397)
        now = self.now()
        estimated = ledger.add_trade({'symbol': 'LA/USDT', 'side': 'long', 'program': 'short', 'model': 'm1',
                                      'origin': 'strategy', 'amount': 0.5, 'entry_price': 100.0, 'exit_price': 100.0,
                                      'exit_reason': 'signal', 'exit_order_id': self.ids['close_order'],
                                      'gross_pnl': 0.0, 'fee': None, 'net_pnl': 0.0, 'pnl_is_estimate': 1,
                                      'entry_order_id': self.ids['open_order'], 'entry_ms': now - 3600_000,
                                      'exit_ms': now})
        unknown = ledger.add_trade({'symbol': 'LA/USDT', 'side': 'long', 'program': 'short', 'amount': 0.5,
                                    'exit_price': 100.0, 'exit_order_id': '123456', 'gross_pnl': 0.0, 'net_pnl': 0.0,
                                    'pnl_is_estimate': 1, 'entry_ms': now - 7200_000, 'exit_ms': now - 5400_000})
        self.assertGreater(estimated, 0)
        # no fills yet: the estimate stays（E3-3：两笔都写上缺项，估算原值抄进 est_*，所以改了 2 行）
        self.assertEqual(ledger.apply_fills_to_trades('LA/USDT'), 2)
        self.assertEqual([(t['pnl_is_estimate'], t['exit_price'], t['gross_pnl'], t['cost_note'])
                          for t in self.rows('SELECT * FROM trade WHERE id IN (?, ?) ORDER BY id', (estimated, unknown))],
                         [(1, 100.0, 0.0, 'missing:exit_fill,missing:entry_fill,missing:funding'),
                          (1, 100.0, 0.0, 'missing:exit_fill,missing:entry_order,missing:funding')])
        requests_before = self.count_requests('GET', '/userTrades')
        added = ledger.backfill_fills(client, 'LA/USDT', self.now() - 60000)
        self.assertEqual(added, 2)                                          # the open and the close of test_02
        self.assertGreater(self.count_requests('GET', '/userTrades'), requests_before)
        self.assertEqual({r['symbol'] for r in sim.requests if r['path'].endswith('/userTrades')}, {'LAUSDT'})
        fills = self.rows('SELECT * FROM fill ORDER BY id')
        self.assertEqual([(f['symbol'], f['exchange_order_id'], f['side'], f['position_side'], f['amount'], f['price'],
                           f['fee'], f['fee_asset'], f['realized_pnl']) for f in fills], [
            ('LA/USDT', self.ids['open_order'], 'buy', 'LONG', 0.5, 100.0, 0.0, 'USDT', 0.0),
            ('LA/USDT', self.ids['close_order'], 'sell', 'LONG', 0.5, 98.5, 0.0246, 'USDT', -0.75)])
        self.assertEqual([f['exchange_trade_id'] for f in fills], [str(t['id']) for t in sim.trades['LAUSDT']])
        self.assertTrue(all(isinstance(f['ts_ms'], int) and f['ts_ms'] > 0 for f in fills))
        self.assertEqual(ledger.backfill_fills(client, 'LA/USDT', self.now() - 60000), 0)   # same trades again: ignored
        self.assertEqual(self.rows('SELECT COUNT(*) AS n FROM fill')[0]['n'], 2)
        # E3-3 口径：平仓成交、开仓成交都对上了，资金费还没读到平仓之后 → 仍是估算（1），cost_note 列出缺项
        self.assertEqual(ledger.apply_fills_to_trades('LA/USDT'), 1)
        trade = self.rows('SELECT * FROM trade WHERE id = ?', (estimated,))[0]
        self.assertEqual((trade['pnl_is_estimate'], trade['exit_price'], trade['gross_pnl'], trade['fee'],
                          trade['cost_note']), (1, 98.5, -0.75, None, 'missing:funding'))
        self.assertAlmostEqual(trade['net_pnl'], -0.75, places=9)             # 净 = 毛（未扣费的估算口径）
        self.assertEqual((trade['entry_fee'], trade['exit_fee'], trade['fee_asset']), (0.0, 0.0246, 'USDT'))
        # 给齐开仓成交和资金费的变体（读到平仓之后 60 秒、期间没有资金费流水）→ 实际值（0）
        ledger.set_state('funding_checked_ms', now + 60_000)
        self.assertEqual(ledger.apply_fills_to_trades('LA/USDT'), 2)        # unknown 那笔的资金费也齐了（0）
        trade = self.rows('SELECT * FROM trade WHERE id = ?', (estimated,))[0]
        self.assertEqual((trade['pnl_is_estimate'], trade['exit_price'], trade['gross_pnl'], trade['fee']),
                         (0, 98.5, -0.75, 0.0246))
        self.assertAlmostEqual(trade['net_pnl'], -0.7746, places=9)
        self.assertEqual((trade['cost_note'], trade['funding'], trade['est_exit_price'], trade['est_gross_pnl']),
                         ('actual', 0.0, 100.0, 0.0))
        self.assertEqual((trade['amount'], trade['entry_price'], trade['exit_reason']), (0.5, 100.0, 'signal'))
        untouched = self.rows('SELECT * FROM trade WHERE id = ?', (unknown,))[0]
        self.assertEqual((untouched['pnl_is_estimate'], untouched['exit_price'], untouched['gross_pnl']), (1, 100.0, 0.0))
        self.assertEqual(untouched['cost_note'], 'missing:exit_fill,missing:entry_order')
        self.assertEqual(ledger.apply_fills_to_trades('LA/USDT'), 0)        # nothing left to change
        # a failed back-fill reports -1 and never raises (the caller keeps its mark and tries again)
        sim.inject_http('/userTrades', status=503, times=None)
        try:
            self.assertEqual(ledger.backfill_fills(client, 'LA/USDT', self.now() - 60000), -1)
        finally:
            sim.clear_faults()
        # a dry ledger never asks the exchange
        dry = EngineLedger(os.path.join(self.dir, 'engine_dry.sqlite'), 'dry', self.now)
        try:
            before = len(sim.requests)
            self.assertEqual(dry.backfill_fills(client, 'LA/USDT', self.now() - 60000), 0)
            self.assertEqual(len(sim.requests), before)
        finally:
            dry.close()

    # ------------------------------------------------------------------ 05  D16
    def test_05_position_read_is_retried_on_transient_network_errors_only(self):
        client, sim = self.client, self.sim
        delays = list(multi_cfg.POSITION_READ_RETRY_DELAYS_S)
        self.assertEqual(delays, [0.5, 1.5])

        def read(expect=None):
            before, sleeps = self.count_requests('GET', '/positionRisk'), len(self.retry_sleeps)
            if expect is None:
                result = client.fetch_positions(['LA/USDT'])
            else:
                with self.assertRaises(expect):
                    client.fetch_positions(['LA/USDT'])
                result = None
            return result, self.count_requests('GET', '/positionRisk') - before, self.retry_sleeps[sleeps:]

        self.assertEqual(read(), ([], 1, []))                               # healthy: one request, no wait
        sim.inject_http('/positionRisk', status=503, times=2)               # two 5xx answers, then healthy
        self.assertEqual(read(), ([], 3, delays))
        sim.raise_next('/positionRisk', ccxt.RequestTimeout, times=1)       # one timeout, then healthy
        self.assertEqual(read(), ([], 2, delays[:1]))
        sim.inject_http('/positionRisk', status=503, times=None)            # down for good: 1 + 2 tries, then the error
        try:
            self.assertEqual(read(ccxt.NetworkError), (None, 3, delays))
        finally:
            sim.clear_faults()
        # not a network error (the exchange answered: bad key): no retry
        sim.inject_http('/positionRisk', status=400, times=1, code=-2015, msg='Invalid API-key, IP, or permissions for action.')
        self.assertEqual(read(ccxt.AuthenticationError), (None, 1, []))
        self.assertFalse(self.pool.rate.limited(self.now()))
        # 第二阶段（约定 E1-5、§4.4 D-I-1）：这里没有本轮快照，两次最终失败照旧抛出，各写一条 positions_read_failed
        # （客户端上下文是 test_03 设的 LB/USDT）；没有其他事件
        self.assertEqual(self.rows("SELECT reason, symbol, detail FROM gate_event ORDER BY id"), [
            {'reason': 'positions_read_failed', 'symbol': 'LB/USDT', 'detail': 'ExchangeNotAvailable no_snapshot'},
            {'reason': 'positions_read_failed', 'symbol': 'LB/USDT', 'detail': 'AuthenticationError no_snapshot'}])
        self.measured['d16'] = {'sleeps_recorded': list(self.retry_sleeps)}

    # ------------------------------------------------------------------ 06  D5 detection
    def test_06_rate_limit_sets_cooldown_writes_one_event_and_is_not_retried(self):
        client, sim, rate = self.client, self.sim, self.pool.rate
        cooldown_ms = int(multi_cfg.RATE_LIMIT_COOLDOWN_S * 1000)
        hits = lambda: self.rows("SELECT * FROM gate_event WHERE reason = 'rate_limit_hit' ORDER BY id")
        self.assertEqual((hits(), rate.limited(self.now())), ([], False))
        # (a) HTTP 429 with Retry-After 120 on the position read: one request, no retry, cooldown 120 s, ONE event
        t0 = self.now()
        client.set_context('LA/USDT', 12, 'unknown')
        sim.inject_http('/positionRisk', status=429, times=1, retry_after=120)
        before, sleeps = self.count_requests('GET', '/positionRisk'), len(self.retry_sleeps)
        with self.assertRaises(ccxt.DDoSProtection):
            client.fetch_positions(['LA/USDT'])
        self.assertEqual(self.count_requests('GET', '/positionRisk') - before, 1, 'a rate-limited read was retried')
        self.assertEqual(len(self.retry_sleeps), sleeps)
        self.assertTrue(rate.limited(self.now()))
        self.assertEqual(rate.until_ms, t0 + 120000)
        self.assertEqual(self.ledger.get_state('rate_limited_until_ms'), str(t0 + 120000))
        events = hits()
        self.assertEqual([(e['symbol'], e['cycle_id'], e['ts_ms']) for e in events], [('LA/USDT', 12, t0)])
        self.assertIn('fetch_positions', events[0]['detail'])
        self.assertIn('DDoSProtection', events[0]['detail'])
        self.assertIn('cooldown_s=120', events[0]['detail'])
        # (b) a second hit inside the cooldown (no Retry-After: 60 s): no new event, the longer cooldown stays
        self.clock[0] = t0 + 10000
        sim.inject_http('/klines', status=429, times=1)
        with self.assertRaises(ccxt.DDoSProtection):
            client.fetch_ohlcv('LA/USDT', '30m', limit=5)
        self.assertEqual(len(hits()), 1)
        self.assertEqual(rate.until_ms, t0 + 120000)
        # (c) cooldown over; Binance body code -1003 (ccxt.RateLimitExceeded): new window, second event, 60 s
        self.clock[0] = t0 + 120001
        self.assertFalse(rate.limited(self.now()))
        sim.inject_http('/ticker/24hr', status=400, times=1, code=-1003, msg='Too many requests.')
        with self.assertRaises(ccxt.RateLimitExceeded):
            client.fetch_ticker('LA/USDT')
        self.assertEqual(rate.until_ms, self.now() + cooldown_ms)
        self.assertEqual(len(hits()), 2)
        self.assertIn('cooldown_s=%d' % multi_cfg.RATE_LIMIT_COOLDOWN_S, hits()[1]['detail'])
        # (d) HTTP 418 on a WRITE: forwarded once, recorded failed, cooldown started, third event
        self.clock[0] = rate.until_ms + 1
        self.assertFalse(rate.limited(self.now()))
        sim.inject_http('/fapi/v1/order', status=418, times=1, method='POST')
        writes_before = len(sim.writes)
        with self.assertRaises(ccxt.DDoSProtection):
            client.create_market_order('LA/USDT', 'buy', 0.5, None, {'positionSide': 'LONG'})
        self.assertEqual(len(sim.writes) - writes_before, 1)
        self.assertEqual((self.last_order_event()['result'], self.last_order_event()['category']), ('failed', 'open'))
        self.assertTrue(rate.limited(self.now()))
        self.assertEqual(len(hits()), 3)
        self.assertEqual(self.ledger.get_state('rate_limited_until_ms'), str(rate.until_ms))
        # (e) the cooldown does not stop the wrapper from forwarding (skipping is the dispatcher's job, D5),
        #     and a successful call does not shorten it
        until = rate.until_ms
        self.assertEqual(client.fetch_positions(['LA/USDT']), [])
        self.assertEqual((rate.until_ms, len(hits())), (until, 3))
        self.clock[0] = until + 1
        self.assertFalse(rate.limited(self.now()))

    # ------------------------------------------------------------------ 06b  D20
    def test_06b_rate_limited_position_read_is_answered_from_the_cycle_snapshot(self):
        """D20 on a pool of its own (own rate-limit state): worker client = this thread, command client =
        the client another thread gets, with the non_blocking context the command runner sets."""
        sim = LiveSim(self.BASES)
        sim.set_position('LAUSDT', 'LONG', 0.5, 100.0)
        sim.set_position('LBUSDT', 'SHORT', 0.2, 100.0)
        pool = ExchangePool('live', 3, self.ledger, lambda: 0.0, self.now, sim.client_factory)
        pool.start()
        worker = pool.client_for_thread()
        with ThreadPoolExecutor(max_workers=1) as other:
            command = other.submit(pool.client_for_thread).result()
        self.assertIsNot(worker, command)
        sleeps = []
        worker._sleep = command._sleep = sleeps.append
        worker.set_context('LA/USDT', 41, 'unknown')
        command.set_context('LA/USDT', None, 'web_command', non_blocking=True)
        first_id = (self.rows('SELECT MAX(id) AS n FROM gate_event')[0]['n'] or 0) + 1
        events = lambda reason: self.rows('SELECT * FROM gate_event WHERE id >= ? AND reason = ? ORDER BY id',
                                          (first_id, reason))
        sent = lambda: sim.count('GET', '/positionRisk')
        key = lambda rows: sorted((r['symbol'], r['side'], r['contracts']) for r in rows)
        LA, LB = ('LA/USDT:USDT', 'long', 0.5), ('LB/USDT:USDT', 'short', 0.2)
        t0 = self.clock[0]

        # (1) no snapshot: a rate-limit error is raised as before D20; while limited the read is still forwarded
        sim.inject_http('/positionRisk', status=429, times=1)
        with self.assertRaises(ccxt.DDoSProtection):
            worker.fetch_positions(['LA/USDT'])
        self.assertTrue(pool.rate.limited(self.now()))
        before = sent()
        self.assertEqual(key(worker.fetch_positions(['LA/USDT'])), [LA])
        self.assertEqual(sent() - before, 1)
        self.assertEqual((len(events('rate_limit_hit')), events('positions_from_snapshot')), (1, []))
        self.clock[0] = pool.rate.until_ms + 1
        self.assertFalse(pool.rate.limited(self.now()))

        # (2) the pre-flight read of a cycle is handed to the pool
        rows = worker.fetch_positions()
        self.assertEqual(key(rows), [LA, LB])
        t_set = self.now()
        pool.set_cycle_positions(rows, t_set)
        # ... a snapshot alone changes nothing: a healthy read is a real request,
        sim.set_position('LCUSDT', 'LONG', 0.3, 100.0)
        before = sent()
        self.assertEqual(key(worker.fetch_positions(['LC/USDT'])), [('LC/USDT:USDT', 'long', 0.3)])
        self.assertEqual(sent() - before, 1)
        sim.set_position('LCUSDT', 'LONG', 0.0)
        # ……不是限频的网络错误照旧重试（D16）；第二阶段（约定 E1-5 / WP-03，§4.4 D-I-1）重试用完后改由快照回答、
        #     不再抛出：恰好一条 positions_from_snapshot（明细 fallback:<类名>）
        sim.inject_http('/positionRisk', status=503, times=None)
        try:
            before, slept = sent(), len(sleeps)
            answer = worker.fetch_positions(['LA/USDT'])
            self.assertEqual((sent() - before, sleeps[slept:]), (3, list(multi_cfg.POSITION_READ_RETRY_DELAYS_S)))
        finally:
            sim.clear_faults()
        self.assertEqual(answer, [r for r in rows if r['symbol'] == 'LA/USDT:USDT'])
        self.assertEqual([(e['symbol'], e['cycle_id'], e['detail']) for e in events('positions_from_snapshot')],
                         [('LA/USDT', 41, 'fetch_positions fallback:ExchangeNotAvailable')])

        # (3) HTTP 429 on a worker's read: answered from the snapshot, filtered to the requested symbol
        self.clock[0] += 1000
        t_hit = self.now()
        sim.inject_http('/positionRisk', status=429, times=1, retry_after=600)
        before, slept = sent(), len(sleeps)
        answer = worker.fetch_positions(['LA/USDT'])
        self.assertEqual(key(answer), [LA])
        self.assertEqual(answer, [r for r in rows if r['symbol'] == 'LA/USDT:USDT'])       # the pre-flight row itself
        self.assertEqual((sent() - before, sleeps[slept:]), (1, []))                        # one request, no retry
        self.assertEqual(pool.rate.until_ms, t_hit + 600000)
        self.assertEqual(len(events('rate_limit_hit')), 2)
        noted = events('positions_from_snapshot')
        self.assertEqual([(e['symbol'], e['cycle_id']) for e in noted], [('LA/USDT', 41)])
        self.assertIn('fetch_positions', noted[0]['detail'])
        # 第二阶段（§4.4）：本轮唯一的一条事件已由第 (2) 段的 503 回退写出
        self.assertIn('fallback:ExchangeNotAvailable', noted[0]['detail'])

        # (4) while the cooldown lasts: answered from the snapshot WITHOUT a request, in every symbol form
        before = sent()
        self.assertEqual(key(worker.fetch_positions(['LB/USDT:USDT'])), [LB])
        self.assertEqual(key(worker.fetch_positions(['LB/USDT'])), [LB])
        self.assertEqual(worker.fetch_positions(['LC/USDT']), [])           # no position in the snapshot: flat
        both = worker.fetch_positions()
        self.assertEqual(key(both), [LA, LB])
        both[0]['contracts'] = 99.0                                         # the caller gets copies
        self.assertEqual(key(worker.fetch_positions()), [LA, LB])
        self.assertEqual(sent() - before, 0)
        self.assertEqual(len(events('positions_from_snapshot')), 1)         # one event per cycle
        # other reads and writes are not touched by D20: they are forwarded
        before_all = len(sim.requests)
        worker.fetch_balance()
        self.assertEqual(len(sim.requests) - before_all, 1)

        # (5) the command client never gets the snapshot: its read is forwarded, its rate-limit error is raised
        sim.set_position('LAUSDT', 'LONG', 0.25, 100.0)                     # the account moved on since pre-flight
        before = sent()
        self.assertEqual(key(command.fetch_positions(['LA/USDT'])), [('LA/USDT:USDT', 'long', 0.25)])
        self.assertEqual(sent() - before, 1)
        sim.inject_http('/positionRisk', status=429, times=1)
        with self.assertRaises(ccxt.DDoSProtection):
            command.fetch_positions(['LA/USDT'])
        self.assertEqual(sent() - before, 2)
        self.assertEqual(key(worker.fetch_positions(['LA/USDT'])), [LA])    # the worker still sees the pre-flight state
        self.assertEqual(len(events('positions_from_snapshot')), 1)
        sim.set_position('LAUSDT', 'LONG', 0.5, 100.0)

        # (6) a snapshot older than 120 s is not used
        self.clock[0] = t_set + 120000
        self.assertTrue(pool.rate.limited(self.now()))
        before = sent()
        self.assertEqual(key(worker.fetch_positions(['LA/USDT'])), [LA])
        self.assertEqual(sent() - before, 0)
        self.clock[0] = t_set + 120001
        self.assertTrue(pool.rate.limited(self.now()))
        self.assertEqual(key(worker.fetch_positions(['LA/USDT'])), [LA])    # forwarded: a real answer
        self.assertEqual(sent() - before, 1)
        sim.inject_http('/positionRisk', status=429, times=1)
        with self.assertRaises(ccxt.DDoSProtection):
            worker.fetch_positions(['LA/USDT'])
        self.assertEqual(sent() - before, 2)

        # (7) the next cycle's snapshot: used again, announced again (once)
        pool.set_cycle_positions(rows, self.now())
        worker.set_context('LB/USDT', 42, 'unknown')
        before = sent()
        self.assertEqual(key(worker.fetch_positions(['LB/USDT'])), [LB])
        self.assertEqual(key(worker.fetch_positions(['LA/USDT'])), [LA])
        self.assertEqual(sent() - before, 0)
        noted = events('positions_from_snapshot')
        self.assertEqual([(e['symbol'], e['cycle_id']) for e in noted], [('LA/USDT', 41), ('LB/USDT', 42)])
        self.assertIn('rate_limited', noted[1]['detail'])

        # (8) end of the cycle: the snapshot is cleared -> a rate-limit error is raised again
        pool.clear_cycle_positions()
        sim.inject_http('/positionRisk', status=429, times=1)
        before = sent()
        with self.assertRaises(ccxt.DDoSProtection):
            worker.fetch_positions(['LA/USDT'])
        self.assertEqual(sent() - before, 1)
        self.assertEqual(len(events('positions_from_snapshot')), 2)
        self.assertEqual(sim.writes, [])
        self.measured['d20'] = {'sim': sim.summary(), 'clock_moved_ms': self.now() - t0}

    # ------------------------------------------------------------------ 07  D18
    def test_07_weight_budget_never_delays_writes_or_the_command_client(self):
        sleeps = B.SleepRecorder()
        budget = WeightBudget(10, sleep=sleeps)                             # a tiny window: 10 weight per minute
        sim = LiveSim(self.BASES)
        pool = ExchangePool('live', 2, self.ledger, lambda: 0.0, self.now, sim.client_factory)
        pool.budget = budget                                                # before start(): the clients are built with it
        pool.start()
        cycle_client = pool.client_for_thread()
        with ThreadPoolExecutor(max_workers=1) as other:                    # the client another thread gets
            command_client = other.submit(pool.client_for_thread).result()
        self.assertIsNot(cycle_client, command_client)
        now = self.now()
        budget.spend(10, now, block=False)
        self.assertEqual(budget.used(now), 10)                              # the window is full
        self.assertEqual(sleeps.calls, [])                                  # block=False: counted, not delayed
        # a cycle client (blocking): writes go straight through although the window is full ...
        cycle_client.set_context('LC/USDT', 5, 'signal')
        cycle_client.create_market_order('LC/USDT', 'buy', 0.5, None, {'positionSide': 'LONG'})
        stop = cycle_client.create_order(symbol='LC/USDT', type='STOP_MARKET', side='sell', amount=0.5,
                                         params={'stopPrice': 95.0, 'type': 'STOP_MARKET', 'positionSide': 'LONG'})
        cycle_client.cancel_order(id=stop['id'], symbol='LC/USDT', params={'trigger': True})
        self.assertEqual(sleeps.calls, [], 'a write waited for the weight budget')
        self.assertEqual(budget.used(now), 13)                              # ... and are still counted (1 each)
        self.assertEqual([w['result'] for w in sim.writes], ['FILLED', 'NEW', 'CANCELED'])
        # the command client (non_blocking context): reads and writes, nothing waits
        command_client.set_context('LC/USDT', None, 'web_command', non_blocking=True)
        self.assertEqual(len(command_client.fetch_positions(['LC/USDT'])), 1)
        command_client.fetch_balance()
        command_client.fetch_ticker('LC/USDT')
        command_client.fetch_ohlcv('LC/USDT', '30m', limit=5)
        command_client.fetch_orders(symbol='LC/USDT', limit=50)
        command_client.create_market_order('LC/USDT', 'sell', 0.5, None, {'positionSide': 'LONG'})
        self.assertEqual(sleeps.calls, [], 'the command client waited for the weight budget')
        self.assertEqual(budget.used(now), 13 + 5 + 5 + 1 + 5 + 5 + 1)      # REQUEST_WEIGHTS, all counted
        # sensitivity: in the same state an ordinary read of a cycle client DOES wait
        cycle_client.fetch_ticker('LC/USDT')
        self.assertGreater(len(sleeps.calls), 0, 'a full weight budget does not delay ordinary reads')
        self.measured['budget'] = {'waits_of_the_blocking_read': len(sleeps.calls), 'sim': sim.summary()}
        # the budget object itself
        own_sleeps = B.SleepRecorder()
        own = WeightBudget(10, sleep=own_sleeps)
        own.spend(6, 1000)
        own.spend(4, 1000)
        self.assertEqual((own.used(1000), own_sleeps.calls), (10, []))      # up to the limit: no wait
        own.spend(4, 1000, block=False)
        self.assertEqual((own.used(1000), own_sleeps.calls), (14, []))
        own.spend(1, 2000)                                                  # full: waits until the window has moved on
        self.assertGreater(len(own_sleeps.calls), 0)
        self.assertEqual(own.used(1000 + 60000 + 1000 + 1), 1)              # rolling 60 s window


# ====================================================================================================== engine level
class P2L2LiveEngine(unittest.TestCase):
    """Engine objects in live mode on the simulator, the ORIGINAL strategy below them.

    FIXTURE NOTE: a real live start takes the model from model_state.json (the staged file says model 2).
    The fixture sets the in-memory model to model 1 with persist=False; no test here switches the model, so the
    staged model_state.json is never written."""
    maxDiff = None
    BASES = ('LVA', 'LVB', 'LVC', 'LVD', 'LVE', 'LVF', 'LVG', 'LVH', 'LVI', 'LVJ')
    N = len(BASES)

    @classmethod
    def setUpClass(cls):
        # The engine's weight budget with its real size; only its waiting is recorded instead of slept: this
        # scenario runs ~20 cycles for 10 symbols within a minute, which fills the 1200-per-minute window (the
        # budget then delays reads by up to 60 s each, as designed - observed as two 54 s waits in run r5).
        cls.budget_waits = B.SleepRecorder()
        cls.eng = B.Engine('live_engine', cls.BASES, mode='live', sim=LiveSim(cls.BASES, equity=10000.0),
                           budget=WeightBudget(multi_cfg.WEIGHT_BUDGET_PER_MIN, sleep=cls.budget_waits))
        cls.measured = {}
        cls.eng.start()

    @classmethod
    def tearDownClass(cls):
        cls.eng.close({'measured': cls.measured, 'weight_budget_wait_steps_recorded': len(cls.budget_waits.calls)})

    def need_long(self, base, amount=0.1):
        record = self.eng.record(base)
        self.assertIsNotNone(record, 'scenario step missing: %s is not held' % base)
        self.assertEqual(record['side'], 'long')
        self.assertAlmostEqual(self.eng.sim.pos.get(base + 'USDT', {}).get('LONG', 0.0), amount, places=9)
        return record

    def selfcheck_state(self):
        return json.loads(self.eng.state('selfcheck'))

    # ------------------------------------------------------------------ 01
    def test_01_wiring_live_and_startup_selfcheck(self):
        eng = self.eng
        self.assertEqual((eng.mode, eng.refusal), ('live', None))
        self.assertIsNone(eng.data_root)                                    # live: the normal state directory
        self.assertTrue(H.inside_sandbox(D.state_dir(None)))                # ... which here is the STAGED tree
        self.assertEqual(eng.sim.factory_calls, [True] * eng.pool_size)
        self.assertTrue(all(c.apiKey == DUMMY_KEY for c in eng.sim.clients))
        self.assertIsNone(eng.pool.dry_book)
        self.assertEqual(os.path.basename(eng.db_path), 'engine.sqlite')
        pointer = H.read_json(eng.paths['pointer'])
        self.assertEqual((pointer['mode'], pointer['db_file'], pointer['boot_id']), ('live', 'engine.sqlite', eng.boot_id))
        self.assertFalse(os.path.exists(eng.paths['db_dry']))
        self.assertEqual({k: v for k, v in eng.startup_items.items() if not v['ok']}, {})
        self.assertEqual(sorted(eng.startup_items), sorted(M.SelfCheck.ITEMS))
        self.assertEqual(eng.startup_items['hedge_mode'], {'ok': True, 'detail': ''})
        self.assertTrue(eng.startup_items['equity']['ok'])
        self.assertTrue(eng.startup_items['single_instance']['ok'])
        self.assertGreater(eng.sim.count('GET', '/positionSide/dual'), 0)   # asked the (simulated) account
        self.assertEqual((eng.state('mode'), eng.state('model')), ('live', 'm1'))
        seeded = eng.arm_and_seed()
        self.assertEqual((seeded['mode'], seeded['symbols'], seeded['ok'], seeded['errors'], seeded['opens'], seeded['note']),
                         ('live', self.N, self.N, 0, 0, None), seeded)
        self.assertEqual(eng.state('gate_armed'), '1')
        snapshot = eng.rows('SELECT * FROM account_snapshot ORDER BY id DESC LIMIT 1')[0]
        self.assertEqual((snapshot['equity'], snapshot['gross_notional'], snapshot['mode']), (10000.0, 0.0, 'live'))
        self.assertEqual(eng.sim.writes, [])
        self.assertGreater(eng.sim.signed, 0)

    # ------------------------------------------------------------------ 02
    def test_02_selfcheck_hedge_mode_and_equity(self):
        eng, sim = self.eng, self.eng.sim
        # one-way account: item fails, the cycle denies the open with self_check_failed, nothing is sent
        sim.dual = False
        items = eng.selfcheck.run_startup()
        self.assertFalse(items['hedge_mode']['ok'])
        self.assertTrue(items['hedge_mode']['detail'])
        self.assertEqual((eng.selfcheck.ok, eng.selfcheck.detail), (False, 'hedge_mode'))
        self.assertFalse(self.selfcheck_state()['hedge_mode']['ok'])
        eng.cross_up('LVA')
        denied = eng.cycle('running')
        row = eng.symbol_rows(denied['cycle_id'])['LVA/USDT']
        self.assertEqual((row['signal'], row['action'], row['permit'], row['permit_reason']),
                         ('LONG', 'none', 'denied', 'self_check_failed'))
        self.assertEqual(eng.rows("SELECT symbol, reason, detail FROM gate_event WHERE cycle_id = ?", (denied['cycle_id'],)),
                         [{'symbol': 'LVA/USDT', 'reason': 'self_check_failed', 'detail': 'hedge_mode'}])
        self.assertEqual((denied['opens'], sim.writes), (0, []))
        # the account is switched to hedge mode: the failing item is looked at again at the next cycle
        sim.dual = True
        recovered = eng.cycle('running')
        self.assertEqual(recovered['errors'], 0)
        self.assertEqual((eng.selfcheck.ok, eng.selfcheck.detail), (True, ''))
        self.assertTrue(self.selfcheck_state()['hedge_mode']['ok'])
        # the mode cannot be read
        sim.inject_http('/positionSide/dual', status=503, times=1)
        items = eng.selfcheck.run_startup()
        self.assertEqual((items['hedge_mode']['ok'], items['hedge_mode']['detail'][:12]), (False, 'read_failed:'))
        self.assertTrue(items['equity']['ok'])
        # the balance cannot be read
        sim.inject_http('/account', status=503, times=None)
        sim.inject_http('/balance', status=503, times=None)
        try:
            items = eng.selfcheck.run_startup()
        finally:
            sim.clear_faults()
        self.assertEqual((items['equity']['ok'], items['equity']['detail'][:12]), (False, 'read_failed:'))
        self.assertTrue(items['hedge_mode']['ok'])
        self.assertEqual((eng.selfcheck.ok, eng.selfcheck.detail), (False, 'equity'))
        # during a rate-limit cooldown neither item sends a request; both fail
        eng.pool.rate.note_limit(now_ms(), 600)
        try:
            before = len(sim.requests)
            items = eng.selfcheck.run_startup()
            self.assertEqual(len(sim.requests), before)
            self.assertEqual((items['hedge_mode'], items['equity']),
                             ({'ok': False, 'detail': 'read_failed: rate_limited'},) * 2)
        finally:
            eng.pool.rate.until_ms = 0                                      # fixture: end the cooldown
        items = eng.selfcheck.run_startup()
        self.assertEqual({k: v for k, v in items.items() if not v['ok']}, {})
        self.assertTrue(eng.selfcheck.ok)
        self.assertEqual(sim.writes, [])

    # ------------------------------------------------------------------ 03  D3
    def test_03_selfcheck_legacy_locks(self):
        eng = self.eng
        self.assertEqual(M.legacy_lock_holders(), {})
        self.assertEqual(M.legacy_lock_holder(multi_cfg.LOCK_NAME), os.getpid())    # our own lock is visible
        settings, watchlist = eng.reader.read_settings(), eng.reader.read_watchlist()
        with lock_held_by_child('bit_long_term') as child:
            self.assertEqual(M.legacy_lock_holder('bit_long_term'), child.pid)
            self.assertEqual(M.legacy_lock_holders(), {'bit_long_term': child.pid})
            items = eng.selfcheck.refresh(settings, watchlist)              # legacy_locks is a per-cycle item
            self.assertFalse(items['legacy_locks']['ok'])
            self.assertIn('bit_long_term', items['legacy_locks']['detail'])
            self.assertIn(str(child.pid), items['legacy_locks']['detail'])
            self.assertEqual((eng.selfcheck.ok, eng.selfcheck.detail), (False, 'legacy_locks'))
            # dry mode: the same observation is only a remark (D3)
            scratch = EngineLedger(os.path.join(eng.root, 'scratch_dry.sqlite'), 'dry', None)
            try:
                dry_items = M.SelfCheck('dry', 'short', eng.pool, scratch, eng.reader, None).run_startup()
            finally:
                scratch.close()
            self.assertTrue(dry_items['legacy_locks']['ok'])
            self.assertIn('bit_long_term', dry_items['legacy_locks']['detail'])
        self.assertEqual(M.legacy_lock_holders(), {})                       # the file is still there, nobody holds it
        self.assertTrue(os.path.isfile(legacy_lock_path('bit_long_term')))
        items = eng.selfcheck.refresh(settings, watchlist)
        self.assertEqual((items['legacy_locks'], eng.selfcheck.ok), ({'ok': True, 'detail': ''}, True))

    # ------------------------------------------------------------------ 03b  D25
    def test_03b_selfcheck_rerun_after_kernel_restart_sends_only_what_a_cycle_start_sends(self):
        """D25 (contract section 19) in live mode, on the call the main loop makes every second:
        SelfCheck.poll(settings, dispatcher.engine_lock). The code is the same in both modes. A re-run happens
        once per kernel_boot_id not seen before and sends exactly what the self-check of a cycle start sends:
        nothing when every item passes, one read per FAILING exchange item, nothing during a rate-limit cooldown,
        and nothing at all while engine_lock is held."""
        eng, sim, check = self.eng, self.eng.sim, self.eng.selfcheck
        lock = eng.dispatcher.engine_lock
        boot_before, writes_before = eng.fields['kernel_boot_id'], len(sim.writes)
        self.assertEqual((check.ok, check.reruns), (True, 0))

        def kernel(boot_id):
            eng.set(kernel_boot_id=boot_id)
            eng.refresh()
            return eng.reader.read_settings()

        def poll(settings, times=3):
            before = len(sim.requests)
            fired = [check.poll(settings, lock) for _ in range(times)]
            self.assertTrue(lock.acquire(blocking=False), 'poll left engine_lock held')
            lock.release()
            return fired, [(r['method'], r['path']) for r in sim.requests[before:]]

        def assert_one_mode_read(sent):
            self.assertEqual(len(sent), 1, sent)
            self.assertEqual(sent[0][0], 'GET')
            self.assertTrue(sent[0][1].endswith('/positionSide/dual'), sent)

        try:
            # the bridge was read at start-up and the id is the one seen then: nothing to do
            self.assertEqual(poll(eng.reader.read_settings()), ([False] * 3, []))
            # kernel restart, every item passing: one re-run, published; the only request is what a cycle start sends
            # (第二阶段 E2-6：真实模式每轮复查持仓模式 → 一次 GET positionSide/dual；约定 §4.4 请求清单规则)
            stamp = eng.rows("SELECT updated_ms FROM engine_state WHERE key = 'selfcheck'")[0]['updated_ms']
            time.sleep(0.005)
            self.assertEqual(poll(kernel('kernel-tvb-d25-1')),
                             ([True, False, False], [('GET', '/fapi/v1/positionSide/dual')]))
            self.assertEqual((check.ok, check.reruns), (True, 1))
            self.assertGreater(eng.rows("SELECT updated_ms FROM engine_state WHERE key = 'selfcheck'")[0]['updated_ms'],
                               stamp)
            # one-way account: hedge_mode fails. Same id: no re-run, no request
            sim.dual = False
            self.assertFalse(check.run_startup()['hedge_mode']['ok'])
            self.assertEqual(poll(eng.reader.read_settings()), ([False] * 3, []))
            # kernel restart with ONE failing exchange item: one re-run = one read of the position mode
            fired, sent = poll(kernel('kernel-tvb-d25-2'))
            self.assertEqual(fired, [True, False, False])
            assert_one_mode_read(sent)
            self.assertEqual((check.ok, check.detail), (False, 'hedge_mode'))
            self.assertFalse(self.selfcheck_state()['hedge_mode']['ok'])
            # the account is switched to hedge mode; the next kernel restart re-checks the failing item: it passes
            sim.dual = True
            fired, sent = poll(kernel('kernel-tvb-d25-3'), times=1)
            self.assertEqual(fired, [True])
            assert_one_mode_read(sent)
            self.assertEqual((check.ok, check.detail), (True, ''))
            self.assertTrue(self.selfcheck_state()['hedge_mode']['ok'])
            # rate-limit cooldown: the re-run still happens (file and lock items) but sends nothing
            sim.dual = False
            self.assertFalse(check.run_startup()['hedge_mode']['ok'])
            eng.pool.rate.note_limit(now_ms(), 600)
            try:
                self.assertEqual(poll(kernel('kernel-tvb-d25-4')), ([True, False, False], []))
                self.assertEqual(check.items['hedge_mode'], {'ok': False, 'detail': 'read_failed: rate_limited'})
            finally:
                eng.pool.rate.until_ms = 0                                  # fixture: end the cooldown
            # engine_lock held (a cycle or a switch_model command): nothing happens, nothing is used up ...
            settings = kernel('kernel-tvb-d25-5')
            with lock:
                before = len(sim.requests)
                self.assertEqual([check.poll(settings, lock) for _ in range(3)], [False] * 3)
                self.assertEqual((len(sim.requests), check.reruns), (before, 4))
            # ... and the re-run is done at the next call
            fired, sent = poll(settings)
            self.assertEqual(fired, [True, False, False])
            assert_one_mode_read(sent)
            # ids seen before never re-run anything
            for boot_id in (boot_before, 'kernel-tvb-d25-2', 'kernel-tvb-d25-5', boot_before):
                self.assertEqual(poll(kernel(boot_id), times=2), ([False, False], []), boot_id)
            self.assertEqual(check.reruns, 5)
        finally:
            # fixture: back to the state the next steps expect (hedge mode, the start-up kernel id, all items ok)
            sim.dual = True
            eng.pool.rate.until_ms = 0
            kernel(boot_before)
            items = check.run_startup()
        self.assertEqual({k: v for k, v in items.items() if not v['ok']}, {})
        self.assertTrue(check.ok)
        self.assertEqual(len(sim.writes), writes_before)

    # ------------------------------------------------------------------ 04  D1 permit
    def test_04_live_permit_denies_without_live_confirm(self):
        eng, sim = self.eng, self.eng.sim
        eng.set(live_confirm=False)                                         # the owner withdraws the confirmation
        eng.cross_up('LVB')
        denied = eng.cycle('running')
        self.assertEqual((denied['symbols'], denied['errors'], denied['opens']), (self.N, 0, 0), denied)
        row = eng.symbol_rows(denied['cycle_id'])['LVB/USDT']
        self.assertEqual((row['signal'], row['action'], row['permit'], row['permit_reason']),
                         ('LONG', 'none', 'denied', 'live_not_confirmed'))
        events = eng.rows("SELECT symbol, reason FROM gate_event WHERE cycle_id = ?", (denied['cycle_id'],))
        self.assertEqual(events, [{'symbol': 'LVB/USDT', 'reason': 'live_not_confirmed'}])
        self.assertIsNone(eng.record('LVB'))
        self.assertEqual(sim.writes, [])
        self.assertEqual(eng.rows('SELECT * FROM order_event'), [])
        eng.set(live_confirm=True)

    # ------------------------------------------------------------------ 05
    def test_05_live_open_is_forwarded_and_recorded_ok(self):
        eng, sim = self.eng, self.eng.sim
        eng.cross_up('LVC', 'LVD')
        opened = eng.cycle('running')
        self.assertEqual((opened['symbols'], opened['ok'], opened['errors'], opened['opens'], opened['closes']),
                         (self.N, self.N, 0, 2, 0), opened)
        self.assertEqual(sorted((w['kind'], w['method'], w['symbol'], w['side'], w['positionSide'], w['result'])
                                for w in sim.writes),
                         [('open', 'POST', 'LVCUSDT', 'BUY', 'LONG', 'FILLED'), ('open', 'POST', 'LVDUSDT', 'BUY', 'LONG', 'FILLED')])
        orders = eng.rows('SELECT * FROM order_event ORDER BY symbol')
        self.assertEqual([(o['symbol'], o['side'], o['position_side'], o['category'], o['reason'], o['result'], o['error'],
                           o['mode'], o['cycle_id']) for o in orders],
                         [(b + '/USDT', 'buy', 'LONG', 'open', 'signal', 'ok', None, 'live', opened['cycle_id'])
                          for b in ('LVC', 'LVD')])
        by_symbol = {w['symbol']: w for w in sim.writes}
        for order in orders:
            sent = by_symbol[order['symbol'].replace('/', '')]
            self.assertEqual(str(order['exchange_order_id']), sent['order_id'])
            self.assertAlmostEqual(order['filled'], 0.1, places=9)
            self.assertAlmostEqual(order['avg_price'], 100.0, places=9)
            self.assertEqual(sent['params'].get('newClientOrderId'), order['client_order_id'])
        for base in ('LVC', 'LVD'):
            self.need_long(base)
            self.assertEqual(eng.record_path(base), os.path.join(TREE, 'bit', 'data', 'bit_positions',
                                                                 'bit_short_term_position_%s_USDT.json' % base))
        positions = eng.rows('SELECT symbol, side, program, origin FROM position ORDER BY symbol')
        self.assertEqual(positions, [{'symbol': b + '/USDT', 'side': 'long', 'program': 'short', 'origin': 'strategy'}
                                     for b in ('LVC', 'LVD')])
        self.assertEqual(eng.held(), {'LVC/USDT', 'LVD/USDT'})
        self.assertEqual(eng.state('opens_today'), '2')
        self.assertFalse(os.path.exists(os.path.join(multi_cfg.DRY_DATA_ROOT, 'bit_positions',
                                                     'bit_short_term_position_LVC_USDT.json')))

    # ------------------------------------------------------------------ 06
    def test_06_rejected_open_is_recorded_failed_and_leaves_no_position(self):
        eng, sim = self.eng, self.eng.sim
        self.need_long('LVC')
        writes_before, orders_before = len(sim.writes), eng.count('order_event')
        sim.inject_http('/fapi/v1/order', status=400, times=None, method='POST', symbol='LVEUSDT', code=-2019,
                        msg='Margin is insufficient.')
        eng.cross_up('LVE')
        try:
            summary = eng.cycle('running')
        finally:
            sim.clear_faults()
        new_writes = sim.writes[writes_before:]
        new_orders = eng.rows('SELECT * FROM order_event ORDER BY id')[orders_before:]
        self.measured['rejected_open'] = {'attempts_forwarded': len(new_writes), 'summary': summary}
        self.assertGreaterEqual(len(new_writes), 1)
        self.assertEqual({(w['symbol'], w['result']) for w in new_writes}, {('LVEUSDT', 'INJECTED HTTP 400')})
        self.assertEqual(len(new_orders), len(new_writes))                  # every forwarded attempt has its record
        for order in new_orders:
            self.assertEqual((order['symbol'], order['category'], order['result'], order['mode'], order['cycle_id']),
                             ('LVE/USDT', 'open', 'failed', 'live', summary['cycle_id']))
            self.assertIn('-2019', order['error'])
            self.assertNotIn(DUMMY_KEY, order['error'])
            self.assertIsNone(order['exchange_order_id'])
        self.assertIsNone(eng.record('LVE'))
        self.assertEqual(sim.pos.get('LVEUSDT', {}).get('LONG', 0.0), 0.0)
        self.assertEqual(eng.held(), {'LVC/USDT', 'LVD/USDT'})
        self.assertEqual(summary['opens'], 0)
        row = eng.symbol_rows(summary['cycle_id'])['LVE/USDT']
        self.assertEqual((row['signal'], row['permit']), ('LONG', 'granted'))      # permitted, the exchange refused
        self.assertEqual(eng.count('position'), 2)

    # ------------------------------------------------------------------ 07  D6
    def test_07_preflight_failure_skips_the_whole_cycle_and_changes_no_state(self):
        eng, sim = self.eng, self.eng.sim
        self.need_long('LVC')
        self.need_long('LVD')
        recorded = []
        eng.pool.client_for_thread()._sleep = recorded.append               # D16 delays of the pre-flight client
        tree_before = B.tree_snapshot()
        counts = {t: eng.count(t) for t in ('symbol_cycle', 'order_event', 'position', 'trade', 'account_snapshot', 'fill')}
        positions_before = eng.rows('SELECT * FROM position ORDER BY symbol')
        requests_before, writes_before = len(sim.requests), len(sim.writes)
        klines_before = sim.count('GET', '/klines')
        eng.cross_up('LVF')                                                 # a crossing is waiting: it must not be acted on
        sim.inject_http('/positionRisk', status=503, times=None)
        try:
            skipped = eng.cycle('running')
        finally:
            sim.clear_faults()
        self.assertEqual((skipped['note'], skipped['symbols'], skipped['ok'], skipped['errors'], skipped['skipped'],
                          skipped['opens'], skipped['closes']), ('account_unreachable', 0, 0, 0, 0, 0, 0), skipped)
        cycle = eng.rows('SELECT * FROM cycle WHERE cycle_id = ?', (skipped['cycle_id'],))[0]
        self.assertEqual((cycle['note'], cycle['symbols'], cycle['mode']), ('account_unreachable', 0, 'live'))
        self.assertIsNotNone(cycle['finished_ms'])
        self.assertEqual({t: eng.count(t) for t in counts}, counts)         # no row of any kind for this cycle
        self.assertEqual(eng.rows('SELECT * FROM position ORDER BY symbol'), positions_before)
        new_requests = sim.requests[requests_before:]
        # nothing else was asked, except the per-cycle position-mode re-check of the self-check at the cycle start
        # (第二阶段 E2-6：一次 GET positionSide/dual；约定 §4.4 请求清单规则)
        self.assertEqual({r['path'].rsplit('/', 1)[-1] for r in new_requests}, {'positionRisk', 'dual'})
        tries = 1 + len(multi_cfg.POSITION_READ_RETRY_DELAYS_S)
        self.assertEqual(len(new_requests), 2 * tries + 1)                  # D6: 2 tries, each with the D16 retries
        self.assertEqual(recorded, list(multi_cfg.POSITION_READ_RETRY_DELAYS_S) * 2)
        self.assertEqual((sim.count('GET', '/klines'), len(sim.writes)), (klines_before, writes_before))
        changed = [k for k in B.tree_changes(tree_before) if not k.startswith('bit/data/logs/')]
        self.assertEqual(changed, [], 'a skipped cycle changed state files')
        self.assertEqual(eng.held(), {'LVC/USDT', 'LVD/USDT'})
        # balance unreadable, positions readable: the cycle runs, held symbols are managed, opens are denied
        sim.inject_http('/account', status=503, times=None)
        sim.inject_http('/balance', status=503, times=None)
        try:
            partial = eng.cycle('running')
        finally:
            sim.clear_faults()
        self.assertEqual((partial['note'], partial['symbols'], partial['opens']), (None, self.N, 0), partial)
        rows = eng.symbol_rows(partial['cycle_id'])
        # (here the original strategy's own balance read fails too, so it gives up before it asks for a permit)
        self.assertEqual(rows['LVF/USDT']['signal'], 'LONG')
        self.assertIn((rows['LVF/USDT']['permit'], rows['LVF/USDT']['permit_reason']),
                      ((None, None), ('denied', 'leverage_unknown')))
        self.measured['balance_down_everywhere'] = {k: rows['LVF/USDT'][k] for k in ('action', 'permit', 'permit_reason', 'error')}
        self.assertEqual((rows['LVC/USDT']['group_no'], rows['LVD/USDT']['group_no']), (1, 1))
        self.assertEqual(eng.held(), {'LVC/USDT', 'LVD/USDT'})
        self.assertIsNone(eng.record('LVF'))
        self.assertEqual(len(sim.writes), writes_before)
        snapshot = eng.rows('SELECT * FROM account_snapshot WHERE cycle_id = ?', (partial['cycle_id'],))[0]
        self.assertIsNone(snapshot['equity'])
        # D6 proper: ONLY the pre-flight balance read fails (the first balance request of the cycle); the
        # strategy's own read works, it asks for the permit, and the arbiter denies: leverage_unknown
        eng.cross_up('LVI')
        fault = sim.inject_http('/account', status=503, times=1)
        try:
            denied = eng.cycle('running')
        finally:
            sim.clear_faults()
        self.assertEqual(fault['hits'], 1)
        self.assertEqual((denied['note'], denied['symbols'], denied['errors'], denied['opens']), (None, self.N, 0, 0), denied)
        row = eng.symbol_rows(denied['cycle_id'])['LVI/USDT']
        self.assertEqual((row['signal'], row['action'], row['permit'], row['permit_reason']),
                         ('LONG', 'none', 'denied', 'leverage_unknown'))
        self.assertIn({'symbol': 'LVI/USDT', 'reason': 'leverage_unknown'},
                      eng.rows('SELECT symbol, reason FROM gate_event WHERE cycle_id = ?', (denied['cycle_id'],)))
        self.assertIsNone(eng.record('LVI'))
        self.assertEqual(eng.held(), {'LVC/USDT', 'LVD/USDT'})
        self.assertEqual(len(sim.writes), writes_before)

    # ------------------------------------------------------------------ 08
    def test_08_command_close_is_forwarded_then_backfilled_to_actual_values(self):
        eng, sim = self.eng, self.eng.sim
        self.need_long('LVC')
        writes_before = len(sim.writes)
        op_id, ack, finished = eng.run_command('close_one', symbol='LVC/USDT', side='long')
        self.assertEqual(finished, 1)
        self.assertEqual((ack['status'], ack['reason'], ack['mode']), ('ok', None, 'live'), ack)
        entry = ack['per_position'][0]
        self.assertEqual((entry['symbol'], entry['side'], entry['result'], entry['remaining_amount']),
                         ('LVCUSDT', 'long', 'closed', 0.0))
        sent = sim.writes[writes_before:]
        self.assertEqual([(w['kind'], w['method'], w['symbol'], w['side'], w['positionSide'], w['result']) for w in sent],
                         [('close', 'POST', 'LVCUSDT', 'SELL', 'LONG', 'FILLED')])
        self.assertEqual(str(entry['order_id']), sent[0]['order_id'])
        order = eng.rows('SELECT * FROM order_event ORDER BY id DESC LIMIT 1')[0]
        self.assertEqual((order['symbol'], order['category'], order['reason'], order['result'], order['error'],
                          str(order['exchange_order_id'])),
                         ('LVC/USDT', 'close', 'web_command', 'ok', None, sent[0]['order_id']))
        self.assertIsNone(eng.record('LVC'))
        self.assertEqual(sim.pos['LVCUSDT']['LONG'], 0.0)
        trade = eng.rows("SELECT * FROM trade WHERE symbol = 'LVC/USDT'")
        self.assertEqual([(t['side'], t['exit_reason'], t['pnl_is_estimate'], t['mode'], str(t['exit_order_id'])) for t in trade],
                         [('long', 'web_command', 1, 'live', sent[0]['order_id'])])
        self.assertAlmostEqual(trade[0]['exit_price'], 100.0, places=9)     # the estimate
        self.assertIn('LVC/USDT', json.loads(eng.state('backfill_pending') or '{}'))
        # what the exchange reports for that close: another price, a realised loss and a fee
        closing = [t for t in sim.trades['LVCUSDT'] if str(t['orderId']) == sent[0]['order_id']]
        self.assertEqual(len(closing), 1)
        closing[0].update(price='98.5', realizedPnl='-0.15', commission='0.004925')
        following = eng.cycle('running')                                    # LVC is flat and on the list: group 2
        self.assertEqual(following['errors'], 0, following)
        self.assertGreater(sim.symbol_count('GET', '/userTrades', 'LVCUSDT'), 0)
        fills = eng.rows("SELECT * FROM fill WHERE symbol = 'LVC/USDT' ORDER BY ts_ms, id")
        self.assertEqual([(f['side'], f['position_side'], f['amount']) for f in fills],
                         [('buy', 'LONG', 0.1), ('sell', 'LONG', 0.1)])
        self.assertEqual((fills[1]['exchange_order_id'], fills[1]['price'], fills[1]['fee'], fills[1]['fee_asset'],
                          fills[1]['realized_pnl']), (sent[0]['order_id'], 98.5, 0.004925, 'USDT', -0.15))
        trade = eng.rows("SELECT * FROM trade WHERE symbol = 'LVC/USDT'")[0]
        # R-23（E3-3 第 5 步）：资金费读完的时刻还没到平仓之后 60 秒 → 仍是估算（1），cost_note 写 missing:funding
        self.assertEqual((trade['pnl_is_estimate'], trade['gross_pnl'], trade['fee']), (1, -0.15, None))
        self.assertEqual(trade['cost_note'], 'missing:funding')
        self.assertAlmostEqual(trade['exit_price'], 98.5, places=9)         # amount-weighted average of the fills
        self.assertAlmostEqual(trade['net_pnl'], -0.15, places=9)            # 净 = 毛（未扣费的估算口径）
        self.assertNotIn('LVC/USDT', json.loads(eng.state('backfill_pending') or '{}'))
        # D12: the dry-only command is refused in live mode
        _op, ack, finished = eng.run_command('dry_inject_position', symbol='LVG/USDT', side='long', amount=0.5)
        self.assertEqual((finished, ack['status'], ack['reason'], ack['mode']), (1, 'refused', 'dry_only', 'live'))
        self.assertEqual(len(sim.writes), writes_before + 1)
        # R-23 变体（E3-3 第 5 步）：资金费读完的时刻 = 平仓时刻 + 60 秒（期间没有资金费流水）→ 实际值（0）
        eng.ledger.set_state('funding_checked_ms', trade['exit_ms'] + 60000)
        eng.ledger.apply_fills_to_trades('LVC/USDT')
        trade = eng.rows("SELECT * FROM trade WHERE symbol = 'LVC/USDT'")[0]
        self.assertEqual((trade['pnl_is_estimate'], trade['gross_pnl'], trade['fee']), (0, -0.15, 0.004925))
        self.assertAlmostEqual(trade['net_pnl'], -0.154925, places=9)
        self.assertEqual(trade['cost_note'], 'actual')

    # ------------------------------------------------------------------ 08a  D11 on the real ccxt path
    def test_08a_partial_close_replaces_the_exchange_stop_order_and_a_full_close_leaves_none(self):
        """D11 in live mode: the stop order the ORIGINAL trailing-stop code placed is cancelled and placed
        again for the remaining amount; after the full close no stop order is left on the (simulated) exchange."""
        eng, sim = self.eng, self.eng.sim
        eng.cross_up('LVJ')
        opened = eng.cycle('running')
        self.assertEqual((opened['errors'], opened['opens']), (0, 1), opened)
        self.need_long('LVJ')
        # fixture as in the dry scenario: the entry time in the trailing record is moved three days back, so
        # that candles after the entry exist and the original code places its stop order in the next cycle
        trailing = eng.trailing('LVJ')
        self.assertIsNone(trailing.get('binance_stop_order_id'))
        trailing['entry_time'] = (datetime.datetime.now() - datetime.timedelta(days=3)).isoformat()
        B.write_json(eng.trailing_path('LVJ'), trailing)
        writes_before = len(sim.writes)
        managed = eng.cycle('running')
        self.assertEqual((managed['errors'], managed['opens'], managed['closes']), (0, 0, 0), managed)
        trailing = eng.trailing('LVJ')
        old_id, stop_price = str(trailing.get('binance_stop_order_id')), trailing['current_stop_loss']
        placed = sim.writes[writes_before:]
        self.assertEqual([(w['kind'], w['method'], w['symbol'], w['side'], w['positionSide'], w['result'], w['order_id'])
                          for w in placed], [('algo_create', 'POST', 'LVJUSDT', 'SELL', 'LONG', 'NEW', old_id)])
        self.assertEqual((sim.algo[old_id]['status'], sim.algo[old_id]['quantity']), ('NEW', '0.1'))
        self.assertAlmostEqual(float(sim.algo[old_id]['triggerPrice']), stop_price, places=2)
        order = eng.rows('SELECT * FROM order_event ORDER BY id DESC LIMIT 1')[0]
        self.assertEqual((order['symbol'], order['category'], order['side'], order['position_side'], order['reason'],
                          order['result'], order['error'], str(order['exchange_order_id']), order['cycle_id']),
                         ('LVJ/USDT', 'stop_place', 'sell', 'LONG', 'stop', 'ok', None, old_id, managed['cycle_id']))
        position = eng.rows("SELECT * FROM position WHERE symbol = 'LVJ/USDT'")[0]
        self.assertEqual(str(position['stop_order_id']), old_id)
        self.assertEqual(eng.count('stop_history', "symbol = 'LVJ/USDT'"), 1)

        # partial_close 0.5: close 0.05, cancel the old stop, place a new one for 0.05 at the same stop price
        writes_before, orders_before = len(sim.writes), eng.count('order_event')
        _op, ack, finished = eng.run_command('partial_close', symbol='LVJ/USDT', fraction=0.5)
        self.assertEqual((finished, ack['status'], ack['reason'], ack['warnings'], ack['mode']),
                         (1, 'ok', None, [], 'live'), ack)
        entry = ack['per_position'][0]
        self.assertEqual((entry['symbol'], entry['side'], entry['result'], entry['reason'], entry['remaining_amount']),
                         ('LVJUSDT', 'long', 'partially_closed', None, 0.05))
        sent = sim.writes[writes_before:]
        new_id = str(eng.trailing('LVJ')['binance_stop_order_id'])
        self.assertNotEqual(new_id, old_id)
        self.assertEqual([(w['kind'], w['method'], w['symbol'], w['result']) for w in sent], [
            ('close', 'POST', 'LVJUSDT', 'FILLED'), ('algo_cancel', 'DELETE', 'LVJUSDT', 'CANCELED'),
            ('algo_create', 'POST', 'LVJUSDT', 'NEW')])
        self.assertEqual((sent[0]['params'].get('quantity'), sent[0]['side'], sent[0]['positionSide']), ('0.05', 'SELL', 'LONG'))
        self.assertEqual(str(entry['order_id']), sent[0]['order_id'])
        self.assertEqual(str(sent[1]['params'].get('algoId')), old_id)
        self.assertEqual((sent[2]['order_id'], sent[2]['params'].get('quantity'), sent[2]['side'], sent[2]['positionSide']),
                         (new_id, '0.05', 'SELL', 'LONG'))
        self.assertEqual(sim.algo[old_id]['status'], 'CANCELED')
        self.assertEqual((sim.algo[new_id]['status'], sim.algo[new_id]['quantity']), ('NEW', '0.05'))
        self.assertAlmostEqual(float(sim.algo[new_id]['triggerPrice']), stop_price, places=2)
        orders = eng.rows('SELECT * FROM order_event ORDER BY id')[orders_before:]
        self.assertEqual([(o['symbol'], o['category'], o['reason'], o['result'], o['error'], str(o['exchange_order_id']))
                          for o in orders], [
            ('LVJ/USDT', 'close', 'web_command', 'ok', None, sent[0]['order_id']),
            ('LVJ/USDT', 'stop_cancel', 'web_command', 'ok', None, old_id),
            ('LVJ/USDT', 'stop_place', 'web_command', 'ok', None, new_id)])
        self.assertEqual((eng.record('LVJ')['amount'], eng.trailing('LVJ')['position_amount']), (0.05, 0.05))
        self.assertEqual(eng.trailing('LVJ')['current_stop_loss'], stop_price)
        self.assertEqual(sim.pos['LVJUSDT']['LONG'], 0.05)
        position = eng.rows("SELECT * FROM position WHERE symbol = 'LVJ/USDT'")[0]
        self.assertEqual((position['amount'], str(position['stop_order_id'])), (0.05, new_id))
        # the next cycle manages the reduced position: it is neither wiped nor resized, the stop order stays
        writes_before = len(sim.writes)
        managed = eng.cycle('running')
        self.assertEqual((managed['errors'], managed['opens'], managed['closes']), (0, 0, 0), managed)
        self.assertEqual(eng.record('LVJ')['amount'], 0.05)
        self.assertEqual(str(eng.trailing('LVJ')['binance_stop_order_id']), new_id)
        self.assertEqual(sim.writes[writes_before:], [])

        # close_one on the rest: the position is closed and the stop order cancelled - none is left NEW
        writes_before = len(sim.writes)
        _op, ack, finished = eng.run_command('close_one', symbol='LVJ/USDT', side='long')
        self.assertEqual((finished, ack['status'], ack['reason'], ack['warnings']), (1, 'ok', None, []), ack)
        self.assertEqual((ack['per_position'][0]['result'], ack['per_position'][0]['remaining_amount']), ('closed', 0.0))
        sent = sim.writes[writes_before:]
        self.assertEqual([(w['kind'], w['result']) for w in sent], [('close', 'FILLED'), ('algo_cancel', 'CANCELED')])
        self.assertEqual((sent[0]['params'].get('quantity'), str(sent[1]['params'].get('algoId'))), ('0.05', new_id))
        self.assertEqual([k for k, v in sim.algo.items() if v['symbol'] == 'LVJUSDT' and v['status'] == 'NEW'], [],
                         'a stop order was left on the exchange after the position was closed')
        self.assertEqual(sim.pos['LVJUSDT']['LONG'], 0.0)
        self.assertIsNone(eng.record('LVJ'))
        self.assertEqual(eng.count('position', "symbol = 'LVJ/USDT'"), 0)
        self.assertEqual(eng.held(), {'LVD/USDT'})

    # ------------------------------------------------------------------ 08b  section 17 C3, D19
    def test_08b_close_with_unknown_outcome_is_settled_by_reading_the_position(self):
        """The answer to the close order never arrives (the original close function then returns no order).
        The command re-reads the position and settles on what the exchange shows."""
        eng, sim = self.eng, self.eng.sim
        eng.cross_up('LVG', 'LVH')
        opened = eng.cycle('running')
        self.assertEqual((opened['errors'], opened['opens']), (0, 2), opened)
        self.need_long('LVG')
        self.need_long('LVH')
        order_path = '/fapi/v1/order'

        def state(base):
            return (B.file_state(eng.record_path(base)), B.file_state(eng.trailing_path(base)),
                    eng.rows('SELECT amount, version FROM position WHERE symbol = ?', (base + '/USDT',)),
                    eng.count('trade', 'symbol = ?', (base + '/USDT',)))

        def last_orders(n):
            return eng.rows('SELECT * FROM order_event ORDER BY id DESC LIMIT %d' % n)[::-1]

        # (a) partial_close, the request never reached the exchange: nothing changed -> failed, state untouched
        before, writes_before = state('LVG'), len(sim.writes)
        plan = sim.raise_next(order_path, ccxt.RequestTimeout, times=1, method='POST')
        _op, ack, finished = eng.run_command('partial_close', symbol='LVG/USDT', fraction=0.5)
        self.assertEqual((finished, plan['hits']), (1, 1))
        self.assertEqual((ack['status'], ack['reason'], ack['warnings']), ('failed', 'close_order_not_submitted', []), ack)
        entry = ack['per_position'][0]
        self.assertEqual((entry['symbol'], entry['side'], entry['result'], entry['reason'], entry['order_id']),
                         ('LVGUSDT', 'long', 'failed', 'close_order_not_submitted', None))
        self.assertAlmostEqual(entry['remaining_amount'], 0.1, places=9)
        self.assertEqual(state('LVG'), before, 'a partial close that did not happen changed the state')
        self.assertEqual(len(sim.writes) - writes_before, 1)                # sent once, never repeated
        order = last_orders(1)[0]
        self.assertEqual((order['symbol'], order['category'], order['reason'], order['result']),
                         ('LVG/USDT', 'close', 'web_command', 'failed'))
        self.assertIn('RequestTimeout', order['error'])
        self.need_long('LVG')

        # (b) partial_close, executed by the exchange, answer lost: the difference counts as filled (C3)
        writes_before, trades_before = len(sim.writes), eng.count('trade')
        plan = sim.lose_answer(order_path)
        op_id, ack, finished = eng.run_command('partial_close', symbol='LVG/USDT', fraction=0.5)
        self.assertEqual((finished, plan['hits']), (1, 1))
        self.assertEqual((ack['status'], ack['reason']), ('ok', None), ack)
        self.assertEqual(ack['warnings'], ['LVGUSDT: outcome_confirmed_by_position_read 0.1 -> 0.05'])
        entry = ack['per_position'][0]
        self.assertEqual((entry['symbol'], entry['side'], entry['result'], entry['reason'], entry['order_id'],
                          entry['remaining_amount']),
                         ('LVGUSDT', 'long', 'partially_closed', 'outcome_confirmed_by_position_read', None, 0.05), ack)
        sent = sim.writes[writes_before:]
        self.assertEqual([(w['kind'], w['symbol'], w['result'], w['params'].get('quantity')) for w in sent],
                         [('close', 'LVGUSDT', 'FILLED', '0.05')])          # one order, filled by the exchange
        self.assertEqual(sim.pos['LVGUSDT']['LONG'], 0.05)
        record = eng.record('LVG')
        self.assertEqual((record['side'], record['amount']), ('long', 0.05))
        self.assertEqual(eng.trailing('LVG')['position_amount'], 0.05)
        self.assertTrue(eng.trailing('LVG')['has_position'])
        self.assertEqual([(p['side'], p['amount']) for p in eng.rows("SELECT * FROM position WHERE symbol = 'LVG/USDT'")],
                         [('long', 0.05)])
        trade = eng.rows('SELECT * FROM trade ORDER BY id')[trades_before:]
        self.assertEqual([(t['symbol'], t['side'], t['amount'], t['exit_reason'], t['exit_order_id'], t['pnl_is_estimate'],
                           t['mode']) for t in trade], [('LVG/USDT', 'long', 0.05, 'web_command', None, 1, 'live')])
        order = last_orders(1)[0]                                           # the wrapper saw only the lost answer
        self.assertEqual((order['category'], order['result'], order['req_amount']), ('close', 'failed', 0.05))
        self.assertEqual(eng.rows('SELECT status FROM command_log WHERE op_id = ?', (op_id,)), [{'status': 'ok'}])
        # the next ordinary close of the rest is accepted by the exchange (record and account agree)
        # (c) close_one, executed, answer lost: position read shows flat -> closed (D19)
        writes_before, trades_before = len(sim.writes), eng.count('trade')
        plan = sim.lose_answer(order_path)
        _op, ack, finished = eng.run_command('close_one', symbol='LVG/USDT', side='long')
        self.assertEqual((finished, plan['hits']), (1, 1))
        self.assertEqual((ack['status'], ack['reason']), ('ok', None), ack)
        entry = ack['per_position'][0]
        self.assertEqual((entry['result'], entry['reason'], entry['order_id'], entry['remaining_amount']),
                         ('closed', 'outcome_confirmed_by_position_read', None, 0.0), ack)
        self.assertEqual([(w['kind'], w['result'], w['params'].get('quantity')) for w in sim.writes[writes_before:]],
                         [('close', 'FILLED', '0.05')])
        self.assertEqual(sim.pos['LVGUSDT']['LONG'], 0.0)
        self.assertIsNone(eng.record('LVG'))
        self.assertFalse((eng.trailing('LVG') or {}).get('has_position'))
        self.assertEqual(eng.count('position', "symbol = 'LVG/USDT'"), 0)
        trade = eng.rows('SELECT * FROM trade ORDER BY id')[trades_before:]
        self.assertEqual([(t['symbol'], t['side'], t['exit_reason'], t['pnl_is_estimate']) for t in trade],
                         [('LVG/USDT', 'long', 'web_command', 1)])

        # (d) close_one, the request never reached the exchange: still open -> failed, record kept
        before, writes_before = state('LVH'), len(sim.writes)
        plan = sim.raise_next(order_path, ccxt.RequestTimeout, times=1, method='POST')
        _op, ack, finished = eng.run_command('close_one', symbol='LVH/USDT', side='long')
        self.assertEqual((finished, plan['hits']), (1, 1))
        self.assertEqual((ack['status'], ack['reason']), ('failed', 'close_order_not_submitted'), ack)
        entry = ack['per_position'][0]
        self.assertEqual((entry['result'], entry['reason'], entry['order_id']), ('failed', 'close_order_not_submitted', None))
        self.assertAlmostEqual(entry['remaining_amount'], 0.1, places=9)
        self.assertEqual(state('LVH'), before)
        self.assertEqual(len(sim.writes) - writes_before, 1)
        self.need_long('LVH')

        # D10 in live mode: reset_symbol is refused while the exchange shows the position, and also when the
        # exchange cannot be asked
        _op, ack, finished = eng.run_command('reset_symbol', symbol='LVH/USDT')
        self.assertEqual((finished, ack['status'], ack['reason']), (1, 'refused', 'position_open'), ack)
        self.assertEqual([(e['symbol'], e['side'], e['result'], e['reason']) for e in ack['per_position']],
                         [('LVHUSDT', 'long', 'skipped', 'position_open')])
        waits = []
        eng.pool.client_for_thread()._sleep = waits.append                  # D16 delays: recorded, not waited
        sim.inject_http('/positionRisk', status=503, times=None)
        try:
            _op, ack, finished = eng.run_command('reset_symbol', symbol='LVH/USDT')
        finally:
            sim.clear_faults()
        self.assertEqual((finished, ack['status'], ack['reason'], ack['per_position']),
                         (1, 'refused', 'exchange_unreachable', []), ack)
        self.assertEqual(waits, list(multi_cfg.POSITION_READ_RETRY_DELAYS_S))
        self.assertEqual(state('LVH'), before, 'a refused reset changed the state')
        self.assertEqual(len(sim.writes) - writes_before, 1)

        # (e) the position read after an unknown outcome fails as well: nothing is assumed, state untouched
        writes_before = len(sim.writes)
        reads_down = []                                                     # the reads BEFORE the order work
        sim.raise_next(order_path, ccxt.RequestTimeout, times=1, method='POST',
                       then=lambda: reads_down.append(sim.inject_http('/positionRisk', status=503, times=None)))
        recorded = []
        eng.pool.client_for_thread()._sleep = recorded.append               # D16 delays: recorded, not waited
        try:
            _op, ack, finished = eng.run_command('partial_close', symbol='LVH/USDT', fraction=0.5)
        finally:
            sim.clear_faults()
        self.assertEqual(len(reads_down), 1)
        self.assertEqual(reads_down[0]['hits'], 1 + len(multi_cfg.POSITION_READ_RETRY_DELAYS_S))
        self.assertEqual(recorded, list(multi_cfg.POSITION_READ_RETRY_DELAYS_S))
        self.assertEqual(len(sim.writes) - writes_before, 1)
        self.assertEqual((ack['status'], ack['reason']), ('failed', 'close_order_not_submitted'), ack)
        self.assertEqual((ack['per_position'][0]['result'], ack['per_position'][0]['remaining_amount']), ('failed', None))
        self.assertEqual(state('LVH'), before)
        self.need_long('LVH')

        # (f) partial_close whose answer is lost while the rest disappears as well (re-read shows flat):
        #     the whole position is settled as closed. Here: the account holds only 0.05 of the recorded 0.1.
        sim.set_position('LVHUSDT', 'LONG', 0.05, 100.0)
        writes_before, trades_before = len(sim.writes), eng.count('trade')
        plan = sim.lose_answer(order_path)
        _op, ack, finished = eng.run_command('partial_close', symbol='LVH/USDT', fraction=0.5)
        self.assertEqual((finished, plan['hits']), (1, 1))
        self.assertEqual((ack['status'], ack['reason']), ('ok', None), ack)
        entry = ack['per_position'][0]
        self.assertEqual((entry['result'], entry['reason'], entry['order_id'], entry['remaining_amount']),
                         ('closed', 'outcome_confirmed_by_position_read', None, 0.0), ack)
        self.assertIn('LVHUSDT: partial_close_filled_whole_position', ack['warnings'])
        self.assertEqual(sim.pos['LVHUSDT']['LONG'], 0.0)
        self.assertIsNone(eng.record('LVH'))
        self.assertEqual(eng.count('position', "symbol = 'LVH/USDT'"), 0)
        trade = eng.rows('SELECT * FROM trade ORDER BY id')[trades_before:]
        self.assertEqual([(t['symbol'], t['amount'], t['exit_reason']) for t in trade], [('LVH/USDT', 0.05, 'web_command')])
        self.assertEqual(eng.held(), {'LVD/USDT'})
        self.assertFalse(eng.pool.rate.limited(now_ms()))

    # ------------------------------------------------------------------ 08c  D20 in a real cycle
    def test_08c_rate_limit_on_the_position_read_of_a_held_symbol_keeps_its_record(self):
        """The pre-flight read works; the NEXT position read (the held symbol's worker, inside the original
        strategy) gets HTTP 429. Without D20 the original reconcile would take the failed read for "closed
        outside", wipe the record and cancel the stop. With D20 the read is answered from the pre-flight rows."""
        eng, sim = self.eng, self.eng.sim
        record = self.need_long('LVD')
        files_before = (B.file_state(eng.record_path('LVD')), eng.trailing('LVD'))
        ledger_before = eng.rows("SELECT symbol, side, amount, origin FROM position ORDER BY symbol")
        self.assertEqual([p['symbol'] for p in ledger_before], ['LVD/USDT'])
        counts = {t: eng.count(t) for t in ('order_event', 'trade')}
        hits_before = eng.count('gate_event', "reason = 'rate_limit_hit'")
        writes_before, reads_before = len(sim.writes), sim.count('GET', '/positionRisk')
        plan = sim.inject_after('/positionRisk', 1, status=429, times=1, retry_after=90)
        try:
            hit = eng.cycle('running')
            fault = plan['armed']
            self.assertIsNotNone(fault, 'no position read followed the pre-flight read')
            self.assertEqual(fault['hits'], 1)
            self.assertTrue(eng.pool.rate.limited(now_ms()))
            rows = eng.symbol_rows(hit['cycle_id'])
            self.measured['d20_cycle'] = {'summary': hit, 'LVD': {k: rows['LVD/USDT'][k] for k in (
                'group_no', 'action', 'error', 'signal', 'permit')}}
            # the held symbol was processed with the pre-flight rows and keeps everything
            snap = eng.rows("SELECT * FROM gate_event WHERE cycle_id = ? AND reason = 'positions_from_snapshot'",
                            (hit['cycle_id'],))
            self.assertEqual([e['symbol'] for e in snap], ['LVD/USDT'], 'D20: the read was not answered from the snapshot')
            limit = eng.rows("SELECT * FROM gate_event WHERE cycle_id = ? AND reason = 'rate_limit_hit'", (hit['cycle_id'],))
            self.assertEqual(len(limit), 1)
            self.assertIn('fetch_positions', limit[0]['detail'])
            self.assertIn('cooldown_s=90', limit[0]['detail'])
            self.assertEqual(eng.count('gate_event', "reason = 'rate_limit_hit'"), hits_before + 1)
            after = eng.record('LVD')
            self.assertIsNotNone(after, 'the record of an OPEN position was wiped after a rate-limited read')
            self.assertEqual((after['side'], after['amount'], after.get('entry_price')),
                             (record['side'], record['amount'], record.get('entry_price')))
            self.assertTrue(eng.trailing('LVD')['has_position'])
            self.assertEqual(eng.trailing('LVD').get('binance_stop_order_id'), files_before[1].get('binance_stop_order_id'))
            self.assertEqual(eng.held(), {'LVD/USDT'})
            self.assertEqual(eng.rows("SELECT symbol, side, amount, origin FROM position ORDER BY symbol"), ledger_before)
            self.assertEqual({t: eng.count(t) for t in counts}, counts)     # no order, no trade ("external" close)
            self.assertEqual(len(sim.writes), writes_before)                # nothing cancelled, nothing closed
            self.assertAlmostEqual(sim.pos['LVDUSDT']['LONG'], 0.1, places=9)
            self.assertEqual((rows['LVD/USDT']['group_no'], rows['LVD/USDT']['action'], rows['LVD/USDT']['error']),
                             (1, 'none', None), rows['LVD/USDT'])
            # exactly two position requests in the cycle: the pre-flight and the one that got 429
            self.assertEqual(sim.count('GET', '/positionRisk') - reads_before, 2)
            # D5: the symbols that had not started are skipped, not "managed" with a failed read
            others = [r for s, r in rows.items() if s != 'LVD/USDT']
            self.assertEqual(len(others), self.N - 1)
            self.assertEqual({(r['action'], r['error'], r['group_no']) for r in others}, {('skipped', 'rate_limited', 2)})
            self.assertEqual((hit['symbols'], hit['skipped'], hit['errors'], hit['opens'], hit['closes']),
                             (self.N, self.N - 1, 0, 0, 0), hit)
        finally:
            sim.clear_faults()
            sim.arm_plan = []
            eng.pool.rate.until_ms = 0      # fixture: end the cooldown so that step 09 starts from a clean state

    # ------------------------------------------------------------------ 09  D5 / D18 in live mode
    def test_09_rate_limit_in_a_cycle_then_close_all_still_runs(self):
        eng, sim = self.eng, self.eng.sim
        record_before = B.file_state(eng.record_path('LVD'))
        self.assertIsNotNone(record_before, 'scenario step missing: LVD is not held')
        hits_before = eng.count('gate_event', "reason = 'rate_limit_hit'")
        fault = sim.inject_http('/klines', status=429, times=1, retry_after=90)
        hit = eng.cycle('running')
        self.assertEqual(fault['hits'], 1)
        self.assertTrue(eng.pool.rate.limited(now_ms()))
        self.assertGreaterEqual(eng.pool.rate.until_ms - now_ms(), 80_000)  # max(60 s, Retry-After 90 s)
        events = eng.rows("SELECT * FROM gate_event WHERE reason = 'rate_limit_hit' ORDER BY id")[hits_before:]
        self.assertEqual(len(events), 1, events)
        self.assertIn('cooldown_s=90', events[0]['detail'])
        self.assertEqual(eng.state('rate_limited_until_ms'), str(eng.pool.rate.until_ms))
        self.assertGreaterEqual(hit['errors'] + hit['skipped'], 1)
        # the next cycle sends nothing at all and manages nothing (a failed position read would be taken for
        # "closed outside" by the original reconcile code and wipe the record)
        requests_before = len(sim.requests)
        cooled = eng.cycle('running')
        self.assertEqual(len(sim.requests), requests_before)
        self.assertEqual((cooled['note'], cooled['opens'], cooled['closes']), ('rate_limited', 0, 0), cooled)
        self.assertEqual(B.file_state(eng.record_path('LVD')), record_before, 'the held position record was touched')
        self.assertEqual(eng.held(), {'LVD/USDT'})
        self.assertAlmostEqual(sim.pos['LVDUSDT']['LONG'], 0.1, places=9)
        self.assertEqual(eng.count('gate_event', "reason = 'rate_limit_hit'"), hits_before + 1)
        # D18: a closing command is executed during the cooldown, with the gate closed
        eng.refresh('stopped')
        writes_before = len(sim.writes)
        _op, ack, finished = eng.run_command('close_all')
        self.assertEqual((finished, ack['status'], ack['mode']), (1, 'ok', 'live'), ack)
        self.assertEqual([(e['symbol'], e['side'], e['result']) for e in ack['per_position']], [('LVDUSDT', 'long', 'closed')])
        self.assertEqual([(w['kind'], w['symbol'], w['result']) for w in sim.writes[writes_before:]],
                         [('close', 'LVDUSDT', 'FILLED')])
        self.assertEqual(eng.held(), set())
        self.assertEqual(sim.pos['LVDUSDT']['LONG'], 0.0)
        self.assertTrue(eng.pool.rate.limited(now_ms()))
        self.assertEqual(eng.rows('SELECT * FROM position'), [])

    # ------------------------------------------------------------------ 10
    def test_10_nothing_dry_was_touched_and_model_file_unchanged(self):
        eng = self.eng
        self.assertEqual(B.file_state(B.MODEL_STATE_FILE), MODEL_STATE_BEFORE)
        self.assertFalse(os.path.exists(multi_cfg.BRIDGE_DIR))
        self.assertEqual(eng.sim.unhandled, [])
        results = {o['result'] for o in eng.rows('SELECT result FROM order_event')}
        self.assertEqual(results, {'ok', 'failed'})                         # never 'dry' in live mode
        self.assertEqual({o['mode'] for o in eng.rows('SELECT mode FROM order_event')}, {'live'})
        self.assertEqual(len(eng.sim.writes), eng.count('order_event'))     # one record per forwarded write
        self.assertEqual(B.NETWORK, [])
        self.assertEqual(eng.state('ledger_errors') or '0', '0')


# ====================================================================================================== D3 entry
class P2L3LegacyLockEntry(unittest.TestCase):
    """D3 on the staged entry. Settings satisfy every condition of D1; a legacy trading entry's lock is held by
    another process: main(['--mode', 'live']) must return 3 before anything is built. The client factory
    raises, so a start that was wrongly accepted would end with exit code 1 at pool.start() - it could never
    reach the main loop or a client."""

    @classmethod
    def setUpClass(cls):
        cls.dir = os.path.join(EV, 'legacy_entry')
        cls.factory_calls = []

    def refusing_factory(self, with_keys):
        self.factory_calls.append(with_keys)
        raise RuntimeError('D3 test: no exchange client may be built')

    def test_01_legacy_lock_holder_detects_another_process_only(self):
        name = 'first_short_term'
        path = legacy_lock_path(name)
        self.assertIn(name, multi_cfg.LEGACY_LOCK_NAMES)
        self.assertFalse(os.path.exists(path))
        self.assertIsNone(M.legacy_lock_holder(name))                       # no lock file at all
        self.assertFalse(os.path.exists(path), 'observing a lock created its file')
        with lock_held_by_child(name) as child:
            self.assertEqual(M.legacy_lock_holder(name), child.pid)
            self.assertNotEqual(child.pid, os.getpid())
            self.assertEqual(M.legacy_lock_holders(), {name: child.pid})
            self.assertIsNone(M.legacy_lock_holder('first_long_term'))      # another name is not affected
            # observing takes nothing: a third process could still not get it, and we never tried
            with self.assertRaises(RuntimeError):
                with single_instance(name):
                    pass
            self.assertEqual(M.legacy_lock_holder(name), child.pid)
        self.assertIsNone(M.legacy_lock_holder(name))                       # file exists, nobody holds it
        self.assertEqual(M.legacy_lock_holders(), {})
        with single_instance(name):                                         # held by THIS process: reported as us
            self.assertEqual(M.legacy_lock_holder(name), os.getpid())
        self.assertIsNone(M.legacy_lock_holder(name))
        self.assertIsNone(M.legacy_lock_holder('no_such_entry'))

    def test_02_live_start_is_refused_with_exit_3_while_a_legacy_entry_runs(self):
        bridge = os.path.join(self.dir, 'bridge')
        B.write_json(os.path.join(bridge, 'control', 'settings.json'),
                     B.settings_doc('stopped', 3, live_confirm=True, kernel_boot_id='kernel-9c1e-1764700000000'))
        B.write_json(os.path.join(bridge, 'control', 'watchlist.json'), B.watchlist_doc(('LVA',), now_ms() - 1000))
        settings = B.ControlReader(bridge, None).read_settings()
        self.assertEqual(M.resolve_mode('live', settings), ('live', None))  # D1 alone would allow it
        with single_instance(multi_cfg.LOCK_NAME):                          # the engine's own lock is free
            pass
        tree_before = B.tree_snapshot()
        with lock_held_by_child('bit_short_term') as child:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = M.main(['--mode', 'live', '--bridge-dir', bridge], client_factory=self.refusing_factory)
            text = output.getvalue()
            self.assertEqual(code, M.EXIT_LOCKED, text)
            self.assertEqual(code, 3)
            self.assertIn('bit_short_term', text)
            self.assertIn(str(child.pid), text)
        self.assertEqual(self.factory_calls, [], 'a client was built')
        for leftover in ('engine.sqlite', 'engine_dry.sqlite', 'engine_current.json'):
            self.assertFalse(os.path.exists(os.path.join(bridge, leftover)), leftover)
        allowed = ('data/runtime_state/instance_bit_multi.lock', 'data/runtime_state/instance_bit_short_term.lock')
        self.assertEqual([k for k in B.tree_changes(tree_before) if k not in allowed], [])
        with single_instance(multi_cfg.LOCK_NAME):                          # released again
            pass


if __name__ == '__main__':
    H.main(__file__)

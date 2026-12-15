# -*- coding: utf-8 -*-
"""P2 tests: open permit and cycle behaviour of the multi-coin engine, through REAL dry-run cycles, offline.

Run only through tests/offline/run_multi.py (tree isolated_p2: staged engine + real config modules with an
empty bit/config/__init__.py, no network, production paths denied). Never start it from the repository.

What is real: Dispatcher.run_cycle, OpenArbiter, DailyReset, ControlReader, EngineLedger, ExchangePool (dry mode,
DryBook), CommandRunner, SelfCheck (bit_multi_main), the ORIGINAL strategy reached through the original entry
run_short_term_strategy, real ccxt above the transport. What is faked: the HTTP transport (sim_multi.MultiSim,
wrapped here by HookSim, which only adds one-shot request hooks) and the engine clock (class Clock, injected as
now_ms into every engine module; it moves only when a test moves it). The strategy itself, the simulator's
klines and the DryBook keep using the wall clock, as the contract says (section 0.7).

Each scenario class builds its own engine (class Rig: the objects of bit_multi_main._run, in the same order,
without the scheduler loop and the two background threads) on its own bridge directory, ledger and simulator.
The dry state root is one fixed directory of the staged tree, so each class moves the state it left behind into
its evidence directory when it ends.

Plan items covered (chapter 19): TV-09, TV-11 ... TV-21, TV-23, TV-24, TV-31 ... TV-33, and the contract
decisions D5, D6 (dry), D14, D15, D21, D22, D23 (section 17, review round 1). Class per scenario:
  PCA gate closed / settings stale (TV-11, TV-18, TV-12)      PCF settings change (TV-23, TV-24, D14, D21, D22)
  PCB list, day roll (TV-13, TV-19, TV-20, TV-21, D23)        PCG faults (TV-09, D5, D6)
  PCC slots (TV-14, TV-15)                                    PCH model 2 (TV-31, TV-32, TV-33)
  PCD leverage cap (TV-16)                                    PCI restart, arming (D15)
  PCE arbiter concurrency (TV-17)                             PCJ markets refresh at the day roll (D23)
  PCK 20 signals, 3 slots, one real cycle (TV-17)
A failing test marked "KNOWN DEFECT" documents a product defect; it is kept failing on purpose.
"""
import contextlib
import gc
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import unittest
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import p1_harness as H

H.assert_sandbox()

import sim_multi  # noqa: E402

import bit.multi  # noqa: E402,F401  first, as the entry does: pins the root `common` package
from common import atomic_state  # noqa: E402
from common.atomic_state import single_instance  # noqa: E402
from bit import bit_multi_main as M  # noqa: E402  imported, never run: main() is not called
from bit.config import bit_multi_config as multi_cfg  # noqa: E402
from bit.config import feature_switches as fs  # noqa: E402
from bit.multi import dispatcher as D  # noqa: E402
from bit.multi.commands import CommandRunner  # noqa: E402
from bit.multi.control_reader import ControlReader  # noqa: E402
from bit.multi.daily_reset import DailyReset  # noqa: E402
from bit.multi.engine_ledger import EngineLedger, write_pointer  # noqa: E402
from bit.multi.exchange_pool import ExchangePool, RateLimitState  # noqa: E402
from bit.multi.open_arbiter import OpenArbiter  # noqa: E402
from bit.multi.tools import control_stub  # noqa: E402
from bit.utils.logger import setup_logger  # noqa: E402

TREE = os.path.join(H.E, 'isolated_p2')
EV = os.path.join(H.E, 'p2_permit_cycle')          # everything this test creates on purpose
TF_S, TF_L = '30m', '2h'
PROGRAM, WORKERS = 'short', multi_cfg.WORKERS
DAY_MS = 86400000
PERMIT_REASONS = ('self_check_failed', 'settings_stale', 'settings_invalid', 'live_not_confirmed', 'gate_closed',
                  'list_invalid', 'not_in_list', 'rate_limited', 'no_slot', 'slot_wait_timeout', 'leverage_unknown',
                  'leverage_cap', 'permit_error')
STATE = {}                                          # module fixtures: lock, model file snapshot


class _Capture(logging.Handler):
    """Keeps ERROR records of the engine's own loggers (the engine swallows its exceptions by design)."""

    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.records = []

    def emit(self, record):
        try:
            if record.name.startswith('bit.multi') or record.name.startswith('bit.bit_multi_main'):
                self.records.append((record.name, record.getMessage()[:600]))
        except Exception:
            pass


CAPTURE = _Capture()


def _write_json(path, obj):
    """Plain writer of the test (temp file + rename): control files are written directly, not via the engine."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.test.tmp'
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(obj, handle)
    os.replace(tmp, path)


def S(base):
    return base + '/USDT'


def MID(base):
    return base + 'USDT'


def utc_date(ms):
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime('%Y-%m-%d')


class Clock:
    """The engine clock of one scenario. Starts at 10:00 UTC of the current UTC date (so no test crosses a UTC
    midnight by accident) and moves only through advance()."""

    def __init__(self):
        real = int(time.time() * 1000)
        self.t = real - real % DAY_MS + 10 * 3600 * 1000

    def now(self):
        return self.t

    def advance(self, ms):
        self.t += int(ms)


def exchange_info_row(base, status='TRADING'):
    """One raw /fapi/v1/exchangeInfo symbol row that ccxt parses into the market of sim_multi.market()."""
    return {
        'symbol': base + 'USDT', 'pair': base + 'USDT', 'contractType': 'PERPETUAL', 'deliveryDate': 4133404800000,
        'onboardDate': 1600000000000, 'status': status, 'baseAsset': base, 'quoteAsset': 'USDT',
        'marginAsset': 'USDT', 'pricePrecision': 3, 'quantityPrecision': 3, 'baseAssetPrecision': 8,
        'quotePrecision': 8, 'underlyingType': 'COIN', 'underlyingSubType': [],
        'filters': [{'filterType': 'PRICE_FILTER', 'tickSize': '0.001', 'minPrice': '0.001', 'maxPrice': '1000000'},
                    {'filterType': 'LOT_SIZE', 'stepSize': '0.001', 'minQty': '0.001', 'maxQty': '1000000'},
                    {'filterType': 'MARKET_LOT_SIZE', 'stepSize': '0.001', 'minQty': '0.001', 'maxQty': '1000000'},
                    {'filterType': 'MIN_NOTIONAL', 'notional': '5'}],
        'orderTypes': ['LIMIT', 'MARKET', 'STOP', 'STOP_MARKET', 'TAKE_PROFIT', 'TAKE_PROFIT_MARKET'],
        'timeInForce': ['GTC', 'IOC', 'FOK', 'GTX']}


class HookSim(sim_multi.MultiSim):
    """MultiSim plus (a) one-shot request hooks: a callable run on the requesting thread right before a matching
    request is answered (used to change a control file or inject a fault in the middle of a cycle), and (b) an
    answer for the public exchangeInfo requests of ccxt's load_markets(True) (D23: markets refresh at the day
    roll). ``listing`` (base -> Binance status) is what the exchange lists NOW; the clients start, as in
    MultiSim, with the markets given to the constructor."""

    def __init__(self, bases, **kwargs):
        self.hooks = []
        super().__init__(bases, **kwargs)
        self.listing = {base: ('SETTLING' if base in self.inactive else 'TRADING') for base in self.bases}

    def _get(self, client, path, q, sym, now_ms, url, headers, body):
        if path.endswith('/exchangeInfo'):
            rows = []
            if path.endswith('/fapi/v1/exchangeInfo'):      # spot and coin-margined: nothing listed
                rows = [exchange_info_row(base, status) for base, status in sorted(self.listing.items())]
            return {'timezone': 'UTC', 'serverTime': now_ms, 'rateLimits': [], 'exchangeFilters': [], 'symbols': rows}
        return super()._get(client, path, q, sym, now_ms, url, headers, body)

    def on_request(self, fn, path='/klines', symbol=None, interval=None, method='GET', times=1):
        hook = {'fn': fn, 'path': path, 'symbol': symbol, 'interval': interval, 'method': method,
                'times': times, 'hits': 0}
        with self.lock:
            self.hooks.append(hook)
        return hook

    def handle(self, client, method, path, q, url, headers, body):
        fire = []
        with self.lock:
            for hook in self.hooks:
                if hook['times'] <= 0 or hook['method'] != method or not path.endswith(hook['path']):
                    continue
                if hook['symbol'] and q.get('symbol') != hook['symbol']:
                    continue
                if hook['interval'] and q.get('interval') != hook['interval']:
                    continue
                hook['times'] -= 1
                hook['hits'] += 1
                fire.append(hook)
        for hook in fire:
            hook['fn']()
        return super().handle(client, method, path, q, url, headers, body)


_SCRATCH = sim_multi.MultiSim(['ZZZ'])


def series_with_last(shape, last):
    """The simulator's named close series with only the newest (open) candle replaced."""
    def closes(limit):
        with _SCRATCH.lock:
            _SCRATCH.path[('ZZZUSDT', 'x')] = shape
            series = _SCRATCH.closes('ZZZUSDT', 'x', limit)
        return series[:-1] + [float(last)]
    return closes


def archive_dry_state(target):
    """Move the dry state of the finished scenario out of the fixed dry root (logs stay: handlers are open)."""
    os.makedirs(target, exist_ok=True)
    for name in ('bit_positions', 'claims', 'dry_book.json', 'bit_short_term', 'bit_long_term'):
        source = os.path.join(multi_cfg.DRY_DATA_ROOT, name)
        if os.path.exists(source):
            shutil.move(source, os.path.join(target, name))


class Rig:
    """One dry-run engine, wired in the order of bit_multi_main._run, with the control files written by the test."""

    def __init__(self, name, bases, listed=None, model='m1', gate='stopped', inactive=(), restart_of=None,
                 settings=None, first=None, unlisted=()):
        self.name = name
        self.dir = os.path.join(EV, name)
        if restart_of is None:
            self.bridge = os.path.join(self.dir, 'bridge')
            self.clock = Clock()
            # `unlisted`: bases the exchange does not list yet (no market in the clients, not in exchangeInfo)
            self.sim = HookSim([b for b in bases if b not in unlisted], inactive=inactive)
            for base in bases:                      # start: short DMR below zero, long trend up
                self.sim.set_path(MID(base), TF_S, 'down')
                self.sim.set_path(MID(base), TF_L, 'up')
            self.settings = {'gate': gate, 'model': model, 'trade_notional_usdt': 10, 'capital_usdt': None,
                             'timeframe_short': TF_S, 'timeframe_long': TF_L, 'max_symbols': 30,
                             'leverage_cap': 10, 'live_confirm': False, 'long_program': False}
            self.settings.update(settings or {})
            self.version = 1
            self.t0 = self.clock.now() - 3600_000
            self._first = dict((base, self.t0 + offset) for base, offset in (first or {}).items())
            self.members = []
            self.list_valid, self.list_date = True, None
            self.set_list(listed if listed is not None else bases)
        else:                                       # a restarted engine: same bridge, simulator, clock, files
            for key in ('bridge', 'clock', 'sim', 'settings', 'version', 't0', '_first', 'members',
                        'list_valid', 'list_date'):
                setattr(self, key, getattr(restart_of, key))
        self.bases = tuple(bases)
        self.summaries = []
        self.stopped = False
        self.write_control()
        self._build()

    # ------------------------------------------------------------------ control files (contract section 4)
    def set(self, **changes):
        if any(self.settings.get(k) != v for k, v in changes.items()):
            self.version += 1
        self.settings.update(changes)

    def set_list(self, bases, direction=None, score=None):
        members = []
        for base in bases:
            first = self._first.setdefault(base, self.t0 + 1000 * (len(self._first) + 1))
            members.append({'base': base, 'first_selected_ms': first,
                            'direction': (direction or {}).get(base, 'LONG'),
                            'score': (score or {}).get(base, 1.0)})
        self.members = members

    def write_settings(self):
        data = dict(self.settings)
        data.update(written_ms=self.clock.now(), settings_version=self.version,
                    kernel_boot_id='stub-permit-%d' % os.getpid())
        _write_json(os.path.join(self.bridge, 'control', 'settings.json'), data)

    def write_watchlist(self, valid=None, exclude=(), date=None):
        now = self.clock.now()
        date = date or self.list_date or utc_date(now)
        start = int(datetime.strptime(date, '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp() * 1000)
        members = [{'symbol': MID(m['base']), 'first_selected_ms': m['first_selected_ms'],
                    'direction': m['direction'], 'score': m['score']}
                   for m in self.members if m['base'] not in exclude]
        _write_json(os.path.join(self.bridge, 'control', 'watchlist.json'), {
            'written_ms': now, 'valid': self.list_valid if valid is None else valid, 'reason': None,
            'business_date': date, 'valid_until_ms': start + DAY_MS - 1000, 'members': members})

    def write_control(self):
        self.write_settings()
        self.write_watchlist()

    # ------------------------------------------------------------------ wiring (order of bit_multi_main._run)
    def _build(self):
        now = self.clock.now
        self.reader = ControlReader(self.bridge, now)
        settings = self.reader.read_settings()
        self.mode, refusal = M.resolve_mode('dry', settings)
        assert (self.mode, refusal) == ('dry', None)
        paths = self.reader.paths
        for key in ('root', 'control', 'commands', 'commands_done', 'acks'):
            os.makedirs(paths[key], exist_ok=True)
        self.db_path = paths['db_dry']
        self.ledger = EngineLedger(self.db_path, self.mode, now)
        self.boot_id = uuid.uuid4().hex
        self.ledger.start(self.boot_id, os.getpid(), PROGRAM)
        write_pointer(paths['root'], self.mode, self.db_path, self.boot_id, os.getpid(), now)
        if settings.ok is True and settings.model in M._MODEL_ENUMS:        # D4: memory only
            fs.load_model_preset(M._MODEL_ENUMS[settings.model], persist=False)
        self.ledger.set_state('model', D.engine_model())
        self.pool = ExchangePool(self.mode, WORKERS + multi_cfg.POOL_EXTRA_CLIENTS, self.ledger,
                                 M._balance_provider(self.reader), now, self.sim.client_factory)
        self.pool.start()
        self.selfcheck = M.SelfCheck(self.mode, PROGRAM, self.pool, self.ledger, self.reader, now)
        self.startup_items = self.selfcheck.run_startup()
        self.data_root = multi_cfg.DRY_DATA_ROOT
        data_root = self.data_root
        self.arbiter = OpenArbiter(self.mode, self.reader, self.pool.rate, self.ledger,
                                   lambda: D.held_symbols(data_root, PROGRAM), now)
        self.daily_reset = DailyReset(self.ledger, now)
        self.dispatcher = D.Dispatcher(PROGRAM, self.mode, self.pool, self.ledger, self.arbiter, self.reader,
                                       self.daily_reset, self.selfcheck, now_ms=now, workers=WORKERS)
        self.runner = CommandRunner(self.mode, self.dispatcher, self.pool, self.ledger, self.reader, now)
        self.arbiter.note_settings(settings)        # D15: the settings read at start count as one read
        self.command_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bit-multi-commands')

    def stop(self):
        """What the entry's finally block does (without releasing the process lock)."""
        if self.stopped:
            return
        self.stopped = True
        self.command_thread.shutdown()
        self.dispatcher.shutdown()
        evidence = {'summaries': self.summaries, 'startup_selfcheck': self.startup_items}
        try:
            evidence['sim'] = self.sim.summary()
            evidence['engine_state'] = {r['key']: r['value'] for r in self.rows('SELECT key, value FROM engine_state')}
            evidence['gate_events'] = self.rows('SELECT id, cycle_id, reason, symbol, detail FROM gate_event')
            evidence['order_events'] = self.rows('SELECT * FROM order_event')
            evidence['trades'] = self.rows('SELECT * FROM trade')
            evidence['positions'] = self.rows('SELECT * FROM position')
            evidence['cycles'] = self.rows('SELECT * FROM cycle')
            evidence['symbol_cycles'] = self.rows(
                'SELECT cycle_id, symbol, timeframe, timeframe_long, group_no, in_list, action, permit, '
                'permit_reason, error, signal, source, cross_signal, prev_dmr, dmr, long_trend FROM symbol_cycle')
            evidence['account_snapshots'] = self.rows('SELECT * FROM account_snapshot')
            evidence['commands'] = self.rows('SELECT * FROM command_log')
        except Exception as exc:
            evidence['evidence_error'] = '%s: %s' % (type(exc).__name__, exc)
        self.ledger.close()
        _write_json(os.path.join(self.dir, 'summary_%s.json' % self.boot_id[:8]), evidence)

    # ------------------------------------------------------------------ ledger, read as the WebUI kernel will
    def rows(self, sql, args=()):
        uri = 'file:%s?mode=ro' % urllib.parse.quote(self.db_path)
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    def state(self, key):
        found = self.rows('SELECT value FROM engine_state WHERE key = ?', (key,))
        return found[0]['value'] if found else None

    def srows(self, summary):
        return {r['symbol']: r for r in
                self.rows('SELECT * FROM symbol_cycle WHERE cycle_id = ?', (summary['cycle_id'],))}

    def orders(self, summary):
        return self.rows('SELECT * FROM order_event WHERE cycle_id = ? ORDER BY id', (summary['cycle_id'],))

    def gate_events(self, summary=None, reason=None):
        sql, args = 'SELECT * FROM gate_event WHERE 1=1', []
        if summary is not None:
            sql, args = sql + ' AND cycle_id = ?', args + [summary['cycle_id']]
        if reason is not None:
            sql, args = sql + ' AND reason = ?', args + [reason]
        return self.rows(sql + ' ORDER BY id', args)

    def count(self, table):
        return self.rows('SELECT COUNT(*) AS n FROM %s' % table)[0]['n']

    # ------------------------------------------------------------------ state files and simulator
    def record(self, base):
        return D.read_position_record(self.data_root, PROGRAM, S(base))

    def held(self):
        return D.held_symbols(self.data_root, PROGRAM)

    def trailing(self, base, timeframe=TF_S):
        return H.read_json(D.trailing_record_path(self.data_root, S(base), timeframe))

    def age_entry(self, base, timeframe=TF_S, days=3):
        """Fixture of the smoke test (05b): the entry time in the coin's trailing-stop record is moved back, so
        candles after the entry exist. The stop price and the stop order are then the original code's work."""
        path = D.trailing_record_path(self.data_root, S(base), timeframe)
        trailing = H.read_json(path)
        assert trailing['has_position'], trailing
        trailing['entry_time'] = (datetime.now() - timedelta(days=days)).isoformat()
        _write_json(path, trailing)

    def path(self, base, shape, timeframe=TF_S):
        self.sim.set_path(MID(base), timeframe, shape)

    def book_positions(self):
        return sorted((p['symbol'], p['side']) for p in self.pool.dry_book.snapshot()['positions'])

    def klines_seen(self, since):
        """(market id, interval) of every klines request received after request number `since`."""
        with self.sim.lock:
            return {(r['symbol'], r['interval']) for r in self.sim.requests[since:] if r['path'].endswith('/klines')}

    def requests(self):
        with self.sim.lock:
            return len(self.sim.requests)

    def paths_seen(self, since=0):
        """The path of every request received after request number `since`, in arrival order."""
        with self.sim.lock:
            return [r['path'] for r in self.sim.requests[since:]]

    def market_reloads(self, since=0):
        """How many times the USDT-M futures market list was requested (ccxt load_markets(True))."""
        return sum(1 for path in self.paths_seen(since) if path.endswith('/fapi/v1/exchangeInfo'))

    def log_lines(self, needle):
        return [line for line in H.read_text(STATE['own_log']).splitlines() if needle in line]

    # ------------------------------------------------------------------ driving
    def cycle(self, timeframe=TF_S, advance_ms=61_000, settings=True, watchlist=True):
        """One cycle the way the main loop triggers it. The engine clock moves 61 s first (a new weight-budget
        window), the control files are rewritten as the kernel does every few seconds (unless a test wants them
        to age), and the settings are shown to the arbiter (main loop, D15)."""
        self.clock.advance(advance_ms)
        if settings:
            self.write_settings()
        if watchlist:
            self.write_watchlist()
        self.arbiter.note_settings(self.reader.read_settings())
        summary = self.dispatcher.run_cycle(timeframe)
        self.summaries.append(summary)
        return summary

    def skip_cooldown(self):
        """Move the engine clock so that the NEXT cycle() starts 1 ms after the rate-limit cooldown has ended."""
        self.clock.advance(max(0, self.pool.rate.until_ms - self.clock.now() - 61_000 + 1))

    def command(self, kind, base=None, **fields):
        """Write one command file (the stub's writer, engine clock) and let the command thread poll once."""
        op_id, path = control_stub.write_command(self.bridge, kind, symbol=S(base) if base else None,
                                                 now_ms=self.clock.now, **fields)
        finished = self.command_thread.submit(self.runner.poll_once).result(timeout=120)
        ack_path = os.path.join(self.reader.paths['acks'], op_id + '.json')
        ack = H.read_json(ack_path) if os.path.isfile(ack_path) else None
        return finished, ack


class Base(unittest.TestCase):
    """Shared assertions. Scenario classes keep their engine in cls.rig; steps are ordered by name."""
    maxDiff = None
    rig = None
    error_mark = 0

    @classmethod
    def mark_errors(cls):
        cls.error_mark = len(CAPTURE.records)

    def engine_errors(self):
        """ERROR records of the engine's own loggers since this class started."""
        return CAPTURE.records[self.error_mark:]

    @classmethod
    def finish(cls):
        rig, cls.rig = cls.rig, None
        if rig is not None:
            rig.stop()
            archive_dry_state(os.path.join(rig.dir, 'dry_state_after'))
        gc.collect()

    def assert_no_write(self, rig=None):
        rig = rig or self.rig
        self.assertEqual(rig.sim.writes, [], 'a write request reached the transport in dry mode')
        self.assertEqual(rig.sim.signed, 0, 'a signed (private) request reached the transport in dry mode')
        self.assertEqual(rig.sim.unhandled, [])

    def assert_counts(self, summary, **expected):
        self.assertEqual({k: summary[k] for k in expected}, expected, summary)

    def assert_opened(self, summary, base, side='long', rig=None):
        rig = rig or self.rig
        row = rig.srows(summary)[S(base)]
        self.assertEqual((row['action'], row['permit'], row['error']), ('open', 'granted', None), row)
        record = rig.record(base)
        self.assertIsNotNone(record, 'no position record for %s' % base)
        self.assertEqual(record['side'], side)
        opens = [o for o in rig.orders(summary) if o['symbol'] == S(base) and o['category'] == 'open']
        self.assertEqual([(o['result'], o['error'], o['mode']) for o in opens], [('dry', None, 'dry')], opens)
        return row

    def assert_denied(self, summary, base, reason, action='none', rig=None):
        """The open was asked for and denied with `reason`: symbol_cycle row, one gate event, no open order."""
        rig = rig or self.rig
        row = rig.srows(summary)[S(base)]
        self.assertEqual((row['action'], row['permit'], row['permit_reason'], row['error']),
                         (action, 'denied', reason, None), row)
        events = [e for e in rig.gate_events(summary, reason) if e['symbol'] == S(base)]
        self.assertEqual(len(events), 1, rig.gate_events(summary))
        opens = [o for o in rig.orders(summary) if o['symbol'] == S(base) and o['category'] == 'open']
        self.assertEqual(opens, [])
        return row, events[0]

    def warm_up(self, rig=None, **expected):
        """First cycle with the gate closed: every flat list symbol saves its first DMR value; the arbiter arms."""
        rig = rig or self.rig
        summary = rig.cycle()
        self.assert_counts(summary, errors=0, opens=0, closes=0, note=None, **expected)
        self.assertEqual(rig.state('gate_armed'), '1')
        return summary


def setUpModule():
    for path in (multi_cfg.DRY_DATA_ROOT, multi_cfg.BRIDGE_DIR, str(atomic_state.STATE_ROOT),
                 str(fs.MODEL_STATE_FILE), EV):
        if not H.inside_sandbox(path):
            raise AssertionError('path outside the evidence root: %s' % path)
    os.makedirs(EV, exist_ok=True)
    os.chdir(multi_cfg.PROJECT_ROOT)                    # main() does this once (D19)
    STATE['stack'] = contextlib.ExitStack()
    STATE['stack'].enter_context(single_instance(multi_cfg.LOCK_NAME))     # self-check item single_instance
    own_log, other_log = multi_cfg.multi_log_file('short', True), multi_cfg.multi_log_file('long', True)
    for path in (own_log, other_log):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    setup_logger('bit.multi', own_log, rotate=True)
    setup_logger('BitMultiLog[long]', other_log, rotate=True)
    logging.getLogger().addHandler(CAPTURE)
    logging.getLogger('bit.multi').addHandler(CAPTURE)
    STATE['own_log'] = own_log
    STATE['model_file'] = str(fs.MODEL_STATE_FILE)
    STATE['model_before'] = (H.read_text(STATE['model_file']), os.stat(STATE['model_file']).st_mtime_ns)
    if os.path.isdir(os.path.join(multi_cfg.DRY_DATA_ROOT, 'bit_positions')):
        raise AssertionError('the dry state root is not empty at start')


def tearDownModule():
    try:
        _write_json(os.path.join(EV, 'engine_error_records.json'), [list(r) for r in CAPTURE.records])
    finally:
        STATE['stack'].close()


def model_file_now():
    return H.read_text(STATE['model_file']), os.stat(STATE['model_file']).st_mtime_ns


# ====================================================================================================== PCA
class PCA_GateClosedAndStaleSettings(Base):
    """TV-11 (gate closed: no open, stop-loss close and signal close still happen), TV-18 (reversal with the
    gate closed: closes, does not open), TV-12 (settings older than 60 s: no open)."""

    @classmethod
    def setUpClass(cls):
        cls.mark_errors()
        cls.rig = Rig('pca_gate', ['AAA', 'BBB', 'CCC', 'DDD', 'EEE', 'FFF', 'HHH'])
        cls.rig.path('CCC', 'up')                   # CCC will open SHORT: short DMR above zero, long trend down
        cls.rig.path('CCC', 'down', TF_L)
        cls.shared = {}

    @classmethod
    def tearDownClass(cls):
        cls.finish()

    def test_01_positions_are_opened_while_the_gate_runs(self):
        rig = self.rig
        self.assertEqual({k: v for k, v in rig.startup_items.items() if not v['ok']}, {})
        self.warm_up(symbols=7, ok=7)
        rig.set(gate='running')
        for base in ('AAA', 'BBB', 'FFF'):
            rig.path(base, 'cross_up')
        rig.path('CCC', 'cross_down')
        summary = rig.cycle()
        self.assert_counts(summary, symbols=7, ok=7, errors=0, opens=4, closes=0)
        for base in ('AAA', 'BBB', 'FFF'):
            self.assert_opened(summary, base, 'long')
        self.assert_opened(summary, 'CCC', 'short')
        self.assertEqual(rig.held(), {S(b) for b in ('AAA', 'BBB', 'CCC', 'FFF')})
        self.assert_no_write()

    def test_02_stop_order_is_placed_for_the_aged_long(self):
        rig = self.rig
        rig.age_entry('AAA')
        summary = rig.cycle()
        self.assert_counts(summary, symbols=7, ok=7, errors=0, opens=0, closes=0)
        trailing = rig.trailing('AAA')
        self.assertTrue(trailing['binance_stop_order_id'], trailing)
        stop = trailing['current_stop_loss']
        self.assertLess(stop, 102.0)
        self.assertGreater(stop, 90.0)
        placed = [o for o in rig.orders(summary) if o['category'] == 'stop_place']
        self.assertEqual([(o['symbol'], o['reason'], o['result']) for o in placed], [('AAA/USDT', 'stop', 'dry')])
        self.shared['stop'] = stop

    def test_03_tv11_gate_closed_no_open_but_stop_close_and_signal_close(self):
        rig = self.rig
        stop = self.shared['stop']
        rig.set(gate='stopped')
        rig.path('AAA', series_with_last('cross_up', stop * 0.97))      # price falls through the stop
        rig.path('BBB', 'cross_down')                                   # long trend up: CLOSE_LONG
        rig.path('DDD', 'cross_up')                                     # flat symbol: a real LONG crossing
        trades_before = rig.count('trade')
        summary = rig.cycle()
        self.assert_counts(summary, symbols=7, ok=7, errors=0, opens=0, closes=2)
        rows = rig.srows(summary)
        # no open: the crossing of the flat symbol is denied
        row, event = self.assert_denied(summary, 'DDD', 'gate_closed')
        self.assertEqual((row['signal'], row['source']), ('LONG', 'cross'))
        self.assertEqual(event['detail'], 'gate=stopped')
        self.assertIsNone(rig.record('DDD'))
        # stop-loss close executed by the original code
        self.assertEqual((rows['AAA/USDT']['action'], rows['AAA/USDT']['error'], rows['AAA/USDT']['group_no']),
                         ('stop_close', None, 1))
        self.assertIsNone(rig.record('AAA'))
        self.assertFalse(rig.trailing('AAA')['has_position'])
        # signal close executed
        self.assertEqual((rows['BBB/USDT']['action'], rows['BBB/USDT']['signal'], rows['BBB/USDT']['error']),
                         ('close', 'CLOSE_LONG', None))
        self.assertIsNone(rig.record('BBB'))
        orders = rig.orders(summary)
        self.assertEqual(sorted((o['symbol'], o['category'], o['side'], o['position_side'], o['reason'], o['result'],
                                 o['error']) for o in orders if o['category'] in ('open', 'close')),
                         [('AAA/USDT', 'close', 'sell', 'LONG', 'stop', 'dry', None),
                          ('BBB/USDT', 'close', 'sell', 'LONG', 'signal', 'dry', None)])
        self.assertEqual([(o['symbol'], o['reason']) for o in orders if o['category'] == 'stop_cancel'],
                         [('AAA/USDT', 'stop')])
        trades = rig.rows('SELECT * FROM trade ORDER BY id')[trades_before:]
        self.assertEqual(sorted((t['symbol'], t['side'], t['exit_reason'], t['mode']) for t in trades),
                         [('AAA/USDT', 'long', 'stop', 'dry'), ('BBB/USDT', 'long', 'signal', 'dry')])
        self.assertEqual(rig.held(), {'CCC/USDT', 'FFF/USDT'})
        self.assertEqual(rig.book_positions(), [('CCC/USDT:USDT', 'short'), ('FFF/USDT:USDT', 'long')])
        self.assertEqual(sorted(p['symbol'] for p in rig.rows('SELECT symbol FROM position')),
                         ['CCC/USDT', 'FFF/USDT'])
        self.assert_no_write()

    def test_04_tv18_reversal_with_gate_closed_closes_but_does_not_open(self):
        rig = self.rig
        self.assertEqual(rig.settings['gate'], 'stopped')
        self.assertEqual(rig.record('CCC')['side'], 'short')
        rig.path('CCC', 'up', TF_L)                 # long trend turns up
        rig.path('CCC', 'cross_up')                 # short DMR crosses above zero while the short is held
        trades_before = rig.count('trade')
        summary = rig.cycle()
        self.assert_counts(summary, symbols=7, ok=7, errors=0, opens=0, closes=1)
        row, _event = self.assert_denied(summary, 'CCC', 'gate_closed', action='reverse')
        self.assertEqual((row['signal'], row['group_no'], row['long_trend']), ('LONG', 1, 'BULLISH'))
        self.assertIsNone(rig.record('CCC'))        # closed, and NOT re-opened in the other direction
        self.assertNotIn('CCC/USDT', rig.held())
        orders = [o for o in rig.orders(summary) if o['symbol'] == 'CCC/USDT']
        self.assertEqual([(o['category'], o['side'], o['position_side'], o['reason'], o['result'], o['error'])
                          for o in orders], [('close', 'buy', 'SHORT', 'reverse', 'dry', None)])
        trades = rig.rows('SELECT * FROM trade ORDER BY id')[trades_before:]
        self.assertEqual([(t['symbol'], t['side'], t['exit_reason']) for t in trades],
                         [('CCC/USDT', 'short', 'reverse')])
        self.assertEqual(rig.book_positions(), [('FFF/USDT:USDT', 'long')])
        self.assertEqual(rig.rows("SELECT side FROM position WHERE symbol = 'CCC/USDT'"), [])
        self.assert_no_write()

    def test_05_tv12_settings_exactly_60s_old_still_open(self):
        """Boundary of contract section 5: 0 <= now - written_ms <= SETTINGS_STALE_S is fresh."""
        rig = self.rig
        rig.set(gate='running')
        rig.cycle()                                 # the settings file is written at the start of this cycle
        written = H.read_json(rig.reader.paths['settings'])['written_ms']
        rig.path('HHH', 'cross_up')
        summary = rig.cycle(advance_ms=multi_cfg.SETTINGS_STALE_S * 1000, settings=False)
        self.assertEqual(rig.clock.now() - written, 60_000)
        self.assertEqual(H.read_json(rig.reader.paths['settings'])['written_ms'], written)
        self.assert_opened(summary, 'HHH')
        self.shared['written'] = written

    def test_06_tv12_settings_older_than_60s_no_open_but_close_happens(self):
        rig = self.rig
        written = self.shared['written']
        rig.path('EEE', 'cross_up')                 # flat symbol: a real LONG crossing
        rig.path('FFF', 'cross_down')               # held long, long trend up: CLOSE_LONG
        summary = rig.cycle(advance_ms=1_000, settings=False)       # the list is still rewritten (fresh)
        self.assertEqual(rig.clock.now() - written, 61_000)
        self.assertEqual(H.read_json(rig.reader.paths['settings'])['gate'], 'running')
        row, event = self.assert_denied(summary, 'EEE', 'settings_stale')
        self.assertEqual(row['signal'], 'LONG')
        self.assertEqual(event['detail'], 'not_fresh')
        self.assertIsNone(rig.record('EEE'))
        rows = rig.srows(summary)
        self.assertEqual((rows['FFF/USDT']['action'], rows['FFF/USDT']['error']), ('close', None))
        self.assertIsNone(rig.record('FFF'))
        self.assert_counts(summary, opens=0, closes=1, errors=0)
        self.assertEqual(rig.held(), {'HHH/USDT'})

    def test_07_tv12_writer_stopped_completely_held_symbol_still_managed(self):
        """Settings AND list older than 60 s: the list is unusable, so only the held symbol is in scope."""
        rig = self.rig
        summary = rig.cycle(settings=False, watchlist=False)
        rows = rig.srows(summary)
        self.assertEqual(sorted(rows), ['HHH/USDT'])
        self.assertEqual((rows['HHH/USDT']['action'], rows['HHH/USDT']['error'], rows['HHH/USDT']['group_no'],
                          rows['HHH/USDT']['in_list']), ('none', None, 1, 0))
        self.assertEqual(rig.record('HHH')['side'], 'long')
        self.assert_counts(summary, symbols=1, opens=0, closes=0, errors=0)

    def test_08_tv12_fresh_settings_again_the_next_crossing_opens(self):
        rig = self.rig
        rig.path('EEE', 'down')
        rig.path('DDD', 'down')
        first = rig.cycle()                         # fresh files again; EEE's DMR goes back below zero
        self.assert_counts(first, symbols=7, opens=0, errors=0)
        rig.path('EEE', 'cross_up')
        summary = rig.cycle()
        self.assert_opened(summary, 'EEE')
        self.assertEqual(rig.gate_events(summary), [])

    def test_09_tv12_settings_file_missing_no_open_cycle_still_runs(self):
        """The settings file is gone (list fresh): the cycle runs on the last good configuration, held symbols
        are managed, the crossing is denied settings_stale (permit check 1)."""
        rig = self.rig
        os.remove(rig.reader.paths['settings'])
        rig.path('DDD', 'cross_up')
        summary = rig.cycle(settings=False)
        self.assertFalse(os.path.exists(rig.reader.paths['settings']))
        self.assert_counts(summary, symbols=7, ok=7, errors=0, opens=0, closes=0, note=None)
        row, event = self.assert_denied(summary, 'DDD', 'settings_stale')
        self.assertEqual((row['signal'], row['timeframe'], row['timeframe_long']), ('LONG', TF_S, TF_L))
        self.assertEqual(event['detail'], 'missing')
        rows = rig.srows(summary)
        for symbol in ('EEE/USDT', 'HHH/USDT'):
            self.assertEqual((rows[symbol]['action'], rows[symbol]['group_no'], rows[symbol]['error']),
                             ('none', 1, None))
        self.assertEqual(rig.held(), {'EEE/USDT', 'HHH/USDT'})
        rig.write_settings()

    def test_99_no_write_and_no_engine_error(self):
        self.assert_no_write()
        self.assertEqual(self.rig.state('ledger_errors') or '0', '0')
        self.assertEqual(self.engine_errors(), [])


# ====================================================================================================== PCB
class PCB_ListAndDayRoll(Base):
    """TV-13 (not on the list / list unusable), TV-21 (stale DMR previous value), TV-19 (UTC day roll),
    TV-20 (yesterday's position whose symbol is not on today's list)."""

    DAY1 = ['AAA', 'BBB', 'CCC', 'DDD', 'FFF', 'GGG']

    @classmethod
    def setUpClass(cls):
        cls.mark_errors()
        cls.rig = Rig('pcb_list', ['AAA', 'BBB', 'CCC', 'DDD', 'EEE', 'FFF', 'GGG', 'NOL'], listed=cls.DAY1)
        cls.shared = {}

    @classmethod
    def tearDownClass(cls):
        cls.finish()

    def denial_events(self):
        marks = ','.join('?' * len(PERMIT_REASONS))
        return self.rig.rows('SELECT * FROM gate_event WHERE reason IN (%s)' % marks, PERMIT_REASONS)

    def test_01_tv13_symbol_not_on_the_list_is_not_in_scope(self):
        rig = self.rig
        self.assertTrue(rig.pool.has_market('NOL/USDT'))
        before = rig.requests()
        summary = self.warm_up(symbols=6, ok=6)
        rig.set(gate='running')
        rig.path('NOL', 'cross_up')
        summary2 = rig.cycle()
        for one in (summary, summary2):
            self.assertEqual(sorted(rig.srows(one)), sorted(S(b) for b in self.DAY1))
        self.assertNotIn('NOLUSDT', {symbol for symbol, _tf in rig.klines_seen(before)})
        self.assertEqual(rig.held(), set())
        self.assertEqual(rig.count('order_event'), 0)

    def test_02_tv13_not_in_list_when_the_list_drops_the_symbol_mid_cycle(self):
        """The arbiter re-reads the list at the moment of the ask (permit check 3). The kernel rewrites the list
        without CCC after the cycle has fixed its scope (hook on CCC's klines request) -> not_in_list."""
        rig = self.rig
        rig.path('CCC', 'cross_up')
        hook = rig.sim.on_request(lambda: rig.write_watchlist(exclude=('CCC',)), symbol='CCCUSDT', interval=TF_S)
        summary = rig.cycle()
        self.assertEqual(hook['hits'], 1)
        row, _event = self.assert_denied(summary, 'CCC', 'not_in_list')
        self.assertEqual((row['signal'], row['source']), ('LONG', 'cross'))
        self.assertIsNone(rig.record('CCC'))
        self.assert_counts(summary, symbols=6, errors=0, opens=0)

    def test_03_tv13_list_invalid_when_the_list_turns_invalid_mid_cycle(self):
        rig = self.rig
        rig.path('DDD', 'cross_up')
        hook = rig.sim.on_request(lambda: rig.write_watchlist(valid=False), symbol='DDDUSDT', interval=TF_S)
        summary = rig.cycle()
        self.assertEqual(hook['hits'], 1)
        row, event = self.assert_denied(summary, 'DDD', 'list_invalid')
        self.assertEqual(row['signal'], 'LONG')
        self.assertIn('valid=False', event['detail'])
        self.assertIsNone(rig.record('DDD'))
        self.assertEqual(rig.count('order_event'), 0)
        self.assertEqual(rig.state('denials_today'), '2')

    def test_04_day_one_positions(self):
        rig = self.rig
        rig.path('AAA', 'cross_up')
        rig.path('GGG', 'cross_up')
        summary = rig.cycle()
        self.assert_opened(summary, 'AAA')
        self.assert_opened(summary, 'GGG')
        self.assert_counts(summary, symbols=6, errors=0, opens=2)
        self.assertEqual(rig.state('opens_today'), '2')

    def test_05_tv21_stale_dmr_previous_value_gives_no_signal_on_return(self):
        """BBB and FFF both leave the list with a negative DMR previous value and return with a positive DMR.
        FFF's saved value is seconds old -> a LONG crossing. BBB's file is made three hours old (plan: "a
        previous-value file some hours old") -> treated as no previous value: no signal, no open."""
        rig = self.rig
        for base in ('BBB', 'FFF'):
            saved = H.read_json(D.dmr_state_path(rig.data_root, 'short', S(base)))
            self.assertLess(saved['last_dmr_value'], 0, base)
        rig.set_list(['AAA', 'CCC', 'DDD', 'GGG'])
        away = rig.cycle()
        self.assertEqual(sorted(rig.srows(away)), ['AAA/USDT', 'CCC/USDT', 'DDD/USDT', 'GGG/USDT'])
        path = D.dmr_state_path(rig.data_root, 'short', 'BBB/USDT')
        saved = H.read_json(path)
        saved['timestamp'] = time.time() - 3 * 3600
        saved['datetime'] = (datetime.now() - timedelta(hours=3)).isoformat()
        _write_json(path, saved)
        rig.set_list(self.DAY1)
        rig.path('BBB', 'cross_up')
        rig.path('FFF', 'cross_up')
        summary = rig.cycle()
        rows = rig.srows(summary)
        fresh = self.assert_opened(summary, 'FFF')                  # control: a fresh previous value does cross
        self.assertLess(fresh['prev_dmr'], 0)
        self.assertEqual((fresh['cross_signal'], fresh['signal']), ('LONG', 'LONG'))
        stale = rows['BBB/USDT']
        self.assertIsNone(stale['prev_dmr'], stale)
        self.assertGreater(stale['dmr'], 0)
        self.assertEqual((stale['cross_signal'], stale['signal'], stale['action'], stale['permit'], stale['error']),
                         (None, None, 'none', None, None))
        self.assertIsNone(rig.record('BBB'))
        self.assertEqual([o['symbol'] for o in rig.orders(summary)], ['FFF/USDT'])
        again = rig.cycle()                         # and nothing later either
        self.assertEqual(rig.srows(again)['BBB/USDT']['signal'], None)
        self.assertIsNone(rig.record('BBB'))
        self.assertEqual(rig.state('opens_today'), '3')
        self.assertEqual(rig.held(), {'AAA/USDT', 'FFF/USDT', 'GGG/USDT'})

    def test_06_tv19_day_roll_resets_counters_once_and_old_list_is_unusable(self):
        rig = self.rig
        day1 = utc_date(rig.clock.now())
        self.assertEqual(rig.state('business_date'), day1)
        self.assertEqual(rig.gate_events(reason='day_roll'), [])
        self.assertEqual((rig.state('opens_today'), rig.state('denials_today')), ('3', '2'))
        self.assertEqual(len(self.denial_events()), 2)
        self.assertEqual(rig.market_reloads(), 0)   # D23: no markets reload on an ordinary cycle
        rig.clock.advance(DAY_MS - 61_000)          # the next cycle starts exactly 24 h later: the next UTC day
        day2 = utc_date(rig.clock.now() + 61_000)
        self.assertNotEqual(day1, day2)
        # the kernel has not produced today's list yet: yesterday's list, freshly rewritten
        rig.list_date = day1
        rig.path('FFF', 'down', TF_L)               # FFF (held long): trend turns down ...
        rig.path('FFF', 'cross_down')               # ... and the short DMR crosses below zero: reverse to SHORT
        before, refreshed = rig.requests(), len(rig.log_lines('市场信息已刷新'))
        summary = rig.cycle()
        self.assertEqual(utc_date(rig.clock.now()), day2)
        rolls = rig.gate_events(reason='day_roll')
        self.assertEqual(len(rolls), 1, rolls)
        self.assertEqual(rolls[0]['detail'], '%s -> %s' % (day1, day2))
        # D23: the markets are reloaded once in the first cycle of the new UTC day, before anything else is asked
        paths = rig.paths_seen(before)
        self.assertEqual(rig.market_reloads(before), 1, paths[:6])
        reload_at = [i for i, path in enumerate(paths) if path.endswith('/fapi/v1/exchangeInfo')][0]
        self.assertEqual([path for path in paths[:reload_at] if not path.endswith('/exchangeInfo')], [])
        self.assertEqual(len(rig.log_lines('市场信息已刷新')), refreshed + 1)
        self.assertEqual(rig.state('business_date'), day2)
        self.assertEqual(rig.rows('SELECT business_date FROM cycle WHERE cycle_id = ?', (summary['cycle_id'],)),
                         [{'business_date': day2}])
        # yesterday's list is not usable today: only held symbols are in scope
        rows = rig.srows(summary)
        self.assertEqual(sorted(rows), ['AAA/USDT', 'FFF/USDT', 'GGG/USDT'])
        self.assertEqual({r['in_list'] for r in rows.values()}, {0})
        # the reversal closes, the open is denied because the list is unusable
        row, event = self.assert_denied(summary, 'FFF', 'list_invalid', action='reverse')
        self.assertEqual(row['signal'], 'SHORT')
        self.assertIn('business_date=%s' % day1, event['detail'])
        self.assertIsNone(rig.record('FFF'))
        # counters were reset by the roll (3 opens / 2 denials before) and count today's events only
        self.assertEqual((rig.state('opens_today'), rig.state('denials_today')), ('0', '1'))
        self.shared.update(day1=day1, day2=day2)

    def test_07_tv19_list_switches_and_no_second_reset(self):
        rig = self.rig
        day2 = self.shared['day2']
        rig.list_date = None
        rig.set_list(['BBB', 'EEE'])                # today's list: BBB stays, EEE is new, the others are gone
        first = rig.cycle()
        rows = rig.srows(first)
        self.assertEqual(sorted(rows), ['AAA/USDT', 'BBB/USDT', 'EEE/USDT', 'GGG/USDT'])
        self.assertEqual({s: (r['group_no'], r['in_list']) for s, r in rows.items()},
                         {'AAA/USDT': (1, 0), 'GGG/USDT': (1, 0), 'BBB/USDT': (2, 1), 'EEE/USDT': (2, 1)})
        self.assertIsNone(rows['EEE/USDT']['prev_dmr'])
        rig.path('EEE', 'cross_up')
        second = rig.cycle()
        self.assert_opened(second, 'EEE')
        third = rig.cycle()
        self.assert_counts(third, opens=0, errors=0)
        self.assertEqual(len(rig.gate_events(reason='day_roll')), 1)        # reset once, not every cycle
        self.assertEqual(rig.market_reloads(), 1)                           # D23: reloaded once, not every cycle
        self.assertEqual((rig.state('opens_today'), rig.state('denials_today')), ('1', '1'))
        self.assertEqual(rig.state('business_date'), day2)
        self.assertEqual({p['symbol']: p['in_list'] for p in rig.rows('SELECT symbol, in_list FROM position')},
                         {'AAA/USDT': 0, 'GGG/USDT': 0, 'EEE/USDT': 1})

    def test_08_tv20_off_list_position_is_still_stop_managed(self):
        """AAA was opened yesterday and is not on today's list: the original stop logic still runs for it
        (stop order placed) and the stop-loss close still executes."""
        rig = self.rig
        self.assertNotIn('AAA', [m['base'] for m in rig.members])
        rig.age_entry('AAA')
        placed = rig.cycle()
        row = rig.srows(placed)['AAA/USDT']
        self.assertEqual((row['group_no'], row['in_list'], row['action'], row['error']), (1, 0, 'none', None))
        self.assertEqual([(o['symbol'], o['category'], o['reason'], o['result']) for o in rig.orders(placed)],
                         [('AAA/USDT', 'stop_place', 'stop', 'dry')])
        stop = rig.trailing('AAA')['current_stop_loss']
        position = rig.rows("SELECT * FROM position WHERE symbol = 'AAA/USDT'")[0]
        self.assertAlmostEqual(position['stop_price'], stop, places=6)
        self.assertEqual(position['in_list'], 0)
        rig.path('AAA', series_with_last('cross_up', stop * 0.97))
        closed = rig.cycle()
        row = rig.srows(closed)['AAA/USDT']
        self.assertEqual((row['action'], row['error'], row['in_list']), ('stop_close', None, 0))
        self.assertIsNone(rig.record('AAA'))
        self.assertEqual(rig.rows("SELECT exit_reason FROM trade WHERE symbol = 'AAA/USDT'"),
                         [{'exit_reason': 'stop'}])

    def test_09_tv20_off_list_position_reversal_only_closes_and_no_new_open(self):
        rig = self.rig
        self.assertEqual(rig.record('GGG')['side'], 'long')
        rig.path('GGG', 'down', TF_L)
        rig.path('GGG', 'cross_down')
        summary = rig.cycle()
        row, _event = self.assert_denied(summary, 'GGG', 'not_in_list', action='reverse')
        self.assertEqual((row['signal'], row['group_no'], row['in_list']), ('SHORT', 1, 0))
        self.assertIsNone(rig.record('GGG'))
        self.assertEqual([(o['category'], o['side'], o['position_side'], o['reason']) for o in rig.orders(summary)
                          if o['symbol'] == 'GGG/USDT'], [('close', 'sell', 'LONG', 'reverse')])
        # flat and not on the list: out of scope from now on, whatever its DMR does
        before = rig.requests()
        for base in ('AAA', 'GGG'):
            rig.path(base, 'up', TF_L)
            rig.path(base, 'cross_up')
        after = rig.cycle()
        self.assertEqual(sorted(rig.srows(after)), ['BBB/USDT', 'EEE/USDT'])
        self.assertEqual({symbol for symbol, _tf in rig.klines_seen(before)}, {'BBBUSDT', 'EEEUSDT'})
        self.assertEqual(rig.held(), {'EEE/USDT'})
        self.assertEqual(rig.book_positions(), [('EEE/USDT:USDT', 'long')])

    def test_99_no_write_and_no_engine_error(self):
        self.assert_no_write()
        self.assertEqual(self.rig.state('ledger_errors') or '0', '0')
        self.assertEqual(self.engine_errors(), [])


# ====================================================================================================== PCC
class PCC_Slots(Base):
    """TV-14 (slots full with max_symbols=2: no open; recovers after a close) and TV-15 (three symbols signal
    in the same cycle with one slot left: the earliest first-selected gets it)."""

    BASES = ['HA', 'HB', 'QA', 'QB', 'QC', 'QD', 'RA']
    # first-selected order (ms after t0): HA, HB, QA, RA, QC, QD, QB
    FIRST = {'HA': 1, 'HB': 2, 'QA': 3, 'RA': 5, 'QC': 10, 'QD': 20, 'QB': 30}

    @classmethod
    def setUpClass(cls):
        cls.mark_errors()
        cls.rig = Rig('pcc_slots', cls.BASES, settings={'max_symbols': 2}, first=cls.FIRST)
        # the list's direction and score must play no part (DV-02): the earliest of the three candidates (QC)
        # is listed SHORT with the lowest score, the latest (QB) with the highest
        cls.rig.set_list(['QB', 'QD', 'QC', 'RA', 'QA', 'HB', 'HA'],
                         direction={'QC': 'SHORT'}, score={'QC': 0.1, 'QD': 5.0, 'QB': 99.0})

    @classmethod
    def tearDownClass(cls):
        cls.finish()

    def test_01_two_slots_are_filled(self):
        rig = self.rig
        self.warm_up(symbols=7, ok=7)
        rig.set(gate='running')
        rig.path('HA', 'cross_up')
        rig.path('HB', 'cross_up')
        summary = rig.cycle()
        self.assert_opened(summary, 'HA')
        self.assert_opened(summary, 'HB')
        self.assertEqual((rig.state('slots_used'), rig.state('slots_max')), ('2', '2'))

    def test_02_tv14_slots_full_no_open(self):
        rig = self.rig
        rig.path('QA', 'cross_up')
        summary = rig.cycle()
        row, event = self.assert_denied(summary, 'QA', 'no_slot')
        self.assertEqual(row['signal'], 'LONG')
        self.assertEqual(event['detail'], 'slots_used=2 max=2')
        self.assertIsNone(rig.record('QA'))
        self.assertEqual(rig.held(), {'HA/USDT', 'HB/USDT'})
        self.assert_counts(summary, symbols=7, errors=0, opens=0)

    def test_03_tv14_recovers_after_a_close(self):
        rig = self.rig
        rig.path('HB', 'cross_down')                # held long, long trend up: the strategy closes it
        rig.path('QA', 'down')
        closing = rig.cycle()
        self.assertEqual(rig.srows(closing)['HB/USDT']['action'], 'close')
        self.assertEqual(rig.held(), {'HA/USDT'})
        rig.path('QA', 'cross_up')
        summary = rig.cycle()
        self.assert_opened(summary, 'QA')
        self.assertEqual(rig.gate_events(summary), [])
        self.assertEqual(rig.held(), {'HA/USDT', 'QA/USDT'})
        self.assertEqual(rig.state('slots_used'), '2')

    def test_04_tv15_one_slot_three_signals_earliest_first_selected_wins(self):
        rig = self.rig
        finished, ack = rig.command('close_one', 'QA', side='long')         # frees exactly one slot
        self.assertEqual((finished, ack['status']), (1, 'ok'), ack)
        self.assertEqual(rig.held(), {'HA/USDT'})
        for base in ('QB', 'QC', 'QD'):
            rig.path(base, 'cross_up')
        # the earliest candidate answers LAST in wall-clock time: its klines are held back for 1.5 s, so the
        # two later-selected symbols reach the arbiter first and have to wait for it
        hook = rig.sim.on_request(lambda: time.sleep(1.5), symbol='QCUSDT', interval=TF_S)
        summary = rig.cycle()
        self.assertEqual(hook['hits'], 1)
        self.assert_counts(summary, symbols=7, errors=0, opens=1)
        self.assert_opened(summary, 'QC')
        for base in ('QD', 'QB'):
            row, event = self.assert_denied(summary, base, 'no_slot')
            self.assertEqual(row['signal'], 'LONG')
            self.assertEqual(event['detail'], 'slots_used=2 max=2')
            self.assertIsNone(rig.record(base))
        self.assertEqual(rig.held(), {'HA/USDT', 'QC/USDT'})
        self.assertEqual(sorted(e['symbol'] for e in rig.gate_events(summary)), ['QB/USDT', 'QD/USDT'])
        self.assertEqual(rig.srows(summary)['RA/USDT']['signal'], None)     # earlier than QC, no signal

    def test_99_no_write_and_no_engine_error(self):
        self.assert_no_write()
        self.assertEqual(self.rig.state('ledger_errors') or '0', '0')
        self.assertEqual(self.engine_errors(), [])


# ====================================================================================================== PCD
class PCD_LeverageCap(Base):
    """TV-16: leverage cap 10 with a tiny capital (1.5 USDT, 10 USDT per trade): the second open is denied
    (leverage_cap, event leverage_block); after the position is closed by the strategy the next open is
    granted again (event leverage_resume) - no command, no settings change in between."""

    @classmethod
    def setUpClass(cls):
        cls.mark_errors()
        cls.rig = Rig('pcd_leverage', ['LA', 'LB', 'LC'], settings={'capital_usdt': 1.5})

    @classmethod
    def tearDownClass(cls):
        cls.finish()

    def leverage_events(self):
        return [(e['reason'], e['symbol']) for e in self.rig.rows(
            "SELECT * FROM gate_event WHERE reason IN ('leverage_block', 'leverage_resume') ORDER BY id")]

    def test_01_first_open_is_within_the_cap(self):
        rig = self.rig
        self.warm_up(symbols=3, ok=3)
        rig.set(gate='running')
        rig.path('LA', 'cross_up')
        summary = rig.cycle()
        self.assert_opened(summary, 'LA')           # (0 + 10) / 1.5 = 6.7 <= 10
        self.assertEqual(rig.state('leverage_blocked'), '0')
        self.assertEqual(self.leverage_events(), [])
        snapshot = rig.rows('SELECT * FROM account_snapshot WHERE cycle_id = ?', (summary['cycle_id'],))[0]
        self.assertAlmostEqual(snapshot['capital_basis'], 1.5, places=6)

    def test_02_second_open_is_denied_leverage_cap_and_block_event(self):
        rig = self.rig
        rig.path('LB', 'cross_up')
        summary = rig.cycle()
        row, event = self.assert_denied(summary, 'LB', 'leverage_cap')
        self.assertEqual(row['signal'], 'LONG')
        self.assertIn('capital=1.5000', event['detail'])
        self.assertIsNone(rig.record('LB'))
        self.assertEqual(self.leverage_events(), [('leverage_block', None)])
        self.assertEqual(rig.state('leverage_blocked'), '1')
        self.assertGreater(float(rig.state('leverage')), 6.0)       # about 9.8 / 1.5
        self.assertLess(float(rig.state('leverage')), 7.0)
        self.assertEqual(rig.held(), {'LA/USDT'})

    def test_03_strategy_closes_the_position_itself(self):
        rig = self.rig
        rig.path('LA', 'cross_down')                # CLOSE_LONG (long trend up)
        rig.path('LB', 'down')
        summary = rig.cycle()
        self.assertEqual(rig.srows(summary)['LA/USDT']['action'], 'close')
        self.assertEqual(rig.held(), set())
        self.assertEqual(self.leverage_events(), [('leverage_block', None)])    # still blocked in this cycle

    def test_04_resume_event_and_open_without_any_manual_step(self):
        rig = self.rig
        rig.path('LB', 'cross_up')
        summary = rig.cycle()
        self.assert_opened(summary, 'LB')
        self.assertEqual(self.leverage_events(), [('leverage_block', None), ('leverage_resume', None)])
        resume = rig.gate_events(summary, 'leverage_resume')
        self.assertEqual(len(resume), 1)
        self.assertEqual(rig.state('leverage_blocked'), '0')
        self.assertEqual(float(rig.state('leverage')), 0.0)         # value at the start of this cycle
        # no manual step: no command was ever written, the settings never changed after the gate was opened
        self.assertEqual(rig.count('command_log'), 0)
        self.assertEqual(os.listdir(rig.reader.paths['commands_done']), [])
        self.assertEqual({r['settings_version'] for r in rig.rows(
            'SELECT settings_version FROM cycle WHERE cycle_id > 1')}, {rig.version})

    def test_05_denial_inside_one_cycle_two_signals(self):
        """Two symbols signal in the same cycle while nothing is held: (0 + 10) / 1.5 passes for the first ask,
        (0 + 10 + 10) / 1.5 = 13.3 does not for the second (approved notional counts) -> one block event."""
        rig = self.rig
        rig.path('LB', 'cross_down')                # close LB first; LA and LC go back below zero
        rig.path('LA', 'down')
        closing = rig.cycle()
        self.assertEqual(rig.srows(closing)['LB/USDT']['action'], 'close')
        self.assertEqual(rig.held(), set())
        rig.path('LA', 'cross_up')
        rig.path('LC', 'cross_up')
        summary = rig.cycle()
        self.assert_counts(summary, symbols=3, errors=0, opens=1)
        rows = rig.srows(summary)
        granted = [b for b in ('LA', 'LC') if rows[S(b)]['permit'] == 'granted']
        denied = [b for b in ('LA', 'LC') if rows[S(b)]['permit'] == 'denied']
        self.assertEqual((len(granted), len(denied)), (1, 1), rows)
        self.assert_opened(summary, granted[0])
        _row, event = self.assert_denied(summary, denied[0], 'leverage_cap')
        self.assertIn('approved=10.0000', event['detail'])
        self.assertEqual(self.leverage_events(), [
            ('leverage_block', None), ('leverage_resume', None),    # steps 02 and 04
            ('leverage_block', None), ('leverage_resume', None),    # LB held at the start of `closing`; flat again
            ('leverage_block', S(denied[0]))])                      # the denial inside this cycle
        self.assertEqual(rig.state('leverage_blocked'), '1')
        self.assertEqual(rig.held(), {S(granted[0])})

    def test_99_no_write_and_no_engine_error(self):
        self.assert_no_write()
        self.assertEqual(self.rig.state('ledger_errors') or '0', '0')
        self.assertEqual(self.engine_errors(), [])


# ====================================================================================================== PCE
class PCE_ArbiterConcurrency(Base):
    """TV-17 (arbiter level): 20 threads ask at the same moment with 3 slots -> exactly 3 grants.
    Real OpenArbiter, ControlReader (real files), EngineLedger and RateLimitState; no dispatcher."""

    SYMBOLS = ['S%02d/USDT' % i for i in range(20)]

    @classmethod
    def setUpClass(cls):
        cls.mark_errors()
        cls.dir = os.path.join(EV, 'pce_arbiter')
        cls.bridge = os.path.join(cls.dir, 'bridge')
        cls.clock = Clock()
        cls.version = 0
        cls.reader = ControlReader(cls.bridge, cls.clock.now)
        cls.ledger = EngineLedger(cls.reader.paths['db_dry'], 'dry', cls.clock.now)
        cls.ledger.start('pce', os.getpid(), 'short')
        cls.held = set()
        cls.arbiter = OpenArbiter('dry', cls.reader, RateLimitState(), cls.ledger, lambda: set(cls.held),
                                  cls.clock.now)
        cls.write('stopped')
        cls.arbiter.note_settings(cls.reader.read_settings())      # D15: armed by a fresh 'stopped'
        cls.cycle_id = 0

    @classmethod
    def tearDownClass(cls):
        cls.ledger.close()

    @classmethod
    def write(cls, gate, max_symbols=3):
        cls.version += 1
        now = cls.clock.now()
        _write_json(cls.reader.paths['settings'], {
            'written_ms': now, 'settings_version': cls.version, 'gate': gate, 'model': 'm1',
            'trade_notional_usdt': 10, 'capital_usdt': None, 'timeframe_short': TF_S, 'timeframe_long': TF_L,
            'max_symbols': max_symbols, 'leverage_cap': 10, 'live_confirm': False, 'long_program': False,
            'kernel_boot_id': 'stub-pce'})
        _write_json(cls.reader.paths['watchlist'], {
            'written_ms': now, 'valid': True, 'reason': None, 'business_date': utc_date(now),
            'valid_until_ms': now - now % DAY_MS + DAY_MS - 1000,
            'members': [{'symbol': s.replace('/', ''), 'first_selected_ms': 1000 + i, 'direction': 'LONG',
                         'score': 1.0} for i, s in enumerate(cls.SYMBOLS)]})

    def rows(self, sql, args=()):
        conn = sqlite3.connect('file:%s?mode=ro' % urllib.parse.quote(self.reader.paths['db_dry']), uri=True)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    def begin(self, pending, max_symbols=3, arbiter=None, equity=1000.0):
        cls = type(self)
        cls.cycle_id += 1
        self.clock.advance(1000)
        self.write('running', max_symbols)
        settings = self.reader.read_settings()
        self.assertTrue(settings.ok and settings.fresh)
        (arbiter or self.arbiter).begin_cycle(
            cls.cycle_id, 'short', 'm1', True, '',
            {'ok': True, 'equity': equity, 'gross_notional': 0.0}, list(pending), settings)
        return cls.cycle_id

    def ask_all(self, symbols):
        """Every symbol asks from its own thread, released together; each reports 'done' afterwards, as the
        dispatcher's worker does."""
        barrier = threading.Barrier(len(symbols))
        results, errors = {}, []

        def work(symbol):
            permit = self.arbiter.permit_for(symbol)
            try:
                barrier.wait(timeout=30)
                results[symbol] = permit(symbol, 'long', 10.0, {'program': 'short_term'})
            except Exception as exc:        # the arbiter must never raise
                errors.append((symbol, repr(exc)))
            finally:
                self.arbiter.mark_done(symbol)

        threads = [threading.Thread(target=work, args=(s,)) for s in symbols]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
        self.assertEqual(errors, [])
        self.assertEqual([t.name for t in threads if t.is_alive()], [])
        self.assertEqual(sorted(results), sorted(symbols))
        return results

    def test_01_tv17_twenty_asks_three_slots_exactly_three_grants(self):
        cycle_id = self.begin(self.SYMBOLS)
        results = self.ask_all(self.SYMBOLS)
        granted = sorted(s for s, r in results.items() if r[0] is True)
        self.assertEqual(len(granted), 3, results)
        self.assertEqual(granted, self.SYMBOLS[:3])                 # and they are the three selected earliest
        self.assertEqual({r for s, r in results.items() if s not in granted}, {(False, 'no_slot')})
        events = self.rows('SELECT reason, symbol FROM gate_event WHERE cycle_id = ?', (cycle_id,))
        self.assertEqual(sorted(e['symbol'] for e in events), self.SYMBOLS[3:])
        self.assertEqual({e['reason'] for e in events}, {'no_slot'})
        self.assertEqual(self.rows("SELECT value FROM engine_state WHERE key = 'denials_today'"), [{'value': '17'}])
        status = self.arbiter.status()
        self.assertEqual((status['slots_used'], status['slots_max'], status['approved_notional']), (3, 3, 30.0))
        self.arbiter.end_cycle()

    def test_02_tv17_no_ordering_pure_race_still_exactly_three(self):
        """No pending order given (no waiting at all): the decision and the bookkeeping are one critical
        section, so a plain race of 20 threads cannot over-grant. Repeated 25 times."""
        for _round in range(25):
            cycle_id = self.begin([])
            results = self.ask_all(self.SYMBOLS)
            granted = [s for s, r in results.items() if r[0] is True]
            self.assertEqual(len(granted), 3, results)
            self.assertEqual({r for s, r in results.items() if s not in granted}, {(False, 'no_slot')})
            self.assertEqual(len(self.rows('SELECT id FROM gate_event WHERE cycle_id = ?', (cycle_id,))), 17)
            self.arbiter.end_cycle()

    def test_03_tv17_held_symbols_take_slots(self):
        type(self).held = {'HELD/USDT'}
        try:
            self.begin(self.SYMBOLS)
            results = self.ask_all(self.SYMBOLS)
            self.assertEqual(sorted(s for s, r in results.items() if r[0] is True), self.SYMBOLS[:2])
            self.arbiter.end_cycle()
        finally:
            type(self).held = set()

    def test_04_tv17_same_symbol_asking_twenty_times_uses_one_slot(self):
        self.begin([self.SYMBOLS[0]], max_symbols=1)
        barrier = threading.Barrier(20)
        results = []

        def work():
            permit = self.arbiter.permit_for(self.SYMBOLS[0])
            barrier.wait(timeout=30)
            results.append(permit(self.SYMBOLS[0], 'long', 10.0, {}))

        threads = [threading.Thread(target=work) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(len(results), 20)
        self.assertEqual(self.arbiter.status()['slots_used'], 1)
        other = self.arbiter.permit_for(self.SYMBOLS[1])(self.SYMBOLS[1], 'long', 10.0, {})
        self.assertEqual(other, (False, 'no_slot'))
        self.arbiter.end_cycle()

    def test_05_asks_outside_a_cycle_are_denied(self):
        result = self.arbiter.permit_for(self.SYMBOLS[5])(self.SYMBOLS[5], 'long', 10.0, {})
        self.assertEqual(result[0], False)

    def test_06_slot_wait_times_out_when_an_earlier_symbol_never_finishes(self):
        """Reason code slot_wait_timeout (contract 9, check 5), with the accepted constructor argument
        slot_wait_timeout_s so the test does not wait 30 s."""
        arbiter = OpenArbiter('dry', self.reader, RateLimitState(), self.ledger, lambda: set(), self.clock.now,
                              slot_wait_timeout_s=0.5)
        self.write('stopped')
        arbiter.note_settings(self.reader.read_settings())
        first, second = self.SYMBOLS[0], self.SYMBOLS[1]
        cycle_id = self.begin([first, second], max_symbols=1, arbiter=arbiter)
        started = time.monotonic()
        result = arbiter.permit_for(second)(second, 'long', 10.0, {})      # `first` is still being processed
        waited = time.monotonic() - started
        self.assertEqual(result, (False, 'slot_wait_timeout'))
        self.assertGreaterEqual(waited, 0.45)
        self.assertLess(waited, 5.0)
        events = self.rows('SELECT reason, symbol, detail FROM gate_event WHERE cycle_id = ?', (cycle_id,))
        self.assertEqual(events, [{'reason': 'slot_wait_timeout', 'symbol': second, 'detail': 'waiting_for=' + first}])
        self.assertEqual(arbiter.permit_for(first)(first, 'long', 10.0, {}), (True, ''))    # the slot was kept
        arbiter.mark_done(first)
        self.assertEqual(arbiter.permit_for(second)(second, 'long', 10.0, {}), (False, 'no_slot'))
        arbiter.end_cycle()

    def test_07_symbol_mismatch_is_permit_error_and_side_is_ignored(self):
        self.begin([], max_symbols=3)
        wrong = self.arbiter.permit_for(self.SYMBOLS[0])(self.SYMBOLS[1], 'long', 10.0, {})
        self.assertEqual(wrong, (False, 'permit_error'))
        # DV-02: side and info play no part; the exchange form of the symbol is the same symbol
        self.assertEqual(self.arbiter.permit_for(self.SYMBOLS[0])(self.SYMBOLS[0] + ':USDT', 'short', 10.0,
                                                                  {'direction': 'LONG', 'score': -5}), (True, ''))
        self.assertEqual(self.arbiter.permit_for(self.SYMBOLS[1])(self.SYMBOLS[1], None, 10.0, None), (True, ''))
        self.arbiter.end_cycle()

    def test_08_capital_unknown_is_leverage_unknown(self):
        """D6: balance unreadable but positions readable -> the cycle runs, opens are denied leverage_unknown."""
        self.begin([], max_symbols=3, equity=None)
        self.assertEqual(self.arbiter.permit_for(self.SYMBOLS[0])(self.SYMBOLS[0], 'long', 10.0, {}),
                         (False, 'leverage_unknown'))
        self.arbiter.end_cycle()


# ====================================================================================================== PCF
class PCF_SettingsChange(Base):
    """TV-23 (trade_notional_usdt change: later opens use the new amount, the existing position is unchanged),
    TV-24 + D14 (timeframe change: flat symbols use the new timeframe from the next cycle and lose their DMR
    previous value; a held symbol keeps its own timeframe until it is closed)."""

    @classmethod
    def setUpClass(cls):
        cls.mark_errors()
        cls.rig = Rig('pcf_settings', ['AAA', 'BBB', 'CCC', 'DDD', 'EEE'])
        # 15m / 1h series for later: BBB's 15m DMR is ABOVE zero while its saved 30m value is BELOW zero
        cls.rig.path('BBB', 'up', '15m')
        cls.rig.path('DDD', 'down', '15m')
        cls.shared = {}

    @classmethod
    def tearDownClass(cls):
        cls.finish()

    def test_01_tv23_new_notional_applies_to_later_opens_only(self):
        rig = self.rig
        self.warm_up(symbols=5, ok=5)
        rig.set(gate='running')
        rig.path('AAA', 'cross_up')
        first = rig.cycle()
        self.assert_opened(first, 'AAA')
        record_a = rig.record('AAA')
        self.shared['amount_a'] = record_a['amount']
        self.assertAlmostEqual(record_a['amount'] * record_a['entry_price'], 10.0, places=6)
        position_a = rig.rows("SELECT * FROM position WHERE symbol = 'AAA/USDT'")[0]
        version_before = rig.version
        rig.set(trade_notional_usdt=25)
        self.assertEqual(rig.version, version_before + 1)
        rig.path('CCC', 'cross_up')
        second = rig.cycle()
        self.assert_opened(second, 'CCC')
        record_c = rig.record('CCC')
        self.assertAlmostEqual(record_c['amount'] * record_c['entry_price'], 25.0, places=6)
        order = [o for o in rig.orders(second) if o['category'] == 'open'][0]
        self.assertAlmostEqual(order['req_amount'], record_c['amount'], places=9)
        self.assertAlmostEqual(order['req_amount'] / record_a['amount'], 2.5, places=6)
        # the existing position: record, ledger row and simulated account untouched
        self.assertEqual(rig.record('AAA'), record_a)
        after = rig.rows("SELECT * FROM position WHERE symbol = 'AAA/USDT'")[0]
        self.assertEqual((after['amount'], after['entry_price'], after['version']),
                         (position_a['amount'], position_a['entry_price'], position_a['version']))
        book = {p['symbol']: p['contracts'] for p in rig.pool.dry_book.snapshot()['positions']}
        self.assertAlmostEqual(book['AAA/USDT:USDT'], 0.098, places=9)
        self.assertAlmostEqual(book['CCC/USDT:USDT'], 0.245, places=9)
        self.assertEqual(rig.rows('SELECT settings_version FROM cycle WHERE cycle_id = ?', (second['cycle_id'],)),
                         [{'settings_version': rig.version}])
        third = rig.cycle()                         # a managing cycle does not resize the old position either
        self.assert_counts(third, opens=0, closes=0, errors=0)
        self.assertEqual(rig.record('AAA'), record_a)

    def test_01b_d7_invalid_timeframe_pair_no_open_last_valid_pair_stays(self):
        """D7: timeframe_long must be longer than timeframe_short. An invalid pair -> opens denied
        settings_invalid, the last valid pair (30m / 2h) stays in use, nothing of D14 happens."""
        rig = self.rig
        rig.set(timeframe_short='2h', timeframe_long='30m')
        rig.write_settings()
        self.assertEqual(rig.dispatcher.active_timeframes(), {'30m'})
        rig.path('EEE', 'cross_up')
        before = rig.requests()
        summary = rig.cycle('30m')
        self.assert_counts(summary, symbols=5, ok=5, errors=0, opens=0, closes=0)
        row, event = self.assert_denied(summary, 'EEE', 'settings_invalid')
        self.assertEqual(row['signal'], 'LONG')
        self.assertEqual(event['detail'], 'timeframes=2h|30m')
        self.assertIsNone(rig.record('EEE'))
        self.assertEqual({(r['timeframe'], r['timeframe_long']) for r in rig.srows(summary).values()}, {('30m', '2h')})
        self.assertEqual({tf for _symbol, tf in rig.klines_seen(before)}, {'30m', '2h'})
        self.assertEqual(rig.gate_events(reason='timeframe_change'), [])
        self.assertEqual(rig.state('tf_pair'), '30m|2h')
        for base in ('AAA', 'BBB', 'CCC', 'DDD', 'EEE'):
            self.assertTrue(os.path.isfile(D.dmr_state_path(rig.data_root, 'short', S(base))), base)
        self.assertEqual({b: rig.record(b)['side'] for b in ('AAA', 'CCC')}, {'AAA': 'long', 'CCC': 'long'})
        rig.set(timeframe_short=TF_S, timeframe_long=TF_L)

    def test_02_tv24_d14_flat_symbols_switch_and_lose_their_dmr_previous_value(self):
        rig = self.rig
        self.assertEqual(rig.state('tf_pair'), '30m|2h')
        rig.write_settings()
        self.assertEqual(rig.dispatcher.active_timeframes(), {'30m'})
        for base in ('AAA', 'BBB', 'CCC', 'DDD', 'EEE'):
            self.assertTrue(os.path.isfile(D.dmr_state_path(rig.data_root, 'short', S(base))), base)
        self.assertLess(H.read_json(D.dmr_state_path(rig.data_root, 'short', 'BBB/USDT'))['last_dmr_value'], 0)
        rig.set(timeframe_short='15m', timeframe_long='1h')
        rig.write_settings()
        self.assertEqual(rig.dispatcher.active_timeframes(), {'15m', '30m'})   # what the main loop schedules
        before = rig.requests()
        new_tf = rig.cycle('15m')
        events = rig.gate_events(reason='timeframe_change')
        self.assertEqual([(e['cycle_id'], e['detail']) for e in events],
                         [(new_tf['cycle_id'], '30m|2h -> 15m|1h dmr_state_removed=3')])
        self.assertEqual(rig.state('tf_pair'), '15m|1h')
        rows = rig.srows(new_tf)
        self.assertEqual(sorted(rows), ['BBB/USDT', 'DDD/USDT', 'EEE/USDT'])   # the held ones are not in this cycle
        for symbol in ('BBB/USDT', 'DDD/USDT', 'EEE/USDT'):
            self.assertIsNone(rows[symbol]['prev_dmr'], rows[symbol])
            self.assertEqual((rows[symbol]['timeframe'], rows[symbol]['timeframe_long'], rows[symbol]['error']),
                             ('15m', '1h', None), rows[symbol])
        # D14: BBB's 30m value (below zero) was deleted, so its 15m value (above zero) is NOT a crossing
        self.assertIsNone(rows['BBB/USDT']['prev_dmr'])
        self.assertGreater(rows['BBB/USDT']['dmr'], 0)
        self.assertEqual((rows['BBB/USDT']['signal'], rows['BBB/USDT']['action'], rows['BBB/USDT']['permit']),
                         (None, 'none', None))
        self.assertIsNone(rig.record('BBB'))
        self.assert_counts(new_tf, symbols=3, opens=0, errors=0)
        self.assertEqual(rig.klines_seen(before), {(MID(b), tf) for b in ('BBB', 'DDD', 'EEE') for tf in ('15m', '1h')})
        for base in ('AAA', 'CCC'):                 # held: their previous values are kept
            self.assertTrue(os.path.isfile(D.dmr_state_path(rig.data_root, 'short', S(base))), base)
        # the held symbols keep their timeframe and their DMR previous value
        before = rig.requests()
        old_tf = rig.cycle('30m')
        rows = rig.srows(old_tf)
        self.assertEqual(sorted(rows), ['AAA/USDT', 'CCC/USDT'])
        for symbol in ('AAA/USDT', 'CCC/USDT'):
            self.assertEqual((rows[symbol]['timeframe'], rows[symbol]['timeframe_long'], rows[symbol]['group_no'],
                              rows[symbol]['error']), ('30m', '2h', 1, None), rows[symbol])
            self.assertIsNotNone(rows[symbol]['prev_dmr'])
        self.assertEqual(rig.klines_seen(before), {('AAAUSDT', '30m'), ('AAAUSDT', '2h'),
                                                   ('CCCUSDT', '30m'), ('CCCUSDT', '2h')})
        self.assertEqual(len(rig.gate_events(reason='timeframe_change')), 1)    # once, not once per cycle

    def test_03_tv24_a_flat_symbol_opens_on_the_new_timeframe(self):
        rig = self.rig
        rig.path('DDD', 'cross_up', '15m')
        summary = rig.cycle('15m')
        self.assert_opened(summary, 'DDD')
        record = rig.record('DDD')
        self.assertEqual((record['timeframe_short'], record['timeframe_long']), ('15m', '1h'))
        self.assertTrue(rig.trailing('DDD', '15m')['has_position'])
        position = rig.rows("SELECT * FROM position WHERE symbol = 'DDD/USDT'")[0]
        self.assertEqual((position['timeframe_short'], position['timeframe_long']), ('15m', '1h'))
        self.assertEqual({p['symbol']: (p['timeframe_short'], p['timeframe_long'])
                          for p in rig.rows('SELECT * FROM position')},
                         {'AAA/USDT': ('30m', '2h'), 'CCC/USDT': ('30m', '2h'), 'DDD/USDT': ('15m', '1h')})

    def test_04_tv24_held_symbol_keeps_its_timeframe_until_closed(self):
        rig = self.rig
        rig.path('AAA', 'cross_down')               # 30m series: CLOSE_LONG for AAA
        closing = rig.cycle('30m')
        rows = rig.srows(closing)
        self.assertEqual(sorted(rows), ['AAA/USDT', 'CCC/USDT'])
        self.assertEqual((rows['AAA/USDT']['action'], rows['AAA/USDT']['timeframe']), ('close', '30m'))
        self.assertIsNone(rig.record('AAA'))
        # TV-23 again: the close is for the amount opened with the OLD notional (10), not the current one (25)
        close = [o for o in rig.orders(closing) if o['category'] == 'close']
        self.assertEqual([(o['symbol'], o['reason']) for o in close], [('AAA/USDT', 'signal')])
        self.assertAlmostEqual(close[0]['req_amount'], self.shared['amount_a'], places=12)
        self.assertNotIn('AAA/USDT:USDT', [p[0] for p in rig.book_positions()])
        # D22: closed on the old pair -> no 30m DMR previous value is left behind for the 15m cycles
        self.assertFalse(os.path.exists(D.dmr_state_path(rig.data_root, 'short', 'AAA/USDT')))
        self.assertEqual(rig.gate_events(closing), [])              # a plain close asks no permit
        self.assertEqual(rig.dispatcher.active_timeframes(), {'15m', '30m'})   # CCC is still held on 30m
        finished, ack = rig.command('close_one', 'CCC', side='long')
        self.assertEqual((finished, ack['status']), (1, 'ok'), ack)
        self.assertEqual(rig.dispatcher.active_timeframes(), {'15m'})
        # CCC's last 30m DMR value was ABOVE zero. Its 15m value is BELOW zero in a falling 1h trend: if the
        # 30m value had survived the command close, this would be a SHORT crossing and a false open
        rig.path('CCC', 'down', '15m')
        rig.path('CCC', 'down', '1h')
        before = rig.requests()
        summary = rig.cycle('15m')
        rows = rig.srows(summary)
        self.assertEqual({s: (r['timeframe'], r['timeframe_long'], r['error']) for s, r in rows.items()},
                         {S(b): ('15m', '1h', None) for b in ('AAA', 'BBB', 'CCC', 'DDD', 'EEE')})
        for symbol in ('AAA/USDT', 'CCC/USDT'):
            self.assertEqual((rows[symbol]['prev_dmr'], rows[symbol]['signal'], rows[symbol]['action']),
                             (None, None, 'none'), rows[symbol])
        self.assertLess(rows['CCC/USDT']['dmr'], 0)
        self.assertEqual(rows['CCC/USDT']['long_trend'], 'BEARISH')
        self.assertEqual(rig.held(), {'DDD/USDT'})
        self.assertEqual({symbol for symbol, _tf in rig.klines_seen(before)},
                         {'AAAUSDT', 'BBBUSDT', 'CCCUSDT', 'DDDUSDT', 'EEEUSDT'})
        self.assertEqual({tf for _symbol, tf in rig.klines_seen(before)}, {'15m', '1h'})
        stale = rig.cycle('30m')                    # a leftover 30m trigger has nothing to do
        self.assert_counts(stale, symbols=0, opens=0, closes=0, errors=0)

    def test_05_d21_reverse_on_the_old_pair_closes_only_and_reopens_on_the_new_pair(self):
        """D21 (+ D22): the settings pair changes while DDD is held long on 15m/1h. A reverse signal on DDD's own
        (old) pair closes the long; the open leg is denied timeframe_changed although the gate runs and a slot
        is free. Its DMR previous value is removed, and the next position is opened on the new pair."""
        rig = self.rig
        self.assertEqual((rig.settings['gate'], rig.settings['timeframe_short']), ('running', '15m'))
        rig.path('EEE', 'down', '15m')              # a second position on 15m/1h (used by the next test)
        self.assert_counts(rig.cycle('15m'), opens=0, closes=0, errors=0)
        rig.path('EEE', 'cross_up', '15m')
        self.assert_opened(rig.cycle('15m'), 'EEE')
        self.assertEqual(rig.held(), {'DDD/USDT', 'EEE/USDT'})
        self.assertEqual({b: (rig.record(b)['timeframe_short'], rig.record(b)['timeframe_long'])
                          for b in ('DDD', 'EEE')}, {'DDD': ('15m', '1h'), 'EEE': ('15m', '1h')})
        rig.set(timeframe_short=TF_S, timeframe_long=TF_L)          # the owner goes back to 30m / 2h
        rig.write_settings()
        self.assertEqual(rig.dispatcher.active_timeframes(), {'15m', '30m'})
        rig.path('DDD', 'down', '1h')               # DDD's own pair: trend turns down ...
        rig.path('DDD', 'cross_down', '15m')        # ... and its 15m DMR crosses below zero: reverse to SHORT
        trades_before, before = rig.count('trade'), rig.requests()
        denials_before = int(rig.state('denials_today') or 0)
        summary = rig.cycle('15m')
        # observation for the report (section 17 names only the gate event): does the wrapper count as a denial?
        _write_json(os.path.join(rig.dir, 'observations.json'),
                    {'denials_today_added_by_one_timeframe_changed_denial':
                     int(rig.state('denials_today') or 0) - denials_before})
        rows = rig.srows(summary)
        self.assertEqual(sorted(rows), ['DDD/USDT', 'EEE/USDT'])    # only the symbols held on 15m
        row, event = self.assert_denied(summary, 'DDD', 'timeframe_changed', action='reverse')
        self.assertEqual((row['signal'], row['long_trend'], row['group_no'], row['timeframe'], row['timeframe_long']),
                         ('SHORT', 'BEARISH', 1, '15m', '1h'))
        self.assertEqual(event['detail'], '15m|1h -> 30m|2h')
        self.assertIsNone(rig.record('DDD'))        # closed and NOT re-opened on the old pair
        self.assertNotIn('DDD/USDT', rig.held())
        self.assertEqual([(o['category'], o['side'], o['position_side'], o['reason'], o['result'], o['error'])
                          for o in rig.orders(summary) if o['symbol'] == 'DDD/USDT'],
                         [('close', 'sell', 'LONG', 'reverse', 'dry', None)])
        self.assertEqual([(t['symbol'], t['side'], t['exit_reason']) for t in
                          rig.rows('SELECT * FROM trade ORDER BY id')[trades_before:]],
                         [('DDD/USDT', 'long', 'reverse')])
        self.assertEqual(rig.book_positions(), [('EEE/USDT:USDT', 'long')])
        self.assert_counts(summary, symbols=2, errors=0, opens=0, closes=1)
        # the arbiter was not asked: the only permit event of the cycle is the wrapper's; D14 ran for the change
        self.assertEqual(sorted((e['reason'], e['symbol'], e['detail']) for e in rig.gate_events(summary)),
                         [('timeframe_change', None, '15m|1h -> 30m|2h dmr_state_removed=3'),
                          ('timeframe_changed', 'DDD/USDT', '15m|1h -> 30m|2h')])
        self.assertEqual((rows['EEE/USDT']['action'], rows['EEE/USDT']['error'], rows['EEE/USDT']['timeframe']),
                         ('none', None, '15m'))
        self.assertEqual({tf for _symbol, tf in rig.klines_seen(before)}, {'15m', '1h'})
        # D22: DDD's 15m DMR value is gone; EEE (still held on the old pair) keeps its own
        self.assertFalse(os.path.exists(D.dmr_state_path(rig.data_root, 'short', 'DDD/USDT')))
        self.assertTrue(os.path.isfile(D.dmr_state_path(rig.data_root, 'short', 'EEE/USDT')))
        # DDD is flat now: it runs on the new pair with no previous value (no signal from mixed timeframes)
        flat = rig.cycle('30m')
        rows = rig.srows(flat)
        self.assertEqual(sorted(rows), ['AAA/USDT', 'BBB/USDT', 'CCC/USDT', 'DDD/USDT'])
        for symbol, one in rows.items():
            self.assertEqual((one['timeframe'], one['timeframe_long'], one['prev_dmr'], one['signal'], one['action'],
                              one['permit'], one['error']), ('30m', '2h', None, None, 'none', None, None), one)
        self.assertLess(rows['DDD/USDT']['dmr'], 0)
        rig.path('DDD', 'cross_up')                 # a real crossing on the new pair (2h trend up)
        reopened = rig.cycle('30m')
        self.assert_opened(reopened, 'DDD')
        record = rig.record('DDD')
        self.assertEqual((record['timeframe_short'], record['timeframe_long']), ('30m', '2h'))
        self.assertTrue(rig.trailing('DDD', '30m')['has_position'])
        self.assertEqual(rig.gate_events(reopened), [])

    def test_06_d22_external_close_on_the_old_pair_leaves_no_dmr_previous_value(self):
        """D22 (review C4): EEE is held on 15m/1h while the settings say 30m/2h, and is closed OUTSIDE the engine
        (exchange-side stop fill or manual close; here: a closing order placed directly in the dry book). The
        original reconcile wipes the record and the same call saves the 15m DMR (above zero) as previous value.
        EEE's 30m DMR is below zero in a falling 2h trend: a surviving 15m value would be a SHORT crossing and
        a false open in the next 30m cycle."""
        rig = self.rig
        dmr_path = D.dmr_state_path(rig.data_root, 'short', 'EEE/USDT')
        record = rig.record('EEE')
        self.assertEqual((record['side'], record['timeframe_short'], record['timeframe_long']), ('long', '15m', '1h'))
        self.assertGreater(H.read_json(dmr_path)['last_dmr_value'], 0)
        rig.path('EEE', 'down')                     # 30m: DMR below zero
        rig.path('EEE', 'down', TF_L)               # 2h: trend down
        closing = rig.pool.dry_book.create_market_order('EEE/USDT', 'sell', record['amount'], None,
                                                        {'positionSide': 'LONG'})
        self.assertEqual(closing['status'], 'closed')
        self.assertEqual(rig.book_positions(), [('DDD/USDT:USDT', 'long')])
        self.assertEqual(rig.record('EEE')['side'], 'long')         # the engine does not know yet
        trades_before, orders_before = rig.count('trade'), rig.count('order_event')
        removed_before = len(rig.log_lines('EEE/USDT 在旧周期 15m|1h'))
        summary = rig.cycle('15m')
        rows = rig.srows(summary)
        self.assertEqual(sorted(rows), ['EEE/USDT'])
        row = rows['EEE/USDT']
        self.assertEqual((row['timeframe'], row['timeframe_long'], row['group_no'], row['error'], row['permit']),
                         ('15m', '1h', 1, None, None))
        self.assertGreater(row['dmr'], 0)           # the value the original code has just saved
        self.assertIsNone(rig.record('EEE'))
        self.assertNotIn('EEE/USDT', rig.held())
        self.assertEqual([(t['symbol'], t['side'], t['exit_reason']) for t in
                          rig.rows('SELECT * FROM trade ORDER BY id')[trades_before:]],
                         [('EEE/USDT', 'long', 'external')])
        self.assertEqual([o['category'] for o in rig.rows('SELECT * FROM order_event ORDER BY id')[orders_before:]
                          if o['category'] in ('open', 'close')], [])
        self.assertEqual(rig.rows("SELECT side FROM position WHERE symbol = 'EEE/USDT'"), [])
        # D22: the file is gone, and it was the dispatcher that removed an existing file
        self.assertFalse(os.path.exists(dmr_path))
        self.assertEqual(len(rig.log_lines('EEE/USDT 在旧周期 15m|1h')), removed_before + 1)
        self.assertEqual(rig.dispatcher.active_timeframes(), {'30m'})
        nxt = rig.cycle('30m')
        row = rig.srows(nxt)['EEE/USDT']
        self.assertEqual((row['timeframe'], row['timeframe_long'], row['prev_dmr'], row['cross_signal'], row['signal'],
                          row['action'], row['permit'], row['error']),
                         ('30m', '2h', None, None, None, 'none', None, None), row)
        self.assertLess(row['dmr'], 0)
        self.assertEqual(row['long_trend'], 'BEARISH')
        self.assertIsNone(rig.record('EEE'))
        self.assert_counts(nxt, symbols=5, opens=0, closes=0, errors=0)
        self.assertEqual(rig.held(), {'DDD/USDT'})
        leftover = rig.cycle('15m')                 # nothing is on 15m any more
        self.assert_counts(leftover, symbols=0, opens=0, closes=0, errors=0)

    def test_07_d21_only_the_long_timeframe_changes(self):
        """D7 resolves the two timeframes per field and D21 compares the PAIR: 30m/2h -> 30m/4h while DDD is held
        on 30m/2h. DDD stays in the 30m cycle with its own 2h trend; a reverse closes only (timeframe_changed);
        after that it runs with the 4h trend like the flat symbols."""
        rig = self.rig
        record = rig.record('DDD')
        self.assertEqual((record['side'], record['timeframe_short'], record['timeframe_long']), ('long', '30m', '2h'))
        rig.set(timeframe_long='4h')
        rig.write_settings()
        self.assertEqual(rig.dispatcher.active_timeframes(), {'30m'})
        before = rig.requests()
        managed = rig.cycle('30m')
        rows = rig.srows(managed)
        self.assertEqual({s: (r['timeframe'], r['timeframe_long'], r['group_no'], r['action'], r['error'])
                          for s, r in rows.items()},
                         {'DDD/USDT': ('30m', '2h', 1, 'none', None), 'AAA/USDT': ('30m', '4h', 2, 'none', None),
                          'BBB/USDT': ('30m', '4h', 2, 'none', None), 'CCC/USDT': ('30m', '4h', 2, 'none', None),
                          'EEE/USDT': ('30m', '4h', 2, 'none', None)})
        self.assertEqual({tf for symbol, tf in rig.klines_seen(before) if symbol == 'DDDUSDT'}, {'30m', '2h'})
        self.assertEqual({tf for symbol, tf in rig.klines_seen(before) if symbol != 'DDDUSDT'}, {'30m', '4h'})
        self.assertEqual([(e['reason'], e['detail']) for e in rig.gate_events(managed)],
                         [('timeframe_change', '30m|2h -> 30m|4h dmr_state_removed=4')])
        self.assertEqual(rig.state('tf_pair'), '30m|4h')
        rig.path('DDD', 'down', TF_L)               # DDD's own long timeframe (2h) turns down ...
        rig.path('DDD', 'cross_down')               # ... and its 30m DMR crosses below zero
        before = rig.requests()
        summary = rig.cycle('30m')
        row, event = self.assert_denied(summary, 'DDD', 'timeframe_changed', action='reverse')
        self.assertEqual((row['signal'], row['long_trend'], row['timeframe'], row['timeframe_long']),
                         ('SHORT', 'BEARISH', '30m', '2h'))
        self.assertEqual(event['detail'], '30m|2h -> 30m|4h')
        self.assertIsNone(rig.record('DDD'))
        self.assertEqual([(o['category'], o['side'], o['position_side'], o['reason']) for o in rig.orders(summary)
                          if o['symbol'] == 'DDD/USDT'], [('close', 'sell', 'LONG', 'reverse')])
        self.assertEqual({tf for symbol, tf in rig.klines_seen(before) if symbol == 'DDDUSDT'}, {'30m', '2h'})
        self.assertEqual(rig.held(), set())
        self.assertEqual(rig.book_positions(), [])
        self.assertFalse(os.path.exists(D.dmr_state_path(rig.data_root, 'short', 'DDD/USDT')))     # D22
        before = rig.requests()
        after = rig.cycle('30m')
        row = rig.srows(after)['DDD/USDT']
        self.assertEqual((row['timeframe'], row['timeframe_long'], row['group_no'], row['prev_dmr'], row['signal'],
                          row['action'], row['permit'], row['error']),
                         ('30m', '4h', 2, None, None, 'none', None, None), row)
        self.assertEqual({tf for _symbol, tf in rig.klines_seen(before)}, {'30m', '4h'})
        self.assert_counts(after, symbols=5, opens=0, closes=0, errors=0)

    def test_08_d22_stop_loss_close_on_the_old_pair_gives_no_false_signal_on_the_new_pair(self):
        """TV-24 + D22 with the original stop-loss: BBB is opened on 30m/4h, the settings change to 15m/1h, the
        price falls through BBB's stop on its own 30m cycle (stop_close; the 30m DMR of that cycle is far below
        zero). BBB's 15m DMR is above zero in a rising 1h trend: a surviving 30m value would be a LONG crossing
        and a false open in the next 15m cycle."""
        rig = self.rig
        rig.path('BBB', 'cross_up')                 # 30m crossing, 4h trend up
        self.assert_opened(rig.cycle('30m'), 'BBB')
        record = rig.record('BBB')
        self.assertEqual((record['timeframe_short'], record['timeframe_long']), ('30m', '4h'))
        rig.set(timeframe_short='15m', timeframe_long='1h')
        rig.age_entry('BBB', '30m')
        placed = rig.cycle('30m')
        rows = rig.srows(placed)
        self.assertEqual({s: (r['timeframe'], r['timeframe_long'], r['action'], r['error']) for s, r in rows.items()},
                         {'BBB/USDT': ('30m', '4h', 'none', None)})          # held: keeps its own pair
        self.assertEqual([(o['symbol'], o['category'], o['reason'], o['result']) for o in rig.orders(placed)],
                         [('BBB/USDT', 'stop_place', 'stop', 'dry')])
        self.assertEqual([(e['reason'], e['detail']) for e in rig.gate_events(placed)],
                         [('timeframe_change', '30m|4h -> 15m|1h dmr_state_removed=4')])
        stop = rig.trailing('BBB', '30m')['current_stop_loss']
        self.assertGreater(stop, 90.0)
        rig.path('BBB', series_with_last('cross_up', stop * 0.97))     # the 30m price falls through the stop
        trades_before = rig.count('trade')
        closed = rig.cycle('30m')
        row = rig.srows(closed)['BBB/USDT']
        self.assertEqual((row['action'], row['error'], row['timeframe'], row['timeframe_long'], row['permit']),
                         ('stop_close', None, '30m', '4h', None))
        self.assertIsNone(rig.record('BBB'))
        self.assertFalse(rig.trailing('BBB', '30m')['has_position'])
        self.assertEqual([(t['symbol'], t['side'], t['exit_reason']) for t in
                          rig.rows('SELECT * FROM trade ORDER BY id')[trades_before:]],
                         [('BBB/USDT', 'long', 'stop')])
        self.assertEqual(rig.book_positions(), [])
        self.assert_counts(closed, symbols=1, errors=0, opens=0, closes=1)
        self.assertFalse(os.path.exists(D.dmr_state_path(rig.data_root, 'short', 'BBB/USDT')))     # D22
        self.assertEqual(rig.dispatcher.active_timeframes(), {'15m'})
        before = rig.requests()
        nxt = rig.cycle('15m')
        rows = rig.srows(nxt)
        self.assertEqual(sorted(rows), [S(b) for b in ('AAA', 'BBB', 'CCC', 'DDD', 'EEE')])
        row = rows['BBB/USDT']
        self.assertEqual((row['timeframe'], row['timeframe_long'], row['prev_dmr'], row['cross_signal'], row['signal'],
                          row['action'], row['permit'], row['error']),
                         ('15m', '1h', None, None, None, 'none', None, None), row)
        self.assertGreater(row['dmr'], 0)
        self.assertEqual(row['long_trend'], 'BULLISH')
        self.assertIsNone(rig.record('BBB'))
        self.assert_counts(nxt, symbols=5, opens=0, closes=0, errors=0)
        self.assertEqual({tf for _symbol, tf in rig.klines_seen(before)}, {'15m', '1h'})
        self.assertEqual(rig.held(), set())
        self.assertEqual(rig.count('position'), 0)

    def test_99_no_write_and_no_engine_error(self):
        self.assert_no_write()
        self.assertEqual(self.rig.state('ledger_errors') or '0', '0')
        self.assertEqual(self.engine_errors(), [])


# ====================================================================================================== PCG
class PCG_FaultsAndRateLimit(Base):
    """TV-09 (one symbol failing does not affect the others), D6 in dry mode (pre-flight answered by the dry
    book), D5 (after HTTP 429 the symbols that have not started are skipped, not managed; opens are denied
    rate_limited during the cooldown; everything resumes when the cooldown ends)."""

    @classmethod
    def setUpClass(cls):
        cls.mark_errors()
        cls.rig = Rig('pcg_faults', ['AAA', 'BBB', 'CCC', 'DDD', 'XXX'], inactive=('XXX',))
        cls.shared = {}

    @classmethod
    def tearDownClass(cls):
        cls.finish()

    def test_01_d6_preflight_is_answered_by_the_dry_book(self):
        rig = self.rig
        warm = self.warm_up(symbols=5, ok=4, skipped=1)
        rows = rig.srows(warm)
        self.assertEqual((rows['XXX/USDT']['action'], rows['XXX/USDT']['error']), ('skipped', 'no_market'))
        rig.set(gate='running')
        rig.path('AAA', 'cross_up')
        opened = rig.cycle()
        self.assert_opened(opened, 'AAA')
        managed = rig.cycle()
        self.assert_counts(managed, note=None, errors=0)
        snapshots = rig.rows('SELECT * FROM account_snapshot ORDER BY id')
        self.assertEqual([s['cycle_id'] for s in snapshots],
                         [warm['cycle_id'], opened['cycle_id'], managed['cycle_id']])      # one per cycle
        self.assertEqual([s['equity'] for s in snapshots], [1000.0, 1000.0, 1000.0])        # dry default balance
        self.assertEqual([s['gross_notional'] for s in snapshots[:2]], [0.0, 0.0])
        self.assertAlmostEqual(snapshots[2]['gross_notional'], 0.098 * 100.0, places=6)     # contracts x mark
        self.assertEqual([s['symbols_held'] for s in snapshots], [0, 1, 1])
        self.assertEqual(json.loads(snapshots[2]['untracked_positions']), [])
        rig.set(capital_usdt=500)                   # the dry balance follows the settings
        capital = rig.cycle()
        snapshot = rig.rows('SELECT * FROM account_snapshot WHERE cycle_id = ?', (capital['cycle_id'],))[0]
        self.assertEqual((snapshot['equity'], snapshot['capital_basis']), (500.0, 500.0))
        rig.set(capital_usdt=None)
        # the account reads never reached the transport: only public GETs, nothing signed
        counts = rig.sim.summary()['counts']
        self.assertEqual({key.split(' ')[0] for key in counts}, {'GET'}, counts)
        self.assertEqual([key for key in counts if key.endswith(('/positionRisk', '/account', '/balance'))], [])
        self.assert_no_write()

    def test_02_tv09_failing_symbols_do_not_affect_the_others(self):
        rig = self.rig
        rig.sim.fail_klines('BBBUSDT')              # network error for one symbol
        rig.sim.inject_http('/klines', status=500, times=None, symbol='DDDUSDT')   # HTTP 500 for another
        rig.path('CCC', 'cross_up')
        try:
            summary = rig.cycle()
        finally:
            rig.sim.clear_faults()
        self.assert_counts(summary, symbols=5, ok=2, errors=2, skipped=1, opens=1, closes=0, note=None)
        rows = rig.srows(summary)
        self.assertEqual({s: (r['action'], r['error']) for s, r in rows.items()},
                         {'AAA/USDT': ('none', None), 'BBB/USDT': ('error', 'fetch_failed'),
                          'CCC/USDT': ('open', None), 'DDD/USDT': ('error', 'fetch_failed'),
                          'XXX/USDT': ('skipped', 'no_market')})
        self.assert_opened(summary, 'CCC')
        self.assertEqual(rig.record('AAA')['side'], 'long')
        self.assertFalse(rig.pool.rate.limited(rig.clock.now()))    # a plain failure is not a rate limit
        recovered = rig.cycle()
        self.assert_counts(recovered, symbols=5, ok=4, errors=0, skipped=1)

    def test_03_tv09_failing_held_symbol_keeps_its_position(self):
        rig = self.rig
        orders_before = rig.count('order_event')
        rig.sim.fail_klines('AAAUSDT')
        rig.path('BBB', 'cross_up')
        try:
            summary = rig.cycle()
        finally:
            rig.sim.clear_faults()
        rows = rig.srows(summary)
        self.assertEqual((rows['AAA/USDT']['action'], rows['AAA/USDT']['error'], rows['AAA/USDT']['group_no']),
                         ('error', 'fetch_failed', 1))
        self.assertEqual((rows['CCC/USDT']['action'], rows['CCC/USDT']['error']), ('none', None))
        self.assert_opened(summary, 'BBB')
        self.assertEqual(rig.record('AAA')['side'], 'long')         # not wiped, not closed
        self.assertTrue(rig.trailing('AAA')['has_position'])
        self.assertEqual(rig.book_positions(), [('AAA/USDT:USDT', 'long'), ('BBB/USDT:USDT', 'long'),
                                                ('CCC/USDT:USDT', 'long')])
        self.assertEqual(rig.count('order_event'), orders_before + 1)       # only BBB's open
        self.assertEqual(len(rig.rows("SELECT * FROM position WHERE symbol = 'AAA/USDT'")), 1)

    def test_04_d5_http_429_skips_the_symbols_that_have_not_started(self):
        rig = self.rig
        finished, ack = rig.command('close_one', 'BBB', side='long')        # BBB back to the flat group
        self.assertEqual((finished, ack['status']), (1, 'ok'), ack)
        normal = rig.cycle()
        self.assert_counts(normal, symbols=5, ok=4, errors=0, skipped=1)
        self.shared['records'] = {b: rig.record(b) for b in ('AAA', 'CCC')}
        self.shared['orders'] = rig.count('order_event')
        self.shared['trades'] = rig.count('trade')
        fault = rig.sim.inject_http('/klines', status=429, times=1, symbol='AAAUSDT', retry_after=300)
        before = rig.requests()
        summary = rig.cycle()
        self.assertEqual(fault['hits'], 1)
        now = rig.clock.now()
        self.assertTrue(rig.pool.rate.limited(now))
        self.assertEqual(rig.pool.rate.until_ms, now + 300_000)             # max(60 s, Retry-After 300 s)
        self.assertEqual(rig.state('rate_limited_until_ms'), str(now + 300_000))
        hits = rig.gate_events(reason='rate_limit_hit')
        self.assertEqual([(h['symbol'], h['cycle_id']) for h in hits], [('AAA/USDT', summary['cycle_id'])])
        self.assertIn('cooldown_s=300', hits[0]['detail'])
        rows = rig.srows(summary)
        self.assertEqual((rows['AAA/USDT']['action'], rows['AAA/USDT']['error']), ('error', 'fetch_failed'))
        # the flat group starts after the held group has finished: none of it started before the 429
        for symbol in ('BBB/USDT', 'DDD/USDT'):
            self.assertEqual((rows[symbol]['action'], rows[symbol]['error'], rows[symbol]['group_no']),
                             ('skipped', 'rate_limited', 2), rows[symbol])
        seen = {symbol for symbol, _tf in rig.klines_seen(before)}
        self.assertFalse(seen & {'BBBUSDT', 'DDDUSDT'}, seen)
        self.assertIn(rows['CCC/USDT']['action'], ('none', 'skipped'))      # ran beside AAA: either is correct
        self.shared['until'] = rig.pool.rate.until_ms

    def test_05_d5_during_the_cooldown_nothing_is_managed_and_nothing_is_wiped(self):
        rig = self.rig
        before = rig.requests()
        rig.path('DDD', 'cross_up')                 # a crossing during the cooldown must not open either
        summary = rig.cycle()
        self.assertTrue(rig.pool.rate.limited(rig.clock.now()))
        self.assert_counts(summary, symbols=5, ok=0, errors=0, skipped=5, opens=0, closes=0, note=None)
        rows = rig.srows(summary)
        self.assertEqual({s: r['error'] for s, r in rows.items()},
                         {'AAA/USDT': 'rate_limited', 'BBB/USDT': 'rate_limited', 'CCC/USDT': 'rate_limited',
                          'DDD/USDT': 'rate_limited', 'XXX/USDT': 'no_market'})
        self.assertEqual(rig.requests(), before)    # not one request during the cooldown cycle
        # D5's reason: a held symbol must not be "reconciled" (wiped) while the account cannot be read
        self.assertEqual({b: rig.record(b) for b in ('AAA', 'CCC')}, self.shared['records'])
        self.assertEqual(rig.book_positions(), [('AAA/USDT:USDT', 'long'), ('CCC/USDT:USDT', 'long')])
        self.assertEqual((rig.count('order_event'), rig.count('trade')), (self.shared['orders'], self.shared['trades']))
        self.assertEqual(len(rig.rows('SELECT * FROM position')), 2)
        self.assertEqual(len(rig.gate_events(reason='rate_limit_hit')), 1)
        rig.path('DDD', 'down')

    def test_06_d5_cooldown_ends_by_the_clock_and_cycles_resume(self):
        rig = self.rig
        self.assertEqual(rig.pool.rate.until_ms, self.shared['until'])
        rig.skip_cooldown()                         # next cycle: 1 ms after the end
        summary = rig.cycle()
        self.assertEqual(rig.clock.now(), self.shared['until'] + 1)
        self.assertFalse(rig.pool.rate.limited(rig.clock.now()))
        self.assert_counts(summary, symbols=5, ok=4, errors=0, skipped=1, opens=0, closes=0)
        rows = rig.srows(summary)
        self.assertEqual({s: (r['action'], r['error']) for s, r in rows.items() if s != 'XXX/USDT'},
                         {S(b): ('none', None) for b in ('AAA', 'BBB', 'CCC', 'DDD')})
        self.assertEqual({b: rig.record(b)['side'] for b in ('AAA', 'CCC')}, {'AAA': 'long', 'CCC': 'long'})

    def test_07_d5_open_is_denied_rate_limited_when_the_limit_hits_mid_symbol(self):
        """DDD's own long-timeframe klines are refused with Binance body code -1003 (ccxt.RateLimitExceeded,
        the second error class of D5) after its short klines were read. The original code goes on without a
        trend and asks to open; permit check 4 must refuse: rate_limited."""
        rig = self.rig
        rig.path('DDD', 'cross_up')
        hook = rig.sim.on_request(
            lambda: rig.sim.inject_http('/klines', status=400, times=1, symbol='DDDUSDT', code=-1003,
                                        msg='Too many requests'),
            symbol='DDDUSDT', interval=TF_L)
        summary = rig.cycle()
        self.assertEqual(hook['hits'], 1)
        self.assertTrue(rig.pool.rate.limited(rig.clock.now()))
        row, _event = self.assert_denied(summary, 'DDD', 'rate_limited')
        self.assertEqual((row['signal'], row['long_trend']), ('LONG', None))
        self.assertIsNone(rig.record('DDD'))
        hits = rig.gate_events(reason='rate_limit_hit')
        self.assertEqual([(h['symbol'], h['cycle_id']) for h in hits][1:], [('DDD/USDT', summary['cycle_id'])])
        self.assertIn('RateLimitExceeded', hits[1]['detail'])
        self.assertIn('cooldown_s=60', hits[1]['detail'])           # no Retry-After header: RATE_LIMIT_COOLDOWN_S
        self.assertEqual(rig.pool.rate.until_ms, rig.clock.now() + 60_000)
        self.assertEqual({b: rig.record(b)['side'] for b in ('AAA', 'CCC')}, {'AAA': 'long', 'CCC': 'long'})
        self.shared['until'] = rig.pool.rate.until_ms

    def test_08_d5_after_the_cooldown_the_next_crossing_opens(self):
        rig = self.rig
        rig.path('DDD', 'down')
        rig.skip_cooldown()
        first = rig.cycle()
        self.assertFalse(rig.pool.rate.limited(rig.clock.now()))
        self.assert_counts(first, symbols=5, ok=4, errors=0, skipped=1)
        rig.path('DDD', 'cross_up')
        summary = rig.cycle()
        self.assert_opened(summary, 'DDD')
        self.assertEqual(rig.gate_events(summary), [])

    def test_99_no_write(self):
        self.assert_no_write()
        self.assertEqual(self.rig.state('ledger_errors') or '0', '0')


# ====================================================================================================== PCH
class PCH_Model2(Base):
    """TV-31 (model 2: no automatic open, list symbols only produce the signal), TV-32 (model 2: an injected
    external position is taken over in the next cycle and stop management starts), TV-33 (switch_model
    m1 <-> m2 takes effect in the next cycle; model_state.json is not rewritten in dry mode)."""

    @classmethod
    def setUpClass(cls):
        cls.mark_errors()
        cls.rig = Rig('pch_model2', ['AAA', 'BBB', 'CCC', 'EXT'], listed=['AAA', 'BBB', 'CCC'], model='m2')
        cls.rig.path('EXT', 'up')                   # the external LONG agrees with the DMR sign (no correction signal)

    @classmethod
    def tearDownClass(cls):
        cls.finish()

    def stop_checks(self, base):
        text = H.read_text(STATE['own_log'])
        return sum(1 for line in text.splitlines()
                   if 'ShortTermStrategy[%s]' % S(base) in line and '【移动止损检查】开始' in line)

    def test_01_tv31_model2_signal_only_no_open(self):
        rig = self.rig
        self.assertEqual(json.loads(STATE['model_before'][0])['running_model'], 'NEW')
        self.assertEqual(D.engine_model(), 'm2')
        self.assertEqual({k: v for k, v in rig.startup_items.items() if not v['ok']}, {})
        self.warm_up(symbols=3, ok=3)
        rig.set(gate='running')                     # everything else would allow the open
        rig.path('AAA', 'cross_up')
        summary = rig.cycle()
        self.assert_counts(summary, symbols=3, ok=3, errors=0, opens=0, closes=0, model='m2')
        row = rig.srows(summary)['AAA/USDT']
        self.assertLess(row['prev_dmr'], 0)
        self.assertGreater(row['dmr'], 0)
        self.assertEqual((row['cross_signal'], row['signal'], row['source'], row['long_trend']),
                         ('LONG', 'LONG', 'cross', 'BULLISH'))
        self.assertEqual((row['action'], row['permit'], row['permit_reason'], row['error']),
                         ('none', None, None, None))
        self.assertIsNone(rig.record('AAA'))
        self.assertEqual(rig.held(), set())
        self.assertEqual(rig.count('order_event'), 0)
        self.assertEqual(rig.count('position'), 0)
        self.assertEqual(rig.pool.dry_book.snapshot()['positions'], [])
        # it is the model that kept it flat, not a denial: the permit was not even asked, the self-check is ok
        self.assertEqual(rig.gate_events(summary), [])
        self.assertEqual({k: v['ok'] for k, v in json.loads(rig.state('selfcheck')).items() if not v['ok']}, {})
        self.assertEqual(rig.rows('SELECT model FROM cycle WHERE cycle_id = ?', (summary['cycle_id'],)),
                         [{'model': 'm2'}])
        self.assertEqual(model_file_now(), STATE['model_before'])

    def test_02_tv32_injected_external_position_is_taken_over(self):
        rig = self.rig
        self.assertFalse(any(m['base'] == 'EXT' for m in rig.members))      # not on the list (DV-16 scope)
        finished, ack = rig.command('dry_inject_position', 'EXT', side='long', amount=0.5)
        self.assertEqual((finished, ack['status'], ack['kind'], ack['mode']),
                         (1, 'ok', 'dry_inject_position', 'dry'), ack)
        self.assertEqual(rig.book_positions(), [('EXT/USDT:USDT', 'long')])
        self.assertIsNone(rig.record('EXT'))        # the command itself creates no engine record
        checks_before = self.stop_checks('EXT')
        summary = rig.cycle()
        self.assert_counts(summary, symbols=4, errors=0, opens=0, closes=0)
        row = rig.srows(summary)['EXT/USDT']
        self.assertEqual((row['action'], row['error'], row['group_no'], row['in_list'], row['permit']),
                         ('claim', None, 1, 0, None))
        record = rig.record('EXT')
        self.assertIsNotNone(record)
        self.assertEqual((record['side'], record['source'], record['amount']), ('long', 'CLAIMED', 0.5))
        self.assertEqual((record['timeframe_short'], record['timeframe_long']), (TF_S, TF_L))
        trailing = rig.trailing('EXT')
        self.assertTrue(trailing['has_position'])
        self.assertEqual(trailing['side'], 'long')
        position = rig.rows("SELECT * FROM position WHERE symbol = 'EXT/USDT'")
        self.assertEqual([(p['side'], p['origin'], p['amount'], p['in_list']) for p in position],
                         [('long', 'claimed', 0.5, 0)])
        self.assertEqual(rig.orders(summary), [])   # taken over, not opened: no order of any kind
        snapshot = rig.rows('SELECT * FROM account_snapshot WHERE cycle_id = ?', (summary['cycle_id'],))[0]
        self.assertEqual([(u['symbol'], u['side']) for u in json.loads(snapshot['untracked_positions'])],
                         [('EXT/USDT', 'long')])    # untracked at the start of the cycle that claimed it
        self.assertEqual(self.stop_checks('EXT'), checks_before)
        # the next cycle: the original trailing-stop check runs for the taken-over position
        managed = rig.cycle()
        row = rig.srows(managed)['EXT/USDT']
        self.assertEqual((row['action'], row['error'], row['group_no']), ('none', None, 1))
        self.assertEqual(self.stop_checks('EXT'), checks_before + 1)
        snapshot = rig.rows('SELECT * FROM account_snapshot WHERE cycle_id = ?', (managed['cycle_id'],))[0]
        self.assertEqual(json.loads(snapshot['untracked_positions']), [])
        # and once candles after the entry exist, the original code places the stop order (dry book)
        rig.age_entry('EXT')
        stopped = rig.cycle()
        placed = [o for o in rig.orders(stopped) if o['category'] == 'stop_place']
        self.assertEqual([(o['symbol'], o['side'], o['position_side'], o['reason'], o['result'], o['error'])
                          for o in placed], [('EXT/USDT', 'sell', 'LONG', 'stop', 'dry', None)])
        position = rig.rows("SELECT * FROM position WHERE symbol = 'EXT/USDT'")[0]
        self.assertAlmostEqual(position['stop_price'], rig.trailing('EXT')['current_stop_loss'], places=6)
        self.assertEqual(rig.pool.dry_book.snapshot()['open_stops'], 1)
        self.assertEqual(model_file_now(), STATE['model_before'])

    def test_03_tv33_switch_to_m1_takes_effect_in_the_next_cycle(self):
        rig = self.rig
        finished, ack = rig.command('switch_model', model='m1')
        self.assertEqual((finished, ack['status'], ack['reason']), (1, 'ok', None), ack)
        self.assertEqual((D.engine_model(), rig.state('model')), ('m1', 'm1'))
        self.assertEqual(model_file_now(), STATE['model_before'])   # dry mode: memory only (persist=False)
        # D4: until the settings say m1 too, the self-check item model_agreement fails -> no new opens
        rig.path('CCC', 'cross_up')
        summary = rig.cycle()
        row, event = self.assert_denied(summary, 'CCC', 'self_check_failed')
        self.assertEqual(row['signal'], 'LONG')
        self.assertIn('model_agreement', event['detail'])
        self.assertIsNone(rig.record('CCC'))
        self.assertEqual(rig.rows('SELECT model FROM cycle WHERE cycle_id = ?', (summary['cycle_id'],)),
                         [{'model': 'm1'}])
        # the kernel writes the new model into the settings; the next crossing opens under model 1
        rig.set(model='m1')
        rig.path('BBB', 'cross_up')
        opened = rig.cycle()
        self.assert_counts(opened, model='m1', errors=0, opens=1)
        self.assert_opened(opened, 'BBB')
        self.assertEqual(rig.record('EXT')['side'], 'long')         # the taken-over position is still managed
        self.assertEqual(model_file_now(), STATE['model_before'])

    def test_04_tv33_switch_back_to_m2_takes_effect_in_the_next_cycle(self):
        rig = self.rig
        finished, ack = rig.command('switch_model', model='m2')
        self.assertEqual((finished, ack['status'], ack['reason']), (1, 'ok', None), ack)
        self.assertEqual((D.engine_model(), rig.state('model')), ('m2', 'm2'))
        rig.set(model='m2')
        rig.path('AAA', 'down')
        rig.path('CCC', 'down')
        first = rig.cycle()
        self.assert_counts(first, model='m2', errors=0, opens=0)
        rig.path('AAA', 'cross_up')
        orders_before = rig.count('order_event')
        summary = rig.cycle()
        self.assert_counts(summary, model='m2', errors=0, opens=0)
        row = rig.srows(summary)['AAA/USDT']
        self.assertEqual((row['signal'], row['action'], row['permit']), ('LONG', 'none', None))
        self.assertIsNone(rig.record('AAA'))
        self.assertEqual(rig.count('order_event'), orders_before)
        self.assertEqual(rig.held(), {'BBB/USDT', 'EXT/USDT'})
        self.assertEqual(model_file_now(), STATE['model_before'])
        self.assertEqual(json.loads(H.read_text(STATE['model_file']))['running_model'], 'NEW')
        self.assertEqual(sorted((c['kind'], c['status']) for c in rig.rows('SELECT * FROM command_log')),
                         [('dry_inject_position', 'ok'), ('switch_model', 'ok'), ('switch_model', 'ok')])

    def test_99_no_write_and_no_engine_error(self):
        self.assert_no_write()
        self.assertEqual(self.rig.state('ledger_errors') or '0', '0')
        self.assertEqual(self.engine_errors(), [])


# ====================================================================================================== PCI
class PCI_RestartArming(Base):
    """D15: after a restart the arbiter answers gate_closed until it has read one FRESH settings file with
    gate == 'stopped', whatever the file says in the meantime."""

    @classmethod
    def setUpClass(cls):
        cls.mark_errors()
        cls.first = Rig('pci_restart', ['AAA', 'BBB', 'CCC'])
        cls.rig = None

    @classmethod
    def tearDownClass(cls):
        if cls.first is not None:
            cls.first.stop()
        cls.first = None
        if cls.rig is None:
            archive_dry_state(os.path.join(EV, 'pci_restart', 'dry_state_after'))
        cls.finish()

    def test_01_first_run_opens_a_position(self):
        rig = self.first
        self.assertEqual(rig.state('gate_armed'), '1')              # the start-up settings said 'stopped'
        self.warm_up(rig, symbols=3, ok=3)
        rig.set(gate='running')
        rig.path('AAA', 'cross_up')
        summary = rig.cycle()
        self.assert_opened(summary, 'AAA', rig=rig)

    def test_02_restart_with_gate_running_does_not_open(self):
        first = self.first
        first.stop()
        first.clock.advance(5_000)
        rig = type(self).rig = Rig('pci_restart', first.bases, restart_of=first)
        self.assertNotEqual(rig.boot_id, first.boot_id)
        self.assertEqual(H.read_json(rig.reader.paths['pointer'])['boot_id'], rig.boot_id)
        self.assertEqual(H.read_json(rig.reader.paths['settings'])['gate'], 'running')
        self.assertEqual(rig.state('gate_armed'), '0')
        self.assertEqual({k: v for k, v in rig.startup_items.items() if not v['ok']}, {})
        rig.path('BBB', 'cross_up')
        summary = rig.cycle()
        row, event = self.assert_denied(summary, 'BBB', 'gate_closed')
        self.assertEqual(row['signal'], 'LONG')
        self.assertEqual(event['detail'], 'not_armed')
        self.assertIsNone(rig.record('BBB'))
        self.assertEqual(rig.state('gate_armed'), '0')
        # the position opened before the restart is managed all the same
        rows = rig.srows(summary)
        self.assertEqual((rows['AAA/USDT']['action'], rows['AAA/USDT']['group_no'], rows['AAA/USDT']['error']),
                         ('none', 1, None))
        self.assertEqual(rig.record('AAA')['side'], 'long')

    def test_03_a_stale_stopped_does_not_arm(self):
        rig = self.rig
        rig.set(gate='stopped')
        rig.write_settings()                        # 'stopped', written now ...
        rig.set(gate='running')                     # (what the next fresh write would say)
        rig.path('CCC', 'cross_up')
        summary = rig.cycle(settings=False)         # ... and 61 s old when the engine first reads it
        self.assertEqual(H.read_json(rig.reader.paths['settings'])['gate'], 'stopped')
        self.assertEqual(rig.state('gate_armed'), '0')
        self.assert_denied(summary, 'CCC', 'settings_stale')
        self.assertIsNone(rig.record('CCC'))

    def test_04_fresh_stopped_arms_then_running_opens(self):
        rig = self.rig
        rig.set(gate='stopped')
        rig.path('BBB', 'down')
        rig.path('CCC', 'down')
        armed = rig.cycle()
        self.assert_counts(armed, opens=0, errors=0)
        self.assertEqual(rig.state('gate_armed'), '1')
        rig.set(gate='running')
        rig.path('BBB', 'cross_up')
        summary = rig.cycle()
        self.assert_opened(summary, 'BBB')
        self.assertEqual(rig.gate_events(summary), [])

    def test_99_no_write_and_no_engine_error(self):
        self.assert_no_write(self.rig)
        self.assertEqual(self.rig.state('ledger_errors') or '0', '0')
        self.assertEqual(self.engine_errors(), [])


# ====================================================================================================== PCJ
class PCJ_MarketsRefreshAtDayRoll(Base):
    """D23 (contract section 17): in the first cycle of a new UTC day the pool reloads the markets on its first
    client and shares them with the others, before the scope is computed. On failure the old markets stay."""

    @classmethod
    def setUpClass(cls):
        cls.mark_errors()
        # NEW: on the list from the start, but the exchange does not list it yet. OLD: an ordinary market.
        cls.rig = Rig('pcj_markets', ['AAA', 'OLD', 'NEW'], unlisted=('NEW',))
        cls.observed = {}

    @classmethod
    def tearDownClass(cls):
        cls.finish()

    def test_01_day_one_no_reload_and_the_unknown_market_is_skipped(self):
        rig = self.rig
        self.assertEqual((rig.pool.has_market('NEW/USDT'), rig.pool.has_market('OLD/USDT')), (False, True))
        warm = self.warm_up(symbols=3, ok=2, skipped=1)
        rig.set(gate='running')
        second = rig.cycle()
        for summary in (warm, second):
            rows = rig.srows(summary)
            self.assertEqual({s: (r['action'], r['error']) for s, r in rows.items()},
                             {'AAA/USDT': ('none', None), 'OLD/USDT': ('none', None),
                              'NEW/USDT': ('skipped', 'no_market')})
        self.assertEqual(rig.market_reloads(), 0)
        self.assertEqual([p for p in rig.paths_seen() if p.endswith('/exchangeInfo')], [])
        self.assertEqual(rig.gate_events(reason='day_roll'), [])

    def test_02_d23_day_roll_reloads_the_markets_before_the_scope_is_computed(self):
        rig = self.rig
        rig.sim.listing['NEW'] = 'TRADING'          # listed by the exchange in the meantime
        rig.sim.listing['OLD'] = 'SETTLING'         # ... and this one has stopped trading
        rig.clock.advance(DAY_MS - 61_000)          # the next cycle is the first of the next UTC day
        before = rig.requests()
        summary = rig.cycle()
        self.assertEqual(len(rig.gate_events(reason='day_roll')), 1)
        paths = rig.paths_seen(before)
        self.assertEqual(rig.market_reloads(before), 1, paths[:6])
        reload_at = [i for i, path in enumerate(paths) if path.endswith('/fapi/v1/exchangeInfo')][0]
        self.assertEqual([path for path in paths[:reload_at] if not path.endswith('/exchangeInfo')], [])
        # the new snapshot decides THIS cycle's scope, and every worker's client has it (NEW's klines were read)
        self.assertEqual((rig.pool.has_market('NEW/USDT'), rig.pool.has_market('OLD/USDT'),
                          rig.pool.has_market('AAA/USDT')), (True, False, True))
        rows = rig.srows(summary)
        self.assertEqual({s: (r['action'], r['error']) for s, r in rows.items()},
                         {'AAA/USDT': ('none', None), 'NEW/USDT': ('none', None),
                          'OLD/USDT': ('skipped', 'no_market')})
        self.assertIsNone(rows['NEW/USDT']['prev_dmr'])
        self.assertLess(rows['NEW/USDT']['dmr'], 0)
        self.assert_counts(summary, symbols=3, ok=2, skipped=1, errors=0, opens=0, note=None)
        seen = rig.klines_seen(before)
        self.assertIn(('NEWUSDT', TF_S), seen)
        self.assertNotIn('OLDUSDT', {symbol for symbol, _tf in seen})
        self.assertEqual({bool(c.markets.get('NEW/USDT:USDT', {}).get('active')) for c in rig.sim.clients}, {True},
                         'a pool client did not get the reloaded markets')
        self.assertEqual({c.markets['OLD/USDT:USDT']['active'] for c in rig.sim.clients}, {False})

    def test_03_d23_the_new_market_trades_and_later_cycles_do_not_reload(self):
        rig = self.rig
        before = rig.requests()
        rig.path('NEW', 'cross_up')
        summary = rig.cycle()
        self.assert_opened(summary, 'NEW')
        self.assertEqual(rig.record('NEW')['side'], 'long')
        book = {p['symbol']: p['contracts'] for p in rig.pool.dry_book.snapshot()['positions']}
        self.assertEqual(sorted(book), ['NEW/USDT:USDT'])
        self.assertAlmostEqual(book['NEW/USDT:USDT'], 0.098, places=9)     # step size 0.001 from the reloaded market
        managed = rig.cycle()
        self.assert_counts(managed, symbols=3, ok=2, skipped=1, errors=0)
        self.assertEqual(rig.market_reloads(before), 0)
        self.assertEqual(len(rig.gate_events(reason='day_roll')), 1)

    def test_04_d23_failed_reload_keeps_the_old_markets_and_the_cycle_runs(self):
        rig = self.rig
        rig.sim.listing['NEW'] = 'SETTLING'         # what a successful reload would bring: NEW unusable, OLD back
        rig.sim.listing['OLD'] = 'TRADING'
        fault = rig.sim.inject_http('/fapi/v1/exchangeInfo', status=500, times=None)
        warned = len(rig.log_lines('刷新市场信息失败'))
        rig.clock.advance(DAY_MS - 61_000)
        before = rig.requests()
        try:
            summary = rig.cycle()
        finally:
            rig.sim.clear_faults()
        self.assertGreaterEqual(fault['hits'], 1)
        self.assertEqual(rig.market_reloads(before), fault['hits'])
        self.assertEqual(len(rig.gate_events(reason='day_roll')), 2)
        self.assertEqual(len(rig.log_lines('刷新市场信息失败')), warned + 1)          # the warning of D23
        self.assertFalse(rig.pool.rate.limited(rig.clock.now()))
        # the old snapshot stays: NEW is still a market (its position is managed), OLD still is not
        self.assertEqual((rig.pool.has_market('NEW/USDT'), rig.pool.has_market('OLD/USDT')), (True, False))
        rows = rig.srows(summary)
        self.assertEqual({s: (r['action'], r['error'], r['group_no']) for s, r in rows.items()},
                         {'AAA/USDT': ('none', None, 2), 'NEW/USDT': ('none', None, 1),
                          'OLD/USDT': ('skipped', 'no_market', 2)})
        self.assert_counts(summary, symbols=3, ok=2, skipped=1, errors=0, opens=0, closes=0, note=None)
        self.assertEqual(rig.record('NEW')['side'], 'long')
        self.assertEqual({bool(c.markets.get('NEW/USDT:USDT', {}).get('active')) for c in rig.sim.clients}, {True})
        # 第二阶段 WP-08（约定 E2-7、§10 R-11）：换日刷新失败后，紧接着的下一轮就重试刷新（故障已清掉）并成功
        again = rig.requests()
        later = rig.cycle()
        self.assert_counts(later, symbols=3, ok=3, skipped=0, errors=0)
        # 这一轮恰好重新加载一次市场信息，换成上面设的上架状态：OLD 恢复交易、NEW 不再是可用合约（仍持仓、照常管理）
        self.assertEqual(rig.market_reloads(again), 1)
        self.assertEqual((rig.pool.has_market('OLD/USDT'), rig.pool.has_market('NEW/USDT')), (True, False))
        type(self).observed = {'reloads_in_the_cycle_after_a_failed_day_roll_reload': rig.market_reloads(again),
                               'has_market_NEW_after_the_retried_reload': rig.pool.has_market('NEW/USDT'),
                               'has_market_OLD_after_the_retried_reload': rig.pool.has_market('OLD/USDT')}
        _write_json(os.path.join(rig.dir, 'observations.json'), self.observed)

    def test_05_d23_held_symbol_whose_market_stops_trading_is_still_managed_not_wiped(self):
        """The next day roll succeeds and brings the listing of step 04: NEW (held long) is no longer trading.
        Contract D24 (section 18): a HELD symbol is never skipped for a missing/inactive market — it stays with the
        original flow and a gate event held_no_market is written. What must hold in any case: the position record is
        not wiped and no order is sent blind. The rest is written down for the report."""
        rig = self.rig
        self.assertEqual((rig.sim.listing['NEW'], rig.sim.listing['OLD']), ('SETTLING', 'TRADING'))
        self.assertEqual(rig.record('NEW')['side'], 'long')
        orders_before, trades_before = rig.count('order_event'), rig.count('trade')
        rig.clock.advance(DAY_MS - 61_000)
        before = rig.requests()
        summary = rig.cycle()
        self.assertEqual(rig.market_reloads(before), 1)
        self.assertEqual(len(rig.gate_events(reason='day_roll')), 3)
        self.assertEqual((rig.pool.has_market('NEW/USDT'), rig.pool.has_market('OLD/USDT')), (False, True))
        rows = rig.srows(summary)
        self.assertEqual({s: (r['action'], r['error'], r['group_no']) for s, r in rows.items()},
                         {'AAA/USDT': ('none', None, 2), 'OLD/USDT': ('none', None, 2),
                          'NEW/USDT': ('none', None, 1)})
        self.assert_counts(summary, symbols=3, ok=3, skipped=0, errors=0, opens=0, closes=0, note=None)
        self.assertIn('held_no_market', [e['reason'] for e in rig.gate_events(summary)])
        self.assertEqual(rig.record('NEW')['side'], 'long')         # not wiped
        self.assertTrue(rig.trailing('NEW')['has_position'])
        self.assertEqual(rig.book_positions(), [('NEW/USDT:USDT', 'long')])
        self.assertEqual((rig.count('order_event'), rig.count('trade')), (orders_before, trades_before))
        self.assertIn('NEWUSDT', {symbol for symbol, _tf in rig.klines_seen(before)})      # still managed
        snapshot = rig.rows('SELECT * FROM account_snapshot WHERE cycle_id = ?', (summary['cycle_id'],))[0]
        self.observed.update({
            'held_symbol_with_inactive_market': {
                'row': rows['NEW/USDT']['action'] + '/' + str(rows['NEW/USDT']['error']),
                'still_counts_as_held': 'NEW/USDT' in rig.held(), 'slots_used': rig.state('slots_used'),
                'ledger_position_rows': len(rig.rows("SELECT * FROM position WHERE symbol = 'NEW/USDT'")),
                'gate_events_of_the_cycle': [e['reason'] for e in rig.gate_events(summary)],
                'snapshot_anomalies': snapshot['anomalies'], 'snapshot_untracked': snapshot['untracked_positions']}})
        _write_json(os.path.join(rig.dir, 'observations.json'), self.observed)

    def test_99_no_write_and_no_engine_error(self):
        self.assert_no_write()
        self.assertEqual(self.rig.state('ledger_errors') or '0', '0')
        self.assertEqual(self.engine_errors(), [])


# ====================================================================================================== PCK
class PCK_TwentySignalsThreeSlots(Base):
    """TV-17 through one real cycle: 20 flat list symbols all give a LONG crossing in the same cycle (worker
    threads ask concurrently) with max_symbols=3 -> exactly 3 positions, the three selected earliest."""

    BASES = ['T%02d' % i for i in range(20)]

    @classmethod
    def setUpClass(cls):
        cls.mark_errors()
        # first-selected order is the REVERSE of the name order, so name order cannot explain the outcome
        first = {base: 1000 * (20 - i) for i, base in enumerate(cls.BASES)}
        cls.rig = Rig('pck_twenty', cls.BASES, settings={'max_symbols': 3}, first=first)

    @classmethod
    def tearDownClass(cls):
        cls.finish()

    def test_01_tv17_twenty_signals_three_slots_exactly_three_opens(self):
        rig = self.rig
        self.warm_up(symbols=20, ok=20)
        rig.set(gate='running')
        for base in self.BASES:
            rig.path(base, 'cross_up')
        summary = rig.cycle()
        self.assert_counts(summary, symbols=20, ok=20, errors=0, opens=3, closes=0, note=None)
        rows = rig.srows(summary)
        self.assertEqual({r['signal'] for r in rows.values()}, {'LONG'})
        granted = sorted(s for s, r in rows.items() if r['permit'] == 'granted')
        winners = sorted(S(b) for b in self.BASES[-3:])             # T19, T18, T17: the earliest first-selected
        self.assertEqual(granted, winners)
        self.assertEqual({(r['action'], r['permit'], r['permit_reason']) for s, r in rows.items() if s not in winners},
                         {('none', 'denied', 'no_slot')})
        self.assertEqual(rig.held(), set(winners))
        self.assertEqual(sorted(p[0] for p in rig.book_positions()), [w + ':USDT' for w in winners])
        opens = [o for o in rig.orders(summary) if o['category'] == 'open']
        self.assertEqual(sorted(o['symbol'] for o in opens), winners)
        events = rig.gate_events(summary)
        self.assertEqual({e['reason'] for e in events}, {'no_slot'})
        self.assertEqual(sorted(e['symbol'] for e in events), sorted(S(b) for b in self.BASES[:-3]))
        self.assertEqual((rig.state('opens_today'), rig.state('denials_today')), ('3', '17'))
        self.assertEqual(len(rig.rows('SELECT * FROM position')), 3)

    def test_02_tv17_next_cycle_still_three(self):
        rig = self.rig
        summary = rig.cycle()                       # the 17 crossings are over (previous value now above zero)
        self.assert_counts(summary, symbols=20, ok=20, errors=0, opens=0, closes=0)
        self.assertEqual(len(rig.held()), 3)
        self.assertEqual((rig.state('slots_used'), rig.state('slots_max')), ('3', '3'))

    def test_99_no_write_and_no_engine_error(self):
        self.assert_no_write()
        self.assertEqual(self.rig.state('ledger_errors') or '0', '0')
        self.assertEqual(self.engine_errors(), [])


class PCZ_ModelStateFile(Base):
    """After every scenario above (start-ups with m1 and m2, two switch_model commands): the sandbox's
    bit/data/config/model_state.json has the content and the mtime it had before the first engine was built."""

    def test_model_state_file_untouched(self):
        self.assertEqual(model_file_now(), STATE['model_before'])
        self.assertEqual(json.loads(STATE['model_before'][0])['running_model'], 'NEW')
        self.assertFalse(os.path.exists(multi_cfg.BRIDGE_DIR), 'the default bridge directory was created')


if __name__ == '__main__':
    H.main(__file__)

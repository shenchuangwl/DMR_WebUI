# -*- coding: utf-8 -*-
"""P2 tests, group F (bridge, commands) and group G (dry run): TV-22, TV-25 ... TV-30, decisions D10, D11,
D15, D18, D19. Dry mode only; the live-mode code paths are in test_p2_live_paths.py (which imports the
fixtures of this file).

Run only through tests/offline/run_multi.py (tree isolated_p2: staged engine, no network, production paths
denied). Never start it from the repository.

What is real: every module of bit/multi, the staged bit/bit_multi_main.py (resolve_mode, SelfCheck, main()),
the original strategy reached through the ORIGINAL entry, real ccxt above the transport, the stub
(bit/multi/tools/control_stub.py, in-process and as a child process). What is faked: only the HTTP transport
(sim_multi.MultiSim; one subclass here adds "hold one symbol's klines request" for the D18 test).

Classes (run in name order; inside a class the tests are steps of one scenario):
  P2B1AtomicBridgeFiles   TV-22  temp file + rename, concurrent readers never see a partial file
  P2B2StubProcess         stub as a child process: serve --once / set / command; never imports bit.config
  P2B3Commands            TV-25, TV-26, D10, D11, D18, command-file handling, TV-28 (one dry engine)
  P2B4RestartGate         TV-27 + D15 (stub boot-id watch, engine denies until armed)
  P2B5ModeResolution      TV-30 (staged main(): exit 2 for every missing condition; exit 3 when the legacy
                          locks cannot be observed; dry otherwise)
  P2B6ClaimedPartialClose D11 + section 17 C2 (decimal remaining amount on a claimed 0.3 position, model 2) and
                          section 17 "one bad command file never stops the later ones" (then a valid close_all)
  P2B9DryIsolation        TV-29 (what the whole file changed in the staged tree)
"""
import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone

import p1_harness as H

H.assert_sandbox()

# ---------------------------------------------------------------- audit recorder (installed before bit.*)
_E = H.E + os.sep
FILE_EVENTS = []        # ('open-w' | 'rename', path[, destination]) while _RECORDING['on']
NETWORK = []            # every connection attempt of this process
_RECORDING = {'on': False}


def _audit(event, args):
    try:
        if event in ('socket.connect', 'socket.sendto', 'socket.getaddrinfo', 'socket.gethostbyname'):
            if event == 'socket.connect' and tuple(args[1:2]) == (('127.0.0.1', 9),):
                return      # the harness's own "is the network blocked" probe (p1_harness.assert_sandbox)
            NETWORK.append((event, repr(args[1:])[:120]))
            return
        if not _RECORDING['on']:
            return
        if event == 'open':
            path, mode, flags = args
            writing = (isinstance(mode, str) and any(x in mode for x in 'wax+')) or (
                isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
            if writing and isinstance(path, (str, bytes)):
                FILE_EVENTS.append(('open-w', os.fsdecode(path)))
        elif event == 'os.rename':
            FILE_EVENTS.append(('rename', os.fsdecode(args[0]), os.fsdecode(args[1])))
    except Exception:       # a recorder must never disturb the code under test
        pass


sys.addaudithook(_audit)

import sim_multi  # noqa: E402

import bit.multi  # noqa: E402,F401  first, as the entry does: pins the root `common` package
from common import atomic_state  # noqa: E402
from common.atomic_state import single_instance  # noqa: E402
from bit import bit_multi_main as M  # noqa: E402  imported; main() is called only for refusals and dry --run-once
from bit.config import bit_multi_config as multi_cfg  # noqa: E402
from bit.config import feature_switches as fs  # noqa: E402
from bit.multi import dispatcher as D  # noqa: E402
from bit.multi.commands import CommandRunner  # noqa: E402
from bit.multi.control_reader import ControlReader, atomic_write_json  # noqa: E402
from bit.multi.daily_reset import DailyReset  # noqa: E402
from bit.multi.engine_ledger import EngineLedger, write_pointer  # noqa: E402
from bit.multi.exchange_pool import ExchangePool, WeightBudget  # noqa: E402
from bit.multi.open_arbiter import OpenArbiter  # noqa: E402
from bit.multi.tools import control_stub  # noqa: E402
from bit.utils.logger import setup_logger  # noqa: E402

LABEL = os.path.splitext(os.path.basename(sys.argv[0] if __name__ == '__main__' else __file__))[0]
TREE = os.path.join(H.E, 'isolated_p2')
EV = os.path.join(H.E, 'p2_tvb', LABEL)             # everything this label creates on purpose
TF_SHORT, TF_LONG = '30m', '2h'
SETTINGS_KEYS = ('written_ms', 'settings_version', 'gate', 'model', 'trade_notional_usdt', 'capital_usdt',
                 'timeframe_short', 'timeframe_long', 'max_symbols', 'leverage_cap', 'live_confirm',
                 'long_program', 'kernel_boot_id')
ACK_KEYS = ('op_id', 'kind', 'status', 'reason', 'per_position', 'warnings', 'finished_ms', 'mode')
ALLOWED_DRY_CHANGES = ('bit/data/dry/', 'data/runtime_state/instance_bit_multi.lock',
                       'data/runtime_state/risk_ledger_bit_multi_dry_')


def now_ms():
    return int(time.time() * 1000)


def write_json(path, obj):
    """Plain writer of the test (temp file + rename): control files the test writes itself."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tvb.tmp'
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(obj, handle)
    os.replace(tmp, path)


def tree_snapshot():
    snap = {}
    for dirpath, _dirs, files in os.walk(TREE):
        for name in files:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            snap[os.path.relpath(path, TREE)] = (st.st_size, st.st_mtime_ns)
    return snap


def tree_changes(before):
    after = tree_snapshot()
    return sorted(k for k in set(after) | set(before) if after.get(k) != before.get(k))


def file_state(path):
    """(content, mtime_ns) of a file, or None."""
    try:
        return H.read_text(path), os.stat(path).st_mtime_ns
    except FileNotFoundError:
        return None


def utc_date(ms):
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime('%Y-%m-%d')


def settings_doc(gate='stopped', version=1, written_ms=None, **fields):
    doc = {'written_ms': now_ms() if written_ms is None else written_ms, 'settings_version': version, 'gate': gate,
           'model': 'm1', 'trade_notional_usdt': 10, 'capital_usdt': None, 'timeframe_short': TF_SHORT,
           'timeframe_long': TF_LONG, 'max_symbols': 30, 'leverage_cap': 10, 'live_confirm': False,
           'long_program': False, 'kernel_boot_id': 'stub-tvb-%d' % os.getpid()}
    doc.update(fields)
    return doc


def watchlist_doc(bases, t0, written_ms=None, **fields):
    now = now_ms() if written_ms is None else written_ms
    doc = {'written_ms': now, 'valid': True, 'reason': None, 'business_date': utc_date(now),
           'valid_until_ms': (now // 86400000 + 1) * 86400000,
           'members': [{'symbol': base + 'USDT', 'first_selected_ms': t0 + i, 'direction': 'LONG', 'score': 1.0}
                       for i, base in enumerate(bases)]}
    doc.update(fields)
    return doc


def cross_to(last, direction='up'):
    """Scripted close series: a steady fall (rise) and then ONE candle 2 % up (down) that ends exactly at
    `last`. Same shape as the simulator's 'cross_up' / 'cross_down', anchored at the final close instead, so
    the strategy's amount (notional / price) is a round number."""
    def closes(limit):
        n = limit - 1 if limit > 1 else limit
        jump, step = (1.02, 0.999) if direction == 'up' else (0.98, 1.001)
        series = [(last / jump) * step ** (i - (n - 1)) for i in range(n)]
        if len(series) < limit:
            series.append(float(last))
        return series
    return closes


class HoldSim(sim_multi.MultiSim):
    """MultiSim + "hold the klines request of chosen symbols until released" (for the D18 test: a cycle that
    is really running, holding engine_lock, while commands arrive). The wait happens BEFORE the simulator's
    own lock is taken, so every other request is answered meanwhile."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.hold_symbols = set()
        self.reached = threading.Event()
        self.released = threading.Event()

    def handle(self, client, method, path, q, url, headers, body):
        if path.endswith('/klines') and q.get('symbol') in self.hold_symbols and not self.released.is_set():
            self.reached.set()
            self.released.wait(120)
        return super().handle(client, method, path, q, url, headers, body)


class SleepRecorder:
    """Stands in for time.sleep in a WeightBudget: records the wait instead of waiting."""

    def __init__(self):
        self.calls = []

    def __call__(self, seconds):
        self.calls.append(seconds)


def move_aside(path, into):
    """Move leftover state of an earlier label / class out of the way (kept as evidence, never deleted)."""
    if os.path.lexists(path):
        os.makedirs(into, exist_ok=True)
        shutil.move(path, os.path.join(into, '%s.%d' % (os.path.basename(path), now_ms())))


class Engine:
    """The engine objects, built in the order of bit_multi_main._run (which has no separate wiring function),
    without the scheduler loop and the two background threads. Cycles are started with Dispatcher.run_cycle,
    commands with CommandRunner.poll_once on the calling thread (or the runner's own loop, see TV-25)."""

    def __init__(self, name, bases, listed=None, mode='dry', sim=None, workers=3, spare_clients=4, settings=None,
                 budget=None, reset_state=True, refresh=None):
        self.name, self.bases = name, tuple(bases)
        self.listed = tuple(bases if listed is None else listed)
        self.requested_mode = mode
        self.root = os.path.join(EV, name)
        self.bridge = os.path.join(self.root, 'bridge')
        self.sim = sim or sim_multi.MultiSim(self.bases)
        self.workers, self.pool_size = workers, workers + spare_clients
        self.fields = {}
        if mode == 'live':      # what a real kernel would write after the owner's confirmation
            self.fields.update(live_confirm=True, kernel_boot_id='kernel-tvb-%d' % os.getpid())
        self.fields.update(settings or {})
        self.gate, self.version, self.t0 = 'stopped', 1, now_ms() - 3600_000
        self.budget, self.reset_state, self._refresh = budget, reset_state, refresh
        self.stack = contextlib.ExitStack()
        self.summaries = []
        self.started = False

    # ---- control files (contract section 4), written directly unless a refresh function was given
    def set(self, **fields):
        self.fields.update(fields)
        self.version += 1

    def refresh(self, gate=None):
        if self._refresh is not None:
            return self._refresh(gate)
        if gate is not None and gate != self.gate:
            self.gate = gate
            self.version += 1
        write_json(os.path.join(self.bridge, 'control', 'settings.json'),
                   settings_doc(self.gate, self.version, **self.fields))
        write_json(os.path.join(self.bridge, 'control', 'watchlist.json'), watchlist_doc(self.listed, self.t0))

    # ---- wiring
    def start(self):
        for path in (multi_cfg.DRY_DATA_ROOT, str(atomic_state.STATE_ROOT), str(fs.MODEL_STATE_FILE), self.root,
                     D.state_dir(None)):
            if not H.inside_sandbox(path):
                raise AssertionError('path outside the evidence root: %s' % path)
        if self._refresh is None or not os.path.isfile(os.path.join(self.bridge, 'control', 'settings.json')):
            self.refresh()
        os.chdir(multi_cfg.PROJECT_ROOT)                    # main() does this once (D19)
        self.stack.enter_context(single_instance(multi_cfg.LOCK_NAME))
        self.reader = ControlReader(self.bridge, None)
        settings = self.reader.read_settings()
        self.start_settings = settings
        self.mode, self.refusal = M.resolve_mode(self.requested_mode, settings)
        if self.refusal or self.mode != self.requested_mode:
            raise AssertionError('fixture: mode %r not resolved (%r)' % (self.requested_mode, self.refusal))
        dry = self.mode == 'dry'
        self.data_root = multi_cfg.DRY_DATA_ROOT if dry else None
        if self.reset_state:                                # start from an empty state directory and dry book
            leftover = os.path.join(self.root, 'state_before')
            move_aside(D.state_dir(self.data_root), leftover)
            if dry:
                move_aside(os.path.join(multi_cfg.DRY_DATA_ROOT, 'dry_book.json'), leftover)
        self.own_log, other_log = multi_cfg.multi_log_file('short', dry), multi_cfg.multi_log_file('long', dry)
        for path in (self.own_log, other_log):
            os.makedirs(os.path.dirname(path), exist_ok=True)
        setup_logger('bit.multi', self.own_log, rotate=True)
        setup_logger('BitMultiLog[long]', other_log, rotate=True)
        paths = self.paths = self.reader.paths
        for key in ('root', 'control', 'commands', 'commands_done', 'acks'):
            os.makedirs(paths[key], exist_ok=True)
        self.db_path = paths['db_live'] if self.mode == 'live' else paths['db_dry']
        self.ledger = EngineLedger(self.db_path, self.mode, None)
        self.boot_id = '%s%010d%06d' % (self.name[:8], os.getpid(), now_ms() % 1000000)
        self.ledger.start(self.boot_id, os.getpid(), 'short')
        write_pointer(paths['root'], self.mode, self.db_path, self.boot_id, os.getpid(), None)
        # dry: _run applies settings.model once, memory only (D4). live: _run applies nothing (the model is
        # what model_state.json says). FIXTURE for live: the staged file says model 2, the tests need model 1,
        # so the memory is set here with persist=False - the staged file is never written by a test.
        if settings.ok is True and settings.model in M._MODEL_ENUMS:
            fs.load_model_preset(M._MODEL_ENUMS[settings.model], persist=False)
        self.ledger.set_state('model', D.engine_model())
        self.pool = ExchangePool(self.mode, self.pool_size, self.ledger, M._balance_provider(self.reader), None,
                                 self.sim.client_factory)
        if self.budget is not None:
            self.pool.budget = self.budget                  # before start(): the clients are built with it
        self.pool.start()
        self.selfcheck = M.SelfCheck(self.mode, 'short', self.pool, self.ledger, self.reader, None)
        self.startup_items = self.selfcheck.run_startup()
        data_root = self.data_root
        self.arbiter = OpenArbiter(self.mode, self.reader, self.pool.rate, self.ledger,
                                   lambda: D.held_symbols(data_root, 'short'), None)
        self.daily_reset = DailyReset(self.ledger, None)
        self.dispatcher = D.Dispatcher('short', self.mode, self.pool, self.ledger, self.arbiter, self.reader,
                                       self.daily_reset, self.selfcheck, now_ms=None, workers=self.workers)
        self.stack.callback(self.dispatcher.shutdown)
        self.runner = CommandRunner(self.mode, self.dispatcher, self.pool, self.ledger, self.reader, None)
        self.arbiter.note_settings(settings)
        self.started = True
        return self

    def close(self, extra=None):
        evidence = {'name': self.name, 'summaries': self.summaries, 'sim': self.sim.summary()}
        evidence.update(extra or {})
        try:
            if self.started:
                evidence['ledger_counts'] = {t: self.rows('SELECT COUNT(*) AS n FROM %s' % t)[0]['n'] for t in (
                    'cycle', 'symbol_cycle', 'order_event', 'position', 'trade', 'gate_event', 'command_log',
                    'account_snapshot', 'stop_history', 'fill')}
                evidence['engine_state'] = {r['key']: r['value'] for r in self.rows('SELECT key, value FROM engine_state')}
                evidence['order_events'] = self.rows('SELECT * FROM order_event')
                evidence['gate_events'] = self.rows('SELECT cycle_id, reason, symbol, detail FROM gate_event')
                evidence['commands'] = self.rows('SELECT op_id, kind, status, received_ms, finished_ms FROM command_log')
                evidence['trades'] = self.rows('SELECT * FROM trade')
        except Exception as exc:
            evidence['evidence_error'] = '%s: %s' % (type(exc).__name__, exc)
        try:
            self.stack.close()
            if self.started:
                self.ledger.close()
        finally:
            write_json(os.path.join(self.root, 'summary_%s.json' % getattr(self, 'label', self.name)), evidence)

    # ---- driving
    def cycle(self, gate=None, timeframe=TF_SHORT, refresh=True):
        """One cycle the way the main loop triggers it: fresh control files, settings shown to the arbiter."""
        if refresh:
            self.refresh(gate)
        self.arbiter.note_settings(self.reader.read_settings())
        summary = self.dispatcher.run_cycle(timeframe)
        self.summaries.append(summary)
        return summary

    def command(self, kind, **kwargs):
        return control_stub.write_command(self.bridge, kind, **kwargs)

    def poll(self):
        return self.runner.poll_once()

    def ack_path(self, op_id):
        return os.path.join(self.paths['acks'], op_id + '.json')

    def ack(self, op_id):
        path = self.ack_path(op_id)
        return H.read_json(path) if os.path.isfile(path) else None

    def run_command(self, kind, **kwargs):
        """Write one command, poll once, return (op_id, ack, finished count)."""
        self.refresh()
        op_id, _path = self.command(kind, **kwargs)
        finished = self.poll()
        return op_id, self.ack(op_id), finished

    # ---- read-outs (the ledger is read the way the WebUI kernel will: a read-only connection)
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

    def symbol_rows(self, cycle_id):
        return {r['symbol']: r for r in self.rows('SELECT * FROM symbol_cycle WHERE cycle_id = ?', (cycle_id,))}

    def count(self, table, where='1=1', args=()):
        return self.rows('SELECT COUNT(*) AS n FROM %s WHERE %s' % (table, where), args)[0]['n']

    def record(self, base):
        return D.read_position_record(self.data_root, 'short', base + '/USDT')

    def record_path(self, base):
        return D.position_record_path(self.data_root, 'short', base + '/USDT')

    def trailing_path(self, base, timeframe=TF_SHORT):
        return D.trailing_record_path(self.data_root, base + '/USDT', timeframe)

    def trailing(self, base):
        path = self.trailing_path(base)
        return H.read_json(path) if os.path.isfile(path) else None

    def held(self):
        return D.held_symbols(self.data_root, 'short')

    def book(self):
        """Dry book positions: {(base, side): contracts}."""
        return {(p['symbol'].split('/')[0], p['side']): float(p['contracts'])
                for p in self.pool.dry_book.snapshot()['positions']}

    def arm_and_seed(self, bases=None):
        """Fresh 'stopped' settings (arms the gate, D15) and one cycle on falling prices, so that every symbol
        has a previous DMR value below zero."""
        for base in (bases or self.bases):
            self.sim.set_path(base + 'USDT', TF_SHORT, 'down')
            self.sim.set_path(base + 'USDT', TF_LONG, 'up')
        return self.cycle('stopped')

    def cross_up(self, *bases):
        for base in bases:
            self.sim.set_path(base + 'USDT', TF_SHORT, cross_to(100.0, 'up'))
            self.sim.set_price(base + 'USDT', 100.0)


MODEL_STATE_FILE = str(fs.MODEL_STATE_FILE)
MODULE_START = {'tree': tree_snapshot(), 'model_state': file_state(MODEL_STATE_FILE),
                'memory_model': fs.FEATURE_SWITCHES['running_model']['mode']}


# ====================================================================================================== TV-22
class P2B1AtomicBridgeFiles(unittest.TestCase):
    """TV-22: every bridge file is written as "temp file in the same directory, then rename"; a concurrent
    reader never sees a partial file. Readers run on threads against (a) atomic_write_json and (b) the stub's
    own writer (StubServer.tick), and read both raw and through ControlReader."""

    @classmethod
    def setUpClass(cls):
        cls.dir = os.path.join(EV, 'atomic')
        os.makedirs(cls.dir, exist_ok=True)
        cls.evidence = {}

    @classmethod
    def tearDownClass(cls):
        write_json(os.path.join(cls.dir, 'summary.json'), cls.evidence)

    @staticmethod
    def hammer(path, writer, generations, check, readers=4):
        """Start reader threads on `path`, call writer(i) `generations` times, return the read statistics."""
        stop = threading.Event()
        stats = {'reads': 0, 'bad': [], 'missing': 0}
        guard = threading.Lock()

        def reader():
            reads, bad, missing = 0, [], 0
            while not stop.is_set():
                try:
                    with open(path, 'rb') as handle:
                        raw = handle.read()
                except FileNotFoundError:
                    missing += 1
                    continue
                reads += 1
                try:
                    check(json.loads(raw.decode('utf-8')))
                except Exception as exc:
                    if len(bad) < 5:
                        bad.append('%s: %s (len %d)' % (type(exc).__name__, str(exc)[:80], len(raw)))
            with guard:
                stats['reads'] += reads
                stats['missing'] += missing
                stats['bad'].extend(bad)

        threads = [threading.Thread(target=reader) for _ in range(readers)]
        for thread in threads:
            thread.start()
        try:
            for i in range(generations):
                writer(i)
        finally:
            stop.set()
            for thread in threads:
                thread.join()
        return stats

    @staticmethod
    def payload(i):
        size = 10 if i % 2 else 200_000 + i          # a short and a long document alternate
        return {'seq': i, 'size': size, 'pad': 'x' * size}

    @staticmethod
    def check_payload(obj):
        if not isinstance(obj, dict) or len(obj['pad']) != obj['size']:
            raise ValueError('incomplete document')

    def test_01_reader_harness_detects_a_non_atomic_writer(self):
        """Sensitivity check of the harness itself: a writer that truncates and writes in two steps IS caught."""
        path = os.path.join(self.dir, 'non_atomic.json')

        def writer(i):
            text = json.dumps(self.payload(i))
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write(text[:len(text) // 2])
                handle.flush()
                time.sleep(0.003)
                handle.write(text[len(text) // 2:])

        writer(0)
        stats = self.hammer(path, writer, 40, self.check_payload)
        self.evidence['non_atomic_control'] = {'reads': stats['reads'], 'bad': len(stats['bad'])}
        self.assertGreater(len(stats['bad']), 0, 'the reader harness cannot see a half-written file')

    def test_02_atomic_write_json_concurrent_readers(self):
        path = os.path.join(self.dir, 'atomic.json')
        atomic_write_json(path, self.payload(0))
        generations = 200
        stats = self.hammer(path, lambda i: atomic_write_json(path, self.payload(i)), generations, self.check_payload)
        self.evidence['atomic_write_json'] = {'generations': generations, 'reads': stats['reads'],
                                              'bad': stats['bad'], 'missing': stats['missing']}
        self.assertEqual(stats['bad'], [], 'a reader saw a partial or damaged file')
        self.assertEqual(stats['missing'], 0, 'the file was absent for a reader between two writes')
        self.assertGreater(stats['reads'], generations)
        self.assertEqual(H.read_json(path)['seq'], generations - 1)
        self.assertEqual(sorted(os.listdir(self.dir)), sorted(n for n in os.listdir(self.dir) if not n.endswith('.tmp')),
                         'a temp file was left behind')

    def test_03_temp_file_then_rename_for_every_bridge_file(self):
        """What the writer does on the file system: the final name is never opened for writing; every write
        goes to a dot-temp file in the SAME directory and arrives by rename. Covers settings.json,
        watchlist.json, stub_overrides.json, a command file (stub side) and an ack + the pointer (engine side)."""
        bridge = os.path.join(self.dir, 'bridge_audit')
        stub = control_stub.StubServer(bridge, symbols=['AAAUSDT', 'BBBUSDT'], log=lambda text: None)
        reader = ControlReader(bridge, None, 60, 60, 5, 35, 10)
        del FILE_EVENTS[:]
        _RECORDING['on'] = True
        try:
            stub.tick()
            control_stub.update_overrides(bridge, control_stub.parse_assignments(['gate=running']))
            stub.tick()
            op_id, command_path = control_stub.write_command(bridge, 'close_all')
            reader.write_ack('tvbaudit', {'op_id': 'tvbaudit', 'status': 'ok'})
            write_pointer(bridge, 'dry', os.path.join(bridge, 'engine_dry.sqlite'), 'boot-audit', os.getpid(), None)
        finally:
            _RECORDING['on'] = False
        events = [e for e in FILE_EVENTS if e[1].startswith(bridge + os.sep)]
        paths = reader.paths
        finals = {paths['settings']: 2, paths['watchlist']: 2, paths['stub_overrides']: 1, command_path: 1,
                  os.path.join(paths['acks'], 'tvbaudit.json'): 1, paths['pointer']: 1}
        opened = [e[1] for e in events if e[0] == 'open-w']
        renames = [(e[1], e[2]) for e in events if e[0] == 'rename']
        self.evidence['audit'] = {'opened_for_write': [os.path.relpath(p, bridge) for p in opened],
                                  'renames': [[os.path.relpath(a, bridge), os.path.relpath(b, bridge)] for a, b in renames]}
        for final in finals:
            self.assertNotIn(final, opened, 'the final file was opened for writing directly')
        for path in opened:
            name = os.path.basename(path)
            self.assertTrue(name.startswith('.') and name.endswith('.tmp'), 'written file is not a temp file: %s' % path)
        self.assertEqual(sorted(opened), sorted(src for src, _dst in renames), 'a temp file was not renamed')
        for src, dst in renames:
            self.assertEqual(os.path.dirname(src), os.path.dirname(dst), 'temp file not in the directory of its target')
        for final, minimum in finals.items():
            self.assertGreaterEqual(sum(1 for _src, dst in renames if dst == final), minimum, final)
        leftovers = [os.path.join(d, n) for d, _s, names in os.walk(bridge) for n in names if n.endswith('.tmp')]
        self.assertEqual(leftovers, [])
        self.assertEqual(H.read_json(paths['settings'])['gate'], 'running')
        self.assertEqual(H.read_json(command_path)['op_id'], op_id)

    def test_04_stub_writer_against_reader_threads(self):
        """The stub rewrites settings and a 300-member watchlist 150 times (the gate flips every tick, so the
        content really changes) while threads read both files raw and through ControlReader."""
        bridge = os.path.join(self.dir, 'bridge_stub')
        symbols = ['S%03dUSDT' % i for i in range(300)]
        stub = control_stub.StubServer(bridge, symbols=symbols, log=lambda text: None)
        stub.tick()
        paths = ControlReader(bridge, None, 60, 60, 5, 35, 10).paths
        stop = threading.Event()
        problems, counts = [], {'settings': 0, 'watchlist': 0}
        guard = threading.Lock()

        def through_reader():
            reader = ControlReader(bridge, None, 60, 60, 5, 35, 10)
            seen = {'settings': 0, 'watchlist': 0}
            bad = []
            while not stop.is_set():
                settings = reader.read_settings()
                seen['settings'] += 1
                if not (settings.ok and settings.fresh and settings.problem is None):
                    bad.append('settings: %s' % settings.problem)
                watchlist = reader.read_watchlist()
                seen['watchlist'] += 1
                if not (watchlist.ok and watchlist.fresh and len(watchlist.members) == 300):
                    bad.append('watchlist: %s members=%d' % (watchlist.problem, len(watchlist.members)))
            with guard:
                problems.extend(bad[:5])
                for key in seen:
                    counts[key] += seen[key]

        def check_watchlist(obj):
            if len(obj['members']) != 300 or set(obj) != {'written_ms', 'valid', 'reason', 'business_date',
                                                           'valid_until_ms', 'members'}:
                raise ValueError('incomplete watchlist')

        def check_settings(obj):
            if set(obj) != set(SETTINGS_KEYS):
                raise ValueError('incomplete settings')

        threads = [threading.Thread(target=through_reader) for _ in range(2)]
        for thread in threads:
            thread.start()
        raw_stats = {}

        def tick(i):
            control_stub.update_overrides(bridge, {'gate': 'running' if i % 2 else 'stopped'})
            stub.tick()

        try:
            raw_stats['watchlist'] = self.hammer(paths['watchlist'], tick, 75, check_watchlist, readers=2)
            raw_stats['settings'] = self.hammer(paths['settings'], tick, 75, check_settings, readers=2)
        finally:
            stop.set()
            for thread in threads:
                thread.join()
        self.evidence['stub_writer'] = {
            'ticks': 150, 'reader_reads': counts, 'reader_problems': problems,
            'raw': {k: {'reads': v['reads'], 'bad': v['bad'], 'missing': v['missing']} for k, v in raw_stats.items()}}
        self.assertEqual(problems, [], 'ControlReader saw an unusable file while the stub was writing')
        for name, stats in raw_stats.items():
            self.assertEqual((stats['bad'], stats['missing']), ([], 0), name)
            self.assertGreater(stats['reads'], 75, name)
        self.assertGreater(min(counts.values()), 150)
        self.assertGreaterEqual(H.read_json(paths['settings'])['settings_version'], 140)   # the content kept changing


# ====================================================================================================== stub
STUB_WRAPPER = r'''
import json, os, runpy, sys
out, argv = sys.argv[1], sys.argv[2:]
env_before = set(os.environ)
sys.argv = ['control_stub'] + argv
code = 'no SystemExit'
try:
    runpy.run_module('bit.multi.tools.control_stub', run_name='__main__', alter_sys=True)
except SystemExit as exc:
    code = exc.code
names = sorted(sys.modules)
report = {
    'code': code, 'pid': os.getpid(),
    'bit_config': [n for n in names if n == 'bit.config' or n.startswith('bit.config.')],
    'strategy': [n for n in names if n.startswith('bit.strategy') or n.startswith('bit.bit_') or n.startswith('bit.common')],
    'exchange_library': [n for n in names if n == 'ccxt' or n.startswith('ccxt.')][:3],
    'bit_modules': [n for n in names if n == 'bit' or n.startswith('bit.')],
    'env_names_added': sorted(set(os.environ) - env_before),
}
with open(out, 'w', encoding='utf-8') as handle:
    json.dump(report, handle)
'''


class P2B2StubProcess(unittest.TestCase):
    """The stub as the operator runs it (`python -m bit.multi.tools.control_stub ...`), as a child process of
    this sandboxed test: a tiny wrapper runs the module as __main__ and then reports sys.modules."""

    @classmethod
    def setUpClass(cls):
        cls.dir = os.path.join(EV, 'stub_process')
        cls.bridge = os.path.join(cls.dir, 'bridge')
        os.makedirs(cls.dir, exist_ok=True)
        cls.wrapper = os.path.join(cls.dir, 'stub_wrapper.py')
        with open(cls.wrapper, 'w', encoding='utf-8') as handle:
            handle.write(STUB_WRAPPER)
        cls.runs = []
        cls.reader = ControlReader(cls.bridge, None, 60, 60, 5, 35, 10)

    @classmethod
    def tearDownClass(cls):
        write_json(os.path.join(cls.dir, 'summary.json'), {'runs': cls.runs})

    def stub(self, *args):
        """Run the stub in a child process. Returns (report of the wrapper, stdout+stderr)."""
        out = os.path.join(self.dir, 'report_%02d.json' % len(self.runs))
        done = subprocess.run([sys.executable, self.wrapper, out] + list(args), cwd=TREE, env=dict(os.environ),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, 'wrapper failed: %s' % done.stdout[-2000:])
        report = H.read_json(out)
        self.runs.append({'args': list(args), 'report': report, 'output': done.stdout[-600:]})
        # contract section 6 / A1: the stub process never imports bit.config (nor the strategy, nor ccxt)
        self.assertEqual(report['bit_config'], [], 'the stub process imported bit.config: %s' % (args,))
        self.assertEqual(report['strategy'], [])
        self.assertEqual(report['exchange_library'], [])
        self.assertEqual(report['env_names_added'], [])
        self.assertIn('bit.multi.control_reader', report['bit_modules'])
        return report, done.stdout

    def test_01_serve_once_with_symbols(self):
        before = now_ms()
        report, _out = self.stub('serve', '--bridge-dir', self.bridge, '--symbols', 'AAAUSDT,BBBUSDT', '--once')
        after = now_ms()
        self.assertEqual(report['code'], 0)
        paths = self.reader.paths
        settings = H.read_json(paths['settings'])
        self.assertEqual(sorted(settings), sorted(SETTINGS_KEYS))
        self.assertEqual((settings['gate'], settings['model'], settings['trade_notional_usdt'], settings['capital_usdt'],
                          settings['timeframe_short'], settings['timeframe_long'], settings['max_symbols'],
                          settings['leverage_cap'], settings['live_confirm'], settings['long_program'],
                          settings['settings_version']),
                         ('stopped', 'm1', 10.0, None, '30m', '2h', 30, 10.0, False, False, 1))
        self.assertIs(settings['live_confirm'], False)
        boot = settings['kernel_boot_id'].split('-')
        self.assertEqual((boot[0], int(boot[1])), ('stub', report['pid']))
        self.assertTrue(before - 5000 <= int(boot[2]) <= after)
        self.assertTrue(before - 5000 <= settings['written_ms'] <= after)
        watchlist = H.read_json(paths['watchlist'])
        self.assertEqual(sorted(watchlist), ['business_date', 'members', 'reason', 'valid', 'valid_until_ms', 'written_ms'])
        self.assertEqual((watchlist['valid'], watchlist['reason'], watchlist['business_date']),
                         (True, None, utc_date(watchlist['written_ms'])))
        self.assertEqual(watchlist['valid_until_ms'], (watchlist['written_ms'] // 86400000 + 1) * 86400000)
        start = int(boot[2])
        self.assertEqual([(m['symbol'], m['first_selected_ms'], m['direction'], m['score']) for m in watchlist['members']],
                         [('AAAUSDT', start, 'LONG', 0), ('BBBUSDT', start + 1, 'LONG', 0)])
        # the engine's reader accepts both files
        read = self.reader.read_settings()
        self.assertTrue(read.ok and read.fresh and read.timeframes_valid)
        self.assertEqual(M.resolve_mode('live', read)[0], None)             # D1: a stub id can never go live
        listed = self.reader.read_watchlist()
        self.assertTrue(listed.usable(now_ms()))
        self.assertEqual([m.symbol for m in listed.ordered()], ['AAA/USDT', 'BBB/USDT'])
        self.assertFalse(os.path.exists(multi_cfg.BRIDGE_DIR), 'the default bridge directory was created')

    def test_02_set_overrides_are_picked_up_by_the_next_serve(self):
        report, out = self.stub('set', '--bridge-dir', self.bridge, 'gate=running', 'max_symbols=5',
                                'trade_notional_usdt=25', 'capital_usdt=400', 'symbols=CCCUSDT,DDDUSDT',
                                'timeframe_short=15m', 'timeframe_long=1h', 'leverage_cap=3', 'long_program=true')
        self.assertEqual(report['code'], 0, out)
        overrides = H.read_json(self.reader.paths['stub_overrides'])
        self.assertEqual(overrides['values']['gate'], 'running')
        self.assertEqual(overrides['values']['symbols'], ['CCCUSDT', 'DDDUSDT'])
        report, _out = self.stub('serve', '--bridge-dir', self.bridge, '--symbols', 'AAAUSDT,BBBUSDT', '--once')
        self.assertEqual(report['code'], 0)
        settings = H.read_json(self.reader.paths['settings'])
        self.assertEqual((settings['gate'], settings['max_symbols'], settings['trade_notional_usdt'],
                          settings['capital_usdt'], settings['timeframe_short'], settings['timeframe_long'],
                          settings['leverage_cap'], settings['long_program'], settings['live_confirm']),
                         ('running', 5, 25.0, 400.0, '15m', '1h', 3.0, True, False))
        self.assertEqual(settings['settings_version'], 2)                   # one bump for the changed values
        self.assertEqual(int(settings['kernel_boot_id'].split('-')[1]), report['pid'])
        watchlist = H.read_json(self.reader.paths['watchlist'])
        self.assertEqual([m['symbol'] for m in watchlist['members']], ['CCCUSDT', 'DDDUSDT'])
        # list_valid / business_date, and removing an override with 'key='
        report, _out = self.stub('set', '--bridge-dir', self.bridge, 'list_valid=false', 'business_date=2020-01-02',
                                 'max_symbols=')
        self.assertEqual(report['code'], 0)
        self.stub('serve', '--bridge-dir', self.bridge, '--symbols', 'AAAUSDT,BBBUSDT', '--once')
        settings = H.read_json(self.reader.paths['settings'])
        watchlist = H.read_json(self.reader.paths['watchlist'])
        self.assertEqual(settings['max_symbols'], 30)
        self.assertEqual((watchlist['valid'], watchlist['reason'], watchlist['business_date']),
                         (False, 'stub_override', '2020-01-02'))
        self.assertFalse(self.reader.read_watchlist().usable(now_ms()))

    def test_03_no_way_to_confirm_live_and_bad_input_is_refused(self):
        settings_before = file_state(self.reader.paths['settings'])
        overrides_before = file_state(self.reader.paths['stub_overrides'])
        for args in (('set', '--bridge-dir', self.bridge, 'live_confirm=true'),
                     ('set', '--bridge-dir', self.bridge, 'kernel_boot_id=real'),
                     ('set', '--bridge-dir', self.bridge, 'gate=open'),
                     ('serve', '--bridge-dir', self.bridge, '--symbols', 'AAAUSDT', '--once', '--live-confirm'),
                     ('serve', '--symbols', 'AAAUSDT', '--once'),                       # --bridge-dir is required
                     ('serve', '--bridge-dir', self.bridge, '--symbols', 'AAA-USDT', '--once'),
                     ('command', '--bridge-dir', self.bridge, 'buy_now')):
            report, out = self.stub(*args)
            self.assertEqual(report['code'], 2, '%s -> %s' % (args, out[-300:]))
        self.assertEqual(file_state(self.reader.paths['settings']), settings_before)
        self.assertEqual(file_state(self.reader.paths['stub_overrides']), overrides_before)
        self.assertIs(H.read_json(self.reader.paths['settings'])['live_confirm'], False)

    def test_04_command_files(self):
        paths = self.reader.paths
        before = now_ms()
        report, out = self.stub('command', '--bridge-dir', self.bridge, 'close_one', '--symbol', 'AAAUSDT',
                                '--side', 'long', '--ttl', '30')
        self.assertEqual(report['code'], 0, out)
        report, out = self.stub('command', '--bridge-dir', self.bridge, 'partial_close', '--symbol', 'BBBUSDT',
                                '--fraction', '0.5')
        self.assertEqual(report['code'], 0, out)
        report, out = self.stub('command', '--bridge-dir', self.bridge, 'dry_inject_position', '--symbol', 'CCCUSDT',
                                '--side', 'short', '--amount', '0.5', '--entry-price', '101.5')
        self.assertEqual(report['code'], 0, out)
        report, out = self.stub('command', '--bridge-dir', self.bridge, 'switch_model', '--model', 'm2')
        self.assertEqual(report['code'], 0, out)
        names = sorted(n for n in os.listdir(paths['commands']) if n.endswith('.json'))
        self.assertEqual([n.split('-')[0] for n in names], ['000001', '000002', '000003', '000004'])
        listed = self.reader.list_commands()
        self.assertEqual([os.path.basename(p) for p, _c in listed], names)
        commands = [c for _p, c in listed]
        base_keys = {'op_id', 'kind', 'symbol', 'side', 'fraction', 'model', 'operator', 'created_ms', 'expires_ms'}
        for name, command in zip(names, commands):
            self.assertEqual(name, '%s-%s.json' % (name.split('-')[0], command['op_id']))
            self.assertTrue(before - 5000 <= command['created_ms'] <= now_ms())
            self.assertEqual(set(command) - {'amount', 'entry_price'}, base_keys)
        self.assertEqual([(c['kind'], c['symbol'], c['side'], c['fraction'], c['model']) for c in commands], [
            ('close_one', 'AAAUSDT', 'long', None, None), ('partial_close', 'BBBUSDT', None, 0.5, None),
            ('dry_inject_position', 'CCCUSDT', 'short', None, None), ('switch_model', None, None, None, 'm2')])
        self.assertEqual(commands[0]['expires_ms'] - commands[0]['created_ms'], 30000)
        self.assertEqual(commands[1]['expires_ms'] - commands[1]['created_ms'], 60000)
        self.assertEqual((commands[2]['amount'], commands[2]['entry_price']), (0.5, 101.5))
        self.assertNotIn('amount', commands[0])
        # --wait without an engine: no ack -> exit code 3, the file stays
        report, out = self.stub('command', '--bridge-dir', self.bridge, 'close_all', '--wait', '0.6')
        self.assertEqual(report['code'], 3, out)
        self.assertEqual(len([n for n in os.listdir(paths['commands']) if n.endswith('.json')]), 5)
        self.assertEqual(os.listdir(paths['acks']) if os.path.isdir(paths['acks']) else [], [])

    def test_05_settings_version_changes_only_when_a_value_changes(self):
        bridge = os.path.join(self.dir, 'bridge_version')
        stub = control_stub.StubServer(bridge, symbols=['AAAUSDT'], log=lambda text: None)
        first = stub.tick()['settings']
        second = stub.tick()['settings']
        self.assertEqual((first['settings_version'], second['settings_version']), (1, 1))
        control_stub.update_overrides(bridge, control_stub.parse_assignments(['trade_notional_usdt=12']))
        third = stub.tick()['settings']
        self.assertEqual((third['settings_version'], third['trade_notional_usdt']), (2, 12.0))
        self.assertEqual(stub.tick()['settings']['settings_version'], 2)
        self.assertEqual(first['kernel_boot_id'], third['kernel_boot_id'])


# ====================================================================================================== commands
class P2B3Commands(unittest.TestCase):
    """One dry engine, one scenario. Bases TVA ... TVE and TVH are on the list; TVX is a market that is not.

      01 arm, open TVA TVB TVC TVD through the original strategy; the original stop order for TVB
      02 TV-25  close_one through the runner's own polling loop: starts within the poll interval, ack written
      03 D11    partial_close 0.5 on TVB (order, both records, the stop order, ack, ledger)
      04 D10    reset_symbol refused while TVC is open; performed after TVC was closed outside
      05        command files: malformed, unknown kind, expired, interrupted, duplicate op_id
      06 D18    switch_model waits while a cycle holds engine_lock; a later close_one is executed meanwhile
      07 D18    close_one with the gate closed, the rate limit active and the weight budget full
      08 TV-26  close_all: every held symbol closed with its own result; TVX (no engine record) is skipped
      08b TV-26 close_all with a mixed outcome: one closed, one failed, one skipped -> ack 'partial'
      09 TV-28  the transport saw no write and no signed request; a keyed client is refused in dry mode
    """
    maxDiff = None
    LISTED = ('TVA', 'TVB', 'TVC', 'TVD', 'TVE', 'TVH')
    BASES = LISTED + ('TVX',)

    @classmethod
    def setUpClass(cls):
        cls.sleeps = SleepRecorder()
        cls.budget = WeightBudget(multi_cfg.WEIGHT_BUDGET_PER_MIN, sleep=cls.sleeps)
        cls.eng = Engine('commands', cls.BASES, listed=cls.LISTED, sim=HoldSim(cls.BASES), budget=cls.budget)
        cls.measured = {}
        cls.eng.start()

    @classmethod
    def tearDownClass(cls):
        eng = cls.eng
        try:
            if eng.started:                                 # leave the dry book flat for whoever runs next
                for (base, side), contracts in eng.book().items():
                    eng.pool.dry_book.create_market_order(
                        base + '/USDT', 'sell' if side == 'long' else 'buy', contracts, None,
                        {'positionSide': side.upper()})
        finally:
            eng.close({'measured': cls.measured, 'budget_sleeps': len(cls.sleeps.calls)})

    def assert_no_write(self):
        self.assertEqual(self.eng.sim.writes, [], 'a write request reached the transport in dry mode')
        self.assertEqual(self.eng.sim.signed, 0, 'a signed (private) request reached the transport in dry mode')

    def need_long(self, base, amount):
        record = self.eng.record(base)
        self.assertIsNotNone(record, 'scenario step missing: %s is not held' % base)
        self.assertEqual(record['side'], 'long')
        self.assertAlmostEqual(record['amount'], amount, places=9)
        self.assertAlmostEqual(self.eng.book().get((base, 'long'), 0.0), amount, places=9)

    # ------------------------------------------------------------------ 01
    def test_01_open_four_positions_and_one_stop_order(self):
        eng = self.eng
        self.assertEqual((eng.mode, {k: v for k, v in eng.startup_items.items() if not v['ok']}), ('dry', {}))
        self.assertEqual(eng.sim.factory_calls, [False] * eng.pool_size)
        first = eng.arm_and_seed(self.LISTED)
        self.assertEqual((first['symbols'], first['ok'], first['errors'], first['opens']), (6, 6, 0, 0))
        self.assertEqual(eng.state('gate_armed'), '1')
        eng.cross_up('TVA', 'TVB', 'TVC', 'TVD')
        opened = eng.cycle('running')
        self.assertEqual((opened['symbols'], opened['ok'], opened['errors'], opened['opens'], opened['closes']),
                         (6, 6, 0, 4, 0))
        self.assertEqual(eng.held(), {'TVA/USDT', 'TVB/USDT', 'TVC/USDT', 'TVD/USDT'})
        for base in ('TVA', 'TVB', 'TVC', 'TVD'):
            self.need_long(base, 0.1)                       # notional 10 at price 100
            self.assertTrue(eng.trailing(base)['has_position'], base)
        orders = eng.rows('SELECT * FROM order_event ORDER BY id')
        self.assertEqual(sorted((o['symbol'], o['category'], o['side'], o['position_side'], o['reason'], o['result'],
                                 o['error'], o['mode']) for o in orders),
                         [(b + '/USDT', 'open', 'buy', 'LONG', 'signal', 'dry', None, 'dry')
                          for b in ('TVA', 'TVB', 'TVC', 'TVD')])
        # the original trailing-stop code places its stop order once candles after the entry exist
        # (fixture as in the smoke test: the entry time in the coin's trailing record is moved three days back)
        trailing = eng.trailing('TVB')
        self.assertIsNone(trailing.get('binance_stop_order_id'))
        trailing['entry_time'] = (datetime.now() - timedelta(days=3)).isoformat()
        write_json(eng.trailing_path('TVB'), trailing)
        managed = eng.cycle('running')
        self.assertEqual((managed['symbols'], managed['ok'], managed['errors'], managed['opens'], managed['closes']),
                         (6, 6, 0, 0, 0))
        trailing = eng.trailing('TVB')
        self.assertTrue(trailing.get('binance_stop_order_id'), 'the original code did not place a stop order')
        self.assertLess(trailing['current_stop_loss'], 100.0)
        stops = eng.rows("SELECT * FROM order_event WHERE category = 'stop_place'")
        self.assertEqual([(s['symbol'], s['side'], s['position_side'], s['reason'], s['result'], s['error'])
                          for s in stops], [('TVB/USDT', 'sell', 'LONG', 'stop', 'dry', None)])
        self.assertAlmostEqual(stops[0]['req_amount'], 0.1, places=9)
        self.assertEqual(eng.pool.dry_book.snapshot()['open_stops'], 1)
        self.assert_no_write()

    # ------------------------------------------------------------------ 02  TV-25
    def test_02_close_one_starts_within_the_poll_interval_and_acks(self):
        """The runner's own loop (run_forever, as the engine's command thread runs it). Three commands written
        at different moments of the poll cycle: each must be picked up (command_log.received_ms) within
        COMMAND_POLL_S of its creation and answered by an ack file."""
        eng = self.eng
        self.need_long('TVA', 0.1)
        eng.refresh('running')
        stop = threading.Event()
        thread = threading.Thread(target=eng.runner.run_forever, args=(stop,), name='tvb-commands')
        thread.start()
        poll_ms = int(multi_cfg.COMMAND_POLL_S * 1000)
        slack_ms = 400                                      # scheduling jitter of this host; the poll itself is idle
        trials = []
        try:
            for wait_s, base in ((0.35, 'TVA'), (0.9, 'TVA'), (1.45, 'TVE')):
                time.sleep(wait_s)                          # a real wait: the phase inside the poll interval
                created = now_ms()                          # just before the file is written (the stricter bound)
                op_id, _path = eng.command('close_one', symbol=base + '/USDT', side='long')
                ack = control_stub.wait_for_ack(eng.bridge, op_id, 3 * multi_cfg.COMMAND_POLL_S, poll_s=0.05)
                seen = now_ms()
                log = eng.rows('SELECT * FROM command_log WHERE op_id = ?', (op_id,))
                trials.append({'base': base, 'op_id': op_id, 'created_ms': created, 'ack': ack, 'ack_seen_ms': seen,
                               'log': log})
        finally:
            stop.set()
            thread.join(30)
        self.assertFalse(thread.is_alive(), 'the command loop did not stop')
        self.measured['tv25'] = [
            {'base': t['base'], 'start_delay_ms': (t['log'][0]['received_ms'] - t['created_ms']) if t['log'] else None,
             'ack_delay_ms': (t['ack']['finished_ms'] - t['created_ms']) if t['ack'] else None,
             'status': t['ack'] and t['ack']['status'], 'reason': t['ack'] and t['ack']['reason']} for t in trials]
        for trial in trials:
            self.assertIsNotNone(trial['ack'], 'no ack within %s s: %s' % (3 * multi_cfg.COMMAND_POLL_S, trial['base']))
            self.assertEqual(sorted(trial['ack']), sorted(ACK_KEYS))
            self.assertEqual(len(trial['log']), 1)
            start_delay = trial['log'][0]['received_ms'] - trial['created_ms']
            self.assertLessEqual(start_delay, poll_ms + slack_ms, 'execution started %d ms after the command was '
                                 'written (poll interval %d ms)' % (start_delay, poll_ms))
            self.assertGreaterEqual(start_delay, -50)
            self.assertLessEqual(trial['ack']['finished_ms'] - trial['created_ms'], poll_ms + slack_ms + 2000)
            self.assertEqual((trial['ack']['op_id'], trial['ack']['kind'], trial['ack']['mode']),
                             (trial['op_id'], 'close_one', 'dry'))
        closed, again, never = [t['ack'] for t in trials]
        self.assertEqual((closed['status'], closed['reason']), ('ok', None))
        entry = closed['per_position'][0]
        self.assertEqual((entry['symbol'], entry['side'], entry['result'], entry['remaining_amount']),
                         ('TVAUSDT', 'long', 'closed', 0.0))
        self.assertTrue(entry['order_id'])
        self.assertEqual((again['status'], again['reason']), ('failed', 'no_engine_position'))
        self.assertEqual((never['status'], never['reason']), ('failed', 'no_engine_position'))
        self.assertIsNone(eng.record('TVA'))
        self.assertNotIn(('TVA', 'long'), eng.book())
        closes = eng.rows("SELECT * FROM order_event WHERE category = 'close'")
        self.assertEqual([(c['symbol'], c['side'], c['position_side'], c['reason'], c['result'], c['error'])
                          for c in closes], [('TVA/USDT', 'sell', 'LONG', 'web_command', 'dry', None)])
        self.assertEqual(str(closes[0]['exchange_order_id']), str(entry['order_id']))
        self.assertEqual([(t['symbol'], t['side'], t['exit_reason'], t['mode']) for t in eng.rows('SELECT * FROM trade')],
                         [('TVA/USDT', 'long', 'web_command', 'dry')])
        self.assertEqual(os.listdir(eng.paths['commands']), ['done'])       # all three archived
        self.assertEqual(len(os.listdir(eng.paths['commands_done'])), 3)
        self.assert_no_write()

    # ------------------------------------------------------------------ 03  D11
    def test_03_partial_close_half(self):
        eng = self.eng
        self.need_long('TVB', 0.1)
        record_before, trailing_before = eng.record('TVB'), eng.trailing('TVB')
        old_stop_id, stop_price = str(trailing_before['binance_stop_order_id']), trailing_before['current_stop_loss']
        position_before = eng.rows("SELECT * FROM position WHERE symbol = 'TVB/USDT'")[0]
        orders_before = eng.count('order_event')
        dmr_before = file_state(D.dmr_state_path(eng.data_root, 'short', 'TVB/USDT'))
        # fraction outside (0, 1) is refused before anything is touched
        for fraction in (1.0, 0, 1.5):
            _op, ack, finished = eng.run_command('partial_close', symbol='TVB/USDT', fraction=fraction)
            self.assertEqual((finished, ack['status'], ack['reason'], ack['warnings']),
                             (1, 'failed', 'malformed', ['bad_field: fraction']), fraction)
        self.need_long('TVB', 0.1)
        self.assertEqual(eng.count('order_event'), orders_before)

        op_id, ack, finished = eng.run_command('partial_close', symbol='TVB/USDT', fraction=0.5)
        self.assertEqual(finished, 1)
        self.assertEqual((ack['kind'], ack['status'], ack['reason'], ack['mode']), ('partial_close', 'ok', None, 'dry'), ack)
        self.assertEqual(ack['warnings'], [])
        self.assertEqual(len(ack['per_position']), 1)
        entry = ack['per_position'][0]
        self.assertEqual((entry['symbol'], entry['side'], entry['result'], entry['reason']),
                         ('TVBUSDT', 'long', 'partially_closed', None))
        self.assertAlmostEqual(entry['remaining_amount'], 0.05, places=9)
        # the order: half of the recorded amount, through the original close function
        orders = eng.rows('SELECT * FROM order_event ORDER BY id')[orders_before:]
        self.assertEqual([(o['symbol'], o['category'], o['side'], o['position_side'], o['reason'], o['result'],
                           o['error']) for o in orders], [
            ('TVB/USDT', 'close', 'sell', 'LONG', 'web_command', 'dry', None),
            ('TVB/USDT', 'stop_cancel', None, None, 'web_command', 'dry', None),
            ('TVB/USDT', 'stop_place', 'sell', 'LONG', 'web_command', 'dry', None)], orders)
        self.assertAlmostEqual(orders[0]['req_amount'], 0.05, places=9)
        self.assertAlmostEqual(orders[0]['filled'], 0.05, places=9)
        self.assertEqual(str(orders[0]['exchange_order_id']), str(entry['order_id']))
        # position record: only the amount changed
        record = eng.record('TVB')
        self.assertAlmostEqual(record['amount'], 0.05, places=9)
        self.assertEqual({k: v for k, v in record.items() if k != 'amount'},
                         {k: v for k, v in record_before.items() if k != 'amount'})
        # trailing record: amount reduced, stop order replaced by one for the remaining amount, the rest kept
        trailing = eng.trailing('TVB')
        self.assertAlmostEqual(trailing['position_amount'], 0.05, places=9)
        self.assertTrue(trailing['has_position'])
        new_stop_id = str(trailing['binance_stop_order_id'])
        self.assertNotEqual(new_stop_id, old_stop_id)
        self.assertEqual(str(orders[1]['exchange_order_id']), old_stop_id)
        self.assertEqual(str(orders[2]['exchange_order_id']), new_stop_id)
        self.assertAlmostEqual(orders[2]['req_amount'], 0.05, places=9)
        self.assertAlmostEqual(orders[2]['ref_price'], stop_price, places=9)
        for key in ('current_stop_loss', 'entry_time', 'entry_price', 'side', 'kline_cycle_count', 'stop_loss_history'):
            self.assertEqual(trailing.get(key), trailing_before.get(key), key)
        self.assertEqual(eng.pool.dry_book.snapshot()['open_stops'], 1)
        self.assertEqual(file_state(D.dmr_state_path(eng.data_root, 'short', 'TVB/USDT')), dmr_before)
        # the account (dry book) and the ledger
        self.assertAlmostEqual(eng.book()[('TVB', 'long')], 0.05, places=9)
        position = eng.rows("SELECT * FROM position WHERE symbol = 'TVB/USDT'")
        self.assertEqual(len(position), 1)
        self.assertAlmostEqual(position[0]['amount'], 0.05, places=9)
        self.assertGreater(position[0]['version'], position_before['version'])
        self.assertEqual(str(position[0]['stop_order_id']), new_stop_id)
        self.assertEqual((position[0]['origin'], position[0]['entry_ms']),
                         (position_before['origin'], position_before['entry_ms']))
        trade = eng.rows("SELECT * FROM trade WHERE symbol = 'TVB/USDT'")
        self.assertEqual([(t['side'], t['exit_reason'], t['pnl_is_estimate'], str(t['exit_order_id'])) for t in trade],
                         [('long', 'web_command', 1, str(entry['order_id']))])
        self.assertAlmostEqual(trade[0]['amount'], 0.05, places=9)
        self.assertEqual(eng.rows('SELECT status FROM command_log WHERE op_id = ?', (op_id,)), [{'status': 'ok'}])
        # the next cycle manages the reduced position with the original code and does not wipe or resize it
        managed = eng.cycle('running')
        self.assertEqual((managed['errors'], managed['opens'], managed['closes']), (0, 0, 0))
        self.assertEqual(eng.symbol_rows(managed['cycle_id'])['TVB/USDT']['group_no'], 1)
        self.need_long('TVB', 0.05)
        self.assertAlmostEqual(eng.trailing('TVB')['position_amount'], 0.05, places=9)
        self.assert_no_write()

    # ------------------------------------------------------------------ 04  D10
    def test_04_reset_symbol_refused_while_open_then_performed_when_flat(self):
        eng = self.eng
        self.need_long('TVC', 0.1)
        files = (eng.record_path('TVC'), eng.trailing_path('TVC'), D.dmr_state_path(eng.data_root, 'short', 'TVC/USDT'))
        before = [file_state(p) for p in files]
        self.assertTrue(all(before), 'record, trailing record and DMR value must exist before the reset')
        orders_before, trades_before = eng.count('order_event'), eng.count('trade')
        op_id, ack, finished = eng.run_command('reset_symbol', symbol='TVC/USDT')
        self.assertEqual(finished, 1)
        self.assertEqual((ack['kind'], ack['status'], ack['reason']), ('reset_symbol', 'refused', 'position_open'), ack)
        self.assertEqual([(e['symbol'], e['side'], e['result'], e['reason']) for e in ack['per_position']],
                         [('TVCUSDT', 'long', 'skipped', 'position_open')])
        self.assertAlmostEqual(ack['per_position'][0]['remaining_amount'], 0.1, places=9)
        self.assertEqual([file_state(p) for p in files], before, 'a refused reset changed a state file')
        self.need_long('TVC', 0.1)
        self.assertEqual((eng.count('order_event'), eng.count('trade')), (orders_before, trades_before))
        self.assertEqual(eng.count('position', "symbol = 'TVC/USDT'"), 1)
        self.assertEqual(eng.rows('SELECT status FROM command_log WHERE op_id = ?', (op_id,)), [{'status': 'refused'}])
        # the position disappears outside the engine (as when the exchange stop order fills): straight on the
        # dry book, not through the engine
        eng.pool.dry_book.create_market_order('TVC/USDT', 'sell', 0.1, None, {'positionSide': 'LONG'})
        self.assertNotIn(('TVC', 'long'), eng.book())
        self.assertIsNotNone(eng.record('TVC'))
        op_id, ack, finished = eng.run_command('reset_symbol', symbol='TVC/USDT')
        self.assertEqual(finished, 1)
        self.assertEqual((ack['status'], ack['reason'], ack['warnings']), ('ok', None, []), ack)
        self.assertEqual([(e['symbol'], e['side'], e['result'], e['reason'], e['remaining_amount'])
                          for e in ack['per_position']], [('TVCUSDT', 'long', 'already_flat', 'local_state_reset', 0.0)])
        self.assertIsNone(eng.record('TVC'))
        self.assertFalse(os.path.exists(files[0]))
        self.assertFalse((eng.trailing('TVC') or {}).get('has_position'))
        self.assertFalse(os.path.exists(files[2]), 'the DMR previous value survived the reset')
        self.assertNotIn('TVC/USDT', eng.held())
        self.assertEqual(eng.count('position', "symbol = 'TVC/USDT'"), 0)
        self.assertEqual(eng.count('order_event'), orders_before)            # a reset sends no order
        trades = eng.rows("SELECT * FROM trade WHERE symbol = 'TVC/USDT'")
        self.assertEqual([(t['side'], t['exit_reason'], t['pnl_is_estimate']) for t in trades], [('long', 'external', 1)])
        log = eng.rows('SELECT * FROM command_log WHERE op_id = ?', (op_id,))[0]
        self.assertEqual(log['status'], 'ok')
        self.assertEqual(json.loads(log['detail'])['snapshot']['position']['side'], 'long')   # kept for recovery
        # a symbol with no state at all, flat: performed, nothing to report
        _op, ack, finished = eng.run_command('reset_symbol', symbol='TVE/USDT')
        self.assertEqual((finished, ack['status'], ack['reason'], ack['per_position']), (1, 'ok', None, []))
        self.assert_no_write()

    # ------------------------------------------------------------------ 05  command files
    def test_05_command_file_handling(self):
        eng = self.eng
        self.need_long('TVD', 0.1)
        eng.refresh('running')
        commands = eng.paths['commands']
        orders_before, trades_before = eng.count('order_event'), eng.count('trade')
        # (a) not JSON; (b) JSON but an unknown kind; (c) expired; (d) interrupted; (e) a valid one
        def write(name, text):
            with open(os.path.join(commands, name), 'w', encoding='utf-8') as handle:
                handle.write(text)

        write('000900-tvbmalformed.json', '{"op_id": "tvbmalformed", "kind": "close_one", ')
        created = now_ms()
        write('000901-tvbbadkind.json', json.dumps({
            'op_id': 'tvbbadkind', 'kind': 'buy_now', 'symbol': 'TVDUSDT', 'side': 'long', 'fraction': None,
            'model': None, 'operator': 'tvb', 'created_ms': created, 'expires_ms': created + 60000}))
        expired_id, expired_path = eng.command('close_one', symbol='TVD/USDT', side='long', ttl_s=60,
                                               now_ms=lambda: now_ms() - 120000)
        interrupted_id, _path = eng.command('close_one', symbol='TVD/USDT', side='long')
        eng.ledger.log_command(interrupted_id, 'close_one')      # what a crash in the middle of the execution leaves
        self.assertEqual(eng.ledger.command_status(interrupted_id), 'received')
        inject_id, inject_path = eng.command('dry_inject_position', symbol='TVX/USDT', side='long', amount=0.5,
                                             entry_price=100.0)
        self.assertEqual([os.path.basename(p).split('-')[0] for p in (expired_path, _path, inject_path)],
                         ['000902', '000903', '000904'])
        self.assertEqual(eng.poll(), 5)
        acks = {name: eng.ack(name) for name in ('tvbmalformed', 'tvbbadkind', expired_id, interrupted_id, inject_id)}
        for name, ack in acks.items():
            self.assertIsNotNone(ack, 'no ack for %s' % name)
            self.assertEqual(sorted(ack), sorted(ACK_KEYS), name)
            self.assertEqual((ack['op_id'], ack['mode']), (name, 'dry'))
        self.assertEqual((acks['tvbmalformed']['status'], acks['tvbmalformed']['reason']), ('failed', 'malformed'))
        self.assertEqual((acks['tvbbadkind']['status'], acks['tvbbadkind']['reason'], acks['tvbbadkind']['warnings']),
                         ('failed', 'malformed', ['bad_field: kind']))
        self.assertEqual((acks[expired_id]['status'], acks[expired_id]['kind']), ('expired', 'close_one'))
        self.assertEqual((acks[interrupted_id]['status'], acks[interrupted_id]['reason']),
                         ('failed', 'interrupted_outcome_unknown'))
        self.assertEqual((acks[inject_id]['status'], acks[inject_id]['reason']), ('ok', None))
        # none of the three TVD commands was executed
        self.need_long('TVD', 0.1)
        self.assertEqual((eng.count('order_event'), eng.count('trade')), (orders_before, trades_before))
        self.assertAlmostEqual(eng.book()[('TVX', 'long')], 0.5, places=9)
        self.assertIsNone(eng.record('TVX'))
        statuses = {r['op_id']: r['status'] for r in eng.rows('SELECT op_id, status FROM command_log')}
        self.assertEqual([statuses.get(k) for k in ('tvbmalformed', 'tvbbadkind', expired_id, interrupted_id, inject_id)],
                         ['failed', 'failed', 'expired', 'failed', 'ok'])
        self.assertEqual(os.listdir(commands), ['done'])
        done = os.listdir(eng.paths['commands_done'])
        for name in ('000900-tvbmalformed.json', '000901-tvbbadkind.json', os.path.basename(expired_path)):
            self.assertIn(name, done)
        # (f) the same op_id again: never executed twice (a second execution would double the injected amount)
        ack_before = file_state(eng.ack_path(inject_id))
        duplicate = dict(H.read_json(os.path.join(eng.paths['commands_done'], os.path.basename(inject_path))))
        duplicate['created_ms'], duplicate['expires_ms'] = now_ms(), now_ms() + 60000
        write('000950-%s.json' % inject_id, json.dumps(duplicate))
        self.assertEqual(eng.poll(), 1)
        self.assertEqual(os.listdir(commands), ['done'])
        self.assertAlmostEqual(eng.book()[('TVX', 'long')], 0.5, places=9)
        self.assertEqual(file_state(eng.ack_path(inject_id)), ack_before, 'the ack of a finished command was rewritten')
        # ... and once more after the kernel has consumed (removed) the ack: the ledger still knows the op_id
        os.remove(eng.ack_path(inject_id))
        write('000951-%s.json' % inject_id, json.dumps(duplicate))
        self.assertEqual(eng.poll(), 1)
        self.assertEqual(os.listdir(commands), ['done'])
        self.assertAlmostEqual(eng.book()[('TVX', 'long')], 0.5, places=9)
        self.assertFalse(os.path.exists(eng.ack_path(inject_id)))
        self.assertEqual(eng.rows('SELECT status FROM command_log WHERE op_id = ?', (inject_id,)), [{'status': 'ok'}])
        # the interrupted one stays 'never re-executed' when its file shows up again
        again = dict(duplicate, op_id=interrupted_id, kind='close_one', symbol='TVDUSDT')
        write('000952-%s.json' % interrupted_id, json.dumps(again))
        self.assertEqual(eng.poll(), 1)
        self.need_long('TVD', 0.1)
        self.assertEqual(eng.poll(), 0)
        self.assert_no_write()

    # ------------------------------------------------------------------ 06  D18
    def test_06_switch_model_waits_for_the_running_cycle_later_commands_do_not(self):
        eng, sim = self.eng, self.eng.sim
        self.need_long('TVD', 0.1)
        self.assertEqual(D.engine_model(), 'm1')
        model_state_before = file_state(MODEL_STATE_FILE)
        sim.hold_symbols = {'TVHUSDT'}
        sim.reached.clear()
        sim.released.clear()
        eng.refresh('running')
        eng.arbiter.note_settings(eng.reader.read_settings())
        result = []
        cycle_thread = threading.Thread(target=lambda: result.append(eng.dispatcher.run_cycle(TF_SHORT)), name='tvb-cycle')
        cycle_thread.start()
        try:
            self.assertTrue(sim.reached.wait(60), 'the cycle never reached the held klines request')
            self.assertTrue(eng.dispatcher.engine_lock.locked())            # a cycle is running
            switch_id, switch_path = eng.command('switch_model', model='m2')
            close_id, close_path = eng.command('close_one', symbol='TVD/USDT', side='long')
            back_id, back_path = eng.command('switch_model', model='m1')
            started = time.monotonic()
            finished = eng.poll()
            poll_s = time.monotonic() - started
            # the close was executed although the cycle is still running; both model switches wait, in order
            self.assertEqual(finished, 1)
            self.assertTrue(cycle_thread.is_alive())
            close_ack = eng.ack(close_id)
            self.assertEqual((close_ack['status'], close_ack['per_position'][0]['result']), ('ok', 'closed'), close_ack)
            self.assertIsNone(eng.record('TVD'))
            self.assertNotIn(('TVD', 'long'), eng.book())
            self.assertFalse(os.path.exists(close_path))
            for op_id, path in ((switch_id, switch_path), (back_id, back_path)):
                self.assertTrue(os.path.isfile(path), 'a deferred switch_model file was removed')
                self.assertIsNone(eng.ack(op_id))
                self.assertIsNone(eng.ledger.command_status(op_id))     # not even 'received': it will run later
            self.assertEqual((D.engine_model(), eng.state('model')), ('m1', 'm1'))
            self.assertLess(poll_s, 20)
            self.measured['d18_poll_s_while_cycle_runs'] = round(poll_s, 3)
            self.assertEqual(eng.poll(), 0)                                 # still deferred, nothing new
        finally:
            sim.released.set()
            cycle_thread.join(120)
            sim.hold_symbols = set()
        self.assertFalse(cycle_thread.is_alive())
        summary = result[0]
        eng.summaries.append(summary)
        self.assertEqual((summary['errors'], summary['note']), (0, None), summary)
        self.assertEqual(eng.symbol_rows(summary['cycle_id'])['TVH/USDT']['error'], None)
        # the cycle is over: the next poll executes both switches in file order (m1 -> m2 -> m1)
        self.assertEqual(eng.poll(), 2)
        acks = [eng.ack(switch_id), eng.ack(back_id)]
        self.assertEqual([(a['kind'], a['status'], a['reason']) for a in acks], [('switch_model', 'ok', None)] * 2)
        self.assertLessEqual(acks[0]['finished_ms'], acks[1]['finished_ms'])
        log = eng.rows('SELECT op_id, status, detail FROM command_log WHERE op_id IN (?, ?) ORDER BY received_ms, finished_ms',
                       (switch_id, back_id))
        self.assertEqual([json.loads(r['detail'])['model'] for r in log if r['op_id'] == switch_id], ['m2'])
        self.assertEqual([json.loads(r['detail'])['model'] for r in log if r['op_id'] == back_id], ['m1'])
        self.assertEqual((D.engine_model(), eng.state('model')), ('m1', 'm1'))
        self.assertEqual(os.listdir(eng.paths['commands']), ['done'])
        self.assertEqual(file_state(MODEL_STATE_FILE), model_state_before)   # D4: dry never writes the model file
        self.assert_no_write()

    # ------------------------------------------------------------------ 07  D18
    def test_07_close_is_not_blocked_by_gate_rate_limit_or_weight_budget(self):
        eng = self.eng
        self.need_long('TVB', 0.05)
        old_stop_id = str(eng.trailing('TVB')['binance_stop_order_id'])
        eng.refresh('stopped')                                              # 1. the open gate is closed
        self.assertEqual(eng.reader.read_settings().gate, 'stopped')
        now = now_ms()
        eng.pool.rate.note_limit(now, 600)                                  # 2. rate-limit cooldown is active
        self.assertTrue(eng.pool.rate.limited(now_ms()))
        self.budget.spend(multi_cfg.WEIGHT_BUDGET_PER_MIN * 3, now, block=False)    # 3. the weight window is full
        self.assertGreaterEqual(self.budget.used(now_ms()), multi_cfg.WEIGHT_BUDGET_PER_MIN * 3)
        try:
            # sensitivity: in this state an ordinary (blocking) read on a cycle client IS delayed
            client = eng.pool.client_for_thread()
            client.set_context(None, None, None, non_blocking=False)
            del self.sleeps.calls[:]
            client.fetch_ticker('TVB/USDT')
            self.assertGreater(len(self.sleeps.calls), 0, 'a full weight budget does not delay ordinary reads')
            del self.sleeps.calls[:]
            orders_before = eng.count('order_event')
            started = time.monotonic()
            op_id, ack, finished = eng.run_command('close_one', symbol='TVB/USDT', side='long')
            elapsed = time.monotonic() - started
            self.measured['d18_close_under_limits_s'] = round(elapsed, 3)
            self.assertEqual(finished, 1)
            self.assertEqual((ack['status'], ack['reason']), ('ok', None), ack)
            entry = ack['per_position'][0]
            self.assertEqual((entry['symbol'], entry['side'], entry['result'], entry['remaining_amount']),
                             ('TVBUSDT', 'long', 'closed', 0.0))
            self.assertEqual(self.sleeps.calls, [], 'the weight budget delayed a closing command')
            self.assertLess(elapsed, 10)
            orders = eng.rows('SELECT * FROM order_event ORDER BY id')[orders_before:]
            self.assertEqual([(o['symbol'], o['category'], o['reason'], o['result'], o['error']) for o in orders], [
                ('TVB/USDT', 'close', 'web_command', 'dry', None), ('TVB/USDT', 'stop_cancel', 'web_command', 'dry', None)])
            self.assertAlmostEqual(orders[0]['req_amount'], 0.05, places=9)     # the remaining half of step 03
            self.assertEqual(str(orders[1]['exchange_order_id']), old_stop_id)
            self.assertIsNone(eng.record('TVB'))
            self.assertNotIn(('TVB', 'long'), eng.book())
            self.assertEqual(eng.pool.dry_book.snapshot()['open_stops'], 0)
            self.assertEqual(eng.held(), set())
            self.assertTrue(eng.pool.rate.limited(now_ms()))                    # the cooldown was not cleared by it
        finally:
            eng.pool.rate.until_ms = 0          # fixture: end the cooldown so that step 08 can run cycles
        self.assert_no_write()

    # ------------------------------------------------------------------ 08  TV-26
    def test_08_close_all_closes_every_held_symbol_and_lists_the_untracked_one(self):
        eng = self.eng
        self.assertEqual(eng.held(), set(), 'scenario step missing: positions left over from earlier steps')
        self.assertEqual(eng.book(), {('TVX', 'long'): 0.5}, 'scenario step missing: the injected TVX position')
        seeded = eng.arm_and_seed(self.LISTED)                              # closed symbols lost their DMR value
        self.assertEqual((seeded['errors'], seeded['opens']), (0, 0))
        eng.cross_up('TVA', 'TVC', 'TVD')
        opened = eng.cycle('running')
        self.assertEqual((opened['errors'], opened['opens']), (0, 3), opened)
        self.assertEqual(eng.held(), {'TVA/USDT', 'TVC/USDT', 'TVD/USDT'})
        untracked = json.loads(eng.rows('SELECT untracked_positions FROM account_snapshot ORDER BY id DESC LIMIT 1')[0][
            'untracked_positions'])
        self.assertEqual([(u['symbol'], u['side']) for u in untracked], [('TVX/USDT', 'long')])
        orders_before, trades_before = eng.count('order_event'), eng.count('trade')
        eng.refresh('stopped')                                              # closing does not need the open gate
        op_id, ack, finished = eng.run_command('close_all')
        self.assertEqual(finished, 1)
        self.assertEqual(sorted(ack), sorted(ACK_KEYS))
        self.assertEqual((ack['kind'], ack['status'], ack['reason'], ack['mode'], ack['warnings']),
                         ('close_all', 'ok', None, 'dry', []), ack)
        self.assertEqual([(e['symbol'], e['side'], e['result'], e['reason']) for e in ack['per_position']], [
            ('TVAUSDT', 'long', 'closed', None), ('TVCUSDT', 'long', 'closed', None), ('TVDUSDT', 'long', 'closed', None),
            ('TVXUSDT', 'long', 'skipped', 'no_engine_record')])
        for entry in ack['per_position'][:3]:
            self.assertTrue(entry['order_id'], entry)
            self.assertEqual(entry['remaining_amount'], 0.0)
        self.assertEqual((ack['per_position'][3]['order_id'], ack['per_position'][3]['remaining_amount']), (None, 0.5))
        orders = eng.rows('SELECT * FROM order_event ORDER BY id')[orders_before:]
        self.assertEqual([(o['symbol'], o['category'], o['side'], o['position_side'], o['reason'], o['result'], o['error'])
                          for o in orders],
                         [(b + '/USDT', 'close', 'sell', 'LONG', 'close_all', 'dry', None) for b in ('TVA', 'TVC', 'TVD')])
        self.assertEqual([str(o['exchange_order_id']) for o in orders],
                         [str(e['order_id']) for e in ack['per_position'][:3]])
        trades = eng.rows('SELECT * FROM trade ORDER BY id')[trades_before:]
        self.assertEqual([(t['symbol'], t['side'], t['exit_reason']) for t in trades],
                         [(b + '/USDT', 'long', 'close_all') for b in ('TVA', 'TVC', 'TVD')])
        self.assertEqual(eng.held(), set())
        self.assertEqual(eng.rows('SELECT * FROM position'), [])
        self.assertEqual(eng.book(), {('TVX', 'long'): 0.5})                # D19: the untracked position is not touched
        self.assertEqual(eng.rows('SELECT status FROM command_log WHERE op_id = ?', (op_id,)), [{'status': 'ok'}])
        # nothing held: close_all is still answered, listing only the untracked position
        _op, ack, finished = eng.run_command('close_all')
        self.assertEqual((finished, ack['status']), (1, 'ok'))
        self.assertEqual([(e['symbol'], e['result']) for e in ack['per_position']], [('TVXUSDT', 'skipped')])
        self.assert_no_write()

    # ------------------------------------------------------------------ 08b  TV-26, mixed outcome
    def test_08b_close_all_reports_each_position_and_is_partial_when_one_fails(self):
        """Two held symbols. The account amount of TVC is made smaller than the engine's record (as after a
        manual reduction outside the engine): the original close function sends the RECORDED amount, the
        account rejects it (ReduceOnly, -2022). close_all must still close TVA, report TVC as failed with what
        is left, list TVX as skipped, and answer 'partial'."""
        eng = self.eng
        self.assertEqual(eng.held(), set(), 'scenario step missing')
        seeded = eng.arm_and_seed(self.LISTED)
        self.assertEqual((seeded['errors'], seeded['opens']), (0, 0))
        eng.cross_up('TVA', 'TVC')
        opened = eng.cycle('running')
        self.assertEqual((opened['errors'], opened['opens']), (0, 2), opened)
        self.need_long('TVA', 0.1)
        self.need_long('TVC', 0.1)
        eng.pool.dry_book.create_market_order('TVC/USDT', 'sell', 0.04, None, {'positionSide': 'LONG'})   # outside the engine
        left = eng.book()[('TVC', 'long')]
        self.assertAlmostEqual(left, 0.06, places=9)
        record_before = file_state(eng.record_path('TVC'))
        orders_before, trades_before = eng.count('order_event'), eng.count('trade')
        op_id, ack, finished = eng.run_command('close_all')
        self.assertEqual(finished, 1)
        self.assertEqual((ack['kind'], ack['status'], ack['reason'], ack['mode']),
                         ('close_all', 'partial', 'some_positions_not_closed', 'dry'), ack)
        self.assertEqual([(e['symbol'], e['side'], e['result'], e['reason']) for e in ack['per_position']], [
            ('TVAUSDT', 'long', 'closed', None), ('TVCUSDT', 'long', 'failed', 'close_order_not_submitted'),
            ('TVXUSDT', 'long', 'skipped', 'no_engine_record')])
        closed, failed, skipped = ack['per_position']
        self.assertTrue(closed['order_id'])
        self.assertEqual((closed['remaining_amount'], failed['order_id'], skipped['remaining_amount']), (0.0, None, 0.5))
        self.assertAlmostEqual(failed['remaining_amount'], left, places=12)
        orders = eng.rows('SELECT * FROM order_event ORDER BY id')[orders_before:]
        self.assertEqual([(o['symbol'], o['category'], o['reason'], o['result'], o['error'] is None) for o in orders], [
            ('TVA/USDT', 'close', 'close_all', 'dry', True), ('TVC/USDT', 'close', 'close_all', 'dry', False)])
        self.assertIn('-2022', orders[1]['error'])
        self.assertEqual((orders[1]['req_amount'], orders[1]['filled']), (0.1, None))
        # the failed one keeps its record and its ledger row; the closed one is gone; one trade row only
        self.assertEqual(file_state(eng.record_path('TVC')), record_before)
        self.assertEqual(eng.held(), {'TVC/USDT'})
        self.assertEqual([p['symbol'] for p in eng.rows('SELECT symbol FROM position')], ['TVC/USDT'])
        trades = eng.rows('SELECT * FROM trade ORDER BY id')[trades_before:]
        self.assertEqual([(t['symbol'], t['exit_reason']) for t in trades], [('TVA/USDT', 'close_all')])
        self.assertEqual(eng.book(), {('TVC', 'long'): left, ('TVX', 'long'): 0.5})
        self.assertEqual(eng.rows('SELECT status FROM command_log WHERE op_id = ?', (op_id,)), [{'status': 'partial'}])
        # leave the scenario as step 09 expects it: the rest of TVC goes outside, then the local state is reset
        eng.pool.dry_book.create_market_order('TVC/USDT', 'sell', left, None, {'positionSide': 'LONG'})
        _op, ack, finished = eng.run_command('reset_symbol', symbol='TVC/USDT')
        self.assertEqual((finished, ack['status'], ack['reason']), (1, 'ok', None), ack)
        self.assertEqual(eng.held(), set())
        self.assertEqual(eng.book(), {('TVX', 'long'): 0.5})
        self.assert_no_write()

    # ------------------------------------------------------------------ 09  TV-28
    def test_09_dry_mode_sends_no_write_and_refuses_a_keyed_client(self):
        eng, sim = self.eng, self.eng.sim
        orders = eng.rows('SELECT symbol, category, result, mode, error FROM order_event')
        categories = {}
        for order in orders:
            categories[order['category']] = categories.get(order['category'], 0) + 1
        self.measured['tv28'] = {'order_events': categories, 'sim': sim.summary()}
        # the scenario above really did all four kinds of write, several commands and a stop order ...
        for category in ('open', 'close', 'stop_place', 'stop_cancel'):
            self.assertGreater(categories.get(category, 0), 0, category)
        self.assertGreaterEqual(eng.count('command_log', "status = 'ok'"), 8)
        self.assertGreaterEqual(eng.count('trade'), 7)
        # ... every one of them is marked as a rehearsal in the wrapper's record ...
        self.assertEqual({(o['result'], o['mode']) for o in orders}, {('dry', 'dry')})
        # (the only order with an error text is the one the dry book rejected on purpose in step 08b)
        self.assertEqual([(o['symbol'], o['category']) for o in orders if o['error']], [('TVC/USDT', 'close')])
        # ... and none reached the transport: no non-GET request, no signed request, nothing unhandled
        self.assert_no_write()
        self.assertEqual(sim.unhandled, [])
        counts = sim.summary()['counts']
        self.assertEqual({key.split(' ')[0] for key in counts}, {'GET'}, counts)
        self.assertEqual({key.split(' ')[1].rsplit('/', 1)[-1] for key in counts} - {'klines', 'time', '24hr'}, set())
        self.assertEqual(sim.factory_calls, [False] * eng.pool_size)
        self.assertTrue(all(not c.apiKey and not c.secret for c in sim.clients))
        self.assertEqual(NETWORK, [], 'a connection was attempted')
        self.assertEqual(eng.state('ledger_errors') or '0', '0')
        # ExchangePool.start refuses a client that carries credentials in dry mode, before any request
        other = sim_multi.MultiSim(('TVA',))
        pool = ExchangePool('dry', 2, None, lambda: 1000.0, None, lambda with_keys: other.make_client(with_keys=True))
        with self.assertRaises(RuntimeError):
            pool.start()
        self.assertEqual((other.requests, other.writes, other.signed), ([], [], 0))
        with self.assertRaises(RuntimeError):
            pool.client_for_thread()                                        # no usable client was kept


# ====================================================================================================== TV-27
class P2B4RestartGate(unittest.TestCase):
    """TV-27 + D15. Control files come from the real stub (StubServer.tick). An engine is stopped and a new
    one started on the same bridge directory and the same dry state ("restart"): new boot id in the pointer
    file. The kernel rule (here: the stub) puts the gate back to stopped; and even before the kernel reacts,
    the restarted engine denies every open until it has read a fresh 'stopped' once."""
    maxDiff = None
    BASES = ('RSA', 'RSB', 'RSC', 'RSD', 'RSE')

    @classmethod
    def setUpClass(cls):
        cls.notices = []
        cls.bridge = os.path.join(EV, 'restart', 'bridge')
        cls.sim = sim_multi.MultiSim(cls.BASES)
        cls.stub = control_stub.StubServer(cls.bridge, symbols=[b + 'USDT' for b in cls.BASES], log=cls.notices.append)
        cls.engines = []

    @classmethod
    def tearDownClass(cls):
        for eng in cls.engines:
            if eng.started and not getattr(eng, 'closed', False):
                eng.close({'stub_notices': cls.notices})

    def new_engine(self, name, reset_state):
        eng = Engine('restart', self.BASES, sim=self.sim, reset_state=reset_state,
                     refresh=lambda gate: self.stub.tick())
        eng.root = os.path.join(EV, 'restart')              # both engines share the bridge directory
        eng.bridge = self.bridge
        eng.label = name
        self.engines.append(eng)
        return eng.start()

    def stop_engine(self, eng):
        eng.close({'stub_notices': list(self.notices), 'label': eng.label})
        eng.closed = True

    def set_gate(self, gate):
        control_stub.update_overrides(self.bridge, control_stub.parse_assignments(['gate=%s' % gate]))

    def test_01_restart_forces_gate_stopped_and_engine_denies_until_armed(self):
        sim, stub = self.sim, self.stub
        self.assertEqual(stub.tick()['settings']['gate'], 'stopped')
        first = self.new_engine('first', reset_state=True)
        boot_first = H.read_json(first.paths['pointer'])['boot_id']
        self.assertEqual(boot_first, first.boot_id)
        seeded = first.arm_and_seed()                       # refresh = stub.tick(): sees the first boot id
        self.assertEqual((seeded['symbols'], seeded['errors'], seeded['opens']), (5, 0, 0))
        self.assertEqual(first.state('gate_armed'), '1')
        self.assertEqual(H.read_json(first.paths['stub_overrides'])['engine_boot_id'], boot_first)
        self.set_gate('running')
        first.cross_up('RSA')
        opened = first.cycle()
        self.assertEqual((opened['errors'], opened['opens']), (0, 1), opened)
        self.assertEqual(first.held(), {'RSA/USDT'})
        self.assertEqual(H.read_json(first.paths['settings'])['gate'], 'running')
        self.stop_engine(first)

        # ---- restart: the kernel has not noticed yet, the settings on disk still say 'running' and are fresh
        notices_before = len(self.notices)
        second = self.new_engine('second', reset_state=False)
        self.assertNotEqual(second.boot_id, boot_first)
        self.assertEqual(H.read_json(second.paths['pointer'])['boot_id'], second.boot_id)
        self.assertEqual((second.start_settings.gate, second.start_settings.fresh), ('running', True))
        self.assertEqual(second.state('gate_armed'), '0')
        second.cross_up('RSB')
        denied = second.cycle(refresh=False)                # no stub tick: only 'running' has been seen
        self.assertEqual((denied['symbols'], denied['errors'], denied['opens'], denied['closes']), (5, 0, 0, 0), denied)
        rows = second.symbol_rows(denied['cycle_id'])
        self.assertEqual((rows['RSB/USDT']['signal'], rows['RSB/USDT']['action'], rows['RSB/USDT']['permit'],
                          rows['RSB/USDT']['permit_reason']), ('LONG', 'none', 'denied', 'gate_closed'))
        gate_events = second.rows("SELECT symbol, reason, detail FROM gate_event WHERE cycle_id = ?", (denied['cycle_id'],))
        self.assertEqual(gate_events, [{'symbol': 'RSB/USDT', 'reason': 'gate_closed', 'detail': 'not_armed'}])
        self.assertEqual(second.state('gate_armed'), '0')
        self.assertIsNone(second.record('RSB'))
        # the position opened before the restart is still managed (group 1), not wiped
        self.assertEqual((rows['RSA/USDT']['group_no'], rows['RSA/USDT']['error']), (1, None))
        self.assertEqual(second.record('RSA')['side'], 'long')
        self.assertEqual(second.held(), {'RSA/USDT'})

        # ---- the kernel rule: the stub's next tick sees the new boot id and writes gate=stopped, unasked
        written = stub.tick()
        self.assertEqual(written['settings']['gate'], 'stopped')
        overrides = H.read_json(second.paths['stub_overrides'])
        self.assertEqual((overrides['values']['gate'], overrides['engine_boot_id']), ('stopped', second.boot_id))
        self.assertTrue(any(second.boot_id in text for text in self.notices[notices_before:]), self.notices)
        self.assertEqual(stub.tick()['settings']['gate'], 'stopped')        # and it stays stopped
        second.cross_up('RSC')
        still = second.cycle(refresh=False)
        self.assertEqual(second.state('gate_armed'), '1')                   # a fresh 'stopped' was read: armed
        row = second.symbol_rows(still['cycle_id'])['RSC/USDT']
        self.assertEqual((row['signal'], row['action'], row['permit'], row['permit_reason']),
                         ('LONG', 'none', 'denied', 'gate_closed'))
        self.assertEqual(second.rows("SELECT detail FROM gate_event WHERE cycle_id = ? AND symbol = 'RSC/USDT'",
                                     (still['cycle_id'],)), [{'detail': 'gate=stopped'}])
        self.assertEqual(second.held(), {'RSA/USDT'})

        # ---- only an explicit `set gate=running` reopens it; then the armed engine opens again
        self.set_gate('running')
        second.cross_up('RSD')
        reopened = second.cycle()
        self.assertEqual(H.read_json(second.paths['settings'])['gate'], 'running')
        self.assertEqual((reopened['errors'], reopened['opens']), (0, 1), reopened)
        row = second.symbol_rows(reopened['cycle_id'])['RSD/USDT']
        self.assertEqual((row['action'], row['permit']), ('open', 'granted'))
        self.assertEqual(second.held(), {'RSA/USDT', 'RSD/USDT'})
        self.assertEqual((sim.writes, sim.signed), ([], 0))
        # leave nothing held
        _op, ack, _n = second.run_command('close_all')
        self.assertEqual(ack['status'], 'ok', ack)
        self.assertEqual(second.held(), set())
        self.stop_engine(second)

    def test_02_a_set_before_the_stub_has_seen_the_new_boot_id_is_overwritten(self):
        """Stub only: `set gate=running` issued after an engine start but before the stub's next tick does not
        survive that tick (the gate must be opened AFTER the kernel has registered the restart)."""
        bridge = os.path.join(EV, 'restart', 'bridge_stub_only')
        stub = control_stub.StubServer(bridge, gate='running', symbols=['RSAUSDT'], log=lambda text: None)
        self.assertEqual(stub.tick()['settings']['gate'], 'running')        # no engine yet: the start value
        write_pointer(bridge, 'dry', os.path.join(bridge, 'engine_dry.sqlite'), 'boot-one', 1, None)
        control_stub.update_overrides(bridge, control_stub.parse_assignments(['gate=running']))
        self.assertEqual(stub.tick()['settings']['gate'], 'stopped')
        control_stub.update_overrides(bridge, control_stub.parse_assignments(['gate=running']))
        self.assertEqual(stub.tick()['settings']['gate'], 'running')
        self.assertEqual(stub.tick()['settings']['gate'], 'running')        # same boot id: nothing forced
        write_pointer(bridge, 'dry', os.path.join(bridge, 'engine_dry.sqlite'), 'boot-two', 2, None)
        after = stub.tick()['settings']
        self.assertEqual(after['gate'], 'stopped')
        self.assertIs(after['live_confirm'], False)
        # a second stub process (kernel restart) on the same directory keeps what it finds
        other = control_stub.StubServer(bridge, gate='running', symbols=['RSAUSDT'], log=lambda text: None)
        self.assertEqual(other.tick()['settings']['gate'], 'stopped')


# ====================================================================================================== TV-30
class P2B5ModeResolution(unittest.TestCase):
    """TV-30 / D1 on the STAGED entry, in-process: bit_multi_main.main(argv). Every refusal must return exit
    code 2 before any exchange client is built and before a ledger or pointer file exists. The client factory
    given to main() raises, so even a wrongly accepted live start could not get a client."""
    BASES = ('MRA', 'MRB')

    @classmethod
    def setUpClass(cls):
        cls.dir = os.path.join(EV, 'mode')
        cls.results = []
        cls.factory_calls = []

    @classmethod
    def tearDownClass(cls):
        write_json(os.path.join(cls.dir, 'summary.json'), {'results': cls.results})

    def refusing_factory(self, with_keys):
        self.factory_calls.append(with_keys)
        raise RuntimeError('TV-30: no exchange client may be built on a refused start')

    def bridge_with(self, name, settings):
        bridge = os.path.join(self.dir, name)
        if settings is not None:
            path = os.path.join(bridge, 'control', 'settings.json')
            if isinstance(settings, str):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, 'w', encoding='utf-8') as handle:
                    handle.write(settings)
            else:
                write_json(path, settings)
            write_json(os.path.join(bridge, 'control', 'watchlist.json'), watchlist_doc(self.BASES, now_ms() - 1000))
        return bridge

    def run_main(self, name, argv, settings):
        bridge = self.bridge_with(name, settings)
        cwd, threads = os.getcwd(), set(threading.enumerate())
        code = M.main(list(argv) + ['--bridge-dir', bridge], client_factory=self.refusing_factory)
        self.results.append({'case': name, 'argv': list(argv), 'exit': code})
        self.assertEqual(os.getcwd(), cwd)
        self.assertEqual([t.name for t in set(threading.enumerate()) - threads if t.is_alive()], [])
        return code, bridge

    def assert_refused(self, name, argv, settings):
        code, bridge = self.run_main(name, argv, settings)
        self.assertEqual(code, M.EXIT_REFUSED, name)
        self.assertEqual(code, 2)
        self.assertEqual(self.factory_calls, [], '%s: a client was built although the start was refused' % name)
        for leftover in ('engine.sqlite', 'engine_dry.sqlite', 'engine_current.json'):
            self.assertFalse(os.path.exists(os.path.join(bridge, leftover)), '%s: %s was created' % (name, leftover))
        with single_instance(multi_cfg.LOCK_NAME):          # the lock was released
            pass

    @staticmethod
    def live_ok(**fields):
        """Settings that satisfy every condition of D1."""
        doc = settings_doc('stopped', 7, live_confirm=True, kernel_boot_id='kernel-7f3a-1764700000000')
        doc.update(fields)
        return doc

    def test_01_all_conditions_met_resolves_live_function_level_only(self):
        """The positive case is checked on resolve_mode only - the entry is never started in live mode."""
        bridge = self.bridge_with('all_met', self.live_ok())
        settings = ControlReader(bridge, None).read_settings()
        self.assertTrue(settings.ok and settings.fresh and settings.live_confirm)
        self.assertEqual(M.resolve_mode('live', settings), ('live', None))
        self.assertEqual(M.resolve_mode('dry', settings), ('dry', None))    # confirmation alone never means live
        self.assertEqual(M.resolve_mode(None, settings), ('dry', None))

    def test_02_mode_live_without_live_confirm(self):
        self.assert_refused('no_confirm', ['--mode', 'live'], self.live_ok(live_confirm=False))

    def test_03_mode_live_with_stub_kernel_boot_id(self):
        self.assert_refused('stub_id', ['--mode', 'live'], self.live_ok(kernel_boot_id='stub-4242-1764700000000'))

    def test_04_mode_live_with_stale_settings(self):
        stale = now_ms() - (multi_cfg.SETTINGS_STALE_S + 1) * 1000
        self.assert_refused('stale', ['--mode', 'live'], self.live_ok(written_ms=stale))
        ahead = now_ms() + (multi_cfg.CLOCK_SKEW_TOLERANCE_S + 30) * 1000
        self.assert_refused('written_in_future', ['--mode', 'live'], self.live_ok(written_ms=ahead))

    def test_05_mode_live_with_missing_or_malformed_settings(self):
        self.assert_refused('missing', ['--mode', 'live'], None)
        self.assert_refused('not_json', ['--mode', 'live'], '{"written_ms": ')
        incomplete = self.live_ok()
        del incomplete['leverage_cap']
        self.assert_refused('key_missing', ['--mode', 'live'], incomplete)
        self.assert_refused('confirm_not_bool', ['--mode', 'live'], self.live_ok(live_confirm='true'))

    def test_06_run_once_and_max_cycles_are_rejected_with_mode_live(self):
        """Even with settings that satisfy D1 completely: the argument rule alone refuses."""
        self.assert_refused('run_once', ['--mode', 'live', '--run-once'], self.live_ok())
        self.assert_refused('run_once_tf', ['--mode', 'live', '--run-once', '--timeframe', '30m'], self.live_ok())
        self.assert_refused('max_cycles', ['--mode', 'live', '--max-cycles', '1'], self.live_ok())
        self.assert_refused('unknown_mode', ['--mode', 'real'], self.live_ok())

    def test_07_live_confirm_without_mode_live_runs_dry(self):
        sim = sim_multi.MultiSim(self.BASES)
        for base in self.BASES:
            sim.set_path(base + 'USDT', TF_SHORT, 'down')
        bridge = self.bridge_with('confirm_only', self.live_ok())
        code = M.main(['--run-once', '--timeframe', TF_SHORT, '--bridge-dir', bridge], client_factory=sim.client_factory)
        self.results.append({'case': 'confirm_only', 'exit': code, 'sim': sim.summary()})
        self.assertEqual(code, M.EXIT_OK)
        pointer = H.read_json(os.path.join(bridge, 'engine_current.json'))
        self.assertEqual((pointer['mode'], pointer['db_file']), ('dry', 'engine_dry.sqlite'))
        self.assertFalse(os.path.exists(os.path.join(bridge, 'engine.sqlite')), 'a live ledger was created')
        self.assertTrue(sim.factory_calls and not any(sim.factory_calls), 'a keyed client was requested')
        self.assertTrue(all(not c.apiKey and not c.secret for c in sim.clients))
        self.assertEqual((sim.writes, sim.signed), ([], 0))
        uri = 'file:%s?mode=ro' % urllib.parse.quote(os.path.join(bridge, 'engine_dry.sqlite'))
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            state = dict(conn.execute('SELECT key, value FROM engine_state').fetchall())
            cycles = conn.execute('SELECT mode, symbols, errors FROM cycle').fetchall()
        finally:
            conn.close()
        self.assertEqual(state['mode'], 'dry')
        self.assertEqual(cycles, [('dry', 2, 0)])
        self.assertEqual(self.factory_calls, [])

    def test_08_live_start_is_refused_with_exit_3_when_legacy_locks_cannot_be_observed(self):
        """Contract section 17: every condition of D1 is met, but /proc/locks cannot be read, so nobody can
        tell whether a legacy trading entry is running -> exit 3, before a client, ledger or pointer exists.
        FIXTURE: the staged module's path constant is pointed at a file that does not exist."""
        self.assertTrue(M.legacy_locks_observable())                        # on this host it is readable
        bridge = self.bridge_with('locks_unobservable', self.live_ok())
        settings = ControlReader(bridge, None).read_settings()
        self.assertEqual(M.resolve_mode('live', settings), ('live', None))  # D1 alone would allow it
        missing = os.path.join(self.dir, 'no_such_proc_locks')
        cwd, threads = os.getcwd(), set(threading.enumerate())
        output = io.StringIO()
        original = M._PROC_LOCKS
        M._PROC_LOCKS = missing
        try:
            self.assertFalse(M.legacy_locks_observable())
            self.assertEqual(M.legacy_lock_holders(), {})                   # "nobody" - but it cannot be known
            with contextlib.redirect_stdout(output):
                code = M.main(['--mode', 'live', '--bridge-dir', bridge], client_factory=self.refusing_factory)
        finally:
            M._PROC_LOCKS = original
        self.results.append({'case': 'locks_unobservable', 'exit': code, 'output': output.getvalue()[-300:]})
        self.assertEqual((code, M.EXIT_LOCKED), (3, 3), output.getvalue())
        self.assertIn(missing, output.getvalue())                           # the message names what could not be read
        self.assertEqual(self.factory_calls, [], 'a client was built although the start was refused')
        for leftover in ('engine.sqlite', 'engine_dry.sqlite', 'engine_current.json'):
            self.assertFalse(os.path.exists(os.path.join(bridge, leftover)), leftover)
        self.assertFalse(os.path.exists(missing))
        self.assertEqual(os.getcwd(), cwd)
        self.assertEqual([t.name for t in set(threading.enumerate()) - threads if t.is_alive()], [])
        with single_instance(multi_cfg.LOCK_NAME):                          # the lock was released
            pass
        self.assertTrue(M.legacy_locks_observable())

    def test_09_dry_start_with_unobservable_legacy_locks_only_warns(self):
        """The same blind spot in dry mode: the engine starts (exit 0), the self-check item single_instance
        fails (its own lock is not visible either), so nothing is opened."""
        sim = sim_multi.MultiSim(self.BASES)
        for base in self.BASES:
            sim.set_path(base + 'USDT', TF_SHORT, 'down')
        bridge = self.bridge_with('locks_unobservable_dry', self.live_ok())
        original = M._PROC_LOCKS
        M._PROC_LOCKS = os.path.join(self.dir, 'no_such_proc_locks')
        try:
            code = M.main(['--run-once', '--timeframe', TF_SHORT, '--bridge-dir', bridge],
                          client_factory=sim.client_factory)
        finally:
            M._PROC_LOCKS = original
        self.results.append({'case': 'locks_unobservable_dry', 'exit': code, 'sim': sim.summary()})
        self.assertEqual(code, M.EXIT_OK)
        self.assertEqual(H.read_json(os.path.join(bridge, 'engine_current.json'))['mode'], 'dry')
        uri = 'file:%s?mode=ro' % urllib.parse.quote(os.path.join(bridge, 'engine_dry.sqlite'))
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            state = dict(conn.execute('SELECT key, value FROM engine_state').fetchall())
            cycles = conn.execute('SELECT mode, symbols, errors, opens FROM cycle').fetchall()
        finally:
            conn.close()
        items = json.loads(state['selfcheck'])
        self.assertFalse(items['single_instance']['ok'])
        self.assertTrue(items['legacy_locks']['ok'])                        # dry: a remark only (D3)
        self.assertEqual(cycles, [('dry', 2, 0, 0)])
        self.assertEqual((sim.writes, sim.signed), ([], 0))
        self.assertEqual(self.factory_calls, [])


# ====================================================================================================== D11 / C2
class P2B6ClaimedPartialClose(unittest.TestCase):
    """One dry engine. DCL is on the list; DCA, DCB, DCC are markets that are not (model 2 takes them over).

      01 switch_model m2 by command; three "external" LONG positions of 0.3 / 0.3 / 0.5 are injected and taken
         over by the ORIGINAL claim code in the next cycle
      02 C2  partial_close 0.5 of the claimed 0.3: the record says exactly 0.15; a full close leaves the book flat
      03 C2  partial_close 0.33 of 0.3 (0.099 filled): record == account amount, a multiple of the amount step;
             a full close leaves the book flat (binary 0.3 - 0.099 = 0.20099999999999998 would be cut to 0.200
             by the exchange's amount precision and leave 0.001 behind)
      04     eight command files that cannot be parsed / read, then a valid close_all: the valid one still runs
      05     switch_model back to m1; the model file was never written; nothing reached the transport
    """
    maxDiff = None
    BASES = ('DCL', 'DCA', 'DCB', 'DCC')

    @classmethod
    def setUpClass(cls):
        cls.eng = Engine('decimal', cls.BASES, listed=('DCL',))
        cls.measured = {}
        cls.eng.start()

    @classmethod
    def tearDownClass(cls):
        eng = cls.eng
        try:
            if eng.started:
                for (base, side), contracts in eng.book().items():
                    eng.pool.dry_book.create_market_order(
                        base + '/USDT', 'sell' if side == 'long' else 'buy', contracts, None,
                        {'positionSide': side.upper()})
            fs.load_model_preset(fs.RunningModel.ORIGINAL, persist=False)   # fixture: memory back to model 1
        finally:
            eng.close({'measured': cls.measured})

    def need_claimed(self, base, amount):
        record = self.eng.record(base)
        self.assertIsNotNone(record, 'scenario step missing: %s is not held' % base)
        self.assertEqual((record['side'], record.get('source')), ('long', 'CLAIMED'))
        self.assertEqual(record['amount'], amount)
        self.assertAlmostEqual(self.eng.book().get((base, 'long'), 0.0), amount, places=12)

    def close_whole(self, base, amount):
        """close_one on the rest; the account must be flat afterwards, with no remainder of any size."""
        eng = self.eng
        orders_before = eng.count('order_event')
        _op, ack, finished = eng.run_command('close_one', symbol=base + '/USDT', side='long')
        self.assertEqual((finished, ack['status'], ack['reason'], ack['warnings']), (1, 'ok', None, []), ack)
        entry = ack['per_position'][0]
        self.assertEqual((entry['symbol'], entry['side'], entry['result'], entry['reason'], entry['remaining_amount']),
                         (base + 'USDT', 'long', 'closed', None, 0.0), ack)
        order = eng.rows('SELECT * FROM order_event ORDER BY id')[orders_before]
        self.assertEqual((order['symbol'], order['category'], order['side'], order['position_side'], order['reason'],
                          order['result'], order['error']),
                         (base + '/USDT', 'close', 'sell', 'LONG', 'web_command', 'dry', None), order)
        self.assertEqual(order['req_amount'], amount)                       # the recorded amount, sent as it is
        self.assertAlmostEqual(order['filled'], amount, places=12)
        self.assertNotIn((base, 'long'), eng.book(), 'a remainder was left on the account')
        self.assertEqual([p for p in eng.pool.dry_book.fetch_positions([base + '/USDT'])], [])
        self.assertIsNone(eng.record(base))
        self.assertFalse((eng.trailing(base) or {}).get('has_position'))
        self.assertEqual(eng.count('position', 'symbol = ?', (base + '/USDT',)), 0)
        return ack

    # ------------------------------------------------------------------ 01
    def test_01_model_2_takes_over_three_injected_positions(self):
        eng, sim = self.eng, self.eng.sim
        self.assertEqual((eng.mode, D.engine_model()), ('dry', 'm1'))
        seeded = eng.arm_and_seed(('DCL',))
        self.assertEqual((seeded['symbols'], seeded['errors'], seeded['opens']), (1, 0, 0), seeded)
        _op, ack, finished = eng.run_command('switch_model', model='m2')
        self.assertEqual((finished, ack['status'], ack['reason']), (1, 'ok', None), ack)
        self.assertEqual((D.engine_model(), eng.state('model')), ('m2', 'm2'))
        eng.set(model='m2')                                 # what the kernel writes after the ok ack (D4)
        for base, amount in (('DCA', 0.3), ('DCB', 0.3), ('DCC', 0.5)):
            sim.set_path(base + 'USDT', TF_SHORT, 'up')     # the LONG agrees with the DMR sign: no correction signal
            sim.set_path(base + 'USDT', TF_LONG, 'up')
            sim.set_price(base + 'USDT', 100.0)
            _op, ack, finished = eng.run_command('dry_inject_position', symbol=base + '/USDT', side='long',
                                                 amount=amount, entry_price=100.0)
            self.assertEqual((finished, ack['status'], ack['reason']), (1, 'ok', None), ack)
            self.assertIsNone(eng.record(base))
        self.assertEqual(eng.book(), {('DCA', 'long'): 0.3, ('DCB', 'long'): 0.3, ('DCC', 'long'): 0.5})
        claimed = eng.cycle('running')
        self.assertEqual((claimed['symbols'], claimed['errors'], claimed['opens'], claimed['closes'], claimed['model']),
                         (4, 0, 0, 0, 'm2'), claimed)
        rows = eng.symbol_rows(claimed['cycle_id'])
        for base, amount in (('DCA', 0.3), ('DCB', 0.3), ('DCC', 0.5)):
            row = rows[base + '/USDT']
            self.assertEqual((row['action'], row['error'], row['group_no'], row['in_list']), ('claim', None, 1, 0), row)
            self.need_claimed(base, amount)
            self.assertTrue(eng.trailing(base)['has_position'])
        self.assertEqual(sorted((p['symbol'], p['side'], p['origin'], p['amount']) for p in eng.rows('SELECT * FROM position')),
                         [('DCA/USDT', 'long', 'claimed', 0.3), ('DCB/USDT', 'long', 'claimed', 0.3),
                          ('DCC/USDT', 'long', 'claimed', 0.5)])
        self.assertEqual(eng.count('order_event'), 0)       # taken over, not opened
        self.assertEqual((sim.writes, sim.signed), ([], 0))

    # ------------------------------------------------------------------ 02  the case named in the review (C2)
    def test_02_partial_close_half_of_0_3_then_full_close_leaves_the_book_flat(self):
        eng = self.eng
        self.need_claimed('DCA', 0.3)
        op_id, ack, finished = eng.run_command('partial_close', symbol='DCA/USDT', fraction=0.5)
        self.assertEqual((finished, ack['status'], ack['reason'], ack['warnings']), (1, 'ok', None, []), ack)
        entry = ack['per_position'][0]
        self.assertEqual((entry['symbol'], entry['side'], entry['result'], entry['reason']),
                         ('DCAUSDT', 'long', 'partially_closed', None))
        self.assertAlmostEqual(entry['remaining_amount'], 0.15, places=12)
        order = eng.rows('SELECT * FROM order_event ORDER BY id DESC LIMIT 1')[0]
        self.assertEqual((order['symbol'], order['category'], order['reason'], order['result'], order['error']),
                         ('DCA/USDT', 'close', 'web_command', 'dry', None))
        self.assertAlmostEqual(order['req_amount'], 0.15, places=12)
        self.assertAlmostEqual(order['filled'], 0.15, places=12)
        record = eng.record('DCA')
        self.assertEqual(record['amount'], 0.15, 'the remaining amount is not the exact decimal difference')
        self.assertEqual(record.get('source'), 'CLAIMED')
        self.assertEqual(eng.trailing('DCA')['position_amount'], 0.15)
        self.assertAlmostEqual(eng.book()[('DCA', 'long')], 0.15, places=12)
        position = eng.rows("SELECT * FROM position WHERE symbol = 'DCA/USDT'")
        self.assertEqual([(p['side'], p['origin'], p['amount']) for p in position], [('long', 'claimed', 0.15)])
        self.measured['half'] = {'record_amount': repr(record['amount']), 'book_amount': repr(eng.book()[('DCA', 'long')]),
                                 'ack_remaining': repr(entry['remaining_amount'])}
        self.close_whole('DCA', 0.15)
        trades = eng.rows("SELECT * FROM trade WHERE symbol = 'DCA/USDT' ORDER BY id")
        self.assertEqual([(t['side'], t['origin'], t['exit_reason'], t['amount'], t['model']) for t in trades],
                         [('long', 'claimed', 'web_command', 0.15, 'm2')] * 2)
        self.assertEqual((eng.sim.writes, eng.sim.signed), ([], 0))

    # ------------------------------------------------------------------ 03  the case that binary floats get wrong
    def test_03_partial_close_a_third_keeps_record_and_account_equal(self):
        eng = self.eng
        self.need_claimed('DCB', 0.3)
        self.assertNotEqual(0.3 - 0.099, 0.201)             # why this case: plain float subtraction is off by one ulp
        op_id, ack, finished = eng.run_command('partial_close', symbol='DCB/USDT', fraction=0.33)
        self.assertEqual((finished, ack['status'], ack['reason'], ack['warnings']), (1, 'ok', None, []), ack)
        entry = ack['per_position'][0]
        self.assertEqual((entry['result'], entry['reason']), ('partially_closed', None))
        order = eng.rows('SELECT * FROM order_event ORDER BY id DESC LIMIT 1')[0]
        self.assertEqual((order['symbol'], order['category'], order['error']), ('DCB/USDT', 'close', None))
        self.assertEqual(order['filled'], 0.099)            # 0.3 * 0.33 cut to the amount step 0.001
        record, book = eng.record('DCB'), eng.book()[('DCB', 'long')]
        self.measured['third'] = {'record_amount': repr(record['amount']), 'book_amount': repr(book),
                                  'ack_remaining': repr(entry['remaining_amount']), 'filled': repr(order['filled'])}
        self.assertEqual(record['amount'], 0.201, 'the remaining amount is not the exact decimal difference')
        self.assertEqual(eng.trailing('DCB')['position_amount'], 0.201)
        self.assertAlmostEqual(book, 0.201, places=12)
        self.assertAlmostEqual(entry['remaining_amount'], 0.201, places=12)
        self.assertEqual(float(eng.pool.client_for_thread().amount_to_precision('DCB/USDT', record['amount'])), 0.201,
                         'the exchange would cut the recorded amount below what is held')
        self.close_whole('DCB', 0.201)

    # ------------------------------------------------------------------ 04  section 17: bad files never block
    def test_04_unparsable_and_unreadable_files_do_not_stop_a_later_close_all(self):
        eng = self.eng
        self.need_claimed('DCC', 0.5)
        eng.refresh('stopped')
        commands = eng.paths['commands']
        self.assertEqual(os.listdir(commands), ['done'])
        created = now_ms()
        valid_fields = {'kind': 'close_one', 'symbol': 'DCCUSDT', 'side': 'long', 'fraction': None, 'model': None,
                        'operator': 'tvb', 'created_ms': created, 'expires_ms': created + 60000}
        bad = [
            ('000801-tvbtruncated.json', b'{"op_id": "tvbtruncated", "kind": "close_one", "symbol": "DCCUSDT", '),
            ('000802-tvbdeep.json', b'[' * 200000),                         # RecursionError inside the JSON parser
            ('000803-tvbbinary.json', b'\xff\xfe\x00{"op_id"\x80\x81'),          # not UTF-8
            ('000804-tvbarray.json', json.dumps([dict(valid_fields, op_id='tvbarray')]).encode()),
            ('000805-tvbempty.json', b''),
            ('000806-tvbunreadable.json', b'{'),                            # mode 000 below
            ('000807-tvbtraversal.json', json.dumps(dict(valid_fields, op_id='../../tvbtraversal')).encode()),
            ('000808-tvbintid.json', json.dumps(dict(valid_fields, op_id=12345)).encode()),
        ]
        for name, content in bad:
            with open(os.path.join(commands, name), 'wb') as handle:
                handle.write(content)
        unreadable = os.path.join(commands, '000806-tvbunreadable.json')
        os.chmod(unreadable, 0)
        really_unreadable = not os.access(unreadable, os.R_OK)
        listed = eng.reader.list_commands()
        self.assertEqual([os.path.basename(p) for p, _c in listed], [name for name, _c in bad])
        self.assertEqual([c for _p, c in listed],
                         [{'_malformed': True, 'op_id': name.split('-', 1)[1][:-5]} for name, _c in bad])
        op_id, valid_path = eng.command('close_all')
        self.assertEqual(os.path.basename(valid_path), '000809-%s.json' % op_id)   # after every bad file
        orders_before = eng.count('order_event')
        finished = eng.poll()
        os.chmod(os.path.join(eng.paths['commands_done'], '000806-tvbunreadable.json'), 0o644)   # evidence stays readable
        self.measured['bad_files'] = {'finished': finished, 'unreadable_file_was_unreadable': really_unreadable,
                                      'left_in_commands': os.listdir(commands)}
        self.assertEqual(finished, len(bad) + 1)
        # the valid command was executed
        ack = eng.ack(op_id)
        self.assertIsNotNone(ack, 'the valid close_all behind the bad files was not executed')
        self.assertEqual((ack['kind'], ack['status'], ack['reason'], ack['warnings']), ('close_all', 'ok', None, []), ack)
        self.assertEqual([(e['symbol'], e['side'], e['result'], e['remaining_amount']) for e in ack['per_position']],
                         [('DCCUSDT', 'long', 'closed', 0.0)])
        self.assertEqual(eng.book(), {})
        self.assertEqual(eng.held(), set())
        orders = eng.rows('SELECT * FROM order_event ORDER BY id')[orders_before:]
        self.assertEqual([(o['symbol'], o['category'], o['reason'], o['req_amount'], o['error']) for o in orders],
                         [('DCC/USDT', 'close', 'close_all', 0.5, None)])   # exactly one order: no bad file acted
        # every bad file: ack failed / malformed under the op_id of its file name, archived, logged
        for name, _content in bad:
            bad_id = name.split('-', 1)[1][:-5]
            bad_ack = eng.ack(bad_id)
            self.assertIsNotNone(bad_ack, name)
            self.assertEqual(sorted(bad_ack), sorted(ACK_KEYS), name)
            self.assertEqual((bad_ack['op_id'], bad_ack['status'], bad_ack['reason'], bad_ack['per_position'], bad_ack['mode']),
                             (bad_id, 'failed', 'malformed', [], 'dry'), name)
            self.assertTrue(os.path.isfile(os.path.join(eng.paths['commands_done'], name)), name)
            self.assertEqual(eng.rows('SELECT status FROM command_log WHERE op_id = ?', (bad_id,)), [{'status': 'failed'}])
        self.assertEqual(os.listdir(commands), ['done'])
        stray = [os.path.join(d, n) for d, _s, names in os.walk(eng.root) for n in names if 'tvbtraversal' in n
                 and os.path.dirname(os.path.join(d, n)) not in (eng.paths['acks'], eng.paths['commands_done'])]
        self.assertEqual(stray, [], 'an op_id with path separators wrote a file outside acks/')
        self.assertEqual(eng.poll(), 0)
        self.assertEqual((eng.sim.writes, eng.sim.signed), ([], 0))

    # ------------------------------------------------------------------ 05
    def test_05_switch_back_to_model_1_and_nothing_was_written_outside(self):
        eng = self.eng
        _op, ack, finished = eng.run_command('switch_model', model='m1')
        self.assertEqual((finished, ack['status'], ack['reason']), (1, 'ok', None), ack)
        self.assertEqual((D.engine_model(), eng.state('model')), ('m1', 'm1'))
        eng.set(model='m1')
        self.assertEqual(file_state(MODEL_STATE_FILE), MODULE_START['model_state'])
        self.assertEqual({(o['result'], o['mode']) for o in eng.rows('SELECT result, mode FROM order_event')},
                         {('dry', 'dry')})
        self.assertEqual((eng.sim.writes, eng.sim.signed, eng.sim.unhandled), ([], 0, []))
        self.assertEqual(eng.state('ledger_errors') or '0', '0')


# ====================================================================================================== TV-29
class P2B9DryIsolation(unittest.TestCase):
    """TV-29, over everything this file did (opens, stops, closes, commands, restarts, entry runs - all dry):
    which files of the staged tree changed since this module was imported."""

    def test_01_only_the_dry_root_and_two_kinds_of_runtime_state_files_changed(self):
        changed = tree_changes(MODULE_START['tree'])
        write_json(os.path.join(EV, 'tv29_changed_files.json'), changed)
        outside = [k for k in changed if not k.startswith(ALLOWED_DRY_CHANGES)]
        self.assertEqual(outside, [], 'dry mode changed files outside the dry root')
        # it is a real statement: the scenario did write position records, a dry book and dry logs
        self.assertTrue(any(k.startswith('bit/data/dry/bit_positions/') for k in changed))
        self.assertIn('bit/data/dry/dry_book.json', changed)
        self.assertTrue(any(k.startswith('bit/data/dry/logs/') for k in changed))
        self.assertIn('data/runtime_state/instance_bit_multi.lock', changed)
        runtime = sorted(k for k in changed if k.startswith('data/runtime_state/'))
        self.assertTrue(all(k == 'data/runtime_state/instance_bit_multi.lock'
                            or k.startswith('data/runtime_state/risk_ledger_bit_multi_dry_') for k in runtime), runtime)
        # nothing under bit/data outside dry/: no live position record, no live log, no claims file
        self.assertEqual([k for k in changed if k.startswith('bit/data/') and not k.startswith('bit/data/dry/')], [])

    def test_02_model_state_file_content_and_mtime_unchanged(self):
        self.assertIsNotNone(MODULE_START['model_state'])
        self.assertEqual(file_state(MODEL_STATE_FILE), MODULE_START['model_state'])
        self.assertEqual(json.loads(MODULE_START['model_state'][0])['running_model'], 'NEW')
        self.assertEqual(MODULE_START['memory_model'], 'NEW')               # what the file says ...
        self.assertEqual(D.engine_model(), 'm1')                            # ... while the dry engine ran model 1 (D4)

    def test_03_state_is_under_the_dry_root_and_the_given_bridge_directory(self):
        self.assertEqual(multi_cfg.DRY_DATA_ROOT, os.path.join(TREE, 'bit', 'data', 'dry'))
        self.assertTrue(os.path.isfile(os.path.join(multi_cfg.DRY_DATA_ROOT, 'dry_book.json')))
        self.assertFalse(os.path.exists(multi_cfg.BRIDGE_DIR), 'the default bridge directory was created')
        for name in ('commands', 'restart', 'decimal'):
            bridge = os.path.join(EV, name, 'bridge')
            self.assertTrue(os.path.isfile(os.path.join(bridge, 'engine_dry.sqlite')), name)
            self.assertFalse(os.path.exists(os.path.join(bridge, 'engine.sqlite')), name)
            self.assertEqual(H.read_json(os.path.join(bridge, 'engine_current.json'))['mode'], 'dry')
        self.assertEqual(NETWORK, [])


if __name__ == '__main__':
    H.main(__file__)

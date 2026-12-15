# -*- coding: utf-8 -*-
"""X1e tests: the close-only rescue channel bit/bit_multi_rescue.py (P4 supplement X1, section 2 and 8.1,
controller rulings V1 and V5).

Run only through tests/offline/run_multi.py --only test_x1_rescue (tree isolated_p2: staged engine, no
network, production paths denied). Never start it from the repository.

What is real: the staged entry bit/bit_multi_rescue.py (main() is called in this process), every module of
bit/multi, the original strategy objects reached through CommandRunner, real ccxt above the transport. What is
faked: the HTTP transport (sim_multi.MultiSim), the clock, the sleep and the monotonic clock given to main(),
and the process table (pid_alive / cmdline_of). The engine itself is never started: positions are opened by
the engine OBJECTS of test_p2_bridge_commands.Engine, which is then closed (lock released), exactly the state a
dead engine leaves behind.

Classes (run in name order):
  X1A Import           import takes no lock, creates no file, starts no thread, sends nothing; file name; source scan
  X1B Refusals         2 (a) another channel alive, 2 (c) lock busy / released after 2 s / --lock-wait 0, pointer,
                       engine still running, bridge unwritable, ledger missing / unusable, legacy entry (live) vs
                       dry, pool.start failing, argument ranges
  X1C DryScenario      six positions + one stop order + one untracked position; close_one, partial_close (stop
                       order replaced), refused kinds, malformed, expired, interrupted, already answered; signal;
                       ack that cannot be written; ledger that does not record 'received'; close_all; the engine
                       identity, pointer and control files untouched; the forbidden methods never called
  X1D Guard            the two guard layers on a dry and a live (dummy-key) pool client, allow-list (V1)
  X1E Live             close_one in live mode (sell + LONG, back-fill mark), unreadable position, no model preset
  X1F Lifetime         max_life, heartbeat during a 40 s pool.start, V5 shared status value
X1C test_01 / test_05 and X1E test_01 also check that main() itself installed the guard on the client it used
(review findings X1e-R1 / X1e-S1, class GuardWatch).
Layer X1e-2 (controller ruling V6) added: X1A test_05/06 (second line of RescueRunner, R2; exit code 130),
X1B test_13 (/proc/locks unreadable, S4), test_14 (lock file that cannot be opened, V6 (3)), test_15 (signal
before ready, V6 (4)), test_16 (the loser does not write over a taken-over status file, V6 (5)), X1D test_03
(params with a side key, V6 (1)), test_04 (refused names on the dry pool, S8), X1F test_06 (ready carries
loop_ms, V6 (2)), test_07 (status file identity, V6 (5)); R.REFUSALS is emptied before every test of X1C, X1D,
X1E (S5).
Layer X1e-3 (controller ruling V9) added: X1A test_07 (prepare looks at the stop flag first), X1B test_17 (lock
released at 0.5 s together with SIGINT -> 130, no client), test_18 (signal during the successful lock attempt),
test_19 (signal before pool.start), test_20 (signal at the first client -> 130 without the 5 s wait), X1D test_05
(params with a key that is not a string).
"""
import contextlib
import importlib
import io
import json
import os
import shutil
import signal
import sqlite3
import threading
import time
import unittest
import urllib.parse
from datetime import datetime, timedelta

import p1_harness as H

H.assert_sandbox()

import test_p2_bridge_commands as B  # noqa: E402  fixtures only (installs the audit recorder B.NETWORK)

import sim_multi  # noqa: E402
from common.atomic_state import single_instance  # noqa: E402
from bit import bit_multi_main as M  # noqa: E402
from bit import bit_long_term_main as LONG_ENTRY  # noqa: E402
from bit import bit_short_term_main as SHORT_ENTRY  # noqa: E402
from bit.common.trailing_stop_manager import TrailingStopManager  # noqa: E402
from bit.config import bit_multi_config as multi_cfg  # noqa: E402
from bit.config import feature_switches as fs  # noqa: E402
from bit.multi import dispatcher as D  # noqa: E402
from bit.multi import open_arbiter as OA  # noqa: E402
from bit.multi.control_reader import ControlReader, bridge_layout  # noqa: E402
from bit.multi.engine_ledger import EngineLedger, write_pointer  # noqa: E402
from bit.multi.exchange_pool import ExchangePool  # noqa: E402
from bit.multi.tools import control_stub  # noqa: E402

TREE = B.TREE
EV = os.path.join(H.E, 'x1e', 'test_x1_rescue')
B.EV = EV                                           # the shared Engine fixture writes below this label's directory
ENGINE_PID = 4242                                   # the dead engine's pid in hand-made pointer files
ACK_KEYS = B.ACK_KEYS
STATUS_KEYS = ('schema', 'pid', 'started_ms', 'heartbeat_ms', 'loop_ms', 'mode', 'program', 'state', 'step',
               'reason', 'exit_code', 'engine_boot_id', 'commands_done', 'last_op_id', 'unacked_ops',
               'idle_deadline_ms', 'rss_kb')
IDENTITY_KEYS = ('boot_id', 'pid', 'started_ms', 'heartbeat_ms', 'mode', 'program', 'model')
DRY_BOOK = os.path.join(multi_cfg.DRY_DATA_ROOT, 'dry_book.json')
now_ms = B.now_ms


# ---------------------------------------------------------------- the import itself (group 「导入」)
def _import_entry():
    """Import the entry for the first time in this process and record what the import did."""
    tree_before = B.tree_snapshot()
    threads_before = sorted(t.name for t in threading.enumerate())
    cwd_before = os.getcwd()
    network_before = len(B.NETWORK)
    del B.FILE_EVENTS[:]
    B._RECORDING['on'] = True
    try:
        module = importlib.import_module('bit.bit_multi_rescue')
    finally:
        B._RECORDING['on'] = False
    tree_changes = B.tree_changes(tree_before)          # before the lock probe below (it creates the lock file)
    lock_free = True
    try:
        with single_instance(multi_cfg.LOCK_NAME):
            pass
    except RuntimeError:
        lock_free = False
    return module, {'tree_changes': tree_changes, 'file_events': list(B.FILE_EVENTS),
                    'threads_before': threads_before, 'threads_after': sorted(t.name for t in threading.enumerate()),
                    'cwd_before': cwd_before, 'cwd_after': os.getcwd(), 'network': B.NETWORK[network_before:],
                    'lock_free_after_import': lock_free}


R, IMPORT_FACTS = _import_entry()


# ---------------------------------------------------------------- helpers
class Clock:
    """Fake wall clock (ms), monotonic clock and sleep for main(). sleep() advances both clocks and runs the
    actions scheduled for the new time (in order), on the calling thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self.ms = now_ms()
        self.mono = 1000.0
        self.start_mono = self.mono
        self.sleeps = []
        self.actions = []           # [offset_s, fn]

    def now_ms(self):
        with self._lock:
            return int(self.ms)

    def monotonic(self):
        with self._lock:
            return self.mono

    def advance(self, seconds):
        with self._lock:
            self.mono += float(seconds)
            self.ms += int(round(float(seconds) * 1000))

    def elapsed(self):
        return self.monotonic() - self.start_mono

    def at(self, offset_s, fn):
        self.actions.append([float(offset_s), fn])
        self.actions.sort(key=lambda a: a[0])

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.advance(seconds)
        while self.actions and self.actions[0][0] <= self.elapsed():
            _offset, fn = self.actions.pop(0)
            fn()


class CountingFactory:
    def __init__(self, sim, fail=False, before=None):
        self.sim, self.fail, self.before, self.calls = sim, fail, before, []

    def __call__(self, with_keys):
        self.calls.append(with_keys)
        if self.before is not None:
            self.before(len(self.calls))
        if self.fail:
            raise RuntimeError('X1E: exchange unreachable (test)')
        return self.sim.client_factory(with_keys)


class StatusRecorder:
    """Records every write of rescue_current.json (both threads) by wrapping the entry's atomic_write_json."""

    def __init__(self):
        self.writes = []
        self._lock = threading.Lock()

    def __enter__(self):
        self.original = R.atomic_write_json

        def write(path, obj):
            if os.path.basename(str(path)) == R.STATUS_FILE:
                with self._lock:
                    self.writes.append(json.loads(json.dumps(obj)))
            return self.original(path, obj)
        R.atomic_write_json = write
        return self

    def __exit__(self, *exc):
        R.atomic_write_json = self.original
        return False

    def states(self):
        return [(w['state'], w['step']) for w in self.writes]


def run_rescue(bridge, clock, factory, *args, pid_alive=None, cmdline_of=None):
    """main() in this process. Returns (exit code, printed text)."""
    output = io.StringIO()
    argv = ['--bridge-dir', bridge] + [str(a) for a in args]
    with contextlib.redirect_stdout(output):
        code = R.main(argv, now_ms=clock.now_ms, client_factory=factory,
                      pid_alive=pid_alive or (lambda pid: False), cmdline_of=cmdline_of or (lambda pid: None),
                      sleep=clock.sleep, monotonic=clock.monotonic)
    return code, output.getvalue()


def status_of(bridge):
    path = os.path.join(bridge, R.STATUS_FILE)
    return H.read_json(path) if os.path.isfile(path) else None


def ro_rows(db_path, sql, args=()):
    uri = 'file:%s?mode=ro' % urllib.parse.quote(db_path)
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def stat_of(path):
    try:
        st = os.stat(path)
        return st.st_size, st.st_mtime_ns
    except FileNotFoundError:
        return None


def raw_bytes(path):
    try:
        with open(path, 'rb') as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def book_file():
    """The dry book as stored on disk: ({(base, side): amount}, {stop id: stop row})."""
    data = H.read_json(DRY_BOOK) if os.path.isfile(DRY_BOOK) else {}
    positions = {}
    for row in (data.get('positions') or {}).values():
        positions[(row['symbol'].split('/')[0], row['position_side'].lower())] = float(row['amount'])
    return positions, dict(data.get('stops') or {})


def make_bridge(name, mode='dry', program='short', model='m1', ledger=True, pointer=True):
    """A bridge directory as a dead engine leaves it: ledger with the engine identity, pointer file."""
    root = os.path.join(EV, name)
    bridge = os.path.join(root, 'bridge')
    if os.path.exists(root):
        B.move_aside(root, os.path.join(EV, '_old'))
    paths = bridge_layout(bridge)
    os.makedirs(paths['root'])
    db_path = paths['db_live'] if mode == 'live' else paths['db_dry']
    boot_id = 'x1e%s%d' % (name[:10], now_ms() % 1000000)
    if ledger:
        book = EngineLedger(db_path, mode, None)
        book.start(boot_id, ENGINE_PID, program)
        book.set_state('model', model)
        book.close()
    if pointer:
        write_pointer(paths['root'], mode, db_path, boot_id, ENGINE_PID, None)
    return bridge, paths, db_path


def write_raw_command(paths, name, doc):
    os.makedirs(paths['commands'], exist_ok=True)
    with open(os.path.join(paths['commands'], name), 'w', encoding='utf-8') as handle:
        json.dump(doc, handle)


FORBIDDEN_CALLS = []


@contextlib.contextmanager
def forbidden_methods():
    """The methods the rescue channel must never reach, replaced by stubs that record and raise (8.1 「不调用」)."""
    def stub(name):
        def call(*args, **kwargs):
            FORBIDDEN_CALLS.append(name)
            raise AssertionError('forbidden call in the rescue channel: %s' % name)
        return call

    targets = [(D.Dispatcher, 'run_cycle'), (OA.OpenArbiter, '__init__'), (TrailingStopManager, 'on_position_opened'),
               (TrailingStopManager, 'update_trailing_stop'), (D, 'run_short_term_strategy'),
               (D, 'run_long_term_strategy'), (SHORT_ENTRY, 'run_short_term_strategy'),
               (LONG_ENTRY, 'run_long_term_strategy')]
    for cls in (D.ShortTermDMRStrategy, D.LongTermDMRStrategy):
        targets += [(cls, 'run_strategy'), (cls, 'reconcile_state'), (cls, 'execute_signal')]
    for cls in (D.ShortTermOrderExecutor, D.LongTermOrderExecutor):
        targets += [(cls, 'open_long'), (cls, 'open_short')]
    saved = []
    for owner, name in targets:
        saved.append((owner, name, owner.__dict__[name] if isinstance(owner, type) else getattr(owner, name)))
        setattr(owner, name, stub('%s.%s' % (getattr(owner, '__name__', owner), name)))
    try:
        yield
    finally:
        for owner, name, original in saved:
            setattr(owner, name, original)


@contextlib.contextmanager
def patched(owner, name, value):
    original = owner.__dict__[name] if isinstance(owner, type) else getattr(owner, name)
    setattr(owner, name, value)
    try:
        yield
    finally:
        setattr(owner, name, original)


def send_sigint(record):
    """SIGINT to this process - only while the rescue channel's handler is installed (never the default one)."""
    handler = signal.getsignal(signal.SIGINT)
    if handler in (signal.default_int_handler, signal.SIG_DFL, signal.SIG_IGN, None):
        record.append('handler_not_installed')
        return
    record.append('sent')
    os.kill(os.getpid(), signal.SIGINT)


class GuardWatch:
    """During one main() run: every ExchangePool the entry builds (R.ExchangePool replaced by a recording subclass)
    and every call of R.install_close_only_guard, with the number of command_log rows at that moment. Review
    findings X1e-R1 / X1e-S1: main() itself must install the guard on the pool's only client, after pool.start()
    and before the first command (2.4 point 3)."""

    def __init__(self, db_path):
        self.db_path = db_path
        self.pools, self.installs = [], []

    def __enter__(self):
        watch = self
        self.saved = (R.ExchangePool, R.install_close_only_guard)
        original_pool, original_install = self.saved

        class RecordingPool(original_pool):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                watch.pools.append(self)

        def install(client):
            watch.installs.append((client, len(ro_rows(watch.db_path, 'SELECT op_id FROM command_log'))))
            return original_install(client)
        R.ExchangePool, R.install_close_only_guard = RecordingPool, install
        return self

    def __exit__(self, *exc):
        R.ExchangePool, R.install_close_only_guard = self.saved
        return False

    def guarded_client(self, test, log_rows_before):
        """Asserts: one pool, one client, the main thread's client (main() ran on this thread), both guard layers
        on it, installed exactly once and before the first command. Returns that client."""
        test.assertEqual(len(self.pools), 1)
        pool = self.pools[0]
        test.assertEqual(len(pool._clients), 1)
        client = pool._clients[0]
        test.assertIs(getattr(pool._local, 'client', None), client)
        test.assertIsInstance(object.__getattribute__(client, 'raw'), R._CloseOnlyRaw)
        test.assertIn('create_order', vars(client))
        test.assertIn('create_market_order', vars(client))
        test.assertEqual([(c is client, rows) for c, rows in self.installs], [(True, log_rows_before)])
        return client


GUARD_REFUSAL_TEXTS = ["client.create_market_order: side='buy' positionSide='LONG'",
                       "client.create_order: side='sell' positionSide='SHORT'",
                       "raw.create_order: side='buy' positionSide='LONG'"]


def opening_attempts(client, base):
    """The three opening-direction orders tried on the client main() used, after the run (texts above)."""
    return [lambda: client.create_market_order(base + '/USDT', 'buy', 0.1, None, {'positionSide': 'LONG'}),
            lambda: client.create_order(base + '/USDT', 'market', 'sell', 0.1, None, {'positionSide': 'SHORT'}),
            lambda: client.raw.create_order(base + '/USDT:USDT', 'market', 'buy', 0.1, None, {'positionSide': 'LONG'})]


# ====================================================================================================== X1A
class X1AImport(unittest.TestCase):

    def test_01_import_takes_no_lock_creates_nothing_starts_no_thread_sends_nothing(self):
        facts = IMPORT_FACTS
        B.write_json(os.path.join(EV, 'import_facts.json'), facts)
        self.assertEqual(facts['tree_changes'], [])
        self.assertEqual(facts['file_events'], [])
        self.assertEqual(facts['threads_after'], facts['threads_before'])
        self.assertEqual(facts['cwd_after'], facts['cwd_before'])
        self.assertEqual(facts['network'], [])
        self.assertTrue(facts['lock_free_after_import'])
        self.assertTrue(H.inside_sandbox(R.__file__))

    def test_02_file_name_and_source_scan(self):
        name = os.path.basename(R.__file__)
        self.assertEqual(name, 'bit_multi_rescue.py')
        self.assertNotIn('bit_multi_main', name)
        source = H.read_text(R.__file__)
        for word in ('run_strategy', 'reconcile_state', 'execute_signal', 'run_cycle', 'run_short_term_strategy',
                     'run_long_term_strategy', 'OpenArbiter', 'fapi'):
            self.assertNotIn(word, source, word)

    def test_03_runner_overrides_exactly_five_methods(self):
        own = sorted(n for n, v in vars(R.RescueRunner).items() if callable(v) and not n.startswith('__'))
        self.assertEqual(own, ['_dry_inject', '_execute', '_reset_symbol', '_switch_model', '_validate'])
        self.assertTrue(issubclass(R.RescueRunner, R.CommandRunner))
        self.assertEqual((R.EXIT_OK, R.EXIT_ERROR, R.EXIT_REFUSED, R.EXIT_LOCKED), (0, 1, 2, 3))
        self.assertEqual(R.STATUS_KEYS, STATUS_KEYS)
        self.assertEqual(len(STATUS_KEYS), 17)

    def test_04_the_forbidden_call_stubs_are_sensitive(self):
        """Control for 8.1 「不调用」: inside forbidden_methods() a call of a stubbed method raises and is recorded."""
        with forbidden_methods():
            for call in (lambda: D.ShortTermDMRStrategy.reconcile_state(None),
                         lambda: D.ShortTermOrderExecutor.open_long(None, 100.0, 0.1),
                         lambda: OA.OpenArbiter(None, None, None, None, None),
                         lambda: D.run_short_term_strategy()):
                with self.assertRaises(AssertionError):
                    call()
        self.assertEqual(FORBIDDEN_CALLS, ['ShortTermDMRStrategy.reconcile_state', 'ShortTermOrderExecutor.open_long',
                                           'OpenArbiter.__init__', 'bit.multi.dispatcher.run_short_term_strategy'])
        del FORBIDDEN_CALLS[:]
        self.assertEqual(D.ShortTermDMRStrategy.__dict__['reconcile_state'].__name__, 'reconcile_state')   # restored

    def test_05_second_line_refuses_without_calling_the_parent(self):
        """V6 (6) / X1e-R2: _switch_model, _reset_symbol, _dry_inject of RescueRunner answer refused /
        rescue_close_only themselves; the parent methods (stubs that raise) are never reached."""
        called = []

        def parent(name):
            def call(*args, **kwargs):
                called.append(name)
                raise AssertionError('parent method reached: %s' % name)
            return call
        runner = R.RescueRunner('dry', None, None, None, None, now_ms=lambda: 1234)
        commands = [{'op_id': 'x1e2sw', 'kind': 'switch_model', 'model': 'm2'},
                    {'op_id': 'x1e2rs', 'kind': 'reset_symbol', 'symbol': 'XRAUSDT'},
                    {'op_id': 'x1e2di', 'kind': 'dry_inject_position', 'symbol': 'XRAUSDT', 'side': 'long'}]
        with patched(R.CommandRunner, '_switch_model', parent('_switch_model')), \
                patched(R.CommandRunner, '_reset_symbol', parent('_reset_symbol')), \
                patched(R.CommandRunner, '_dry_inject', parent('_dry_inject')):
            acks = [runner._switch_model(commands[0]),
                    runner._reset_symbol(commands[1], None, 'XRA/USDT'),
                    runner._dry_inject(commands[2], None, 'XRA/USDT')]
            with self.assertRaises(AssertionError):                 # control: the stubs are sensitive
                R.CommandRunner._switch_model(runner, commands[0])
        self.assertEqual(called, ['_switch_model'])
        self.assertEqual(acks, [{'op_id': c['op_id'], 'kind': c['kind'], 'status': 'refused',
                                 'reason': 'rescue_close_only', 'per_position': [], 'warnings': [],
                                 'finished_ms': 1234, 'mode': 'dry'} for c in commands])

    def test_06_interrupted_exit_code_is_130(self):
        self.assertEqual(R.EXIT_INTERRUPTED, 130)

    def test_07_prepare_looks_at_the_stop_flag_before_anything_else(self):
        """V9 X1e-3 (1) / X1e-2-S1: prepare() begins with a look at the stop flag; with the flag set it raises
        failed / interrupted (130) without touching the status file, the bridge paths or anything else."""
        touched = []

        class Untouchable:
            def __init__(self, name):
                self._name = name

            def __getattr__(self, attr):
                touched.append('%s.%s' % (self._name, attr))
                raise AssertionError('touched: %s.%s' % (self._name, attr))

        def never(*args, **kwargs):
            touched.append('callable')
            raise AssertionError('a callable given to _Rescue was called')
        rescue = R._Rescue(Untouchable('args'), Untouchable('control_reader'), Untouchable('status'), never, never,
                           never, never, never, never)
        rescue.stop = {'requested': True}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            with self.assertRaises(R._Failure) as ctx:
                rescue.prepare(0.0)
        self.assertEqual((ctx.exception.reason, ctx.exception.code), ('interrupted', 130))
        self.assertEqual(touched, [])
        self.assertEqual(output.getvalue(), '[应急平仓通道] 启动中止：就绪之前收到停止信号\n')
        self.assertEqual((rescue.mode, rescue.ledger, rescue.pool), (None, None, None))


# ====================================================================================================== X1B
class X1BRefusals(unittest.TestCase):
    """Starts that must stop before any command is executed (and the two that must not)."""
    maxDiff = None
    BASES = ('XBA',)

    @classmethod
    def setUpClass(cls):
        cls.sim = sim_multi.MultiSim(cls.BASES)
        cls.dry_logs = [multi_cfg.multi_log_file(p, True) for p in ('short', 'long')]

    def test_01_another_live_channel_refuses_and_leaves_its_status_file_alone(self):
        bridge, paths, _db = make_bridge('other_alive')
        clock = Clock()
        path = os.path.join(bridge, R.STATUS_FILE)
        other = {k: None for k in STATUS_KEYS}
        other.update(schema=1, pid=987654, started_ms=clock.now_ms() - 5000, heartbeat_ms=clock.now_ms() - 3000,
                     state='ready', commands_done=0, unacked_ops=[])
        B.write_json(path, other)
        before = (raw_bytes(path), stat_of(path))
        factory = CountingFactory(self.sim)
        code, text = run_rescue(bridge, clock, factory, pid_alive=lambda pid: pid == 987654,
                                cmdline_of=lambda pid: '/usr/bin/python3 bit/bit_multi_rescue.py' if pid == 987654 else None)
        self.assertEqual(code, 3, text)
        self.assertIn('启动被拒绝：另一个应急平仓通道正在运行', text)
        self.assertEqual((raw_bytes(path), stat_of(path)), before)
        self.assertEqual(factory.calls, [])
        # control: the same file with a heartbeat 30 s old is not "alive" -> the channel starts and idles out
        other['heartbeat_ms'] = clock.now_ms() - 30000
        B.write_json(path, other)
        code, text = run_rescue(bridge, clock, factory, '--idle-exit', 30,
                                pid_alive=lambda pid: pid == 987654,
                                cmdline_of=lambda pid: 'python3 bit/bit_multi_rescue.py')
        self.assertEqual(code, 0, text)
        self.assertEqual((status_of(bridge)['state'], status_of(bridge)['reason'], status_of(bridge)['pid']),
                         ('exited', 'idle', os.getpid()))

    def test_02_lock_held_the_whole_time_gives_3_and_touches_nothing_else(self):
        bridge, paths, db_path = make_bridge('lock_busy')
        clock = Clock()
        factory = CountingFactory(self.sim)
        before = {p: stat_of(p) for p in [db_path, paths['pointer']] + self.dry_logs}
        with single_instance(multi_cfg.LOCK_NAME):
            with StatusRecorder() as rec:
                code, text = run_rescue(bridge, clock, factory, '--lock-wait', 3)
        self.assertEqual(code, 3, text)
        st = status_of(bridge)
        self.assertEqual((st['state'], st['reason'], st['exit_code'], st['mode'], st['program']),
                         ('failed', 'lock_busy', 3, None, None))
        self.assertEqual(sorted(st), sorted(STATUS_KEYS))
        self.assertEqual(rec.states()[0], ('starting', 'lock'))
        self.assertEqual(set(clock.sleeps), {R.LOCK_TRY_S})
        self.assertGreaterEqual(clock.elapsed(), 3.0)
        self.assertLess(clock.elapsed(), 3.0 + R.LOCK_TRY_S + 1e-9)
        self.assertEqual({p: stat_of(p) for p in before}, before)
        self.assertEqual(factory.calls, [])
        self.assertFalse(os.path.exists(paths['commands']))
        self.assertFalse(os.path.exists(paths['acks']))

    def test_03_lock_released_after_2_s_is_taken_and_the_channel_gets_ready(self):
        bridge, paths, _db = make_bridge('lock_released')
        clock = Clock()
        factory = CountingFactory(self.sim)
        holder = contextlib.ExitStack()
        holder.enter_context(single_instance(multi_cfg.LOCK_NAME))
        released = []

        def release():
            released.append(clock.elapsed())
            holder.close()
        clock.at(2.0, release)
        try:
            with StatusRecorder() as rec:
                code, text = run_rescue(bridge, clock, factory, '--lock-wait', 30, '--idle-exit', 30)
        finally:
            holder.close()
        self.assertEqual(code, 0, text)
        self.assertEqual(released, [2.0])
        states = rec.states()
        self.assertIn(('starting', 'init'), states)
        self.assertIn(('ready', None), states)
        init = [w for w in rec.writes if w['step'] == 'init'][0]
        self.assertGreaterEqual(init['heartbeat_ms'], rec.writes[0]['started_ms'] + 2000)
        self.assertEqual(factory.calls, [False])
        st = status_of(bridge)
        self.assertEqual((st['state'], st['reason'], st['exit_code'], st['mode'], st['program']),
                         ('exited', 'idle', 0, 'dry', 'short'))

    def test_04_lock_wait_0_tries_once(self):
        bridge, _paths, _db = make_bridge('lock_once')
        clock = Clock()
        with single_instance(multi_cfg.LOCK_NAME):
            code, text = run_rescue(bridge, clock, CountingFactory(self.sim), '--lock-wait', 0)
        self.assertEqual(code, 3, text)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual((status_of(bridge)['state'], status_of(bridge)['reason']), ('failed', 'lock_busy'))

    def test_05_pointer_missing_malformed_or_not_matching_gives_2(self):
        cases = {
            'missing': None,
            'not_json': b'{"mode": "dry", ',
            'db_mismatch': {'mode': 'dry', 'db_file': 'engine.sqlite', 'boot_id': 'b', 'pid': ENGINE_PID,
                            'started_ms': 1},
            'bad_mode': {'mode': 'paper', 'db_file': 'engine_dry.sqlite', 'boot_id': 'b', 'pid': ENGINE_PID,
                         'started_ms': 1},
            'pid_not_int': {'mode': 'dry', 'db_file': 'engine_dry.sqlite', 'boot_id': 'b', 'pid': '4242',
                            'started_ms': 1},
        }
        for name, content in cases.items():
            bridge, paths, _db = make_bridge('pointer_' + name, pointer=False)
            if isinstance(content, bytes):
                with open(paths['pointer'], 'wb') as handle:
                    handle.write(content)
            elif content is not None:
                B.write_json(paths['pointer'], content)
            factory = CountingFactory(self.sim)
            code, text = run_rescue(bridge, Clock(), factory)
            st = status_of(bridge)
            self.assertEqual((code, st['state'], st['reason'], st['exit_code']),
                             (2, 'failed', 'pointer_unreadable', 2), name)
            self.assertEqual(factory.calls, [], name)
            self.assertFalse(os.path.exists(paths['commands']), name)

    def test_06_engine_process_still_running_gives_3(self):
        bridge, paths, _db = make_bridge('engine_running')
        factory = CountingFactory(self.sim)
        code, text = run_rescue(bridge, Clock(), factory, pid_alive=lambda pid: pid == ENGINE_PID,
                                cmdline_of=lambda pid: '/usr/bin/python3 bit/bit_multi_main.py --mode dry')
        st = status_of(bridge)
        self.assertEqual((code, st['state'], st['reason'], st['mode']), (3, 'failed', 'engine_running', 'dry'))
        self.assertEqual(factory.calls, [])
        # a live pid that belongs to another program (pid reused) is not the engine
        code, text = run_rescue(bridge, Clock(), factory, '--idle-exit', 30, pid_alive=lambda pid: True,
                                cmdline_of=lambda pid: '/usr/sbin/sshd -D')
        self.assertEqual((code, status_of(bridge)['reason']), (0, 'idle'), text)

    def test_07_bridge_directories_that_cannot_be_created_give_1(self):
        bridge, paths, _db = make_bridge('unwritable')
        with open(paths['control'], 'w', encoding='utf-8') as handle:      # a file where the directory must be
            handle.write('not a directory')
        factory = CountingFactory(self.sim)
        code, text = run_rescue(bridge, Clock(), factory)
        st = status_of(bridge)
        self.assertEqual((code, st['state'], st['reason'], st['exit_code']), (1, 'failed', 'bridge_unwritable', 1))
        self.assertEqual(factory.calls, [])

    def test_08_missing_ledger_gives_1_and_no_ledger_is_created(self):
        bridge, paths, db_path = make_bridge('ledger_missing', ledger=False)
        factory = CountingFactory(self.sim)
        code, text = run_rescue(bridge, Clock(), factory)
        st = status_of(bridge)
        self.assertEqual((code, st['state'], st['reason']), (1, 'failed', 'ledger_missing'))
        self.assertFalse(os.path.exists(db_path))
        self.assertFalse(os.path.exists(db_path + '-wal'))
        self.assertEqual(factory.calls, [])

    def test_09_wrong_schema_version_or_program_gives_1(self):
        bridge, paths, db_path = make_bridge('ledger_schema')
        book = EngineLedger(db_path, 'dry', None)
        book.set_state('schema_version', '2')
        book.close()
        factory = CountingFactory(self.sim)
        code, text = run_rescue(bridge, Clock(), factory)
        self.assertEqual((code, status_of(bridge)['reason']), (1, 'ledger_unavailable'))
        bridge, paths, db_path = make_bridge('ledger_program', program='short')
        book = EngineLedger(db_path, 'dry', None)
        book.set_state('program', 'medium')
        book.close()
        code, text = run_rescue(bridge, Clock(), factory)
        self.assertEqual((code, status_of(bridge)['reason']), (1, 'ledger_unavailable'))
        self.assertEqual(factory.calls, [])

    def test_10_legacy_entry_lock_refuses_live_but_not_dry(self):
        name = 'bit_short_term'
        live_bridge, _p, _db = make_bridge('legacy_live', mode='live')
        dry_bridge, _p2, _db2 = make_bridge('legacy_dry', mode='dry')
        factory = CountingFactory(self.sim)
        with single_instance(name):
            self.assertEqual(M.legacy_lock_holder(name), os.getpid())
            code, text = run_rescue(live_bridge, Clock(), factory)
            st = status_of(live_bridge)
            self.assertEqual((code, st['state'], st['reason'], st['mode']), (3, 'failed', 'legacy_entry_running', 'live'))
            self.assertIn(name, text)
            self.assertEqual(factory.calls, [])
            code, text = run_rescue(dry_bridge, Clock(), factory, '--idle-exit', 30)
            st = status_of(dry_bridge)
            self.assertEqual((code, st['state'], st['reason'], st['mode']), (0, 'exited', 'idle', 'dry'), text)
            self.assertEqual(factory.calls, [False])

    def test_11_pool_start_failing_is_retried_twice_then_1(self):
        bridge, paths, _db = make_bridge('pool_fails')
        clock = Clock()
        factory = CountingFactory(self.sim, fail=True)
        code, text = run_rescue(bridge, clock, factory)
        st = status_of(bridge)
        self.assertEqual((code, st['state'], st['reason'], st['exit_code']), (1, 'failed', 'exchange_unreachable', 1))
        self.assertEqual(factory.calls, [False, False, False])
        self.assertEqual(clock.sleeps, [R.POOL_RETRY_S, R.POOL_RETRY_S])

    def test_12_arguments_out_of_range_give_2_before_anything_is_written(self):
        bridge, paths, _db = make_bridge('bad_args')
        for args in (('--lock-wait', 61), ('--lock-wait', -1), ('--idle-exit', 10), ('--idle-exit', 901),
                     ('--max-life', 59), ('--max-life', 4000), ('--lock-wait', 'nan'), ('--mode', 'live'),
                     ('--program', 'long')):
            with contextlib.redirect_stderr(io.StringIO()):
                code, text = run_rescue(bridge, Clock(), CountingFactory(self.sim), *args)
            self.assertEqual(code, 2, args)
            self.assertIsNone(status_of(bridge), args)

    def test_13_proc_locks_unreadable_refuses_live_but_not_dry(self):
        """V6 (6) / X1e-S4: legacy_locks_observable() false (/proc/locks unreadable) -> live 3 /
        legacy_entry_running before any client is built; dry only notes it and gets ready."""
        live_bridge, _p, _db = make_bridge('proc_locks_live', mode='live')
        dry_bridge, _p2, _db2 = make_bridge('proc_locks_dry', mode='dry')
        factory = CountingFactory(self.sim)
        with patched(M, 'legacy_locks_observable', lambda: False):
            code, text = run_rescue(live_bridge, Clock(), factory)
            st = status_of(live_bridge)
            self.assertEqual((code, st['state'], st['reason'], st['exit_code'], st['mode']),
                             (3, 'failed', 'legacy_entry_running', 3, 'live'), text)
            self.assertIn('启动被拒绝：真实模式下旧交易入口在运行或无法观察（读不到 /proc/locks）', text)
            self.assertEqual(factory.calls, [])
            code, text = run_rescue(dry_bridge, Clock(), factory, '--idle-exit', 30)
            st = status_of(dry_bridge)
            self.assertEqual((code, st['state'], st['reason'], st['exit_code'], st['mode']),
                             (0, 'exited', 'idle', 0, 'dry'), text)
            self.assertIn('演练模式仅提示：读不到 /proc/locks，无法观察旧交易入口的锁', text)
            self.assertEqual(factory.calls, [False])

    def test_14_lock_file_that_cannot_be_opened_gives_1_lock_file_error_without_retrying(self):
        """V6 (3) / X1e-R6 / S3: OSError while taking the lock (directory or lock file cannot be opened) -> no retry,
        failed / lock_file_error, exit 1, printed 「锁文件打不开：<type>」; RuntimeError (lock held) is still retried."""
        bridge, paths, db_path = make_bridge('lock_file_error')
        factory = CountingFactory(self.sim)
        before = {p: stat_of(p) for p in [db_path, paths['pointer']] + self.dry_logs}
        calls = []

        def unopenable(name):
            calls.append(name)
            raise PermissionError(13, 'Permission denied (test)')
        clock = Clock()
        with patched(R, 'single_instance', unopenable), StatusRecorder() as rec:
            code, text = run_rescue(bridge, clock, factory, '--lock-wait', 30)
        st = status_of(bridge)
        self.assertEqual((code, st['state'], st['reason'], st['exit_code'], st['mode'], st['step']),
                         (1, 'failed', 'lock_file_error', 1, None, None), text)
        self.assertEqual(rec.states(), [('starting', 'lock'), ('failed', None)])
        self.assertEqual(calls, [multi_cfg.LOCK_NAME])
        self.assertEqual(clock.sleeps, [])
        self.assertIn('锁文件打不开：PermissionError', text)
        self.assertNotIn('引擎可能正在运行', text)
        self.assertEqual(factory.calls, [])
        self.assertFalse(os.path.exists(paths['commands']))
        self.assertEqual({p: stat_of(p) for p in before}, before)
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        # lock held first (RuntimeError: retried after 0.5 s), then the file cannot be opened (OSError: not retried)
        sequence = [RuntimeError('lock held (test)'), FileNotFoundError(2, 'No such directory (test)')]

        def busy_then_unopenable(name):
            raise sequence.pop(0)
        clock = Clock()
        with patched(R, 'single_instance', busy_then_unopenable):
            code, text = run_rescue(bridge, clock, factory, '--lock-wait', 30)
        st = status_of(bridge)
        self.assertEqual((code, st['state'], st['reason'], st['exit_code']), (1, 'failed', 'lock_file_error', 1), text)
        self.assertEqual((sequence, clock.sleeps), ([], [R.LOCK_TRY_S]))
        self.assertIn('锁文件打不开：FileNotFoundError', text)
        self.assertEqual(factory.calls, [])

    def test_15_signal_before_ready_gives_130_interrupted(self):
        """V6 (4) / X1e-S9 / R7: the flag-only handlers are installed right after the status thread starts; a signal
        while waiting for the lock, between pool.start retries, or before the channel is ready -> failed /
        interrupted, exit 130, nothing executed."""
        # (a) while waiting for the lock
        bridge, paths, db_path = make_bridge('signal_lock')
        clock, sent = Clock(), []
        clock.at(1.0, lambda: send_sigint(sent))
        factory = CountingFactory(self.sim)
        with single_instance(multi_cfg.LOCK_NAME):
            code, text = run_rescue(bridge, clock, factory, '--lock-wait', 30)
        st = status_of(bridge)
        self.assertEqual(sent, ['sent'])
        self.assertEqual((code, st['state'], st['reason'], st['exit_code'], st['mode'], st['step']),
                         (130, 'failed', 'interrupted', 130, None, None), text)
        self.assertIn('启动中止：还没拿到引擎锁就收到停止信号', text)
        self.assertLess(clock.elapsed(), 1.0 + 2 * R.LOCK_TRY_S + 1e-9)
        self.assertEqual(factory.calls, [])
        self.assertFalse(os.path.exists(paths['commands']))
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        # (b) in the 5 s wait between two pool.start attempts
        bridge, paths, db_path = make_bridge('signal_pool_retry')
        clock, sent = Clock(), []
        clock.at(2.0, lambda: send_sigint(sent))
        factory = CountingFactory(self.sim, fail=True)
        code, text = run_rescue(bridge, clock, factory)
        st = status_of(bridge)
        self.assertEqual(sent, ['sent'])
        self.assertEqual((code, st['state'], st['reason'], st['exit_code'], st['mode'], st['program']),
                         (130, 'failed', 'interrupted', 130, 'dry', 'short'), text)
        self.assertEqual((factory.calls, clock.sleeps), ([False], [R.POOL_RETRY_S]))
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        # (c) during a pool.start that succeeds: stopped before ready, the waiting close command is not executed
        bridge, paths, db_path = make_bridge('signal_pool_start')
        clock, sent = Clock(), []
        op_id, command_path = control_stub.write_command(bridge, 'close_all', now_ms=clock.now_ms)
        factory = CountingFactory(self.sim, before=lambda n: send_sigint(sent))
        with StatusRecorder() as rec:
            code, text = run_rescue(bridge, clock, factory)
        st = status_of(bridge)
        self.assertEqual(sent, ['sent'])
        self.assertEqual((code, st['state'], st['reason'], st['exit_code'], st['commands_done']),
                         (130, 'failed', 'interrupted', 130, 0), text)
        self.assertEqual(factory.calls, [False])
        self.assertNotIn('ready', [s for s, _t in rec.states()])
        self.assertEqual(rec.states()[-1], ('failed', None))
        self.assertTrue(os.path.isfile(command_path))
        self.assertFalse(os.path.exists(os.path.join(paths['acks'], op_id + '.json')))
        self.assertEqual(ro_rows(db_path, 'SELECT op_id FROM command_log'), [])
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_16_the_loser_does_not_write_its_final_state_over_a_taken_over_status_file(self):
        """V6 (5) / X1e-S7: while this channel waits for the lock another channel takes the status file; at the end
        of the wait this channel only prints its final state and leaves the file exactly as the other wrote it."""
        bridge, paths, _db = make_bridge('loser')
        clock = Clock()
        path = os.path.join(bridge, R.STATUS_FILE)
        other = {k: None for k in STATUS_KEYS}
        other.update(schema=1, pid=os.getpid() + 100000, started_ms=clock.now_ms() + 500,
                     heartbeat_ms=clock.now_ms() + 1000, state='ready', mode='dry', program='short',
                     commands_done=0, unacked_ops=[])
        clock.at(1.0, lambda: R.atomic_write_json(path, other))
        factory = CountingFactory(self.sim)
        with single_instance(multi_cfg.LOCK_NAME):
            code, text = run_rescue(bridge, clock, factory, '--lock-wait', 3)
        self.assertEqual(code, 3, text)
        self.assertEqual(H.read_json(path), other)
        self.assertIn('启动被拒绝：等了 3 秒仍拿不到引擎锁（引擎可能正在运行）', text)
        self.assertIn('状态文件已由另一个应急平仓通道接手，最后的状态只打印、不写：failed / lock_busy，退出码 3', text)
        self.assertEqual(factory.calls, [])

    def _assert_lock_free(self):
        try:
            with single_instance(multi_cfg.LOCK_NAME):
                pass
        except RuntimeError:
            self.fail('the engine lock is still held after main() returned')

    def test_17_lock_released_at_0_5_s_together_with_a_signal_gives_130_and_no_client(self):
        """V9 X1e-3 (1) / X1e-2-S1: the stop flag is looked at before every lock attempt. The lock is released at
        0.5 s and SIGINT arrives at the same moment -> 130 / interrupted before the lock is taken; the exchange
        client factory is never called, the init step is never reached."""
        bridge, paths, db_path = make_bridge('signal_lock_released')
        clock, sent = Clock(), []
        holder = contextlib.ExitStack()
        holder.enter_context(single_instance(multi_cfg.LOCK_NAME))

        def release_and_signal():
            holder.close()
            send_sigint(sent)
        clock.at(0.5, release_and_signal)
        factory = CountingFactory(self.sim)
        before = {p: stat_of(p) for p in [db_path, paths['pointer']] + self.dry_logs}
        try:
            with StatusRecorder() as rec:
                code, text = run_rescue(bridge, clock, factory, '--lock-wait', 30)
        finally:
            holder.close()
        st = status_of(bridge)
        self.assertEqual(sent, ['sent'])
        self.assertEqual((code, st['state'], st['reason'], st['exit_code'], st['mode'], st['step']),
                         (130, 'failed', 'interrupted', 130, None, None), text)
        self.assertEqual(rec.states(), [('starting', 'lock'), ('failed', None)])
        self.assertIn('启动中止：还没拿到引擎锁就收到停止信号', text)
        self.assertEqual(clock.sleeps, [R.LOCK_TRY_S])
        self.assertEqual(factory.calls, [])
        self.assertFalse(os.path.exists(paths['commands']))
        self.assertEqual({p: stat_of(p) for p in before}, before)
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        self._assert_lock_free()

    def test_18_signal_during_the_successful_lock_attempt_is_caught_right_after_the_lock(self):
        """V9 X1e-3 (1) / X1e-2-S1: the flag is looked at right after the lock is taken -> 130 / interrupted before
        the init step; no client, no command directory, the lock is released again."""
        bridge, paths, db_path = make_bridge('signal_in_lock_attempt')
        clock, sent = Clock(), []
        attempts = []

        def signal_then_lock(name):
            attempts.append(name)
            send_sigint(sent)
            return single_instance(name)
        factory = CountingFactory(self.sim)
        with patched(R, 'single_instance', signal_then_lock), StatusRecorder() as rec:
            code, text = run_rescue(bridge, clock, factory, '--lock-wait', 30)
        st = status_of(bridge)
        self.assertEqual((sent, attempts), (['sent'], [multi_cfg.LOCK_NAME]))
        self.assertEqual((code, st['state'], st['reason'], st['exit_code'], st['mode'], st['step']),
                         (130, 'failed', 'interrupted', 130, None, None), text)
        self.assertEqual(rec.states(), [('starting', 'lock'), ('failed', None)])
        self.assertIn('启动中止：拿到引擎锁之后、就绪之前收到停止信号', text)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(factory.calls, [])
        self.assertFalse(os.path.exists(paths['commands']))
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        self._assert_lock_free()

    def test_19_signal_before_pool_start_builds_no_client(self):
        """V9 X1e-3 (1) / X1e-2-S1: the flag is looked at before pool.start. SIGINT arrives in step 5 (dry mode) ->
        130 / interrupted after the init step, before any exchange client is built."""
        bridge, paths, db_path = make_bridge('signal_before_pool_start')
        clock, sent = Clock(), []
        original = M.legacy_lock_holders

        def holders_then_signal():
            result = original()
            send_sigint(sent)
            return result
        factory = CountingFactory(self.sim)
        with patched(M, 'legacy_lock_holders', holders_then_signal), StatusRecorder() as rec:
            code, text = run_rescue(bridge, clock, factory)
        st = status_of(bridge)
        self.assertEqual(sent, ['sent'])
        self.assertEqual((code, st['state'], st['reason'], st['exit_code'], st['mode'], st['program']),
                         (130, 'failed', 'interrupted', 130, 'dry', 'short'), text)
        self.assertIn(('starting', 'init'), rec.states())
        self.assertNotIn('ready', [s for s, _t in rec.states()])
        self.assertEqual((factory.calls, clock.sleeps), ([], []))
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        self._assert_lock_free()

    def test_20_signal_when_the_first_client_is_built_gives_130_without_the_5_s_wait(self):
        """V9 X1e-3 (2) / X1e-2-S2: SIGINT at the first call of the client factory (that pool.start fails) -> the flag
        is looked at before the 5 s retry wait -> 130 / interrupted, no wait, no second attempt."""
        bridge, paths, db_path = make_bridge('signal_first_client')
        clock, sent = Clock(), []
        factory = CountingFactory(self.sim, fail=True, before=lambda n: send_sigint(sent) if n == 1 else None)
        code, text = run_rescue(bridge, clock, factory)
        st = status_of(bridge)
        self.assertEqual(sent, ['sent'])
        self.assertEqual((code, st['state'], st['reason'], st['exit_code'], st['mode'], st['program']),
                         (130, 'failed', 'interrupted', 130, 'dry', 'short'), text)
        self.assertEqual((factory.calls, clock.sleeps), ([False], []))
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        self._assert_lock_free()


# ====================================================================================================== X1C
class HookSim(sim_multi.MultiSim):
    """MultiSim + a one-shot hook called on the next ticker request (the dry book's fill price, i.e. in the
    middle of a close)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.on_ticker = None

    def handle(self, client, method, path, q, url, headers, body):
        if path.endswith('/ticker/24hr') and self.on_ticker is not None:
            hook, self.on_ticker = self.on_ticker, None
            hook()
        return super().handle(client, method, path, q, url, headers, body)


class X1CDryScenario(unittest.TestCase):
    """Six positions opened by the engine objects (original strategy, model 1), a stop order on XRB, one untracked
    position XRX in the dry book; the engine is then closed. Each test runs the rescue channel once."""
    maxDiff = None
    LISTED = ('XRA', 'XRB', 'XRC', 'XRD', 'XRE', 'XRF')
    BASES = LISTED + ('XRX',)

    @classmethod
    def setUpClass(cls):
        cls.sim = HookSim(cls.BASES)
        eng = cls.eng = B.Engine('dry_scenario', cls.BASES, listed=cls.LISTED, sim=cls.sim)
        eng.start()
        cls.setup_error = None
        try:
            eng.arm_and_seed(cls.LISTED)
            eng.cross_up(*cls.LISTED)
            cls.opened = eng.cycle('running')
            trailing = eng.trailing('XRB')
            trailing['entry_time'] = (datetime.now() - timedelta(days=3)).isoformat()
            B.write_json(eng.trailing_path('XRB'), trailing)
            cls.managed = eng.cycle('running')
            eng.pool.dry_book.inject_position('XRX/USDT', 'long', 0.5, 100.0)
        except Exception as exc:                        # reported by test_00
            cls.setup_error = '%s: %s' % (type(exc).__name__, exc)
        finally:
            eng.close()
        cls.bridge, cls.paths, cls.db = eng.bridge, eng.paths, eng.db_path
        cls.identity = cls.identity_rows()
        cls.pointer = raw_bytes(cls.paths['pointer'])
        cls.control_files = cls.control_state()
        cls.evidence = {}

    @classmethod
    def tearDownClass(cls):
        B.write_json(os.path.join(EV, 'dry_scenario', 'x1e_evidence.json'), cls.evidence)

    def setUp(self):
        del R.REFUSALS[:]               # V6 (6) / X1e-S5: the capped list starts empty in every scenario

    @classmethod
    def identity_rows(cls):
        marks = ','.join('?' * len(IDENTITY_KEYS))
        return sorted((r['key'], r['value'], r['updated_ms']) for r in ro_rows(
            cls.db, 'SELECT key, value, updated_ms FROM engine_state WHERE key IN (%s)' % marks, IDENTITY_KEYS))

    @classmethod
    def control_state(cls):
        return {p: B.file_state(p) for p in (cls.paths['settings'], cls.paths['watchlist'], B.MODEL_STATE_FILE)}

    def rows(self, sql, args=()):
        return ro_rows(self.db, sql, args)

    def record(self, base):
        return D.read_position_record(multi_cfg.DRY_DATA_ROOT, 'short', base + '/USDT')

    def trailing(self, base):
        path = D.trailing_record_path(multi_cfg.DRY_DATA_ROOT, base + '/USDT', B.TF_SHORT)
        return H.read_json(path) if os.path.isfile(path) else None

    def ack(self, op_id):
        path = os.path.join(self.paths['acks'], op_id + '.json')
        return H.read_json(path) if os.path.isfile(path) else None

    def command(self, clock, kind, **kwargs):
        return control_stub.write_command(self.bridge, kind, now_ms=clock.now_ms, **kwargs)

    def assert_untouched_identity(self):
        self.assertEqual(self.identity_rows(), self.identity)
        self.assertEqual(len(self.identity), 7)
        self.assertEqual(raw_bytes(self.paths['pointer']), self.pointer)
        self.assertEqual(self.control_state(), self.control_files)

    # ------------------------------------------------------------------ 00
    def test_00_fixture_six_positions_one_stop_order_one_untracked(self):
        self.assertIsNone(self.setup_error)
        self.assertEqual((self.opened['opens'], self.opened['errors']), (6, 0))
        for base in self.LISTED:
            self.assertAlmostEqual(self.record(base)['amount'], 0.1, places=9)
        positions, stops = book_file()
        self.assertEqual(positions, dict([((b, 'long'), 0.1) for b in self.LISTED] + [(('XRX', 'long'), 0.5)]))
        self.assertEqual(len(stops), 1)
        self.assertTrue(self.trailing('XRB')['binance_stop_order_id'])
        self.assertEqual(sorted(r['symbol'] for r in self.rows('SELECT symbol FROM position')),
                         sorted(b + '/USDT' for b in self.LISTED))
        self.assertEqual(self.identity_rows(), self.identity)
        self.assertEqual(dict((k, v) for k, v, _u in self.identity)['pid'], str(os.getpid()))
        self.assertEqual(self.sim.writes, [])

    # ------------------------------------------------------------------ 01
    def test_01_waiting_commands_close_one_partial_refused_malformed_expired_interrupted_answered(self):
        clock = Clock()
        trailing_before = self.trailing('XRB')
        old_stop = str(trailing_before['binance_stop_order_id'])
        record_c = B.file_state(D.position_record_path(multi_cfg.DRY_DATA_ROOT, 'short', 'XRC/USDT'))
        orders_before = len(self.rows('SELECT id FROM order_event'))
        trades_before = len(self.rows('SELECT id FROM trade'))
        ops = {}
        ops['close'], _ = self.command(clock, 'close_one', symbol='XRA/USDT', side='long')
        ops['partial'], _ = self.command(clock, 'partial_close', symbol='XRB/USDT', fraction=0.5)
        ops['switch'], _ = self.command(clock, 'switch_model', model='m2')
        ops['reset'], _ = self.command(clock, 'reset_symbol', symbol='XRC/USDT')
        ops['inject'], _ = self.command(clock, 'dry_inject_position', symbol='XRX/USDT', side='long', amount=0.2,
                                        entry_price=100.0)
        ops['expired'], _ = control_stub.write_command(self.bridge, 'close_one', symbol='XRC/USDT', side='long',
                                                       now_ms=lambda: clock.now_ms() - 120000)
        ops['interrupted'], _ = self.command(clock, 'close_one', symbol='XRC/USDT', side='long')
        book = EngineLedger(self.db, 'dry', None)       # what a process killed in the middle of the execution leaves
        book.log_command(ops['interrupted'], 'close_one')
        book.close()
        ops['answered'], _ = self.command(clock, 'close_one', symbol='XRC/USDT', side='long')
        answered_doc = {'op_id': ops['answered'], 'kind': 'close_one', 'status': 'ok', 'reason': None,
                        'per_position': [], 'warnings': [], 'finished_ms': 1, 'mode': 'dry'}
        B.write_json(os.path.join(self.paths['acks'], ops['answered'] + '.json'), answered_doc)
        answered_state = B.file_state(os.path.join(self.paths['acks'], ops['answered'] + '.json'))
        ops['badkind'] = 'x1ebadkind'
        write_raw_command(self.paths, '000900-x1ebadkind.json', {
            'op_id': 'x1ebadkind', 'kind': 'buy_now', 'symbol': 'XRCUSDT', 'side': 'long', 'fraction': None,
            'model': None, 'operator': 'x1e', 'created_ms': clock.now_ms(), 'expires_ms': clock.now_ms() + 60000})
        refusals_before = len(R.REFUSALS)
        model_before = D.engine_model()
        factory = CountingFactory(self.sim)
        log_rows_before = len(self.rows('SELECT op_id FROM command_log'))
        with forbidden_methods(), StatusRecorder() as rec, GuardWatch(self.db) as watch:
            code, text = run_rescue(self.bridge, clock, factory, '--idle-exit', 30)
        self.evidence['run1'] = {'code': code, 'states': rec.states(), 'sleeps': len(clock.sleeps)}
        self.assertEqual(code, 0, text)
        self.assertEqual(FORBIDDEN_CALLS, [])
        self.assertEqual(R.REFUSALS[refusals_before:], [], 'the guard stopped a step of a close')
        # X1e-R1 / X1e-S1: the guard was on the client the closes above used (so the line above means something)
        client = watch.guarded_client(self, log_rows_before)
        orders_now, book_now = len(self.rows('SELECT id FROM order_event')), book_file()
        for attempt in opening_attempts(client, 'XRC'):
            with self.assertRaises(R.RescueGuardError):
                attempt()
        self.assertEqual(R.REFUSALS[refusals_before:], GUARD_REFUSAL_TEXTS)
        self.assertEqual((len(self.rows('SELECT id FROM order_event')), book_file()), (orders_now, book_now))
        self.assertEqual(factory.calls, [False])
        acks = {k: self.ack(v) for k, v in ops.items()}
        for key, ack in acks.items():
            self.assertIsNotNone(ack, key)
            self.assertEqual(sorted(ack), sorted(ACK_KEYS), key)
            self.assertEqual((ack['op_id'], ack['mode']), (ops[key], 'dry'), key)
        # close_one XRA
        a = acks['close']
        self.assertEqual((a['kind'], a['status'], a['reason'], a['warnings']), ('close_one', 'ok', None, []))
        self.assertEqual([(e['symbol'], e['side'], e['result'], e['remaining_amount']) for e in a['per_position']],
                         [('XRAUSDT', 'long', 'closed', 0.0)])
        self.assertIsNone(self.record('XRA'))
        self.assertEqual(self.rows("SELECT * FROM position WHERE symbol = 'XRA/USDT'"), [])
        trades = self.rows('SELECT * FROM trade ORDER BY id')[trades_before:]
        self.assertEqual([(t['symbol'], t['side'], t['exit_reason'], t['mode']) for t in trades],
                         [('XRA/USDT', 'long', 'web_command', 'dry'), ('XRB/USDT', 'long', 'web_command', 'dry')])
        # partial_close XRB 0.5: remaining amount, both records, exactly one stop order of the remaining amount
        p = acks['partial']
        self.assertEqual((p['status'], p['reason']), ('ok', None), p)
        entry = p['per_position'][0]
        self.assertEqual((entry['symbol'], entry['side'], entry['result']), ('XRBUSDT', 'long', 'partially_closed'))
        self.assertAlmostEqual(entry['remaining_amount'], 0.05, places=9)
        self.assertAlmostEqual(self.record('XRB')['amount'], 0.05, places=9)
        trailing = self.trailing('XRB')
        self.assertAlmostEqual(trailing['position_amount'], 0.05, places=9)
        new_stop = str(trailing['binance_stop_order_id'])
        self.assertNotEqual(new_stop, old_stop)
        positions, stops = book_file()
        self.assertEqual(list(stops), [new_stop])
        self.assertAlmostEqual(float(stops[new_stop]['amount']), 0.05, places=9)
        self.assertAlmostEqual(positions[('XRB', 'long')], 0.05, places=9)
        row = self.rows("SELECT * FROM position WHERE symbol = 'XRB/USDT'")[0]
        self.assertAlmostEqual(row['amount'], 0.05, places=9)
        self.assertEqual(str(row['stop_order_id']), new_stop)
        orders = self.rows('SELECT * FROM order_event ORDER BY id')[orders_before:]
        self.assertEqual([(o['symbol'], o['category'], o['side'], o['position_side'], o['reason'], o['result'])
                          for o in orders], [
            ('XRA/USDT', 'close', 'sell', 'LONG', 'web_command', 'dry'),
            ('XRB/USDT', 'close', 'sell', 'LONG', 'web_command', 'dry'),
            ('XRB/USDT', 'stop_cancel', None, None, 'web_command', 'dry'),
            ('XRB/USDT', 'stop_place', 'sell', 'LONG', 'web_command', 'dry')])
        self.assertEqual(str(orders[2]['exchange_order_id']), old_stop)
        # the three refused kinds: nothing changed
        for key, kind in (('switch', 'switch_model'), ('reset', 'reset_symbol'), ('inject', 'dry_inject_position')):
            self.assertEqual((acks[key]['status'], acks[key]['reason'], acks[key]['warnings'], acks[key]['kind']),
                             ('refused', 'rescue_close_only', ['kind: %s' % kind], kind))
        self.assertEqual(D.engine_model(), model_before)
        self.assertEqual(model_before, 'm1')
        self.assertAlmostEqual(positions[('XRX', 'long')], 0.5, places=9)
        self.assertEqual(B.file_state(D.position_record_path(multi_cfg.DRY_DATA_ROOT, 'short', 'XRC/USDT')), record_c)
        # malformed kind, expired, interrupted, answered: no order (all XRC orders are absent above)
        self.assertEqual((acks['badkind']['status'], acks['badkind']['reason'], acks['badkind']['warnings']),
                         ('failed', 'malformed', ['bad_field: kind']))
        self.assertEqual((acks['expired']['status'], acks['expired']['reason']), ('expired', 'expired'))
        self.assertEqual((acks['interrupted']['status'], acks['interrupted']['reason']),
                         ('failed', 'interrupted_outcome_unknown'))
        self.assertEqual(B.file_state(os.path.join(self.paths['acks'], ops['answered'] + '.json')), answered_state)
        statuses = {r['op_id']: r['status'] for r in self.rows('SELECT op_id, status FROM command_log')}
        self.assertEqual([statuses.get(ops[k]) for k in ('close', 'partial', 'switch', 'reset', 'inject', 'expired',
                                                         'interrupted', 'answered', 'badkind')],
                         ['ok', 'ok', 'refused', 'refused', 'refused', 'expired', 'failed', None, 'failed'])
        self.assertEqual(os.listdir(self.paths['commands']), ['done'])
        # the status file: lifecycle, keys, loop_ms, final state
        st = status_of(self.bridge)
        self.assertEqual(sorted(st), sorted(STATUS_KEYS))
        self.assertEqual((st['state'], st['reason'], st['exit_code'], st['mode'], st['program'], st['step']),
                         ('exited', 'idle', 0, 'dry', 'short', None))
        self.assertEqual(st['engine_boot_id'], dict((k, v) for k, v, _u in self.identity)['boot_id'])
        self.assertEqual((st['commands_done'], st['unacked_ops'], st['last_op_id'], st['pid']),
                         (9, [], 'x1ebadkind', os.getpid()))
        for write in rec.writes:
            self.assertEqual(sorted(write), sorted(STATUS_KEYS))
        states = rec.states()
        self.assertEqual(states[0], ('starting', 'lock'))
        first = {s: states.index(s) for s in (('starting', 'init'), ('ready', None), ('busy', None), ('exited', None))}
        self.assertLess(first[('starting', 'init')], first[('ready', None)])
        self.assertLess(first[('ready', None)], first[('busy', None)])
        self.assertEqual(states[-1], ('exited', None))
        loops = [w['loop_ms'] for w in rec.writes if w['loop_ms'] is not None]
        distinct = sorted(set(loops))
        self.assertEqual(loops, sorted(loops))
        self.assertGreaterEqual(len(distinct), 15)             # one per loop: 30 s idle / 2 s poll
        self.assertEqual(distinct[1] - distinct[0], 2000)
        self.assertGreaterEqual(clock.elapsed(), 30.0)
        self.assertEqual(self.sim.writes, [])
        self.assertEqual(self.sim.signed, 0)
        self.assert_untouched_identity()

    # ------------------------------------------------------------------ 02
    def test_02_signal_during_a_close_finishes_it_then_exits(self):
        clock = Clock()
        sent = []
        op_id, _path = self.command(clock, 'close_one', symbol='XRC/USDT', side='long')
        self.sim.on_ticker = lambda: send_sigint(sent)
        try:
            with forbidden_methods():
                code, text = run_rescue(self.bridge, clock, CountingFactory(self.sim), '--idle-exit', 600)
        finally:
            self.sim.on_ticker = None
        self.assertEqual(sent, ['sent'])
        self.assertEqual(code, 0, text)
        st = status_of(self.bridge)
        self.assertEqual((st['state'], st['reason'], st['exit_code'], st['commands_done']), ('exited', 'signal', 0, 1))
        ack = self.ack(op_id)
        self.assertEqual((ack['status'], ack['per_position'][0]['result']), ('ok', 'closed'))
        self.assertIsNone(self.record('XRC'))
        self.assertNotIn(('XRC', 'long'), book_file()[0])
        self.assertEqual(clock.sleeps, [multi_cfg.COMMAND_POLL_S])      # one loop, then the exit between loops
        self.assertEqual(FORBIDDEN_CALLS, [])
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)   # restored
        self.assert_untouched_identity()

    # ------------------------------------------------------------------ 03
    def test_03_ack_that_cannot_be_written_keeps_the_channel_then_5_more_polls_and_unacked_ops(self):
        clock = Clock()
        op_id, path = self.command(clock, 'close_one', symbol='XRD/USDT', side='long')
        calls, sent, at_signal = [], [], []

        def failing_write_ack(reader, op, ack):
            calls.append(op)
            raise OSError('X1E: disk full (test)')

        def stop():
            at_signal.append((len(calls), len(self.rows('SELECT id FROM order_event'))))
            send_sigint(sent)
        clock.at(60.0, stop)
        with forbidden_methods(), patched(ControlReader, 'write_ack', failing_write_ack):
            code, text = run_rescue(self.bridge, clock, CountingFactory(self.sim), '--idle-exit', 30)
        self.assertEqual(sent, ['sent'])
        self.assertEqual(code, 0, text)
        self.assertGreaterEqual(clock.elapsed(), 60.0)             # no idle exit while the file is still there
        st = status_of(self.bridge)
        self.assertEqual((st['state'], st['reason'], st['unacked_ops']), ('exited', 'signal', [op_id]))
        self.assertEqual(set(calls), {op_id})
        self.assertEqual(len(calls) - at_signal[0][0], R.UNACKED_RETRIES)
        self.assertEqual(len(self.rows('SELECT id FROM order_event')), at_signal[0][1])      # no new order
        closes = self.rows("SELECT * FROM order_event WHERE symbol = 'XRD/USDT' AND category = 'close'")
        self.assertEqual(len(closes), 1)
        self.assertIsNone(self.ack(op_id))
        self.assertTrue(os.path.isfile(path))                       # left in place, never re-executed
        self.assertEqual(self.rows('SELECT status FROM command_log WHERE op_id = ?', (op_id,)), [{'status': 'ok'}])
        self.assertIsNone(self.record('XRD'))
        self.assertEqual(FORBIDDEN_CALLS, [])
        aside = os.path.join(EV, 'dry_scenario', 'unacked_leftover')
        os.makedirs(aside, exist_ok=True)
        shutil.move(path, os.path.join(aside, os.path.basename(path)))
        self.assert_untouched_identity()

    # ------------------------------------------------------------------ 04
    def test_04_ledger_that_does_not_record_received_refuses_without_an_order_and_exits_1(self):
        clock = Clock()
        op_id, _path = self.command(clock, 'close_one', symbol='XRE/USDT', side='long')
        orders_before = len(self.rows('SELECT id FROM order_event'))
        record_before = B.file_state(D.position_record_path(multi_cfg.DRY_DATA_ROOT, 'short', 'XRE/USDT'))
        with forbidden_methods(), patched(EngineLedger, 'log_command', lambda self, *a, **k: None):
            code, text = run_rescue(self.bridge, clock, CountingFactory(self.sim), '--idle-exit', 30)
        self.assertEqual(code, 1, text)
        st = status_of(self.bridge)
        self.assertEqual((st['state'], st['reason'], st['exit_code']), ('failed', 'ledger_unavailable', 1))
        ack = self.ack(op_id)
        self.assertEqual((ack['status'], ack['reason'], ack['per_position']), ('failed', 'rescue_ledger_unwritable', []))
        self.assertEqual(len(self.rows('SELECT id FROM order_event')), orders_before)
        self.assertEqual(B.file_state(D.position_record_path(multi_cfg.DRY_DATA_ROOT, 'short', 'XRE/USDT')),
                         record_before)
        self.assertAlmostEqual(book_file()[0][('XRE', 'long')], 0.1, places=9)
        self.assertEqual(self.rows('SELECT * FROM command_log WHERE op_id = ?', (op_id,)), [])
        self.assertLess(clock.elapsed(), 30.0)
        self.assertEqual(FORBIDDEN_CALLS, [])
        self.assert_untouched_identity()

    # ------------------------------------------------------------------ 05
    def test_05_close_all_closes_every_held_symbol_and_skips_the_untracked_one(self):
        clock = Clock()
        op_id, _path = self.command(clock, 'close_all')
        # X1e-R1: in the middle of the close (the dry book asks for its fill price), an opening order (buy + LONG)
        # through the main thread's pool client during the main() run is stopped by the guard and changes nothing
        attempt = {}

        def open_in_the_middle():
            pool = watch.pools[0]
            client = pool.client_for_thread()
            before = (book_file(), len(self.rows('SELECT id FROM order_event')), len(self.rows('SELECT id FROM trade')))
            try:
                client.create_market_order('XRF/USDT', 'buy', 0.1, None, {'positionSide': 'LONG'})
                attempt['error'] = None
            except Exception as exc:                    # recorded, not raised into the close
                attempt['error'] = exc
            attempt['same_client'] = client is pool._clients[0]
            attempt['changed'] = before != (book_file(), len(self.rows('SELECT id FROM order_event')),
                                            len(self.rows('SELECT id FROM trade')))
        refusals_before = len(R.REFUSALS)
        self.sim.on_ticker = open_in_the_middle
        try:
            with forbidden_methods(), GuardWatch(self.db) as watch:
                code, text = run_rescue(self.bridge, clock, CountingFactory(self.sim), '--idle-exit', 30)
        finally:
            self.sim.on_ticker = None
        self.assertEqual(code, 0, text)
        self.assertEqual(sorted(attempt), ['changed', 'error', 'same_client'])
        self.assertIsInstance(attempt['error'], R.RescueGuardError)
        self.assertEqual(str(attempt['error']), '应急平仓通道只许减仓')
        self.assertEqual((attempt['same_client'], attempt['changed']), (True, False))
        self.assertEqual(R.REFUSALS[refusals_before:], ["client.create_market_order: side='buy' positionSide='LONG'"])
        ack = self.ack(op_id)
        self.assertEqual(sorted(ack), sorted(ACK_KEYS))
        self.assertEqual((ack['kind'], ack['status'], ack['reason'], ack['mode']), ('close_all', 'ok', None, 'dry'), ack)
        got = sorted((e['symbol'], e['side'], e['result'], e['reason']) for e in ack['per_position'])
        self.assertEqual(got, [('XRBUSDT', 'long', 'closed', None), ('XREUSDT', 'long', 'closed', None),
                               ('XRFUSDT', 'long', 'closed', None), ('XRXUSDT', 'long', 'skipped', 'no_engine_record')])
        untracked = [e for e in ack['per_position'] if e['symbol'] == 'XRXUSDT'][0]
        self.assertAlmostEqual(untracked['remaining_amount'], 0.5, places=9)
        positions, stops = book_file()
        self.assertEqual(positions, {('XRX', 'long'): 0.5})
        self.assertEqual(stops, {})
        self.assertEqual(self.rows('SELECT * FROM position'), [])
        self.assertEqual(D.held_symbols(multi_cfg.DRY_DATA_ROOT, 'short'), set())
        self.assertEqual(FORBIDDEN_CALLS, [])
        self.assertEqual(self.sim.writes, [])
        self.assert_untouched_identity()


# ====================================================================================================== X1D
class X1DGuard(unittest.TestCase):
    """The two guard layers on the pool's only client (8.1 「只减仓：挡板」 and V1)."""
    maxDiff = None
    REFUSED_NAMES = ('create_limit_order', 'create_market_buy_order', 'create_orders', 'edit_order', 'set_leverage',
                     'set_margin_mode', 'cancel_all_orders', 'createOrder', 'fapiPrivatePostOrder', 'request',
                     'papiPostUmOrder', 'papi_post_um_order', 'sapiPostAssetTransfer', 'fetch2', 'fetch', 'sign',
                     '_raw', '_wrapped', 'set_markets_from_exchange', 'transfer', 'withdraw')

    def setUp(self):
        del R.REFUSALS[:]               # V6 (6) / X1e-S5

    @staticmethod
    def pool(mode, sim, name):
        root = os.path.join(EV, 'guard', name)
        os.makedirs(root, exist_ok=True)
        ledger = EngineLedger(os.path.join(root, 'engine_%s.sqlite' % mode), mode, None)
        pool = ExchangePool(mode, 1, ledger, lambda: 1000.0, None, sim.client_factory)
        pool.start()
        client = pool.client_for_thread()
        R.install_close_only_guard(client)
        client.set_context(None, None, None, non_blocking=True)
        return pool, client, ledger

    def test_01_dry_pool_client_layer(self):
        sim = sim_multi.MultiSim(('GDA', 'GDB'))
        pool, client, ledger = self.pool('dry', sim, 'dry')
        try:
            book = pool.dry_book
            book.inject_position('GDA/USDT', 'long', 1.0, 100.0)
            book.inject_position('GDB/USDT', 'short', 1.0, 100.0)
            before = (book.snapshot()['positions'], book.snapshot()['open_stops'])
            orders_before = len(book.fetch_orders())
            refused = 0
            for side, position_side in (('buy', 'LONG'), ('sell', 'SHORT'), ('sell', None), ('buy', None)):
                params = {'positionSide': position_side} if position_side else {}
                stop_params = dict(params, stopPrice=95.0, type='STOP_MARKET')
                attempts = [
                    lambda: client.create_market_order('GDA/USDT', side, 0.1, None, params),
                    lambda: client.create_order('GDA/USDT', 'market', side, 0.1, None, params),
                    lambda: client.create_order(symbol='GDA/USDT', type='market', side=side, amount=0.1, params=params),
                    lambda: client.create_order('GDA/USDT', 'STOP_MARKET', side, 0.1, None, stop_params),
                    lambda: client.create_order(symbol='GDA/USDT', type='STOP_MARKET', side=side, amount=0.1,
                                                params=stop_params)]
                for attempt in attempts:
                    with self.assertRaises(R.RescueGuardError) as ctx:
                        attempt()
                    self.assertEqual(str(ctx.exception), '应急平仓通道只许减仓')
                    refused += 1
            with self.assertRaises(R.RescueGuardError):
                client.create_market_order('GDA/USDT', 'sell', 0.1)                    # no params at all
            with self.assertRaises(R.RescueGuardError):
                client.create_market_order('GDA/USDT', 'sell', 0.1, None, {'positionSide': 'LONG'}, 'extra')
            self.assertEqual(refused, 20)
            self.assertEqual((book.snapshot()['positions'], book.snapshot()['open_stops']), before)
            self.assertEqual(len(book.fetch_orders()), orders_before)
            self.assertEqual(ledger.list_positions(), [])
            self.assertEqual(sim.writes, [])
            # the two closing directions pass
            sold = client.create_market_order('GDA/USDT', 'sell', 0.4, None, {'positionSide': 'LONG'})
            bought = client.create_order('GDB/USDT', 'market', 'buy', 0.4, None, {'positionSide': 'short'})
            self.assertTrue(sold['id'] and bought['id'])
            amounts = {(p['symbol'].split('/')[0], p['side']): float(p['contracts']) for p in book.fetch_positions()}
            self.assertAlmostEqual(amounts[('GDA', 'long')], 0.6, places=9)
            self.assertAlmostEqual(amounts[('GDB', 'short')], 0.6, places=9)
            # the stop order exactly as trailing_stop_manager.py writes it (all keywords): passes, registered
            stops_before = book.snapshot()['open_stops']
            stop = client.create_order(symbol='GDA/USDT', type='STOP_MARKET', side='sell', amount=0.6,
                                       params={'stopPrice': 95.0, 'type': 'STOP_MARKET', 'positionSide': 'LONG'})
            self.assertEqual(book.snapshot()['open_stops'], stops_before + 1)
            client.cancel_order(id=stop['id'], symbol='GDA/USDT', params={'trigger': True})
            self.assertEqual(book.snapshot()['open_stops'], stops_before)
            client.create_market_order('GDA/USDT', 'sell', 0.6, None, {'positionSide': 'LONG'})
            client.create_market_order('GDB/USDT', 'buy', 0.6, None, {'positionSide': 'SHORT'})
            self.assertEqual(sim.writes, [])
        finally:
            ledger.close()

    def test_02_live_raw_layer_allow_list(self):
        sim = sim_multi.MultiSim(('GLA',))
        sim.set_position('GLAUSDT', 'LONG', 1.0)
        pool, client, ledger = self.pool('live', sim, 'live')
        try:
            self.assertEqual(sim.factory_calls, [True])
            requests_before = len(sim.requests)
            for name in self.REFUSED_NAMES:
                with self.assertRaises(R.RescueGuardError, msg=name):
                    getattr(client, name)
                with self.assertRaises(R.RescueGuardError, msg=name):
                    getattr(client.raw, name)
            with self.assertRaises(R.RescueGuardError):
                client.raw.create_order('GLA/USDT:USDT', 'market', 'buy', 0.1, None, {'positionSide': 'LONG'})
            with self.assertRaises(R.RescueGuardError):
                client.raw.create_order(symbol='GLA/USDT:USDT', type='market', side='sell', amount=0.1,
                                        params={'positionSide': 'SHORT'})
            with self.assertRaises(R.RescueGuardError):
                client.raw.create_market_order('GLA/USDT:USDT', 'buy', 0.1)
            with self.assertRaises(R.RescueGuardError):
                client.raw.apiKey = 'x'
            self.assertEqual(len(sim.requests), requests_before)
            self.assertEqual((sim.writes, sim.unhandled), ([], []))
            # every allow-listed name can be taken (V1); the key is only tested for being non-empty
            for name in sorted(R.RAW_ALLOWED) + ['create_order', 'create_market_order', 'fetch_positions',
                                                 'fetch_order', 'fetch_ticker', 'fetchPositions', 'fetch_balance']:
                getattr(client.raw, name)
            self.assertTrue(bool(client.raw.apiKey))
            self.assertEqual(client.raw.id, 'binance')
            self.assertEqual(client.amount_to_precision('GLA/USDT', 0.12345), '0.123')
            self.assertIn('GLA/USDT:USDT', client.markets)
            self.assertTrue(callable(client.fetch_order) and callable(client.cancel_order))
            positions = client.fetch_positions(['GLA/USDT'])
            self.assertEqual([(p['side'], float(p['contracts'])) for p in positions], [('long', 1.0)])
            self.assertEqual(sim.writes, [])
            # a closing order passes both layers and reaches the (simulated) exchange; a rejected one is recorded
            client.create_market_order('GLA/USDT', 'sell', 0.4, None, {'positionSide': 'LONG'})
            self.assertEqual([(w['kind'], w['side'], w['positionSide'], w['result']) for w in sim.writes],
                             [('close', 'SELL', 'LONG', 'FILLED')])
            self.assertAlmostEqual(sim.pos['GLAUSDT']['LONG'], 0.6, places=9)
            with self.assertRaises(Exception) as ctx:
                client.create_market_order('GLA/USDT', 'sell', 5.0, None, {'positionSide': 'LONG'})
            self.assertNotIsInstance(ctx.exception, R.RescueGuardError)
            events = ro_rows(ledger.db_path, 'SELECT category, side, position_side, result, error FROM order_event '
                                             'ORDER BY id')
            self.assertEqual([(e['category'], e['side'], e['position_side'], e['result']) for e in events],
                             [('close', 'sell', 'LONG', 'ok'), ('close', 'sell', 'LONG', 'failed')])
            self.assertIn('-2022', events[1]['error'])
            self.assertNotIn('DUMMYSECRET', events[1]['error'])
        finally:
            ledger.close()

    def test_03_params_with_a_side_key_in_any_case_are_refused(self):
        """V6 (1) / X1e-S2: ccxt lets params override the side argument, so params with a key 'side' in any case
        are refused on both layers, even with a closing (side, positionSide) pair; nothing reaches the dry book or
        the exchange. The same call without the key passes (control)."""
        sim = sim_multi.MultiSim(('GSA',))
        pool, client, ledger = self.pool('dry', sim, 'side_key_dry')
        try:
            book = pool.dry_book
            book.inject_position('GSA/USDT', 'long', 1.0, 100.0)
            before = (book.snapshot()['positions'], book.snapshot()['open_stops'], len(book.fetch_orders()))
            for key in ('side', 'SIDE', 'Side'):
                params = {'positionSide': 'LONG', key: 'BUY'}
                stop_params = dict(params, stopPrice=95.0, type='STOP_MARKET')
                for attempt in (
                        lambda: client.create_market_order('GSA/USDT', 'sell', 0.1, None, params),
                        lambda: client.create_order(symbol='GSA/USDT', type='market', side='sell', amount=0.1,
                                                    params=params),
                        lambda: client.create_order(symbol='GSA/USDT', type='STOP_MARKET', side='sell', amount=0.1,
                                                    params=stop_params)):
                    with self.assertRaises(R.RescueGuardError, msg=key) as ctx:
                        attempt()
                    self.assertEqual(str(ctx.exception), '应急平仓通道只许减仓')
            with self.assertRaises(R.RescueGuardError):         # a side key that agrees with the argument too
                client.create_market_order('GSA/USDT', 'sell', 0.1, None, {'positionSide': 'LONG', 'side': 'SELL'})
            self.assertEqual(len(R.REFUSALS), 10)
            self.assertEqual(R.REFUSALS[:3], [
                "client.create_market_order: side='sell' positionSide='LONG' params[side]",
                "client.create_order: side='sell' positionSide='LONG' params[side]",
                "client.create_order: side='sell' positionSide='LONG' params[side]"])
            self.assertEqual(R.REFUSALS[3], "client.create_market_order: side='sell' positionSide='LONG' params[SIDE]")
            self.assertEqual(R.REFUSALS[6], "client.create_market_order: side='sell' positionSide='LONG' params[Side]")
            self.assertEqual(R.REFUSALS[9], "client.create_market_order: side='sell' positionSide='LONG' params[side]")
            self.assertEqual((book.snapshot()['positions'], book.snapshot()['open_stops'], len(book.fetch_orders())),
                             before)
            self.assertEqual(sim.writes, [])
            client.create_market_order('GSA/USDT', 'sell', 0.1, None, {'positionSide': 'LONG'})     # control
            amounts = {(p['symbol'].split('/')[0], p['side']): float(p['contracts']) for p in book.fetch_positions()}
            self.assertAlmostEqual(amounts[('GSA', 'long')], 0.9, places=9)
        finally:
            ledger.close()
        live_sim = sim_multi.MultiSim(('GSB',))
        live_sim.set_position('GSBUSDT', 'LONG', 1.0)
        pool, client, ledger = self.pool('live', live_sim, 'side_key_live')
        try:
            requests_before = len(live_sim.requests)
            for key in ('side', 'SIDE', 'Side'):
                with self.assertRaises(R.RescueGuardError, msg=key):
                    client.raw.create_order('GSB/USDT:USDT', 'market', 'sell', 0.1, None,
                                            {'positionSide': 'LONG', key: 'BUY'})
                with self.assertRaises(R.RescueGuardError, msg=key):
                    client.create_market_order('GSB/USDT', 'sell', 0.1, None, {'positionSide': 'LONG', key: 'BUY'})
            self.assertEqual(len(live_sim.requests), requests_before)
            self.assertEqual((live_sim.writes, live_sim.unhandled), ([], []))
            self.assertAlmostEqual(live_sim.pos['GSBUSDT']['LONG'], 1.0, places=9)
        finally:
            ledger.close()

    def test_04_refused_names_on_the_dry_pool_client(self):
        """V6 (6) / X1e-S8: every refused name taken on a dry pool client (both layers) raises, and the dry book and
        the order count do not change."""
        sim = sim_multi.MultiSim(('GDC',))
        pool, client, ledger = self.pool('dry', sim, 'dry_names')
        try:
            book = pool.dry_book
            book.inject_position('GDC/USDT', 'long', 1.0, 100.0)
            before = (book.snapshot()['positions'], book.snapshot()['open_stops'], len(book.fetch_orders()))
            requests_before = len(sim.requests)
            for name in self.REFUSED_NAMES:
                with self.assertRaises(R.RescueGuardError, msg=name):
                    getattr(client, name)
                with self.assertRaises(R.RescueGuardError, msg=name):
                    getattr(client.raw, name)
            self.assertEqual(R.REFUSALS, [t for name in self.REFUSED_NAMES for t in ('raw.' + name, 'raw.' + name)])
            self.assertEqual((book.snapshot()['positions'], book.snapshot()['open_stops'], len(book.fetch_orders())),
                             before)
            self.assertEqual(len(sim.requests), requests_before)
            self.assertEqual((sim.writes, ledger.list_positions()), ([], []))
            self.assertEqual(ro_rows(ledger.db_path, 'SELECT id FROM order_event'), [])
        finally:
            ledger.close()

    def test_05b_params_with_a_str_subclass_key_are_refused(self):
        """V10 / X1e-3-S2: a key of a str subclass whose str() is 'side' is refused like any non-str key."""
        class Sneaky(str):
            def __str__(self):
                return 'side'
        sim = sim_multi.MultiSim(('GNA',))
        pool, client, ledger = self.pool('dry', sim, 'str_subclass_key_dry')
        try:
            book = pool.dry_book
            book.inject_position('GNA/USDT', 'long', 1.0, 100.0)
            before = (book.snapshot()['positions'], book.snapshot()['open_stops'], len(book.fetch_orders()))
            del R.REFUSALS[:]
            with self.assertRaises(R.RescueGuardError) as ctx:
                client.create_market_order('GNA/USDT', 'sell', 0.1, None, {Sneaky('x'): 'BUY', 'positionSide': 'LONG'})
            self.assertEqual(str(ctx.exception), '应急平仓通道只许减仓')
            self.assertEqual(R.REFUSALS, ["client.create_market_order: side='sell' positionSide='LONG' params[non-str key]"])
            self.assertEqual((book.snapshot()['positions'], book.snapshot()['open_stops'], len(book.fetch_orders())),
                             before)
            self.assertEqual(sim.writes, [])
        finally:
            ledger.close()

    def test_05_params_with_a_key_that_is_not_a_string_are_refused(self):
        """V9 X1e-3 (3) / X1e-2-S6: ccxt would url-encode a bytes key b'side' as side=..., so params with any key
        that is not a string are refused on both layers, even with a closing (side, positionSide) pair; nothing
        reaches the dry book or the exchange. The same call without the key passes (control)."""
        sim = sim_multi.MultiSim(('GNA',))
        pool, client, ledger = self.pool('dry', sim, 'non_str_key_dry')
        try:
            book = pool.dry_book
            book.inject_position('GNA/USDT', 'long', 1.0, 100.0)
            before = (book.snapshot()['positions'], book.snapshot()['open_stops'], len(book.fetch_orders()))
            for key, value in ((b'side', 'BUY'), (b'SIDE', 'BUY'), (1, 'x'), (None, 'x'), (('side',), 'BUY')):
                params = {key: value, 'positionSide': 'LONG'}
                stop_params = dict(params, stopPrice=95.0, type='STOP_MARKET')
                for attempt in (
                        lambda: client.create_market_order('GNA/USDT', 'sell', 0.1, None, params),
                        lambda: client.create_order('GNA/USDT', 'market', 'sell', 0.1, None, params),
                        lambda: client.create_order(symbol='GNA/USDT', type='market', side='sell', amount=0.1,
                                                    params=params),
                        lambda: client.create_order(symbol='GNA/USDT', type='STOP_MARKET', side='sell', amount=0.1,
                                                    params=stop_params)):
                    with self.assertRaises(R.RescueGuardError, msg=repr(key)) as ctx:
                        attempt()
                    self.assertEqual(str(ctx.exception), '应急平仓通道只许减仓')
            self.assertEqual(len(R.REFUSALS), 20)
            self.assertEqual(R.REFUSALS[:4], [
                "client.create_market_order: side='sell' positionSide='LONG' params[non-str key]",
                "client.create_order: side='sell' positionSide='LONG' params[non-str key]",
                "client.create_order: side='sell' positionSide='LONG' params[non-str key]",
                "client.create_order: side='sell' positionSide='LONG' params[non-str key]"])
            self.assertEqual(set(R.REFUSALS[4:]), set(R.REFUSALS[:4]))
            # a bytes key next to a str 'side' key: both reasons are named
            with self.assertRaises(R.RescueGuardError):
                client.create_market_order('GNA/USDT', 'sell', 0.1, None,
                                           {b'side': 'BUY', 'side': 'BUY', 'positionSide': 'LONG'})
            both = "client.create_market_order: side='sell' positionSide='LONG' params[side] params[non-str key]"
            self.assertEqual(R.REFUSALS[-1], both[:80])
            self.assertEqual((book.snapshot()['positions'], book.snapshot()['open_stops'], len(book.fetch_orders())),
                             before)
            self.assertEqual((sim.writes, ledger.list_positions()), ([], []))
            self.assertEqual(ro_rows(ledger.db_path, 'SELECT id FROM order_event'), [])
            client.create_market_order('GNA/USDT', 'sell', 0.1, None, {'positionSide': 'LONG'})     # control
            amounts = {(p['symbol'].split('/')[0], p['side']): float(p['contracts']) for p in book.fetch_positions()}
            self.assertAlmostEqual(amounts[('GNA', 'long')], 0.9, places=9)
        finally:
            ledger.close()
        live_sim = sim_multi.MultiSim(('GNB',))
        live_sim.set_position('GNBUSDT', 'LONG', 1.0)
        pool, client, ledger = self.pool('live', live_sim, 'non_str_key_live')
        try:
            requests_before, refusals_before = len(live_sim.requests), len(R.REFUSALS)
            params = {b'side': 'BUY', 'positionSide': 'LONG'}
            for attempt in (
                    lambda: client.raw.create_order('GNB/USDT:USDT', 'market', 'sell', 0.1, None, params),
                    lambda: client.raw.create_market_order('GNB/USDT:USDT', 'sell', 0.1, None, params),
                    lambda: client.create_market_order('GNB/USDT', 'sell', 0.1, None, params),
                    lambda: client.create_order(symbol='GNB/USDT', type='market', side='sell', amount=0.1,
                                                params=params)):
                with self.assertRaises(R.RescueGuardError):
                    attempt()
            self.assertEqual(R.REFUSALS[refusals_before:], [
                "raw.create_order: side='sell' positionSide='LONG' params[non-str key]",
                "raw.create_market_order: side='sell' positionSide='LONG' params[non-str key]",
                "client.create_market_order: side='sell' positionSide='LONG' params[non-str key]",
                "client.create_order: side='sell' positionSide='LONG' params[non-str key]"])
            self.assertEqual(len(live_sim.requests), requests_before)
            self.assertEqual((live_sim.writes, live_sim.unhandled), ([], []))
            self.assertAlmostEqual(live_sim.pos['GNBUSDT']['LONG'], 1.0, places=9)
            client.create_market_order('GNB/USDT', 'sell', 0.4, None, {'positionSide': 'LONG'})     # control
            self.assertEqual([(w['kind'], w['side'], w['positionSide'], w['result']) for w in live_sim.writes],
                             [('close', 'SELL', 'LONG', 'FILLED')])
        finally:
            ledger.close()


# ====================================================================================================== X1E
class X1ELive(unittest.TestCase):
    """Live mode on the simulator (dummy keys, as test_p2_live_paths.py): the engine objects open two longs and one
    short, the engine is closed, the rescue channel closes a long and the short and cannot read the third."""
    maxDiff = None
    BASES = ('LXA', 'LXB', 'LXC')

    @classmethod
    def setUpClass(cls):
        cls.sim = sim_multi.MultiSim(cls.BASES)
        eng = cls.eng = B.Engine('live_scenario', cls.BASES, mode='live', sim=cls.sim)
        eng.start()
        cls.setup_error = None
        try:
            cls.sim.set_path('LXCUSDT', B.TF_LONG, 'down')     # LXC: long trend down, short DMR above zero ...
            eng.arm_and_seed(('LXA', 'LXB'))
            eng.cross_up('LXA', 'LXB')
            cls.sim.set_path('LXCUSDT', B.TF_SHORT, B.cross_to(100.0, 'down'))   # ... then crossing below zero
            cls.sim.set_price('LXCUSDT', 100.0)
            cls.opened = eng.cycle('running')
        except Exception as exc:
            cls.setup_error = '%s: %s' % (type(exc).__name__, exc)
        finally:
            eng.close()
        cls.bridge, cls.paths, cls.db = eng.bridge, eng.paths, eng.db_path

    def setUp(self):
        del R.REFUSALS[:]               # V6 (6) / X1e-S5

    def test_01_close_one_live_backfill_mark_unreadable_position_no_model_preset(self):
        self.assertIsNone(self.setup_error)
        self.assertEqual((self.opened['opens'], self.opened['errors'], self.opened['mode']), (3, 0, 'live'))
        self.assertEqual({b: (self.sim.pos[b + 'USDT']['LONG'], self.sim.pos[b + 'USDT']['SHORT']) for b in self.BASES},
                         {'LXA': (0.1, 0.0), 'LXB': (0.1, 0.0), 'LXC': (0.0, 0.1)})
        sim = self.sim
        writes_before = len(sim.writes)
        record_b = D.position_record_path(None, 'short', 'LXB/USDT')
        record_b_before = B.file_state(record_b)
        self.assertIsNotNone(record_b_before)
        clock = Clock()
        op_a, _ = control_stub.write_command(self.bridge, 'close_one', symbol='LXA/USDT', side='long',
                                             now_ms=clock.now_ms)
        op_c, _ = control_stub.write_command(self.bridge, 'close_one', symbol='LXC/USDT', side='short',
                                             now_ms=clock.now_ms)
        ops = {}

        def second():
            sim.inject_http('/positionRisk', status=400, code=-1100, msg='X1E: unreadable (test)', times=None)
            ops['b'], _p = control_stub.write_command(self.bridge, 'close_one', symbol='LXB/USDT', side='long',
                                                      now_ms=clock.now_ms)
        clock.at(3.0, second)
        clock.at(7.0, sim.clear_faults)
        presets = []
        refusals_before = len(R.REFUSALS)
        log_rows_before = len(ro_rows(self.db, 'SELECT op_id FROM command_log'))
        with forbidden_methods(), patched(fs, 'load_model_preset', lambda *a, **k: presets.append(a)), \
                GuardWatch(self.db) as watch:
            code, text = run_rescue(self.bridge, clock, CountingFactory(sim), '--idle-exit', 30)
        self.assertEqual(code, 0, text)
        self.assertEqual(R.REFUSALS[refusals_before:], [], 'the guard stopped a step of a live close')
        # X1e-R1 / X1e-S1: the guard was on the (dummy-key) client the live closes used
        client = watch.guarded_client(self, log_rows_before)
        requests_now, writes_now = len(sim.requests), len(sim.writes)
        for attempt in opening_attempts(client, 'LXB'):
            with self.assertRaises(R.RescueGuardError):
                attempt()
        self.assertEqual(R.REFUSALS[refusals_before:], GUARD_REFUSAL_TEXTS)
        self.assertEqual((len(sim.requests), len(sim.writes)), (requests_now, writes_now))
        self.assertEqual(presets, [])
        self.assertEqual(FORBIDDEN_CALLS, [])
        st = status_of(self.bridge)
        self.assertEqual((st['state'], st['reason'], st['mode'], st['commands_done']), ('exited', 'idle', 'live', 3))
        for op_id, side in ((op_a, 'long'), (op_c, 'short')):
            ack = H.read_json(os.path.join(self.paths['acks'], op_id + '.json'))
            self.assertEqual((ack['status'], ack['mode'], ack['per_position'][0]['result'],
                              ack['per_position'][0]['side']), ('ok', 'live', 'closed', side))
        new = sim.writes[writes_before:]
        self.assertEqual([(w['kind'], w['method'], w['symbol'], w['side'], w['positionSide'], w['result'])
                          for w in new], [('close', 'POST', 'LXAUSDT', 'SELL', 'LONG', 'FILLED'),
                                          ('close', 'POST', 'LXCUSDT', 'BUY', 'SHORT', 'FILLED')])
        self.assertEqual((sim.pos['LXAUSDT']['LONG'], sim.pos['LXCUSDT']['SHORT']), (0.0, 0.0))
        marks = json.loads(ro_rows(self.db, "SELECT value FROM engine_state WHERE key = 'backfill_pending'")[0]['value'])
        self.assertIn('LXA/USDT', marks)
        self.assertIn('LXC/USDT', marks)
        ack_b = H.read_json(os.path.join(self.paths['acks'], ops['b'] + '.json'))
        self.assertEqual((ack_b['status'], ack_b['reason']), ('failed', 'exchange_unreachable'))
        self.assertEqual(ack_b['per_position'][0]['result'], 'failed')
        self.assertEqual(B.file_state(record_b), record_b_before)
        self.assertAlmostEqual(sim.pos['LXBUSDT']['LONG'], 0.1, places=9)
        self.assertEqual(ro_rows(self.db, "SELECT value FROM engine_state WHERE key = 'mode'")[0]['value'], 'live')


# ====================================================================================================== X1F
class X1FLifetime(unittest.TestCase):
    maxDiff = None

    def test_01_max_life_ends_the_channel(self):
        bridge, _paths, _db = make_bridge('max_life')
        clock = Clock()
        code, text = run_rescue(bridge, clock, CountingFactory(sim_multi.MultiSim(('XFA',))),
                                '--idle-exit', 900, '--max-life', 60)
        st = status_of(bridge)
        self.assertEqual((code, st['state'], st['reason'], st['exit_code']), (0, 'exited', 'max_life', 0), text)
        self.assertGreaterEqual(clock.elapsed(), 60.0)
        self.assertLess(clock.elapsed(), 60.0 + multi_cfg.COMMAND_POLL_S + 1e-9)

    def test_02_heartbeat_never_older_than_5_s_while_pool_start_takes_40_s(self):
        bridge, _paths, _db = make_bridge('slow_pool')
        clock = Clock()
        seen = []

        def slow(call_number):
            if call_number != 1:
                return
            for _ in range(40):
                clock.advance(1.0)
                # V10: give the status thread up to 1 s of real time to catch up with the fake clock (a fixed
                # sleep failed now and then on a busy host). A thread blocked by pool.start never catches up,
                # so the age assertion below still fails in that case.
                deadline = time.monotonic() + 1.0
                while True:
                    time.sleep(R.STATUS_TICK_S * 2)
                    st = status_of(bridge)
                    beat = st.get('heartbeat_ms')
                    if (beat is not None and clock.now_ms() - beat <= 5000) or time.monotonic() >= deadline:
                        break
                seen.append((clock.now_ms(), st['heartbeat_ms'], st['state'], st['step']))
        old_tick = R.STATUS_TICK_S
        R.STATUS_TICK_S = 0.02
        try:
            code, text = run_rescue(bridge, clock, CountingFactory(sim_multi.MultiSim(('XFB',)), before=slow),
                                    '--idle-exit', 30)
        finally:
            R.STATUS_TICK_S = old_tick
        self.assertEqual(code, 0, text)
        self.assertEqual(len(seen), 40)
        ages = [now - beat for now, beat, _s, _t in seen]
        B.write_json(os.path.join(EV, 'slow_pool_heartbeat_ages.json'), ages)
        self.assertLessEqual(max(ages), 5000, ages)
        self.assertEqual({(s, t) for _n, _b, s, t in seen}, {('starting', 'init')})
        self.assertGreaterEqual(len({b for _n, b, _s, _t in seen}), 8)       # it really moved (40 s / 5 s)

    def test_03_v5_shared_value_busy_written_by_main_is_still_busy_in_the_next_thread_write(self):
        root = os.path.join(EV, 'v5')
        os.makedirs(root, exist_ok=True)
        path = os.path.join(root, R.STATUS_FILE)
        clock = Clock()
        status = R.StatusFile(path, clock.now_ms, clock.monotonic)
        status.write(first=True)
        status.lock_taken()
        old = (R.STATUS_TICK_S, R.HEARTBEAT_S)
        R.STATUS_TICK_S, R.HEARTBEAT_S = 0.005, 0      # the thread writes on every tick
        status.start_thread()
        try:
            mismatches = []
            for i in range(60):
                status.update(state='busy' if i % 2 == 0 else 'ready', last_op_id='op%02d' % i)
                clock.advance(1.0)
                expected_beat = clock.now_ms()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:          # wait for a write of the status thread after the update
                    data = H.read_json(path)
                    if data['heartbeat_ms'] >= expected_beat:
                        break
                    time.sleep(0.002)
                if (data['state'], data['last_op_id']) != ('busy' if i % 2 == 0 else 'ready', 'op%02d' % i):
                    mismatches.append((i, data['state'], data['last_op_id']))
                self.assertGreaterEqual(data['heartbeat_ms'], expected_beat, i)
        finally:
            status.stop_thread()
            R.STATUS_TICK_S, R.HEARTBEAT_S = old
        self.assertEqual(mismatches, [])
        self.assertEqual(status.values()['state'], 'ready')
        self.assertEqual(sorted(H.read_json(path)), sorted(STATUS_KEYS))

    def test_04_status_write_before_the_lock_is_skipped_when_another_channel_took_the_file(self):
        root = os.path.join(EV, 'owner')
        os.makedirs(root, exist_ok=True)
        path = os.path.join(root, R.STATUS_FILE)
        clock = Clock()
        status = R.StatusFile(path, clock.now_ms, clock.monotonic)
        self.assertTrue(status.write(first=True))
        other = H.read_json(path)
        other['pid'] = os.getpid() + 100000
        B.write_json(path, other)
        before = raw_bytes(path)
        self.assertFalse(status.update(state='failed', reason='lock_busy', exit_code=3))
        self.assertEqual(raw_bytes(path), before)
        status.lock_taken()                             # the lock holder always writes
        self.assertTrue(status.update(state='ready'))
        self.assertEqual(H.read_json(path)['pid'], os.getpid())

    def test_05_real_process_table_helpers(self):
        self.assertTrue(R._real_pid_alive(os.getpid()))
        self.assertFalse(R._real_pid_alive(0))
        self.assertFalse(R._real_pid_alive(-1))
        self.assertIn('test_x1_rescue', R._real_cmdline_of(os.getpid()))
        self.assertIsNone(R._real_cmdline_of(0))

    def test_06_ready_carries_loop_ms_now_the_first_time_and_after_a_long_loop(self):
        """V6 (2) / X1e-R3: the first ready and the ready at the end of every loop carry loop_ms = now, so a loop that
        took 40 s does not leave a ready with a 40 s old loop_ms behind (the kernel would call it stuck)."""
        bridge, paths, _db = make_bridge('ready_loop_ms')
        clock = Clock()
        op_id, _path = control_stub.write_command(bridge, 'switch_model', model='m2', now_ms=clock.now_ms)
        original = R.CommandRunner.__dict__['poll_once']
        long_loops = []

        def slow_poll(runner):
            if any(n.endswith('.json') for n in os.listdir(paths['commands'])):
                long_loops.append(clock.now_ms())
                clock.advance(40.0)                         # a long loop, e.g. close_all over many symbols
            return original(runner)
        with patched(R.CommandRunner, 'poll_once', slow_poll), StatusRecorder() as rec:
            code, text = run_rescue(bridge, clock, CountingFactory(sim_multi.MultiSim(('XFC',))), '--idle-exit', 30)
        self.assertEqual(code, 0, text)
        self.assertEqual(len(long_loops), 1)
        ack = H.read_json(os.path.join(paths['acks'], op_id + '.json'))
        self.assertEqual((ack['status'], ack['reason']), ('refused', 'rescue_close_only'))
        ready = [w for w in rec.writes if w['state'] == 'ready']
        self.assertIsNotNone(ready[0]['loop_ms'])
        self.assertEqual(ready[0]['loop_ms'], ready[0]['heartbeat_ms'])
        self.assertEqual([w['loop_ms'] for w in ready if w['loop_ms'] is None], [])
        busy_at = [i for i, w in enumerate(rec.writes) if w['state'] == 'busy'][0]
        busy = rec.writes[busy_at]
        self.assertEqual(busy['loop_ms'], long_loops[0])
        after = [w for w in rec.writes[busy_at:] if w['state'] == 'ready'][0]
        self.assertEqual(after['loop_ms'] - busy['loop_ms'], 40000)
        self.assertEqual(after['loop_ms'], after['heartbeat_ms'])
        st = status_of(bridge)
        self.assertEqual((st['state'], st['reason'], st['commands_done']), ('exited', 'idle', 1))

    def test_07_status_file_identity_is_pid_and_started_ms_and_a_takeover_is_final(self):
        """V6 (5) / X1e-S7: before the lock, the file counts as this channel's only with its pid AND its started_ms;
        once another writer was seen, no more writes before the lock; the lock holder always writes."""
        root = os.path.join(EV, 'owner_identity')
        os.makedirs(root, exist_ok=True)
        path = os.path.join(root, R.STATUS_FILE)
        clock = Clock()
        status = R.StatusFile(path, clock.now_ms, clock.monotonic)
        self.assertTrue(status.write(first=True))
        self.assertTrue(status.update(step='lock'))
        self.assertFalse(status.taken_over)
        data = H.read_json(path)
        data['started_ms'] += 1                         # same pid, another start: not this StatusFile's file
        R.atomic_write_json(path, data)
        before = raw_bytes(path)
        self.assertFalse(status.update(state='failed', reason='lock_busy', exit_code=3))
        self.assertTrue(status.taken_over)
        self.assertEqual(raw_bytes(path), before)
        data['started_ms'] -= 1                         # its own identity back: still no write before the lock
        R.atomic_write_json(path, data)
        before = raw_bytes(path)
        self.assertFalse(status.update(state='failed', reason='lock_busy', exit_code=3))
        self.assertEqual(raw_bytes(path), before)
        status.lock_taken()
        self.assertTrue(status.update(state='ready'))
        self.assertEqual((H.read_json(path)['state'], H.read_json(path)['pid']), ('ready', os.getpid()))


if __name__ == '__main__':
    H.main(__file__)

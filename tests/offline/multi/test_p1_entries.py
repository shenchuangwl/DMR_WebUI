# -*- coding: utf-8 -*-
"""BM-10 - entry functions of bit_short_term_main.py / bit_long_term_main.py (contract section 8).

The two files are imported as modules inside the staged copy; main() and the __main__ block never run.
  * run_*_strategy() with no argument constructs the classes with exactly the pre-change calls, in the
    pre-change order (checked with recording stand-ins for the classes);
  * with arguments it passes them through as section 8 says; only non-None parameters become keywords;
  * the ``fetch`` and ``error`` reports to event_sink, the early return on a failed fetch, the separator
    line, and that a failing sink never disturbs the round;
  * one round through the REAL classes: no argument (three / two exchange clients are created, as before)
    and injected (no client is created; events, permit, per-symbol log names, records written once);
  * setup_*_schedule(timeframe=..., job=...) registers the given job at the same times as the built-in
    table does for that timeframe.
Not asserted: whether an ``exchange`` passed WITHOUT ``config`` also shares the data fetcher with the
order executor (section 8 only specifies it for ``config``).
"""
import contextlib
import datetime as dt
import inspect
import io
import os
import re
import unittest
from unittest import mock

import schedule

import p1_harness as H
import p1_support as S
from p1_support import EX, KINDS, SIM

import bit.bit_long_term_main as long_main
import bit.bit_short_term_main as short_main

M = S.MARKET_ID
LINE = re.compile(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} - (?P<name>.+?) - (?P<level>[A-Z]+) - (?P<msg>.*)$')
ROWS = ['row-1', 'row-2', 'row-3']       # stands in for the DataFrame returned by get_and_save_data()

PROGRAMS = {
    'short': {
        'module': short_main, 'run': short_main.run_short_term_strategy,
        'setup': short_main.setup_short_term_schedule, 'config_name': 'SHORT_TERM_CONFIG',
        'logger': 'ShortTermMain', 'done': '短周期策略执行完成（双时间框架协调版）',
        'run_params': ['config', 'long_config', 'exchange', 'open_permit', 'event_sink'],
        'classes': {'fetcher': 'ShortTermDataFetcher', 'pm': 'ShortTermPositionManager',
                    'exe': 'ShortTermOrderExecutor', 'risk': 'ShortTermRiskManager',
                    'long_fetcher': 'LongTermDataFetcher', 'engine': 'ShortTermDMRStrategy'},
    },
    'long': {
        'module': long_main, 'run': long_main.run_long_term_strategy,
        'setup': long_main.setup_long_term_schedule, 'config_name': 'LONG_TERM_CONFIG',
        'logger': 'LongTermMain', 'done': '长周期策略执行完成（双时间框架趋势判断版）',
        'run_params': ['config', 'exchange', 'open_permit', 'event_sink'],
        'classes': {'fetcher': 'LongTermDataFetcher', 'pm': 'LongTermPositionManager',
                    'exe': 'LongTermOrderExecutor', 'risk': 'LongTermRiskManager',
                    'engine': 'LongTermDMRStrategy'},
    },
}


class Recorded:
    """Recording stand-ins for the classes an entry function instantiates."""

    def __init__(self, kind, parent, mocks, logger_setup):
        self.kind = kind
        self.parent = parent
        self.mocks = mocks
        self.logger_setup = logger_setup
        for role, m in mocks.items():
            setattr(self, role, m)
            setattr(self, role + '_obj', m.return_value)
        self.fetcher_obj.get_and_save_data.return_value = ROWS

    def calls(self, component_kwargs=None, exe_kwargs=None, long_fetcher_kwargs=None, engine_kwargs=None,
              fetcher_kwargs=None):
        """The full expected call sequence, in the pre-change order."""
        c = mock.call
        component_kwargs = component_kwargs or {}
        ex = self.fetcher_obj.exchange
        seq = [c.fetcher(**(fetcher_kwargs or {})),
               c.pm(ex, **component_kwargs),
               c.exe(ex, self.pm_obj, **(exe_kwargs or {})),
               c.risk(ex, **component_kwargs)]
        engine_args = [self.fetcher_obj, self.exe_obj, self.pm_obj, self.risk_obj]
        if self.kind == 'short':
            seq.append(c.long_fetcher(**(long_fetcher_kwargs or {})))
            engine_args.append(self.long_fetcher_obj)
        seq += [c.fetcher().get_and_save_data(),
                c.engine(*engine_args, **(engine_kwargs or {})),
                c.engine().reconcile_state(),
                c.engine().run_strategy(ROWS)]
        return seq


@contextlib.contextmanager
def recorded(kind):
    program = PROGRAMS[kind]
    module = program['module']
    parent = mock.Mock()
    with contextlib.ExitStack() as stack:
        mocks = {}
        for role, name in program['classes'].items():
            mocks[role] = stack.enter_context(mock.patch.object(module, name))
            parent.attach_mock(mocks[role], role)
        logger_setup = stack.enter_context(mock.patch.object(module, 'setup_logger', wraps=module.setup_logger))
        yield Recorded(kind, parent, mocks, logger_setup)


def run_quietly(function, *args, **kwargs):
    """Call an entry function; returns (return value, what it printed)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        returned = function(*args, **kwargs)
    return returned, out.getvalue()


def log_records(path):
    out = []
    for line in H.read_text(path).splitlines():
        m = LINE.match(line)
        if m is None:
            raise AssertionError('log line does not have the documented format: %r' % line[:200])
        out.append((m.group('name'), m.group('level'), m.group('msg')))
    return out


def count_record(path, name, level, message):
    """How many lines of a (possibly shared, long-lived) log file are exactly this record."""
    if not os.path.exists(path):
        return 0
    wanted = (name, level, message)
    total = 0
    for line in H.read_text(path).splitlines():
        m = LINE.match(line)
        if m is not None and (m.group('name'), m.group('level'), m.group('msg')) == wanted:
            total += 1
    return total


def make_job():
    """A plain callable standing in for the multi-coin engine's round; ``job.calls`` counts invocations."""
    calls = []

    def engine_round():
        calls.append(1)

    engine_round.calls = calls
    return engine_round


class EntryCallShapeTests(S.P1TestCase):

    def test_signatures(self):
        for kind, program in PROGRAMS.items():
            with self.subTest(kind=kind):
                params = inspect.signature(program['run']).parameters
                self.assertEqual(list(params), program['run_params'])
                self.assertTrue(all(p.default is None for p in params.values()))
                params = inspect.signature(program['setup']).parameters
                self.assertEqual(list(params), ['timeframe', 'job'])
                self.assertTrue(all(p.default is None for p in params.values()))

    def test_no_argument_calls_are_the_pre_change_calls(self):
        for kind, program in PROGRAMS.items():
            with self.subTest(kind=kind):
                global_config = KINDS[kind]['global_config']
                with recorded(kind) as rec:
                    returned, printed = run_quietly(program['run'])
                self.assertIsNone(returned)
                # literally Fetcher(), PositionManager(exchange), Executor(exchange, pm), RiskManager(exchange),
                # [LongTermDataFetcher()], Engine(fetcher, executor, pm, risk[, long_fetcher]) - no keyword at all
                self.assertEqual(rec.parent.mock_calls, rec.calls())
                self.assertIs(rec.engine_obj.run_strategy.call_args.args[0], ROWS)
                rec.logger_setup.assert_called_once_with(name=program['logger'],
                                                         log_file=global_config['log_config']['log_file'])
                self.assertIn('-' * 200 + '\n', printed)

    def test_all_arguments_are_passed_through(self):
        for kind, program in PROGRAMS.items():
            with self.subTest(kind=kind):
                cfg, lcfg = self.configs(kind)
                exchange, permit, sink = object(), S.Permit(), S.Sink()
                kwargs = dict(config=cfg, exchange=exchange, open_permit=permit, event_sink=sink)
                if kind == 'short':
                    kwargs['long_config'] = lcfg
                with recorded(kind) as rec:
                    returned, printed = run_quietly(program['run'], **kwargs)
                self.assertIsNone(returned)
                self.assertEqual(rec.parent.mock_calls, rec.calls(
                    fetcher_kwargs={'config': cfg, 'exchange': exchange},
                    component_kwargs={'config': cfg},
                    exe_kwargs={'config': cfg, 'data_fetcher': rec.fetcher_obj},
                    long_fetcher_kwargs={'config': lcfg, 'exchange': exchange},
                    engine_kwargs={'config': cfg, 'open_permit': permit, 'event_sink': sink}))
                # the very objects, not copies
                self.assertIs(rec.fetcher.call_args.kwargs['config'], cfg)
                self.assertIs(rec.fetcher.call_args.kwargs['exchange'], exchange)
                self.assertIs(rec.engine.call_args.kwargs['config'], cfg)
                self.assertIs(rec.engine.call_args.kwargs['open_permit'], permit)
                self.assertIs(rec.engine.call_args.kwargs['event_sink'], sink)
                if kind == 'short':
                    self.assertIs(rec.long_fetcher.call_args.kwargs['config'], lcfg)
                    self.assertIs(rec.long_fetcher.call_args.kwargs['exchange'], exchange)
                rec.logger_setup.assert_called_once_with(name='%s[%s]' % (program['logger'], S.SYMBOL),
                                                         log_file=cfg['log_config']['log_file'])
                self.assertEqual(sink.events, [('fetch', {'symbol': S.SYMBOL, 'program': KINDS[kind]['program'],
                                                          'ok': True, 'rows': len(ROWS)})])
                self.assertEqual(permit.calls, [])
                self.assertIn('-' * 200 + '\n', printed)

    def test_only_non_none_parameters_become_keywords(self):
        for kind, program in PROGRAMS.items():
            cfg, lcfg = self.configs(kind)
            permit, sink = S.Permit(), S.Sink()
            with self.subTest(kind=kind, given='config'):
                with recorded(kind) as rec:
                    run_quietly(program['run'], config=cfg)
                self.assertEqual(rec.parent.mock_calls, rec.calls(
                    fetcher_kwargs={'config': cfg}, component_kwargs={'config': cfg},
                    exe_kwargs={'config': cfg, 'data_fetcher': rec.fetcher_obj},
                    engine_kwargs={'config': cfg}))        # short: LongTermDataFetcher() without long_config
            with self.subTest(kind=kind, given='open_permit'):
                with recorded(kind) as rec:
                    run_quietly(program['run'], open_permit=permit)
                self.assertEqual(rec.parent.mock_calls, rec.calls(engine_kwargs={'open_permit': permit}))
            with self.subTest(kind=kind, given='event_sink'):
                with recorded(kind) as rec:
                    run_quietly(program['run'], event_sink=sink)
                self.assertEqual(rec.parent.mock_calls, rec.calls(engine_kwargs={'event_sink': sink}))
                self.assertEqual(sink.of('fetch'), [{'symbol': KINDS[kind]['global_config']['symbol'],
                                                    'program': KINDS[kind]['program'], 'ok': True,
                                                    'rows': len(ROWS)}])
            with self.subTest(kind=kind, given='exchange'):
                exchange = object()
                with recorded(kind) as rec:
                    run_quietly(program['run'], exchange=exchange)
                self.assertEqual(rec.fetcher.call_args, mock.call(exchange=exchange))
                self.assertEqual(rec.pm.call_args, mock.call(rec.fetcher_obj.exchange))
                self.assertEqual(rec.risk.call_args, mock.call(rec.fetcher_obj.exchange))
                self.assertEqual(rec.exe.call_args.args, (rec.fetcher_obj.exchange, rec.pm_obj))
                self.assertNotIn('config', rec.exe.call_args.kwargs)
                self.assertEqual(rec.engine.call_args.kwargs, {})
                if kind == 'short':
                    self.assertEqual(rec.long_fetcher.call_args, mock.call(exchange=exchange))
        with self.subTest(kind='short', given='long_config'):
            cfg, lcfg = self.configs('short')
            with recorded('short') as rec:
                run_quietly(short_main.run_short_term_strategy, long_config=lcfg)
            self.assertEqual(rec.parent.mock_calls, rec.calls(long_fetcher_kwargs={'config': lcfg}))

    def test_failed_fetch_returns_early(self):
        for kind, program in PROGRAMS.items():
            for with_sink in (False, True):
                with self.subTest(kind=kind, with_sink=with_sink):
                    sink = S.Sink()
                    with recorded(kind) as rec:
                        rec.fetcher_obj.get_and_save_data.return_value = None
                        returned, printed = run_quietly(program['run'], **({'event_sink': sink} if with_sink else {}))
                    self.assertIsNone(returned)
                    rec.engine.assert_not_called()
                    self.assertNotIn('-' * 200, printed)
                    self.assertEqual(sink.events, [('fetch', {'symbol': KINDS[kind]['global_config']['symbol'],
                                                              'program': KINDS[kind]['program'], 'ok': False,
                                                              'rows': None})] if with_sink else [])

    def test_exception_is_caught_and_reported(self):
        for kind, program in PROGRAMS.items():
            symbol = KINDS[kind]['global_config']['symbol']
            with self.subTest(kind=kind, where='constructor', sink=True):
                sink = S.Sink()
                with recorded(kind) as rec:
                    rec.fetcher.side_effect = RuntimeError('client could not be built')
                    returned, _ = run_quietly(program['run'], event_sink=sink)
                self.assertIsNone(returned)
                self.assertEqual(sink.events, [('error', {'symbol': symbol, 'program': KINDS[kind]['program'],
                                                          'error': 'client could not be built'})])
            with self.subTest(kind=kind, where='run_strategy', sink=True):
                sink = S.Sink()
                with recorded(kind) as rec:
                    rec.engine_obj.run_strategy.side_effect = ValueError('round failed')
                    returned, printed = run_quietly(program['run'], event_sink=sink)
                self.assertIsNone(returned)
                self.assertEqual(sink.kinds(), ['fetch', 'error'])
                self.assertEqual(sink.of('error'), [{'symbol': symbol, 'program': KINDS[kind]['program'],
                                                    'error': 'round failed'}])
                self.assertNotIn('-' * 200, printed)
            with self.subTest(kind=kind, where='constructor', sink=False):
                with recorded(kind) as rec:
                    rec.fetcher.side_effect = RuntimeError('client could not be built')
                    returned, _ = run_quietly(program['run'])       # nothing propagates, as before
                self.assertIsNone(returned)

    def test_failing_sink_does_not_disturb_the_round(self):
        for kind, program in PROGRAMS.items():
            with self.subTest(kind=kind, where='fetch report'):
                sink = S.Sink(raises=RuntimeError('sink is down'))
                with recorded(kind) as rec:
                    returned, printed = run_quietly(program['run'], event_sink=sink)
                self.assertIsNone(returned)
                self.assertEqual(sink.kinds(), ['fetch'])
                rec.engine_obj.reconcile_state.assert_called_once_with()
                rec.engine_obj.run_strategy.assert_called_once_with(ROWS)
                self.assertIn('-' * 200 + '\n', printed)
            with self.subTest(kind=kind, where='error report'):
                sink = S.Sink(raises=RuntimeError('sink is down'))
                with recorded(kind) as rec:
                    rec.fetcher.side_effect = RuntimeError('client could not be built')
                    returned, _ = run_quietly(program['run'], event_sink=sink)
                self.assertIsNone(returned)
                self.assertEqual(sink.kinds(), ['error'])


class EntryRealRoundTests(S.P1TestCase):
    """One round through the real classes behind the entry functions."""

    def crossing(self, kind, run, **kwargs):
        """Rounds that end in a LONG crossing for the injected coin."""
        if kind == 'short':
            SIM.shape[(M, S.TF_SHORT)] = 'down'
            run_quietly(run, **kwargs)
            SIM.shape[(M, S.TF_SHORT)] = 'up'
        else:
            SIM.shape[(M, S.TF_LONG)] = 'cross_up'
        return run_quietly(run, **kwargs)

    def test_no_argument_round(self):
        for kind, program in PROGRAMS.items():
            with self.subTest(kind=kind):
                SIM.reset()
                S.clean_global_state()
                log_file = KINDS[kind]['global_config']['log_config']['log_file']
                done = (program['logger'], 'INFO', program['done'])
                before = count_record(log_file, *done)
                with S.binance_factory() as clients:
                    returned, printed = run_quietly(program['run'])
                self.assertIsNone(returned)
                # as before the change: the fetcher, the executor's own fetcher and (short) the long fetcher
                self.assertEqual(len(clients), 3 if kind == 'short' else 2)
                self.assertEqual({g[1] for g in SIM.gets if g[0].endswith('/klines')}, {S.GLOBAL_MARKET_ID})
                self.assertEqual(SIM.orders(), [])            # flat book, no crossing in this data
                self.assertIn('-' * 200 + '\n', printed)
                self.assertEqual(count_record(log_file, *done), before + 1)   # same file, written once

    def test_injected_round_refused_then_allowed(self):
        for kind, program in PROGRAMS.items():
            fetch = {'symbol': S.SYMBOL, 'program': KINDS[kind]['program'], 'ok': True, 'rows': 600}
            expected_kinds = (['fetch', 'signal'] if kind == 'short' else []) + ['fetch', 'signal']
            rounds = 2 if kind == 'short' else 1
            for variant, permit_result, last in (('refused', (False, 'gate_closed'), 'open_denied'),
                                                 ('allowed', (True, ''), 'open')):
                with self.subTest(kind=kind, variant=variant):
                    SIM.reset()
                    root = H.fresh_dir('entry-%s-%s' % (kind, variant))
                    cfg, lcfg = S.configs_for(kind, root)
                    permit, sink = S.Permit(permit_result), S.Sink()
                    kwargs = dict(config=cfg, exchange=EX, open_permit=permit, event_sink=sink)
                    if kind == 'short':
                        kwargs['long_config'] = lcfg
                    with S.binance_factory() as clients:
                        returned, printed = self.crossing(kind, program['run'], **kwargs)
                    self.assertIsNone(returned)
                    self.assertEqual(clients, [])                 # the shared client is used, none is created
                    self.assertEqual(sink.kinds(), expected_kinds + [last])
                    self.assertEqual(sink.of('fetch'), [fetch] * rounds)
                    self.assertEqual(len(permit.calls), 1)
                    self.assertEqual({g[1] for g in SIM.gets if g[0].endswith('/klines')}, {M})
                    position = os.path.join(root, 'bit_positions',
                                            '%s_position_%s.json' % (KINDS[kind]['prefix'], S.SAFE_SYMBOL))
                    if variant == 'refused':
                        self.assertEqual(SIM.orders(), [])
                        self.assertFalse(os.path.exists(position))
                    else:
                        self.assertEqual([o[:4] for o in SIM.orders()], [('open', M, 'BUY', 'LONG')])
                        record = H.read_json(position)
                        self.assertEqual((record['side'], record['timeframe_short'], record['timeframe_long']),
                                         ('long', S.TF_SHORT if kind == 'short' else None, S.TF_LONG))
                    # log: per-symbol logger names in the configured file, every record once
                    records = log_records(cfg['log_config']['log_file'])
                    main_name = '%s[%s]' % (program['logger'], S.SYMBOL)
                    self.assertEqual(records.count((main_name, 'INFO', program['done'])), rounds)
                    names = {name for name, _, _ in records}
                    self.assertEqual(names, {main_name} | {'%s[%s]' % (n, S.SYMBOL)
                                                           for n in KINDS[kind]['names'].values()})
                    self.assertIn('-' * 200 + '\n', printed)

    def test_injected_round_with_failed_fetch(self):
        for kind, program in PROGRAMS.items():
            with self.subTest(kind=kind):
                SIM.reset()
                root = H.fresh_dir('entry-nofetch-%s' % kind)
                cfg, lcfg = S.configs_for(kind, root)
                SIM.klines_down.add((M, cfg['timeframe']))
                sink = S.Sink()
                kwargs = dict(config=cfg, exchange=EX, event_sink=sink)
                if kind == 'short':
                    kwargs['long_config'] = lcfg
                returned, printed = run_quietly(program['run'], **kwargs)
                self.assertIsNone(returned)
                self.assertEqual(sink.events, [('fetch', {'symbol': S.SYMBOL, 'program': KINDS[kind]['program'],
                                                          'ok': False, 'rows': None})])
                self.assertEqual(SIM.requests, [])
                self.assertNotIn('-' * 200, printed)


class ScheduleTests(S.P1TestCase):
    EXPLICIT = {
        '1m': [(1, 'minutes', None, None)],
        '15m': [(1, 'hours', dt.time(0, m, 0), None) for m in (0, 15, 30, 45)],
        '30m': [(1, 'hours', dt.time(0, m, 0), None) for m in (0, 30)],
        '1h': [(1, 'hours', dt.time(0, 0, 0), None)],
        '2h': [(1, 'days', dt.time(h, 0, 0), None) for h in range(0, 24, 2)],
        '1d': [(1, 'days', dt.time(0, 0, 0), None)],
        '1w': [(1, 'weeks', dt.time(0, 0, 0), 'monday')],
    }
    TABLE = ['1m', '3m', '5m', '15m', '30m', '1h', '2h', '4h', '6h', '12h', '1d', '1w', '8h', '3d']

    def setUp(self):
        super().setUp()
        schedule.clear()
        self.addCleanup(schedule.clear)
        # the default branch of the schedule table looks these up; the real bit_config has them
        patcher = mock.patch.dict(S.bit_config.TIMEFRAME_MINUTES, {'8h': 480, '3d': 4320, '1M': 43200})
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def shapes():
        return [(j.interval, j.unit, j.at_time, j.start_day) for j in schedule.default_scheduler.jobs]

    @staticmethod
    def functions():
        return [j.job_func.func for j in schedule.default_scheduler.jobs]

    def builtin(self, program, timeframe):
        """What setup_*_schedule() registers when the GLOBAL timeframe is ``timeframe`` (the built-in table)."""
        config = getattr(program['module'], program['config_name'])
        original = config['timeframe']
        config['timeframe'] = timeframe
        try:
            schedule.clear()
            program['setup']()
            return self.shapes(), self.functions()
        finally:
            config['timeframe'] = original
            schedule.clear()

    def test_given_job_is_registered_at_the_documented_times(self):
        for kind, program in PROGRAMS.items():
            for timeframe, expected in self.EXPLICIT.items():
                with self.subTest(kind=kind, timeframe=timeframe):
                    job = make_job()
                    schedule.clear()
                    program['setup'](timeframe=timeframe, job=job)
                    self.assertEqual(self.shapes(), expected)
                    self.assertTrue(all(f is job for f in self.functions()))
                    self.assertEqual(job.calls, [])               # registering does not run it

    def test_given_job_uses_the_same_times_as_the_builtin_table(self):
        for kind, program in PROGRAMS.items():
            for timeframe in self.TABLE:
                with self.subTest(kind=kind, timeframe=timeframe):
                    builtin_shapes, builtin_functions = self.builtin(program, timeframe)
                    self.assertTrue(builtin_shapes)
                    self.assertTrue(all(f is program['run'] for f in builtin_functions))
                    job = make_job()
                    program['setup'](timeframe=timeframe, job=job)
                    self.assertEqual(self.shapes(), builtin_shapes)
                    self.assertTrue(all(f is job for f in self.functions()))
                    schedule.default_scheduler.jobs[0].job_func()
                    self.assertEqual(job.calls, [1])
                    schedule.clear()

    def test_defaults_of_timeframe_and_job(self):
        for kind, program in PROGRAMS.items():
            with self.subTest(kind=kind, given='timeframe only'):
                schedule.clear()
                program['setup'](timeframe='30m')
                self.assertEqual(self.shapes(), self.EXPLICIT['30m'])
                self.assertTrue(all(f is program['run'] for f in self.functions()))
            with self.subTest(kind=kind, given='job only'):
                job = make_job()
                schedule.clear()
                program['setup'](job=job)
                global_timeframe = KINDS[kind]['global_config']['timeframe']
                self.assertEqual(self.shapes(), self.EXPLICIT[global_timeframe])
                self.assertTrue(all(f is job for f in self.functions()))
            with self.subTest(kind=kind, given='nothing'):
                schedule.clear()
                program['setup']()
                self.assertEqual(self.shapes(), self.EXPLICIT[KINDS[kind]['global_config']['timeframe']])
                self.assertTrue(all(f is program['run'] for f in self.functions()))

    def test_monthly_guard_calls_the_given_job_on_day_one_only(self):
        for kind, program in PROGRAMS.items():
            with self.subTest(kind=kind):
                builtin_shapes, _ = self.builtin(program, '1M')
                job = make_job()
                program['setup'](timeframe='1M', job=job)
                self.assertEqual(self.shapes(), builtin_shapes)
                self.assertEqual(self.shapes(), [(1, 'days', dt.time(0, 0, 0), None)])
                guard = schedule.default_scheduler.jobs[0].job_func
                with mock.patch.object(program['module'], 'datetime') as fake:
                    fake.now.return_value.day = 2
                    guard()
                    self.assertEqual(job.calls, [])
                    fake.now.return_value.day = 1
                    guard()
                    self.assertEqual(job.calls, [1])
                schedule.clear()


if __name__ == '__main__':
    H.main(__file__)

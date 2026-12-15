# -*- coding: utf-8 -*-
"""TV-04 / BM-08 - bit/utils/logger.py: one output channel per log file per process.

Contract section 6. Checked on the real setup_logger of the staged copy:
  * signature, default name / file / level and the format string are unchanged;
  * same logger name + same file: handlers are created once and reused, every record is written once;
  * two logger names on one file share ONE file handler (and one console handler);
  * rotate=True gives a RotatingFileHandler (10 MB, 5 backups, utf-8); later calls reuse whatever the
    first call for that path registered;
  * a log file removed or replaced between calls is re-created and written to;
  * the same logger name asked for a different file switches files, as before;
  * threads calling setup_logger and logging at the same time lose and duplicate nothing.
Not covered: an actual 10 MB roll-over (would write tens of MB on a memory-tight host).
"""
import contextlib
import inspect
import io
import logging
import logging.handlers
import os
import re
import sys
import threading
import unittest
from unittest import mock

import p1_harness as H

H.assert_sandbox()

from bit.config.config import LOG_FILE, LOG_LEVEL  # noqa: E402  (synthetic: 'offline.log', 'INFO')
from bit.utils import logger as L  # noqa: E402

FORMAT = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
LINE = re.compile(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} - (?P<name>.+?) - (?P<level>[A-Z]+) - (?P<msg>.*)$')
LEVEL_NO = logging.getLevelName(LOG_LEVEL) if isinstance(LOG_LEVEL, str) else LOG_LEVEL


def lines(path):
    return H.read_text(path).splitlines()


def messages(path):
    out = []
    for line in lines(path):
        m = LINE.match(line)
        if m is None:
            raise AssertionError('log line does not have the documented format: %r' % line[:200])
        out.append((m.group('name'), m.group('level'), m.group('msg')))
    return out


class LoggerTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        print('\n##### %s' % self.id(), flush=True)
        self.dir = H.fresh_dir(self._testMethodName[:48])
        self.path = os.path.join(self.dir, 'strategy.log')
        self.name = 'P1Log.' + self._testMethodName
        self.addCleanup(os.chdir, os.getcwd())

    def test_signature_is_backward_compatible(self):
        params = inspect.signature(L.setup_logger).parameters
        self.assertEqual(list(params), ['name', 'log_file', 'rotate'])
        self.assertIsNone(params['name'].default)
        self.assertIsNone(params['log_file'].default)
        self.assertIs(params['rotate'].default, False)

    def test_same_name_same_file_handlers_created_once(self):
        first = L.setup_logger(self.name, self.path)
        handlers = list(first.handlers)
        self.assertEqual(len(handlers), 2)
        self.assertIs(type(handlers[0]), logging.handlers.WatchedFileHandler)
        self.assertIs(type(handlers[1]), logging.StreamHandler)
        self.assertEqual(handlers[0].baseFilename, os.path.abspath(self.path))
        for _ in range(50):
            again = L.setup_logger(self.name, self.path)
            self.assertIs(again, first)
            self.assertEqual(len(again.handlers), 2)
            self.assertIs(again.handlers[0], handlers[0])
            self.assertIs(again.handlers[1], handlers[1])
        first.info('hello-once')
        self.assertEqual(messages(self.path), [(self.name, 'INFO', 'hello-once')])

    def test_file_handler_constructed_once_per_path(self):
        # Count constructor calls. (Only the file handler class is wrapped: logging's own code refers to
        # StreamHandler by its module-level name, so that one must stay the real class.)
        consoles = set()
        with mock.patch.object(logging.handlers, 'WatchedFileHandler',
                               wraps=logging.handlers.WatchedFileHandler) as watched:
            for round_no in range(10):
                for suffix in ('a', 'b', 'c'):
                    consoles.add(id(L.setup_logger(self.name + suffix, self.path).handlers[1]))
        self.assertEqual(watched.call_count, 1)
        watched.assert_called_once_with(os.path.abspath(self.path))
        self.assertEqual(len(consoles), 1)   # one shared console handler for all of them

    def test_format_level_and_names_unchanged(self):
        lg = L.setup_logger(self.name, self.path)
        self.assertEqual(lg.level, LEVEL_NO)
        for handler in lg.handlers:
            self.assertEqual(handler.level, LEVEL_NO)
            self.assertEqual(handler.formatter._fmt, FORMAT)
            self.assertIsNone(handler.formatter.datefmt)
        lg.debug('below-level')
        lg.info('at-level %s', 'x')
        lg.warning('警告 warn')
        lg.error('错误 err')
        self.assertEqual(messages(self.path), [(self.name, 'INFO', 'at-level x'),
                                                (self.name, 'WARNING', '警告 warn'),
                                                (self.name, 'ERROR', '错误 err')])

    def test_default_name_and_default_file(self):
        os.chdir(self.dir)
        lg = L.setup_logger()
        self.assertEqual(lg.name, 'TradingBot')
        self.assertEqual(lg.handlers[0].baseFilename, os.path.join(os.path.realpath(self.dir), LOG_FILE))
        lg.info('default-target')
        self.assertEqual(messages(os.path.join(self.dir, LOG_FILE)), [('TradingBot', 'INFO', 'default-target')])

    def test_two_names_one_file_share_one_file_handler(self):
        a = L.setup_logger(self.name + '.A', self.path)
        b = L.setup_logger(self.name + '.B', self.path)
        self.assertIsNot(a, b)
        self.assertIs(a.handlers[0], b.handlers[0])
        self.assertIs(a.handlers[1], b.handlers[1])
        self.assertIs(L._file_handlers[os.path.abspath(self.path)], a.handlers[0])
        a.info('from-a')
        b.info('from-b')
        a.info('from-a-again')
        self.assertEqual(messages(self.path), [(self.name + '.A', 'INFO', 'from-a'),
                                                (self.name + '.B', 'INFO', 'from-b'),
                                                (self.name + '.A', 'INFO', 'from-a-again')])

    def test_single_coin_round_pattern_writes_each_record_once(self):
        # A single-coin round builds five objects that each call setup_logger with its own name and the
        # same file, and the next round does it all again.
        names = [self.name + '.' + n for n in ('Main', 'DataFetcher', 'RiskManager', 'Strategy', 'LongFetcher')]
        expected = []
        for round_no in range(3):
            for n in names:
                lg = L.setup_logger(name=n, log_file=self.path)
                lg.info('round %d', round_no)
                expected.append((n, 'INFO', 'round %d' % round_no))
        self.assertEqual(messages(self.path), expected)
        for n in names:
            self.assertEqual(len(logging.getLogger(n).handlers), 2)

    def test_relative_and_absolute_path_are_one_channel(self):
        os.chdir(self.dir)
        rel = L.setup_logger(self.name + '.rel', 'relative.log')
        absolute = L.setup_logger(self.name + '.abs', os.path.join(os.getcwd(), 'relative.log'))
        self.assertIs(rel.handlers[0], absolute.handlers[0])
        rel.info('r')
        absolute.info('a')
        self.assertEqual([m[2] for m in messages(os.path.join(self.dir, 'relative.log'))], ['r', 'a'])

    def test_rotate_true_gives_rotating_handler(self):
        lg = L.setup_logger(self.name, self.path, rotate=True)
        handler = lg.handlers[0]
        self.assertIs(type(handler), logging.handlers.RotatingFileHandler)
        self.assertEqual(handler.maxBytes, 10 * 1024 * 1024)
        self.assertEqual(handler.backupCount, 5)
        self.assertEqual(handler.encoding, 'utf-8')
        self.assertEqual(handler.baseFilename, os.path.abspath(self.path))
        self.assertEqual(handler.formatter._fmt, FORMAT)
        self.assertEqual(handler.level, LEVEL_NO)
        self.assertIs(type(lg.handlers[1]), logging.StreamHandler)
        lg.info('多币种 rotating')
        self.assertEqual(messages(self.path), [(self.name, 'INFO', '多币种 rotating')])
        # later calls for the same path reuse the registered handler whatever their rotate value
        self.assertIs(L.setup_logger(self.name + '.other', self.path).handlers[0], handler)
        self.assertIs(L.setup_logger(self.name + '.other2', self.path, rotate=False).handlers[0], handler)
        self.assertIs(L.setup_logger(self.name, self.path, rotate=True).handlers[0], handler)

    def test_rotate_requested_later_reuses_first_handler(self):
        plain = L.setup_logger(self.name, self.path)
        handler = plain.handlers[0]
        self.assertIs(type(handler), logging.handlers.WatchedFileHandler)
        self.assertIs(L.setup_logger(self.name + '.late', self.path, rotate=True).handlers[0], handler)

    def test_removed_file_is_recreated_on_next_call(self):
        lg = L.setup_logger(self.name, self.path)
        lg.info('before-removal')
        os.remove(self.path)
        self.assertFalse(os.path.exists(self.path))
        lg = L.setup_logger(self.name, self.path)
        lg.info('after-removal')
        self.assertTrue(os.path.exists(self.path))
        self.assertEqual(messages(self.path), [(self.name, 'INFO', 'after-removal')])

    def test_removed_file_is_recreated_without_another_call(self):
        lg = L.setup_logger(self.name, self.path)
        lg.info('before-removal')
        os.remove(self.path)
        lg.info('after-removal')
        self.assertEqual(messages(self.path), [(self.name, 'INFO', 'after-removal')])

    def test_replaced_file_gets_the_new_records(self):
        lg = L.setup_logger(self.name, self.path)
        lg.info('old-file')
        os.rename(self.path, self.path + '.moved')
        lg = L.setup_logger(self.name, self.path)
        lg.info('new-file')
        self.assertEqual(messages(self.path + '.moved'), [(self.name, 'INFO', 'old-file')])
        self.assertEqual(messages(self.path), [(self.name, 'INFO', 'new-file')])

    def test_same_logger_other_file_switches_files(self):
        other = os.path.join(self.dir, 'other.log')
        lg = L.setup_logger(self.name, self.path)
        lg.info('one')
        lg = L.setup_logger(self.name, other)
        self.assertEqual(len(lg.handlers), 2)
        self.assertEqual(lg.handlers[0].baseFilename, os.path.abspath(other))
        lg.info('two')
        lg = L.setup_logger(self.name, self.path)
        self.assertEqual(lg.handlers[0].baseFilename, os.path.abspath(self.path))
        lg.info('three')
        self.assertEqual([m[2] for m in messages(self.path)], ['one', 'three'])
        self.assertEqual([m[2] for m in messages(other)], ['two'])

    def test_foreign_handler_is_replaced_by_the_two_channels(self):
        lg = L.setup_logger(self.name, self.path)
        file_handler, console_handler = lg.handlers
        lg.addHandler(logging.NullHandler())
        self.assertEqual(len(lg.handlers), 3)
        lg = L.setup_logger(self.name, self.path)
        self.assertEqual(lg.handlers, [file_handler, console_handler])

    def test_console_gets_each_record_once(self):
        first = io.StringIO()
        with contextlib.redirect_stderr(first):
            lg = L.setup_logger(self.name, self.path)
            lg.info('console-A')
            lg = L.setup_logger(self.name, self.path)
            lg.info('console-B')
        second = io.StringIO()
        with contextlib.redirect_stderr(second):
            lg = L.setup_logger(self.name, self.path)
            lg.info('console-C')
        self.assertEqual(first.getvalue().count('console-A'), 1)
        self.assertEqual(first.getvalue().count('console-B'), 1)
        self.assertEqual(first.getvalue().count('console-C'), 0)
        self.assertEqual(second.getvalue().count('console-C'), 1)
        for line in first.getvalue().splitlines() + second.getvalue().splitlines():
            self.assertIsNotNone(LINE.match(line), line[:200])
        # the file got each of the three records once, whatever happened to the console
        self.assertEqual([m[2] for m in messages(self.path)], ['console-A', 'console-B', 'console-C'])
        # back on the real stderr the logger is usable and still has exactly two handlers
        lg = L.setup_logger(self.name, self.path)
        self.assertEqual(len(lg.handlers), 2)
        self.assertIs(lg.handlers[1].stream, sys.stderr)

    def _run_threads(self, name_for):
        threads, per_thread = 6, 60
        barrier = threading.Barrier(threads)
        errors = []

        def worker(k):
            try:
                barrier.wait(timeout=30)
                for i in range(per_thread):
                    lg = L.setup_logger(name_for(k), self.path)
                    lg.info('T%02d-%03d', k, i)
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(repr(exc))

        quiet = io.StringIO()
        with contextlib.redirect_stderr(quiet):   # stderr is swapped before the threads start, not during
            pool = [threading.Thread(target=worker, args=(k,)) for k in range(threads)]
            for t in pool:
                t.start()
            for t in pool:
                t.join(timeout=120)
        self.assertEqual(errors, [])
        self.assertFalse(any(t.is_alive() for t in pool))
        got = sorted(m[2] for m in messages(self.path))
        expected = sorted('T%02d-%03d' % (k, i) for k in range(threads) for i in range(per_thread))
        self.assertEqual(got, expected)   # nothing lost, nothing written twice, no torn line
        self.assertEqual(sorted(quiet.getvalue().count('T%02d-%03d' % (k, i))
                                for k in range(threads) for i in range(per_thread)),
                         [1] * (threads * per_thread))

    def test_threads_sharing_one_logger_name(self):
        self._run_threads(lambda k: self.name)
        self.assertEqual(len(logging.getLogger(self.name).handlers), 2)

    def test_threads_with_own_logger_names_on_one_file(self):
        self._run_threads(lambda k: '%s[%d]' % (self.name, k))
        handlers = {id(logging.getLogger('%s[%d]' % (self.name, k)).handlers[0]) for k in range(6)}
        self.assertEqual(len(handlers), 1)


if __name__ == '__main__':
    H.main(__file__)

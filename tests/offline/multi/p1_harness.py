# -*- coding: utf-8 -*-
"""Process-level safety checks and the unittest entry point shared by the P1 multi-coin tests.

Every tests/offline/multi/test_p1_*.py imports this module first. It refuses to continue unless the
process runs inside the staged copy made by tests/offline/run_multi.py:
  * the ``bit`` package resolves inside BIT_EVIDENCE_ROOT (never the repository);
  * the working directory and the temp directory are inside BIT_EVIDENCE_ROOT;
  * the production-path guard (guard/sitecustomize.py) is active;
  * the kernel network block (no_network.py) is active.
Do not run the test files directly from the repository; use run_multi.py.
"""
import json
import os
import socket
import sys
import tempfile
import unittest

E = os.path.realpath(os.environ['BIT_EVIDENCE_ROOT'])
PROD = os.path.realpath(os.environ['BIT_PRODUCTION_ROOT'])
TMP = os.path.join(E, 'tmp')
RESULTS = os.path.join(E, 'results')


def inside_sandbox(path):
    return (os.path.realpath(str(path)) + os.sep).startswith(E + os.sep)


def _refuse(why):
    sys.stderr.write('p1_harness: refusing to run: %s\n' % why)
    raise SystemExit(4)


def assert_sandbox():
    if (E + os.sep).startswith(PROD + os.sep):
        _refuse('evidence root is inside the repository')
    import bit
    if not inside_sandbox(os.path.dirname(os.path.abspath(bit.__file__))):
        _refuse('the bit package is not the staged copy')
    if not inside_sandbox(os.getcwd()):
        _refuse('working directory is outside the evidence root')
    if not inside_sandbox(tempfile.gettempdir()):
        _refuse('temp directory is outside the evidence root')
    try:
        open(os.path.join(PROD, 'README.md')).close()
    except PermissionError:
        pass
    except Exception as exc:
        _refuse('production-path guard probe raised %s' % type(exc).__name__)
    else:
        _refuse('production-path guard is not active')
    probe = socket.socket()
    try:
        probe.connect(('127.0.0.1', 9))
    except PermissionError:
        pass
    except OSError:
        _refuse('network block is not active')
    else:
        _refuse('network block is not active')
    finally:
        probe.close()


def fresh_dir(name):
    """A new directory under <evidence>/tmp; kept after the run as evidence of where files went."""
    os.makedirs(TMP, exist_ok=True)
    return tempfile.mkdtemp(prefix=name + '-', dir=TMP)


def read_text(path):
    with open(path, 'r', encoding='utf-8') as handle:
        return handle.read()


def read_json(path):
    with open(path, 'r', encoding='utf-8') as handle:
        return json.load(handle)


class _Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed.append(test.id())


def _last_line(traceback_text):
    lines = [line for line in traceback_text.strip().splitlines() if line.strip()]
    return lines[-1][:400] if lines else ''


def main(test_file):
    """Run every TestCase of the calling module, write <evidence>/results/<label>.json, exit 0/1."""
    assert_sandbox()
    label = os.path.splitext(os.path.basename(test_file))[0]
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules['__main__'])
    result = unittest.TextTestRunner(verbosity=2, resultclass=_Result).run(suite)
    problems = list(result.failures) + list(result.errors)
    failed = sorted({test.id().split(' ')[0] for test, _ in problems})
    summary = {
        'label': label,
        'tests_run': result.testsRun,
        'tests_failed': len(failed),
        'failed': failed,
        'failures': [{'id': test.id(), 'detail': _last_line(tb)} for test, tb in result.failures],
        'errors': [{'id': test.id(), 'detail': _last_line(tb)} for test, tb in result.errors],
        'skipped': [{'id': test.id(), 'reason': reason} for test, reason in result.skipped],
        'passed': sorted(result.passed),
        'ok': result.wasSuccessful() and result.testsRun > 0,
    }
    os.makedirs(RESULTS, exist_ok=True)
    with open(os.path.join(RESULTS, label + '.json'), 'w', encoding='utf-8') as handle:
        json.dump(summary, handle, indent=2, ensure_ascii=False)
    sys.exit(0 if summary['ok'] else 1)

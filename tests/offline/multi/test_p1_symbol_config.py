# -*- coding: utf-8 -*-
"""TV-06 / TV-07 / BM-03 - make_symbol_config of the two REAL config files (contract section 7).

Runs in the second staged tree (<evidence>/isolated_cfg): copies of the real bit/config/bit_config.py,
bit_short_term_config.py and bit_long_term_config.py with an EMPTY bit/config/__init__.py, so no .env is
loaded and (the runner passes a clean environment) the key fields are empty strings.

  * TV-06: the copy differs from the global dict only in the keys listed in section 7, key by key;
  * signal_config is regenerated for the given pair with the same structure as the file's own generator;
  * log file / data_root / risk_ledger_name rules; only the log directory is created;
  * TV-07: two copies are independent of each other and of the global dict; the global dict and every
    module-level name are unchanged by the calls.

A config dict holds api_key / api_secret. This file never prints or compares-with-message a whole dict:
differences are reported as key PATHS only, and the two key fields are compared by equality only.
"""
import copy
import inspect
import os
import sys
import unittest

import p1_harness as H

H.assert_sandbox()

import bit.config as config_package  # noqa: E402
import bit.config.bit_config as main_config  # noqa: E402

if os.path.getsize(config_package.__file__) != 0 or 'utils.env_loader' in sys.modules:
    raise SystemExit('refusing to run: bit/config/__init__.py of this tree is not the empty one')
if main_config.API_KEY or main_config.API_SECRET:
    raise SystemExit('refusing to run: a credential is present in the sandbox environment')

import bit.config.bit_long_term_config as long_module  # noqa: E402
import bit.config.bit_short_term_config as short_module  # noqa: E402

PROGRAMS = {
    'short': {'module': short_module, 'name': 'SHORT_TERM_CONFIG', 'getter': 'get_short_term_config',
              'log': 'bit_multi_short_term.log', 'interval': 'correction_min_interval_short',
              'signal_timeout': 1800, 'description': '短周期策略纠错配置', 'global_timeframe': 'TIMEFRAME_SHORT'},
    'long': {'module': long_module, 'name': 'LONG_TERM_CONFIG', 'getter': 'get_long_term_config',
             'log': 'bit_multi_long_term.log', 'interval': 'correction_min_interval_long',
             'signal_timeout': 7200, 'description': '长周期策略纠错配置', 'global_timeframe': 'TIMEFRAME_LONG'},
}
LISTED = {'symbol', 'position_size', 'timeframe', 'risk_config.max_position_size', 'log_config.log_file'}
SIGNAL_KEYS = {'signal_threshold', 'confirmation_periods', 'signal_timeout', 'position_correction_enabled',
               'correction_threshold', 'correction_min_interval', 'sequence_id', 'timeframe_combination',
               'is_matched_sequence', 'description'}

# Arguments that differ from every global value, so that "the key was replaced" can actually be seen.
SYMBOL = 'P1TEST/USDT'
AMOUNT = main_config.TRADE_AMOUNT + 27
TF_SHORT, TF_LONG = next((short, long_) for short, long_ in (('30m', '2h'), ('1h', '4h'), ('5m', '15m'))
                         if short != main_config.TIMEFRAME_SHORT and long_ != main_config.TIMEFRAME_LONG)


def diff_paths(original, other, prefix=''):
    """Key paths at which two config values differ. Values are never returned."""
    if isinstance(original, dict) and isinstance(other, dict):
        out = []
        for key in sorted(set(original) | set(other), key=str):
            path = '%s.%s' % (prefix, key) if prefix else str(key)
            if key not in other:
                out.append(path + ' (missing in copy)')
            elif key not in original:
                out.append(path + ' (added in copy)')
            else:
                out.extend(diff_paths(original[key], other[key], path))
        return out
    return [] if (type(original) is type(other) and original == other) else [prefix]


def nested_key_sets(config):
    return {key: (sorted(value) if isinstance(value, dict) else None) for key, value in config.items()}


class SymbolConfigTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        print('\n##### %s' % self.id(), flush=True)
        self.dir = H.fresh_dir(self._testMethodName[:48])
        # the global dicts as they are before the test, to prove afterwards that nothing touched them
        self._before = {kind: copy.deepcopy(getattr(p['module'], p['name'])) for kind, p in PROGRAMS.items()}
        self.addCleanup(self._globals_unchanged)

    def _globals_unchanged(self):
        for kind, p in PROGRAMS.items():
            self.assertEqual(diff_paths(self._before[kind], getattr(p['module'], p['name'])), [],
                             'the global %s was modified' % p['name'])

    def expected_timeframe(self, kind):
        return TF_SHORT if kind == 'short' else TF_LONG

    # ------------------------------------------------------------------ signature
    def test_signature(self):
        for kind, p in PROGRAMS.items():
            with self.subTest(kind=kind):
                params = inspect.signature(p['module'].make_symbol_config).parameters
                self.assertEqual(list(params), ['symbol', 'amount', 'timeframe_short', 'timeframe_long',
                                                'data_root', 'risk_ledger_name', 'log_file'])
                for name in ('symbol', 'amount', 'timeframe_short', 'timeframe_long'):
                    self.assertEqual(params[name].kind, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                    self.assertIs(params[name].default, inspect.Parameter.empty)
                for name in ('data_root', 'risk_ledger_name', 'log_file'):
                    self.assertEqual(params[name].kind, inspect.Parameter.KEYWORD_ONLY)
                    self.assertIsNone(params[name].default)

    # ------------------------------------------------------------------ TV-06
    def test_only_the_listed_keys_change(self):
        for kind, p in PROGRAMS.items():
            with self.subTest(kind=kind):
                global_config = getattr(p['module'], p['name'])
                made = p['module'].make_symbol_config(SYMBOL, AMOUNT, TF_SHORT, TF_LONG)
                self.assertIsNot(made, global_config)
                paths = diff_paths(global_config, made)
                not_listed = [path for path in paths if path not in LISTED and not path.startswith('signal_config.')]
                self.assertEqual(not_listed, [])                 # key by key: nothing else differs
                for path in sorted(LISTED):
                    self.assertIn(path, paths)                   # and the listed ones really were replaced
                self.assertEqual(nested_key_sets(made), nested_key_sets(global_config))   # no key added or dropped
                self.assertEqual(made['symbol'], SYMBOL)
                self.assertEqual(made['position_size'], AMOUNT)
                self.assertEqual(made['timeframe'], self.expected_timeframe(kind))
                self.assertEqual(made['risk_config']['max_position_size'], AMOUNT * 5)
                self.assertNotIn('data_root', made)
                self.assertNotIn('risk_ledger_name', made)
                self.assertEqual(made['dmr_period'], global_config['dmr_period'])
                self.assertEqual(made['strategy_id'], global_config['strategy_id'])
                # key material is carried over as it is (compared, never shown)
                self.assertTrue(made['api_key'] == global_config['api_key']
                                and made['api_secret'] == global_config['api_secret'],
                                'api_key / api_secret of the copy differ from the global dict')

    def test_amount_and_other_value_types(self):
        for kind, p in PROGRAMS.items():
            with self.subTest(kind=kind):
                made = p['module'].make_symbol_config('ABC/USDT', 12.5, TF_SHORT, TF_LONG)
                self.assertEqual((made['symbol'], made['position_size'], made['risk_config']['max_position_size']),
                                 ('ABC/USDT', 12.5, 62.5))

    def test_signal_config_is_regenerated_for_the_given_pair(self):
        for kind, p in PROGRAMS.items():
            with self.subTest(kind=kind):
                module = p['module']
                correction = main_config.get_adaptive_correction_config(TF_LONG, TF_SHORT)
                made = module.make_symbol_config(SYMBOL, AMOUNT, TF_SHORT, TF_LONG)
                self.assertEqual(made['signal_config'], {
                    'signal_threshold': 1e-6, 'confirmation_periods': 1, 'signal_timeout': p['signal_timeout'],
                    'position_correction_enabled': True,
                    'correction_threshold': correction['correction_threshold'],
                    'correction_min_interval': correction[p['interval']],
                    'sequence_id': correction['sequence_id'],
                    'timeframe_combination': correction['timeframe_combination'],
                    'is_matched_sequence': correction['is_matched_sequence'],
                    'description': correction.get('description', p['description'])})
                self.assertEqual(made['signal_config']['timeframe_combination'], '%s/%s' % (TF_LONG, TF_SHORT))
                # same structure as the file's own _generate_dynamic_signal_config()
                own = module._generate_dynamic_signal_config()
                self.assertEqual(set(made['signal_config']), set(own))
                self.assertEqual(set(own), SIGNAL_KEYS)
                # and for the global pair of timeframes the result is exactly what the file generates itself
                same_pair = module.make_symbol_config(SYMBOL, AMOUNT, main_config.TIMEFRAME_SHORT,
                                                      main_config.TIMEFRAME_LONG)
                self.assertEqual(same_pair['signal_config'], own)
                self.assertEqual(same_pair['timeframe'], getattr(main_config, p['global_timeframe']))

    def test_2h_30m_is_predefined_combination_12(self):
        # plan 12.2: 2h/30m is predefined combination 12 with correction threshold 0.0005
        for kind, p in PROGRAMS.items():
            with self.subTest(kind=kind):
                signal = p['module'].make_symbol_config(SYMBOL, AMOUNT, '30m', '2h')['signal_config']
                self.assertEqual((signal['sequence_id'], signal['correction_threshold'],
                                  signal['timeframe_combination'], signal['is_matched_sequence']),
                                 (12, 0.0005, '2h/30m', True))
                self.assertEqual(signal['correction_min_interval'], 1800 if kind == 'short' else 14400)

    # ------------------------------------------------------------------ log file, data_root, ledger name
    def test_default_log_file(self):
        for kind, p in PROGRAMS.items():
            with self.subTest(kind=kind):
                module = p['module']
                bit_dir = os.path.dirname(os.path.dirname(os.path.abspath(module.__file__)))
                expected = os.path.join(bit_dir, 'data', 'logs', p['log'])
                self.assertTrue(H.inside_sandbox(expected))
                made = module.make_symbol_config(SYMBOL, AMOUNT, TF_SHORT, TF_LONG)
                self.assertEqual(made['log_config']['log_file'], expected)
                self.assertTrue(os.path.isabs(made['log_config']['log_file']))
                self.assertTrue(os.path.isdir(os.path.dirname(expected)))    # the directory is created ...
                self.assertFalse(os.path.exists(expected))                   # ... the file is not

    def test_data_root_and_ledger_name(self):
        for kind, p in PROGRAMS.items():
            module = p['module']
            global_config = getattr(module, p['name'])
            with self.subTest(kind=kind, given='data_root'):
                root = H.fresh_dir('root-%s' % kind)
                made = module.make_symbol_config(SYMBOL, AMOUNT, TF_SHORT, TF_LONG, data_root=root)
                self.assertEqual(made['data_root'], root)
                self.assertNotIn('risk_ledger_name', made)
                self.assertEqual(made['log_config']['log_file'], os.path.join(root, 'logs', p['log']))
                self.assertEqual(os.listdir(root), ['logs'])                 # only the log directory is created
                self.assertEqual(os.listdir(os.path.join(root, 'logs')), [])
                extra = [path for path in diff_paths(global_config, made)
                         if path not in LISTED and not path.startswith('signal_config.')]
                self.assertEqual(extra, ['data_root (added in copy)'])
            with self.subTest(kind=kind, given='risk_ledger_name'):
                made = module.make_symbol_config(SYMBOL, AMOUNT, TF_SHORT, TF_LONG, risk_ledger_name='bit_dry')
                self.assertEqual(made['risk_ledger_name'], 'bit_dry')
                self.assertNotIn('data_root', made)
                extra = [path for path in diff_paths(global_config, made)
                         if path not in LISTED and not path.startswith('signal_config.')]
                self.assertEqual(extra, ['risk_ledger_name (added in copy)'])
            with self.subTest(kind=kind, given='both'):
                root = H.fresh_dir('root2-%s' % kind)
                made = module.make_symbol_config(SYMBOL, AMOUNT, TF_SHORT, TF_LONG, data_root=root,
                                                 risk_ledger_name='bit_dry')
                self.assertEqual((made['data_root'], made['risk_ledger_name']), (root, 'bit_dry'))
                extra = [path for path in diff_paths(global_config, made)
                         if path not in LISTED and not path.startswith('signal_config.')]
                self.assertEqual(extra, ['data_root (added in copy)', 'risk_ledger_name (added in copy)'])

    def test_explicit_log_file_wins(self):
        for kind, p in PROGRAMS.items():
            with self.subTest(kind=kind):
                root = H.fresh_dir('root3-%s' % kind)
                elsewhere = os.path.join(H.fresh_dir('logs-%s' % kind), 'nested', 'engine.log')
                made = p['module'].make_symbol_config(SYMBOL, AMOUNT, TF_SHORT, TF_LONG, data_root=root,
                                                      log_file=elsewhere)
                self.assertEqual(made['log_config']['log_file'], elsewhere)
                self.assertTrue(os.path.isdir(os.path.dirname(elsewhere)))
                self.assertFalse(os.path.exists(elsewhere))
                self.assertEqual(os.listdir(root), [])           # data_root/logs is not created in this case
                bare = p['module'].make_symbol_config(SYMBOL, AMOUNT, TF_SHORT, TF_LONG, log_file='bare.log')
                self.assertEqual(bare['log_config']['log_file'], 'bare.log')

    # ------------------------------------------------------------------ TV-07
    def test_two_copies_are_independent_and_the_global_is_unchanged(self):
        for kind, p in PROGRAMS.items():
            with self.subTest(kind=kind):
                module = p['module']
                global_config = getattr(module, p['name'])
                snapshot = copy.deepcopy(global_config)
                nested_ids = {key: id(value) for key, value in global_config.items() if isinstance(value, dict)}
                first = module.make_symbol_config('AAA/USDT', 11, TF_SHORT, TF_LONG)
                second = module.make_symbol_config('BBB/USDT', 22, TF_SHORT, TF_LONG)
                self.assertIsNot(first, second)
                self.assertGreaterEqual(len(nested_ids), 5)
                for key, value in global_config.items():
                    if isinstance(value, dict):                  # no nested dict is shared by reference
                        self.assertIsNot(first[key], value, key)
                        self.assertIsNot(second[key], value, key)
                        self.assertIsNot(first[key], second[key], key)
                second_before = copy.deepcopy(second)
                # change the first copy at every level
                first['symbol'] = 'ZZZ/USDT'
                first['position_size'] = 999
                first['timeframe'] = '1m'
                first['risk_config']['max_position_size'] = -1
                first['risk_config']['stop_loss_pct'] = 0.99
                first['signal_config']['correction_threshold'] = 9.9
                first['data_config']['data_limit'] = 1
                first['order_config']['retry_attempts'] = 0
                first['log_config']['log_file'] = 'elsewhere.log'
                first['performance_config']['benchmark_symbol'] = 'X'
                first['added_by_test'] = {'x': 1}
                del first['strategy_name']
                self.assertEqual(diff_paths(second_before, second), [])      # the other copy did not move
                self.assertEqual((second['symbol'], second['position_size']), ('BBB/USDT', 22))
                self.assertEqual(diff_paths(snapshot, global_config), [])    # neither did the global dict
                self.assertIs(getattr(module, p['name']), global_config)
                self.assertEqual({key: id(value) for key, value in global_config.items()
                                  if isinstance(value, dict)}, nested_ids)

    def test_module_level_names_are_not_touched(self):
        modules = (main_config, short_module, long_module)
        watched = ('TRADE_SYMBOL', 'TRADE_AMOUNT', 'SYMBOL', 'POSITION_SIZE', 'TIMEFRAME_LONG', 'TIMEFRAME_SHORT',
                   'DMR_LONG_PERIOD', 'DMR_SHORT_PERIOD', 'TIMEFRAME_MINUTES', 'TIMEFRAME_COMBINATIONS',
                   'CORRECTION_SEQUENCES_CONFIG', 'TRAILING_STOP_CONFIG')
        values_before = {name: copy.deepcopy(getattr(main_config, name)) for name in watched}
        names_before = {m.__name__: sorted(vars(m)) for m in modules}
        ids_before = {(m.__name__, name): id(value) for m in modules for name, value in vars(m).items()
                      if not name.startswith('__')}
        callbacks_before = len(main_config._config_change_callbacks)
        root = H.fresh_dir('root-names')
        for p in PROGRAMS.values():
            p['module'].make_symbol_config(SYMBOL, AMOUNT, TF_SHORT, TF_LONG)
            p['module'].make_symbol_config('ABC/USDT', 5, '15m', '1h', data_root=root, risk_ledger_name='bit_dry')
            p['module'].make_symbol_config('DEF/USDT', 7, '1h', '4h', log_file=os.path.join(root, 'x', 'y.log'))
        self.assertEqual({m.__name__: sorted(vars(m)) for m in modules}, names_before)
        ids_after = {(m.__name__, name): id(value) for m in modules for name, value in vars(m).items()
                     if not name.startswith('__')}
        rebound = sorted('%s.%s' % key for key in ids_before if ids_after.get(key) != ids_before[key])
        self.assertEqual(rebound, [])                            # no module-level name points to a new object
        changed = sorted(name for name in watched if getattr(main_config, name) != values_before[name])
        self.assertEqual(changed, [])
        self.assertEqual(len(main_config._config_change_callbacks), callbacks_before)

    def test_single_coin_getter_still_serves_the_global_values(self):
        for kind, p in PROGRAMS.items():
            with self.subTest(kind=kind):
                module = p['module']
                module.make_symbol_config(SYMBOL, AMOUNT, TF_SHORT, TF_LONG)
                served = getattr(module, p['getter'])()
                self.assertIs(served, getattr(module, p['name']))
                self.assertEqual((served['symbol'], served['position_size'], served['timeframe']),
                                 (main_config.TRADE_SYMBOL, main_config.TRADE_AMOUNT,
                                  getattr(main_config, p['global_timeframe'])))
                self.assertEqual(served['signal_config'], module._generate_dynamic_signal_config())


if __name__ == '__main__':
    H.main(__file__)

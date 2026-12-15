# -*- coding: utf-8 -*-
"""TV-05 / BM-07 / BM-09 - state files, log_dmr column, DMR previous value, data_root routing.

Not injected (single-coin call shape): reset flag name, position-record content, the log_dmr back-fill
from the log file and the DMR previous value behave as before.
Injected: per-symbol reset flag, timeframe_short / timeframe_long in the position record (both writers),
log_dmr equals the computed value, a DMR previous value older than 1.5 x the short timeframe is ignored
while a fresh one is used, and ``data_root`` routes position record, DMR state, trailing-stop record,
claims file and CSV under the given root.
Not asserted: a DMR state file that has a value but no usable ``timestamp`` (the contract is silent; the
implementation keeps the value - reported to the controller in the P1 task report as an open choice).
"""
import json
import os
import time
import unittest
from unittest import mock

import pandas as pd

import p1_harness as H
import p1_support as S
from p1_support import EX, KINDS, SIM

BASE_KEYS = {'side', 'amount', 'entry_price', 'timestamp'}
CLAIMED_KEYS = {'side', 'amount', 'entry_price', 'entry_time', 'timestamp', 'source', 'order_id', 'infer_method'}
TIMEFRAME_KEYS = {'timeframe_short', 'timeframe_long'}
SENTINEL = 0.424242


def touch(path):
    with open(path, 'w', encoding='utf-8'):
        pass


def position_file(directory, kind, safe_symbol):
    return os.path.join(directory, '%s_position_%s.json' % (KINDS[kind]['prefix'], safe_symbol))


class StateFileTests(S.P1TestCase):

    # ------------------------------------------------------------------ reset flag
    def test_reset_flag_file_names(self):
        for kind in ('short', 'long'):
            prefix = KINDS[kind]['prefix']
            with self.subTest(kind=kind):
                default = S.build(kind).eng
                self.assertEqual(default.reset_flag_file,
                                 os.path.join(S.GLOBAL_POSITIONS_DIR, '%s_reset.flag' % prefix))
                cfg, lcfg = self.configs(kind)
                injected = S.build(kind, cfg, lcfg).eng
                self.assertEqual(injected.reset_flag_file,
                                 os.path.join(self.root, 'bit_positions',
                                              '%s_reset_%s.flag' % (prefix, S.SAFE_SYMBOL)))
                cfg_plain, lcfg_plain = self.configs(kind, data_root=False)
                plain = S.build(kind, cfg_plain, lcfg_plain).eng
                self.assertEqual(plain.reset_flag_file,
                                 os.path.join(S.GLOBAL_POSITIONS_DIR,
                                              '%s_reset_%s.flag' % (prefix, S.SAFE_SYMBOL)))

    def test_reset_flag_without_config_behaves_as_before(self):
        for kind in ('short', 'long'):
            prefix = KINDS[kind]['prefix']
            with self.subTest(kind=kind):
                SIM.reset()
                S.clean_global_state()
                S.seed(kind, None, None, 'long')
                # a per-symbol flag name means nothing to a single-coin run
                per_symbol = os.path.join(S.GLOBAL_POSITIONS_DIR, '%s_reset_%s.flag' % (prefix, S.GLOBAL_SAFE))
                touch(per_symbol)
                stack = S.build(kind)
                stack.eng.reconcile_state()
                self.assertIsNotNone(stack.state()['position'])
                self.assertTrue(os.path.exists(per_symbol))
                os.remove(per_symbol)
                # the original flag name resets the state and is removed
                flag = os.path.join(S.GLOBAL_POSITIONS_DIR, '%s_reset.flag' % prefix)
                touch(flag)
                stack = S.build(kind)
                stack.eng.reconcile_state()
                state = stack.state()
                self.assertFalse(os.path.exists(flag))
                self.assertIsNone(state['position'])
                self.assertIs(state['tsm']['has_position'], False)
                self.assertIsNone(stack.eng.get_strategy_position())

    def test_reset_flag_with_config_is_per_symbol(self):
        for kind in ('short', 'long'):
            prefix = KINDS[kind]['prefix']
            with self.subTest(kind=kind):
                SIM.reset()
                root = H.fresh_dir('flag-%s' % kind)
                cfg, lcfg = S.configs_for(kind, root)
                S.seed(kind, cfg, lcfg, 'long')
                directory = os.path.join(root, 'bit_positions')
                legacy = os.path.join(directory, '%s_reset.flag' % prefix)
                other_coin = os.path.join(directory, '%s_reset_ABC_USDT.flag' % prefix)
                touch(legacy)
                touch(other_coin)
                stack = S.build(kind, cfg, lcfg)
                stack.eng.reconcile_state()
                self.assertIsNotNone(stack.state()['position'])     # neither file is this coin's flag
                self.assertTrue(os.path.exists(legacy))
                self.assertTrue(os.path.exists(other_coin))
                own = os.path.join(directory, '%s_reset_%s.flag' % (prefix, S.SAFE_SYMBOL))
                touch(own)
                stack = S.build(kind, cfg, lcfg)
                stack.eng.reconcile_state()
                state = stack.state()
                self.assertFalse(os.path.exists(own))
                self.assertIsNone(state['position'])
                self.assertIs(state['tsm']['has_position'], False)
                self.assertTrue(os.path.exists(legacy))
                self.assertTrue(os.path.exists(other_coin))

    # ------------------------------------------------------------------ position record
    def test_position_record_without_config_is_unchanged(self):
        for kind in ('short', 'long'):
            with self.subTest(kind=kind):
                SIM.reset()
                S.clean_global_state()
                S.seed(kind, None, None, 'long')
                record = H.read_json(position_file(S.GLOBAL_POSITIONS_DIR, kind, S.GLOBAL_SAFE))
                self.assertEqual(set(record), BASE_KEYS)
                self.assertEqual((record['side'], record['amount'], record['entry_price']), ('long', 0.1, 100.0))

    def test_position_record_with_config_has_both_timeframes(self):
        for kind, expected in (('short', (S.TF_SHORT, S.TF_LONG)), ('long', (None, S.TF_LONG))):
            with self.subTest(kind=kind):
                SIM.reset()
                root = H.fresh_dir('record-%s' % kind)
                cfg, lcfg = S.configs_for(kind, root)
                S.seed(kind, cfg, lcfg, 'short')
                record = H.read_json(position_file(os.path.join(root, 'bit_positions'), kind, S.SAFE_SYMBOL))
                self.assertEqual(set(record), BASE_KEYS | TIMEFRAME_KEYS)
                self.assertEqual((record['timeframe_short'], record['timeframe_long']), expected)
                self.assertEqual((record['side'], record['amount'], record['entry_price']),
                                 ('short', S.AMOUNT / 100.0, 100.0))
                # the next round reads the same record back
                stack = S.build(kind, cfg, lcfg)
                stack.eng.reconcile_state()
                loaded = stack.eng.get_strategy_position()
                self.assertEqual((loaded['timeframe_short'], loaded['timeframe_long']), expected)

    def test_short_record_without_long_fetcher_has_no_long_timeframe(self):
        cfg, _ = self.configs('short')
        stack = S.build('short', cfg, None)
        self.assertIsNone(stack.eng.long_term_data_fetcher)
        stack.force('LONG')
        record = H.read_json(stack.eng.position_file)
        self.assertEqual((record['timeframe_short'], record['timeframe_long']), (S.TF_SHORT, None))

    def _claimed_record(self, kind, cfg, lcfg, market_id):
        """Model 2: an external position is taken over by the real PositionClaimManager."""
        S.set_model(2)
        SIM.set_position(market_id, 'LONG', 5.0, entry=100.0)
        stack = S.build(kind, cfg, lcfg)
        stack.eng.claim_manager.infer_method = 'MARKET_PRICE'
        stack.run()
        S.set_model(1)
        self.assertEqual(SIM.orders(), [])
        return H.read_json(stack.eng.position_file)

    def test_takeover_record_without_config_is_unchanged(self):
        for kind in ('short', 'long'):
            with self.subTest(kind=kind):
                SIM.reset()
                S.clean_global_state()
                record = self._claimed_record(kind, None, None, S.GLOBAL_MARKET_ID)
                self.assertEqual(set(record), CLAIMED_KEYS)
                self.assertEqual((record['side'], record['amount'], record['entry_price'], record['source']),
                                 ('long', 5.0, 100.0, 'CLAIMED'))

    def test_takeover_record_with_config_has_both_timeframes(self):
        for kind, expected in (('short', (S.TF_SHORT, S.TF_LONG)), ('long', (None, S.TF_LONG))):
            with self.subTest(kind=kind):
                SIM.reset()
                root = H.fresh_dir('takeover-%s' % kind)
                cfg, lcfg = S.configs_for(kind, root)
                record = self._claimed_record(kind, cfg, lcfg, S.MARKET_ID)
                self.assertEqual(set(record), CLAIMED_KEYS | TIMEFRAME_KEYS)
                self.assertEqual((record['timeframe_short'], record['timeframe_long']), expected)
                self.assertEqual((record['side'], record['amount'], record['entry_price'], record['source']),
                                 ('long', 5.0, 100.0, 'CLAIMED'))

    # ------------------------------------------------------------------ log_dmr column (BM-09)
    def _append_sentinel(self, log_file, kind):
        with open(log_file, 'a', encoding='utf-8') as handle:
            handle.write('2026-01-01 00:00:00,000 - P1Sentinel - INFO - %s%s\n'
                         % (KINDS[kind]['log_pattern'], SENTINEL))

    def test_log_dmr_without_config_is_backfilled_from_the_log(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            with self.subTest(kind=kind):
                with S.binance_factory():
                    fetcher = k['Fetcher']()
                raw = fetcher.get_historical_data()
                self._append_sentinel(k['global_config']['log_config']['log_file'], kind)
                with mock.patch.object(fetcher, 'extract_dmr_from_log',
                                       wraps=fetcher.extract_dmr_from_log) as extract:
                    df = fetcher.calculate_dmr(raw)
                self.assertEqual(extract.call_count, 1)
                dmr, log_dmr = df['dmr_%d' % fetcher.dmr_period], df['log_dmr_%d' % fetcher.dmr_period]
                self.assertEqual(float(log_dmr.iloc[-1]), SENTINEL)            # taken from the log, as before
                self.assertNotEqual(float(dmr.iloc[-1]), SENTINEL)
                self.assertTrue((log_dmr.iloc[:-1] == dmr.iloc[:-1]).all())

    def test_log_dmr_with_config_equals_the_computed_value(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            with self.subTest(kind=kind):
                cfg, _ = self.configs(kind)
                fetcher = k['Fetcher'](config=cfg, exchange=EX)
                raw = fetcher.get_historical_data()
                self._append_sentinel(cfg['log_config']['log_file'], kind)
                with mock.patch.object(fetcher, 'extract_dmr_from_log',
                                       wraps=fetcher.extract_dmr_from_log) as extract:
                    df = fetcher.calculate_dmr(raw)
                extract.assert_not_called()                                    # the log file is not read
                dmr, log_dmr = df['dmr_%d' % fetcher.dmr_period], df['log_dmr_%d' % fetcher.dmr_period]
                self.assertEqual(len(dmr), cfg['data_config']['data_limit'])
                self.assertTrue((log_dmr == dmr).all())
                self.assertNotEqual(float(log_dmr.iloc[-1]), SENTINEL)
                self.assertNotEqual(float(dmr.iloc[-1]), 0.0)

    # ------------------------------------------------------------------ DMR previous value (short engine)
    def _write_dmr_state(self, path, value, age_seconds, with_timestamp=True):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        state = {'last_dmr_value': value, 'datetime': 'written by the test'}
        if with_timestamp:
            state['timestamp'] = time.time() - age_seconds
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump(state, handle)

    def test_timeframe_seconds_helper(self):
        helper = S.st_engine_mod._timeframe_seconds
        for text, seconds in (('1m', 60), ('15m', 900), ('30m', 1800), ('1h', 3600), ('2h', 7200),
                              ('1d', 86400), ('1w', 604800)):
            self.assertEqual(helper(text), seconds, text)
        for text in ('', 'm', 'weird', '0m', '-5m', '1M', '30', None, 30):
            self.assertIsNone(helper(text), repr(text))

    def test_dmr_previous_value_without_config_is_used_whatever_its_age(self):
        path = os.path.join(S.GLOBAL_POSITIONS_DIR, 'bit_short_term_dmr_state_%s.json' % S.GLOBAL_SAFE)
        for age in (0, 3600, 10 * 86400):
            with self.subTest(age=age):
                self._write_dmr_state(path, -0.5, age)
                engine = S.build('short').eng
                self.assertEqual(engine.dmr_state_file, path)
                self.assertEqual(engine.last_dmr_value, -0.5)

    def test_dmr_previous_value_with_config_is_ignored_when_stale(self):
        cases = (  # (short timeframe, age of the saved value in seconds, expected previous value)
            ('30m', 0, -0.5),
            ('30m', int(1.4 * 1800), -0.5),
            ('30m', int(1.6 * 1800), None),
            ('30m', 10 * 86400, None),
            ('1h', int(1.6 * 1800), -0.5),       # the same age is still fresh for a 1h coin (limit 5400 s)
            ('1h', int(1.6 * 3600), None),
            ('weird', 10 * 86400, -0.5),         # unparsable timeframe -> no staleness check
        )
        for tf, age, expected in cases:
            with self.subTest(timeframe=tf, age=age):
                root = H.fresh_dir('dmr-prev')
                cfg, lcfg = S.make_configs(root, tf_short=tf)
                path = os.path.join(root, 'bit_positions', 'bit_short_term_dmr_state_%s.json' % S.SAFE_SYMBOL)
                self._write_dmr_state(path, -0.5, age)
                engine = S.build('short', cfg, lcfg).eng
                self.assertEqual(engine.dmr_state_file, path)
                self.assertEqual(engine.last_dmr_value, expected)
                notes = H.read_text(cfg['log_config']['log_file']).count('按没有前值处理')
                self.assertEqual(notes, 1 if (expected is None) else 0)

    def test_stale_previous_value_gives_no_crossing_fresh_one_does(self):
        for age, expect_signal in ((10 * 86400, None), (60, 'LONG')):
            with self.subTest(age=age):
                SIM.reset()
                SIM.shape[(S.MARKET_ID, S.TF_SHORT)] = 'up'      # current DMR12 > 0
                SIM.shape[(S.MARKET_ID, S.TF_LONG)] = 'up'       # long trend bullish
                root = H.fresh_dir('dmr-cross')
                cfg, lcfg = S.make_configs(root)
                path = os.path.join(root, 'bit_positions', 'bit_short_term_dmr_state_%s.json' % S.SAFE_SYMBOL)
                self._write_dmr_state(path, -0.001, age)         # the saved value is below zero
                sink = S.Sink()
                stack = S.build('short', cfg, lcfg, event_sink=sink)
                stack.run()
                signal = sink.of('signal')[0]
                self.assertEqual(signal['signal'], expect_signal)
                self.assertEqual(signal['cross_signal'], expect_signal)
                self.assertEqual(signal['prev_dmr'], None if expect_signal is None else -0.001)
                self.assertGreater(signal['dmr'], 0)
                self.assertEqual(len(SIM.orders(filled_only=True)), 0 if expect_signal is None else 1)
                # either way the value of this round is saved for the next one
                self.assertGreater(H.read_json(path)['last_dmr_value'], 0)

    # ------------------------------------------------------------------ data_root routing
    def test_data_root_routes_every_state_file(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            with self.subTest(kind=kind):
                SIM.reset()
                S.clean_global_state()
                root = H.fresh_dir('route-%s' % kind)
                ledger = 'p1route_%s' % kind
                cfg, lcfg = S.configs_for(kind, root, ledger=ledger)
                ledger_file = os.path.join(S.RUNTIME_STATE_DIR, 'risk_ledger_%s.json' % ledger)
                if os.path.exists(ledger_file):
                    os.remove(ledger_file)
                watched = [S.GLOBAL_POSITIONS_DIR, S.GLOBAL_CSV_DIR['short'], S.GLOBAL_CSV_DIR['long']]
                before = [S.listing(d) for d in watched]
                default_ledger = 'risk_ledger_%s.json' % k['ledger']
                default_ledger_before = S.listing(S.RUNTIME_STATE_DIR).get(default_ledger)

                if kind == 'short':
                    SIM.shape[(S.MARKET_ID, S.TF_SHORT)] = 'down'
                    S.build(kind, cfg, lcfg).run()               # first round only saves the DMR value
                    self.assertEqual(SIM.orders(), [])
                    SIM.shape[(S.MARKET_ID, S.TF_SHORT)] = 'up'
                else:
                    SIM.shape[(S.MARKET_ID, S.TF_LONG)] = 'cross_up'
                stack = S.build(kind, cfg, lcfg)
                stack.run()                                       # real round: crossing -> risk check -> open long
                orders = SIM.orders(filled_only=True)
                self.assertEqual([o[:4] for o in orders], [('open', S.MARKET_ID, 'BUY', 'LONG')])

                positions = os.path.join(root, 'bit_positions')
                engine = stack.eng
                self.assertEqual(engine.position_file, position_file(positions, kind, S.SAFE_SYMBOL))
                self.assertEqual(engine.trailing_stop_manager.data_dir, positions)
                self.assertEqual(engine.trailing_stop_manager.position_file,
                                 os.path.join(positions, 'trailing_stop_%s_%s.json'
                                              % (S.SAFE_SYMBOL, cfg['timeframe'])))
                self.assertTrue(os.path.exists(engine.position_file))
                self.assertIs(H.read_json(engine.trailing_stop_manager.position_file)['has_position'], True)
                expected_files = {os.path.basename(engine.position_file),
                                  os.path.basename(engine.trailing_stop_manager.position_file)}
                if kind == 'short':
                    self.assertEqual(engine.dmr_state_file,
                                     os.path.join(positions, 'bit_short_term_dmr_state_%s.json' % S.SAFE_SYMBOL))
                    self.assertTrue(os.path.exists(engine.dmr_state_file))
                    expected_files.add(os.path.basename(engine.dmr_state_file))
                self.assertEqual(set(os.listdir(positions)), expected_files)

                csv_file = os.path.join(root, k['prefix'], 'CYS_USDT_%s' % k['csv'])
                self.assertTrue(os.path.exists(csv_file))
                saved = pd.read_csv(csv_file)
                period = cfg['dmr_period']
                self.assertEqual(len(saved), cfg['data_config']['data_limit'])
                self.assertTrue((saved['log_dmr_%d' % period] == saved['dmr_%d' % period]).all())
                if kind == 'short':                               # the long data of the short program
                    self.assertTrue(os.path.exists(os.path.join(root, 'bit_long_term',
                                                                'CYS_USDT_long_term_data.csv')))
                self.assertGreater(os.path.getsize(cfg['log_config']['log_file']), 0)
                self.assertTrue(os.path.exists(ledger_file))      # the risk check used the configured ledger
                self.assertEqual(S.listing(S.RUNTIME_STATE_DIR).get(default_ledger), default_ledger_before)
                # nothing was written to the directories a single-coin run uses
                self.assertEqual([S.listing(d) for d in watched], before)

    def test_config_without_data_root_keeps_the_original_directories(self):
        for kind in ('short', 'long'):
            with self.subTest(kind=kind):
                cfg, lcfg = self.configs(kind, data_root=False)
                engine = S.build(kind, cfg, lcfg).eng
                self.assertEqual(engine.position_file, position_file(S.GLOBAL_POSITIONS_DIR, kind, S.SAFE_SYMBOL))
                self.assertEqual(engine.trailing_stop_manager.data_dir, S.GLOBAL_POSITIONS_DIR)
                if kind == 'short':
                    self.assertEqual(engine.dmr_state_file,
                                     os.path.join(S.GLOBAL_POSITIONS_DIR,
                                                  'bit_short_term_dmr_state_%s.json' % S.SAFE_SYMBOL))

    # ------------------------------------------------------------------ claims file
    def _claim_line(self, path):
        lines = H.read_text(path).splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(set(record), {'timestamp', 'position_side', 'position_amount', 'position_price',
                                       'strategy_id', 'claim_reason'})
        return record

    def test_claims_file_with_data_root(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            with self.subTest(kind=kind):
                SIM.reset()
                root = H.fresh_dir('claims-%s' % kind)
                cwd = H.fresh_dir('cwd-%s' % kind)
                os.chdir(cwd)
                cfg, lcfg = S.configs_for(kind, root)
                # an untracked position whose size is within 10 % of position_size is claimed on a same-side signal
                SIM.set_position(S.MARKET_ID, 'LONG', float(S.AMOUNT), entry=100.0)
                stack = S.build(kind, cfg, lcfg)
                stack.force('LONG')
                record = self._claim_line(os.path.join(root, 'claims', '%s_%s.json' % (k['claim'], S.SAFE_SYMBOL)))
                self.assertEqual((record['position_side'], record['position_amount'], record['position_price'],
                                  record['claim_reason']), ('long', float(S.AMOUNT), 100.0, 'signal_match'))
                self.assertEqual(os.listdir(cwd), [])             # nothing relative to the working directory
                self.assertEqual(SIM.orders(), [])                # claiming places no order
                position = H.read_json(stack.eng.position_file)
                self.assertEqual(set(position), BASE_KEYS | TIMEFRAME_KEYS)
                self.assertEqual((position['side'], position['amount']), ('long', float(S.AMOUNT)))

    def test_claims_file_without_config_stays_relative_to_cwd(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            with self.subTest(kind=kind):
                SIM.reset()
                S.clean_global_state()
                cwd = H.fresh_dir('cwd-default-%s' % kind)
                os.chdir(cwd)
                size = float(k['global_config']['position_size'])
                SIM.set_position(S.GLOBAL_MARKET_ID, 'LONG', size, entry=100.0)
                stack = S.build(kind)
                stack.force('LONG')
                record = self._claim_line(os.path.join(cwd, 'data', 'claims',
                                                       '%s_%s.json' % (k['claim'], S.GLOBAL_SAFE)))
                self.assertEqual((record['position_side'], record['position_amount']), ('long', size))
                self.assertEqual(SIM.orders(), [])
                self.assertEqual(set(H.read_json(stack.eng.position_file)), BASE_KEYS)


if __name__ == '__main__':
    H.main(__file__)

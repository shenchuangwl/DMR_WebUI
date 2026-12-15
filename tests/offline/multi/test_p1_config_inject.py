# -*- coding: utf-8 -*-
"""TV-02 / BM-01 / BM-02 / BM-04 and contract section 4 - optional config on the ten classes.

Checked on the real classes of the staged copy:
  * constructed without ``config`` each of the ten classes holds the module-level global dict ITSELF
    (identity) and ``_config_injected`` is False; with ``config`` it holds the passed dict;
  * constructor signatures (new parameters at the end, default None) as in contract section 1;
  * logger names: unchanged without config, ``Name[SYMBOL]`` with config, explicit logger_name wins;
  * BM-02: ``ccxt.binance`` is not evaluated when an exchange is passed, and is called with the unchanged
    argument block otherwise; the order executor reuses a passed data fetcher and builds its own otherwise;
  * the injected dict is what the objects actually use (symbol of positions / orders / klines, amount);
  * BM-04: the correction parameters come from the injected dict, the global getter is not called;
  * RiskLedger name: original name without ``risk_ledger_name``, the configured name with it.
"""
import inspect
import os
import unittest
from unittest import mock

import p1_harness as H
import p1_support as S
from p1_support import EX, KINDS, SIM

import bit.config.bit_long_term_config as long_config_module
import bit.config.bit_short_term_config as short_config_module

PARTS = (('fetcher', 'Fetcher'), ('pm', 'Position'), ('exe', 'Executor'), ('risk', 'Risk'), ('eng', 'Engine'))


class ConfigInjectionTests(S.P1TestCase):

    def test_global_dict_is_one_object_everywhere(self):
        self.assertIs(S.SHORT_TERM_CONFIG, short_config_module.SHORT_TERM_CONFIG)
        self.assertIs(S.LONG_TERM_CONFIG, long_config_module.LONG_TERM_CONFIG)
        for kind, name in (('short', 'SHORT_TERM_CONFIG'), ('long', 'LONG_TERM_CONFIG')):
            k = KINDS[kind]
            for module in (k['fetcher_mod'], k['executor_mod'], k['engine_mod']):
                with self.subTest(module=module.__name__):
                    self.assertIs(getattr(module, name), k['global_config'])

    def test_without_config_each_class_holds_the_global_dict_itself(self):
        seen = []
        for kind in ('short', 'long'):
            k = KINDS[kind]
            stack = S.build(kind)
            for attr, key in PARTS:
                obj = getattr(stack, attr)
                with self.subTest(cls=type(obj).__name__):
                    self.assertIs(type(obj), k[key])
                    self.assertIs(obj.config, k['global_config'])
                    self.assertIs(vars(obj)['_config_injected'], False)
                    seen.append(type(obj).__name__)
            # the fetcher the executor builds for itself, and the long fetcher of the short program
            self.assertIs(stack.exe.data_fetcher.config, k['global_config'])
            self.assertIsNot(stack.exe.data_fetcher, stack.fetcher)
            if kind == 'short':
                self.assertIs(stack.long_fetcher.config, S.LONG_TERM_CONFIG)
                self.assertIs(stack.long_fetcher._config_injected, False)
        self.assertEqual(len(set(seen)), 10)

    def test_with_config_each_class_holds_the_passed_dict(self):
        seen = []
        for kind in ('short', 'long'):
            k = KINDS[kind]
            cfg, lcfg = self.configs(kind)
            stack = S.build(kind, cfg, lcfg)
            for attr, key in PARTS:
                obj = getattr(stack, attr)
                with self.subTest(cls=type(obj).__name__):
                    self.assertIs(type(obj), k[key])
                    self.assertIs(obj.config, cfg)
                    self.assertIsNot(obj.config, k['global_config'])
                    self.assertIs(vars(obj)['_config_injected'], True)
                    seen.append(type(obj).__name__)
            self.assertIs(stack.exe.data_fetcher, stack.fetcher)
            if kind == 'short':
                self.assertIs(stack.long_fetcher.config, lcfg)
                self.assertIs(stack.long_fetcher._config_injected, True)
            # values derived in the constructors come from the passed dict, not from the global one
            self.assertEqual((stack.fetcher.symbol, stack.fetcher.timeframe, stack.fetcher.dmr_period),
                             (S.SYMBOL, cfg['timeframe'], cfg['dmr_period']))
            self.assertEqual(stack.pm.position_size, S.AMOUNT)
            self.assertEqual(stack.eng.position_size, S.AMOUNT)
            self.assertEqual(stack.eng.dmr_period, cfg['dmr_period'])
            self.assertEqual(stack.eng.trailing_stop_manager.symbol, S.SYMBOL)
            self.assertEqual(stack.eng.trailing_stop_manager.timeframe, cfg['timeframe'])
            self.assertNotEqual(k['global_config']['symbol'], S.SYMBOL)
        self.assertEqual(len(set(seen)), 10)

    def test_constructor_signatures(self):
        expected = {
            'Fetcher': (['self', 'config', 'exchange', 'logger_name'], ['config', 'exchange', 'logger_name']),
            'Position': (['self', 'exchange', 'config'], ['config']),
            'Executor': (['self', 'exchange', 'position_manager', 'config', 'data_fetcher'],
                         ['position_manager', 'config', 'data_fetcher']),
            'Risk': (['self', 'exchange', 'config'], ['config']),
        }
        engines = {
            'short': (['self', 'data_fetcher', 'order_executor', 'position_manager', 'risk_manager',
                       'long_term_data_fetcher', 'config', 'open_permit', 'event_sink'],
                      ['long_term_data_fetcher', 'config', 'open_permit', 'event_sink']),
            'long': (['self', 'data_fetcher', 'order_executor', 'position_manager', 'risk_manager',
                      'config', 'open_permit', 'event_sink'],
                     ['config', 'open_permit', 'event_sink']),
        }
        for kind in ('short', 'long'):
            table = dict(expected, Engine=engines[kind])
            for key, (names, optional) in table.items():
                cls = KINDS[kind][key]
                with self.subTest(cls=cls.__name__):
                    params = inspect.signature(cls.__init__).parameters
                    self.assertEqual(list(params), names)
                    for name in names[1:]:
                        if name in optional:
                            self.assertIsNone(params[name].default, name)
                        else:
                            self.assertIs(params[name].default, inspect.Parameter.empty, name)
                        self.assertEqual(params[name].kind, inspect.Parameter.POSITIONAL_OR_KEYWORD, name)

    def test_logger_names_without_config_are_unchanged(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            stack = S.build(kind)
            log_file = os.path.abspath(k['global_config']['log_config']['log_file'])
            for attr, part in (('fetcher', 'fetcher'), ('risk', 'risk'), ('eng', 'engine')):
                with self.subTest(kind=kind, part=part):
                    logger = getattr(stack, attr).logger
                    self.assertEqual(logger.name, k['names'][part])
                    self.assertEqual(logger.handlers[0].baseFilename, log_file)
                    self.assertEqual(len(logger.handlers), 2)
            if kind == 'short':
                self.assertEqual(stack.long_fetcher.logger.name, 'LongTermDataFetcher')

    def test_logger_names_with_config_carry_the_symbol(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            cfg, lcfg = self.configs(kind)
            stack = S.build(kind, cfg, lcfg)
            log_file = os.path.abspath(cfg['log_config']['log_file'])
            for attr, part in (('fetcher', 'fetcher'), ('risk', 'risk'), ('eng', 'engine')):
                with self.subTest(kind=kind, part=part):
                    logger = getattr(stack, attr).logger
                    self.assertEqual(logger.name, '%s[%s]' % (k['names'][part], S.SYMBOL))
                    self.assertEqual(logger.handlers[0].baseFilename, log_file)
                    self.assertEqual(len(logger.handlers), 2)
            if kind == 'short':
                self.assertEqual(stack.long_fetcher.logger.name, 'LongTermDataFetcher[%s]' % S.SYMBOL)
                self.assertEqual(stack.long_fetcher.logger.handlers[0].baseFilename,
                                 os.path.abspath(lcfg['log_config']['log_file']))

    def test_explicit_logger_name_wins(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            cfg, _ = self.configs(kind)
            with self.subTest(kind=kind):
                with_config = k['Fetcher'](config=cfg, exchange=EX, logger_name='P1.Custom.%s' % kind)
                self.assertEqual(with_config.logger.name, 'P1.Custom.%s' % kind)
                self.assertIs(with_config._config_injected, True)
                without_config = k['Fetcher'](exchange=EX, logger_name='P1.CustomGlobal.%s' % kind)
                self.assertEqual(without_config.logger.name, 'P1.CustomGlobal.%s' % kind)
                self.assertIs(without_config.config, k['global_config'])
                self.assertIs(without_config._config_injected, False)

    def test_exchange_client_not_created_when_one_is_passed(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            cfg, _ = self.configs(kind)
            with self.subTest(kind=kind, case='config+exchange'):
                with S.binance_factory() as calls:
                    fetcher = k['Fetcher'](config=cfg, exchange=EX)
                self.assertEqual(calls, [])
                self.assertIs(fetcher.exchange, EX)
            with self.subTest(kind=kind, case='exchange only'):
                with S.binance_factory() as calls:
                    fetcher = k['Fetcher'](exchange=EX)
                self.assertEqual(calls, [])
                self.assertIs(fetcher.exchange, EX)
                self.assertIs(fetcher.config, k['global_config'])

    def _assert_client_block(self, calls, cfg):
        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        self.assertEqual(kwargs, {})
        self.assertEqual(len(args), 1)
        block = args[0]
        self.assertEqual(sorted(block), ['apiKey', 'enableRateLimit', 'options', 'sandbox', 'secret'])
        # key material is compared, never shown
        self.assertTrue(block['apiKey'] == cfg['api_key'], 'apiKey is not the api_key of the effective config')
        self.assertTrue(block['secret'] == cfg['api_secret'], 'secret is not the api_secret of the effective config')
        self.assertIs(block['sandbox'], False)
        self.assertEqual(block['enableRateLimit'], cfg['data_config']['rate_limit'])
        self.assertEqual(block['options'], {'defaultType': 'future',
                                            'recvWindow': cfg['data_config']['recv_window']})

    def test_exchange_client_created_with_unchanged_block_when_none_is_passed(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            with self.subTest(kind=kind, case='no argument'):
                with S.binance_factory() as calls:
                    fetcher = k['Fetcher']()
                self._assert_client_block(calls, k['global_config'])
                self.assertIs(fetcher.exchange, EX)   # whatever ccxt.binance returned
            with self.subTest(kind=kind, case='config only'):
                cfg, _ = self.configs(kind)
                cfg['api_key'] = 'INJECTED-DUMMY-KEY'
                cfg['api_secret'] = 'INJECTED-DUMMY-SECRET'
                cfg['data_config']['recv_window'] = 12345
                cfg['data_config']['rate_limit'] = True
                with S.binance_factory() as calls:
                    k['Fetcher'](config=cfg)
                self._assert_client_block(calls, cfg)

    def test_order_executor_reuses_a_passed_fetcher(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            cfg, _ = self.configs(kind)
            fetcher = k['Fetcher'](config=cfg, exchange=EX)
            pm = k['Position'](EX, config=cfg)
            with self.subTest(kind=kind):
                with mock.patch.object(k['executor_mod'], k['Fetcher'].__name__) as fetcher_class, \
                        S.binance_factory() as calls:
                    exe = k['Executor'](EX, pm, config=cfg, data_fetcher=fetcher)
                fetcher_class.assert_not_called()
                self.assertEqual(calls, [])
                self.assertIs(exe.data_fetcher, fetcher)
                self.assertIs(exe.exchange, EX)
                self.assertIs(exe.position_manager, pm)
                self.assertIs(exe.config, cfg)

    def test_order_executor_builds_its_own_fetcher_when_none_is_passed(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            cfg, _ = self.configs(kind)
            for case, kwargs, expected_config in (('no argument', {}, k['global_config']),
                                                  ('config only', {'config': cfg}, cfg)):
                with self.subTest(kind=kind, case=case):
                    pm = k['Position'](EX, **kwargs)
                    with mock.patch.object(k['executor_mod'], k['Fetcher'].__name__) as fetcher_class:
                        exe = k['Executor'](EX, pm, **kwargs)
                    fetcher_class.assert_called_once_with()          # literally Fetcher(), as before the change
                    self.assertIs(exe.data_fetcher, fetcher_class.return_value)
                    fetcher_class.return_value.sync_time.assert_called_once_with(force=True)
                    self.assertIs(exe.config, expected_config)
                    self.assertIs(exe.position_manager, pm)

    def test_injected_objects_talk_about_the_injected_symbol(self):
        SIM.set_position(S.MARKET_ID, 'LONG', 3.0)
        SIM.set_position(S.GLOBAL_MARKET_ID, 'LONG', 7.0)
        for kind in ('short', 'long'):
            k = KINDS[kind]
            with self.subTest(kind=kind):
                cfg, lcfg = self.configs(kind)
                injected = S.build(kind, cfg, lcfg)
                default = S.build(kind)
                # position manager
                self.assertEqual(injected.pm.get_current_position(side='long')['info']['symbol'], S.MARKET_ID)
                self.assertEqual(default.pm.get_current_position(side='long')['info']['symbol'], S.GLOBAL_MARKET_ID)
                self.assertEqual(injected.pm.calculate_position_size(100.0), S.AMOUNT / 100.0)
                self.assertEqual(default.pm.calculate_position_size(100.0),
                                 k['global_config']['position_size'] / 100.0)
                # data fetcher: klines of the injected symbol and timeframe
                del SIM.gets[:]
                self.assertEqual(len(injected.fetcher.get_historical_data()), cfg['data_config']['data_limit'])
                klines = [g for g in SIM.gets if g[0].endswith('/klines')]
                self.assertEqual(klines, [('/fapi/v1/klines', S.MARKET_ID, cfg['timeframe'])])
                del SIM.gets[:]
                default.fetcher.get_historical_data()
                klines = [g for g in SIM.gets if g[0].endswith('/klines')]
                self.assertEqual(klines, [('/fapi/v1/klines', S.GLOBAL_MARKET_ID,
                                           k['global_config']['timeframe'])])
                # order executor: the order goes to the injected symbol
                del SIM.requests[:]
                order, _ = injected.exe.place_market_order('buy', 0.5, 'LONG')
                self.assertIsNotNone(order)
                self.assertEqual(SIM.orders(), [('open', S.MARKET_ID, 'BUY', 'LONG', 0.5)])
                del SIM.requests[:]
                order, _ = default.exe.place_market_order('buy', 0.5, 'LONG')
                self.assertIsNotNone(order)
                self.assertEqual(SIM.orders(), [('open', S.GLOBAL_MARKET_ID, 'BUY', 'LONG', 0.5)])

    def test_correction_parameters_come_from_the_injected_dict(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            getter_name = k['get_config']
            with self.subTest(kind=kind, case='injected'):
                cfg, lcfg = self.configs(kind)
                cfg['signal_config'].update(correction_threshold=0.0123, correction_min_interval=4321,
                                            sequence_id=77, timeframe_combination='2h/30m',
                                            is_matched_sequence=True)
                engine = S.build(kind, cfg, lcfg).eng
                with mock.patch.object(k['engine_mod'], getter_name,
                                       wraps=getattr(k['engine_mod'], getter_name)) as getter:
                    got = engine._get_current_correction_config()
                getter.assert_not_called()
                self.assertEqual((got['correction_threshold'], got['correction_min_interval'], got['sequence_id'],
                                  got['timeframe_combination'], got['is_matched_sequence']),
                                 (0.0123, 4321, 77, '2h/30m', True))
                # and they decide the correction signal: 0.001 is above the global 0.0005, below the injected 0.0123
                engine.strategy_position = {'side': 'short', 'amount': 1.0, 'entry_price': 100.0}
                self.assertIsNone(engine._detect_position_correction_signal(0.001))
                self.assertEqual(engine._detect_position_correction_signal(0.02), 'LONG')
            with self.subTest(kind=kind, case='not injected'):
                engine = S.build(kind).eng
                with mock.patch.object(k['engine_mod'], getter_name,
                                       wraps=getattr(k['engine_mod'], getter_name)) as getter:
                    got = engine._get_current_correction_config()
                getter.assert_called_once_with()
                expected = k['global_config']['signal_config']
                self.assertEqual(got['correction_threshold'], expected['correction_threshold'])
                self.assertEqual(got['correction_min_interval'], expected['correction_min_interval'])
                engine.strategy_position = {'side': 'short', 'amount': 1.0, 'entry_price': 100.0}
                self.assertEqual(engine._detect_position_correction_signal(0.001), 'LONG')

    def test_csv_directory(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            with self.subTest(kind=kind):
                default = k['Fetcher'](exchange=EX)
                self.assertEqual(default.data_dir, S.GLOBAL_CSV_DIR[kind])
                self.assertEqual(default.data_path, '%s/MAVIA_USDT_%s' % (S.GLOBAL_CSV_DIR[kind], k['csv']))
                cfg, _ = self.configs(kind)
                routed = k['Fetcher'](config=cfg, exchange=EX)
                expected = os.path.join(self.root, k['prefix'])
                self.assertEqual(routed.data_dir, expected)
                self.assertTrue(os.path.isdir(expected))
                self.assertEqual(routed.data_path, '%s/CYS_USDT_%s' % (expected, k['csv']))
                cfg_plain, _ = self.configs(kind, data_root=False)
                self.assertNotIn('data_root', cfg_plain)
                plain = k['Fetcher'](config=cfg_plain, exchange=EX)
                self.assertEqual(plain.data_dir, S.GLOBAL_CSV_DIR[kind])
                self.assertEqual(plain.data_path, '%s/CYS_USDT_%s' % (S.GLOBAL_CSV_DIR[kind], k['csv']))

    def test_risk_ledger_name(self):
        for kind in ('short', 'long'):
            k = KINDS[kind]
            with self.subTest(kind=kind):
                default = k['Risk'](EX)
                self.assertEqual(default.ledger.strategy_name, k['ledger'])
                self.assertEqual(str(default.ledger.path),
                                 os.path.join(S.RUNTIME_STATE_DIR, 'risk_ledger_%s.json' % k['ledger']))
                cfg, _ = self.configs(kind)
                self.assertNotIn('risk_ledger_name', cfg)
                injected = k['Risk'](EX, config=cfg)
                self.assertEqual(injected.ledger.strategy_name, k['ledger'])
                self.assertEqual(injected.logger.name, '%s[%s]' % (k['names']['risk'], S.SYMBOL))

                name = 'p1dry_%s' % kind
                cfg_named, _ = self.configs(kind, ledger=name)
                named = k['Risk'](EX, config=cfg_named)
                named_file = os.path.join(S.RUNTIME_STATE_DIR, 'risk_ledger_%s.json' % name)
                default_name = 'risk_ledger_%s.json' % k['ledger']
                self.assertEqual(named.ledger.strategy_name, name)
                self.assertEqual(str(named.ledger.path), named_file)
                if os.path.exists(named_file):
                    os.remove(named_file)
                default_before = S.listing(S.RUNTIME_STATE_DIR).get(default_name)
                self.assertTrue(named.check_risk_limits())     # reads the simulated equity, writes the ledger
                self.assertTrue(os.path.exists(named_file))
                self.assertEqual(H.read_json(named_file)['strategy'], name)
                self.assertEqual(S.listing(S.RUNTIME_STATE_DIR).get(default_name), default_before)

                cfg_empty, _ = self.configs(kind)
                cfg_empty['risk_ledger_name'] = ''
                self.assertEqual(k['Risk'](EX, config=cfg_empty).ledger.strategy_name, k['ledger'])


if __name__ == '__main__':
    H.main(__file__)

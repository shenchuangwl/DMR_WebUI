# -*- coding: utf-8 -*-
"""TV-03 / BM-05 - the open permit at the four money-path sites (two per engine).

Real engines, real executors, real ccxt order routing against the simulated exchange.
  * open_permit=None: both open sites behave as before (open from flat, close + open on a reversal).
  * a permit that refuses: a reversing signal still closes the opposite position but does not open, and
    the outcome is the same as what the model-2 block ("auto open disabled") leaves behind;
  * a permit that raises, or returns something that is not a (bool, reason) pair: treated as refused;
  * a permit that allows: opens; it is asked once, after the close went out, with the documented arguments;
  * closing paths never consult the permit: CLOSE_LONG / CLOSE_SHORT (short engine), the stop-loss close,
    "already in position", the model-2 block and the claim of an untracked position all return before it.
"""
import unittest

import p1_harness as H
import p1_support as S
from p1_support import KINDS, SIM

M = S.MARKET_ID
G = S.GLOBAL_MARKET_ID
QTY = S.AMOUNT / S.PRICE          # 0.37 contracts at the fixed reference price
FLAT = {'LONG': 0.0, 'SHORT': 0.0}
CLEARED_TSM = {'has_position': False, 'side': None, 'position_amount': None, 'entry_price': None,
               'current_stop_loss': None, 'binance_stop_order_id': None}
# seeded side, reversing signal, expected close order, expected open order
REVERSALS = (
    ('long', 'SHORT', ('close', M, 'SELL', 'LONG', QTY), ('open', M, 'SELL', 'SHORT', QTY)),
    ('short', 'LONG', ('close', M, 'BUY', 'SHORT', QTY), ('open', M, 'BUY', 'LONG', QTY)),
)
OPENS = (('LONG', 'long', ('open', M, 'BUY', 'LONG', QTY)), ('SHORT', 'short', ('open', M, 'SELL', 'SHORT', QTY)))


class PermitCases:
    """Shared cases; ``kind`` is 'short' or 'long'."""
    kind = None

    def setUp(self):
        super().setUp()
        self.k = KINDS[self.kind]
        self.fresh()

    def fresh(self):
        """A clean exchange, a new data root and new per-symbol configs (used per sub-case)."""
        SIM.reset()
        S.set_model(1)
        self.root = H.fresh_dir('%s-%s' % (self.kind, self._testMethodName[:40]))
        self.cfg, self.lcfg = S.configs_for(self.kind, self.root)

    def stack(self, **engine_kwargs):
        return S.build(self.kind, self.cfg, self.lcfg, **engine_kwargs)

    def seed(self, side):
        qty = S.seed(self.kind, self.cfg, self.lcfg, side)
        del SIM.requests[:]
        return qty

    def assert_permit_call(self, call, side, signal, price=S.PRICE):
        self.assertEqual(call['symbol'], S.SYMBOL)
        self.assertEqual(call['side'], side)
        self.assertEqual(call['notional_usdt'], S.AMOUNT)
        self.assertEqual(call['info'], {'program': self.k['program'], 'signal': signal, 'price': price,
                                        'quantity': S.AMOUNT / price})

    # ------------------------------------------------------------------ open_permit=None
    def test_no_permit_opens_from_flat(self):
        for signal, side, order in OPENS:
            with self.subTest(signal=signal):
                self.fresh()
                stack = self.stack()
                self.assertIsNone(stack.eng.open_permit)
                self.assertIsNone(stack.force(signal))
                self.assertEqual(SIM.orders(), [order])
                state = stack.state()
                self.assertEqual((state['position']['side'], state['position']['amount']), (side, QTY))
                self.assertIs(state['tsm']['has_position'], True)

    def test_no_permit_reverses(self):
        for seeded, signal, close, open_ in REVERSALS:
            with self.subTest(signal=signal):
                self.fresh()
                self.seed(seeded)
                stack = self.stack()
                self.assertIsNone(stack.force(signal))
                self.assertEqual(SIM.orders(), [close, open_])
                self.assertEqual(stack.state()['position']['side'], signal.lower())
                self.assertEqual(SIM.positions(M), dict(FLAT, **{signal: QTY}))

    # ------------------------------------------------------------------ refusing permit
    def test_refusing_permit_blocks_open_from_flat(self):
        for signal, side, _ in OPENS:
            with self.subTest(signal=signal):
                self.fresh()
                permit = S.Permit((False, 'gate_closed'))
                stack = self.stack(open_permit=permit)
                self.assertIsNone(stack.force(signal))
                self.assertEqual(SIM.requests, [])
                state = stack.state()
                self.assertIsNone(state['position'])
                self.assertIsNone(state['tsm'])
                self.assertEqual(len(permit.calls), 1)
                self.assert_permit_call(permit.calls[0], side, signal)

    def test_refusing_permit_still_closes_the_opposite_position(self):
        for seeded, signal, close, _ in REVERSALS:
            with self.subTest(signal=signal):
                self.fresh()
                self.seed(seeded)
                permit = S.Permit((False, 'max_positions'))
                stack = self.stack(open_permit=permit)
                self.assertIsNone(stack.force(signal))
                self.assertEqual(SIM.orders(), [close])                 # closed, nothing opened
                self.assertEqual(SIM.positions(M), FLAT)
                state = stack.state()
                self.assertIsNone(state['position'])
                self.assertEqual(state['tsm'], CLEARED_TSM)
                self.assertEqual(len(permit.calls), 1)
                self.assert_permit_call(permit.calls[0], signal.lower(), signal)
                # the permit is asked only after the close order went out and was filled
                self.assertEqual(permit.calls[0]['orders_before'], [close])
                self.assertEqual(permit.calls[0]['exchange_before'], FLAT)

    def test_refusal_leaves_the_same_result_as_the_model2_block(self):
        for seeded, signal, close, _ in REVERSALS:
            with self.subTest(signal=signal):
                outcome = {}
                for variant in ('model2', 'permit'):
                    self.fresh()
                    self.seed(seeded)
                    if variant == 'model2':
                        S.set_model(2)
                        stack = self.stack()
                        self.assertIs(stack.eng.auto_open_enabled, False)
                    else:
                        stack = self.stack(open_permit=S.Permit((False, 'gate_closed')))
                        self.assertIs(stack.eng.auto_open_enabled, True)
                    returned = stack.force(signal)
                    S.set_model(1)
                    state = stack.state()
                    outcome[variant] = (returned, SIM.orders(), state['position'], state['tsm'], state['exchange'])
                self.assertEqual(outcome['permit'], outcome['model2'])
                self.assertEqual(outcome['permit'], (None, [close], None, CLEARED_TSM, FLAT))

    # ------------------------------------------------------------------ permit that fails
    def test_raising_permit_is_treated_as_refused(self):
        for seeded, signal in ((None, 'LONG'), (None, 'SHORT'), ('long', 'SHORT'), ('short', 'LONG')):
            with self.subTest(seeded=seeded, signal=signal):
                self.fresh()
                if seeded:
                    self.seed(seeded)
                permit = S.Permit(raises=RuntimeError('permit backend down'))
                sink = S.Sink()
                stack = self.stack(open_permit=permit, event_sink=sink)
                with S.Records(stack.eng.logger) as log:
                    self.assertIsNone(stack.force(signal))
                self.assertEqual([o[0] for o in SIM.orders()], ['close'] if seeded else [])
                self.assertEqual(SIM.positions(M), FLAT)
                self.assertIsNone(stack.state()['position'])
                self.assertEqual(len(permit.calls), 1)
                self.assertEqual(sink.of('open_denied'),
                                 [{'side': signal.lower(), 'reason': 'permit_error', 'signal': signal,
                                   'symbol': S.SYMBOL, 'program': self.k['program'],
                                   'timeframe': self.cfg['timeframe']}])
                errors = log.messages()
                self.assertEqual(len([m for m in errors if '开仓许可检查出错' in m]), 1)
                self.assertEqual([m for m in errors if '执行信号失败' in m], [])   # did not reach the outer except

    def test_malformed_permit_result_is_treated_as_refused(self):
        for result in (False, True, None, (True,), (True, '', 'extra'), 'yes', 1):
            with self.subTest(result=repr(result)):
                self.fresh()
                self.seed('short')
                permit = S.Permit(result)
                sink = S.Sink()
                stack = self.stack(open_permit=permit, event_sink=sink)
                self.assertIsNone(stack.force('LONG'))
                self.assertEqual([o[0] for o in SIM.orders()], ['close'])
                self.assertEqual(SIM.positions(M), FLAT)
                self.assertEqual([p['reason'] for p in sink.of('open_denied')], ['permit_error'])

    def test_permit_result_values(self):
        cases = (((True, ''), True, None), ((1, None), True, None), ((True, 'ignored'), True, None),
                 ((False, 'gate_closed'), False, 'gate_closed'), ((0, None), False, ''),
                 ((False, ''), False, ''), ((False, 123), False, '123'))
        for result, opens, reason in cases:
            with self.subTest(result=repr(result)):
                self.fresh()
                permit = S.Permit(result)
                sink = S.Sink()
                stack = self.stack(open_permit=permit, event_sink=sink)
                stack.force('LONG')
                self.assertEqual(len(permit.calls), 1)
                if opens:
                    self.assertEqual(SIM.orders(), [OPENS[0][2]])
                    self.assertEqual(sink.kinds(), ['open'])
                else:
                    self.assertEqual(SIM.orders(), [])
                    self.assertEqual([p['reason'] for p in sink.of('open_denied')], [reason])
                    self.assertEqual(sink.kinds(), ['open_denied'])

    # ------------------------------------------------------------------ allowing permit
    def test_allowing_permit_opens_from_flat(self):
        for signal, side, order in OPENS:
            with self.subTest(signal=signal):
                self.fresh()
                permit = S.Permit((True, ''))
                stack = self.stack(open_permit=permit)
                self.assertIsNone(stack.force(signal))
                self.assertEqual(SIM.orders(), [order])
                self.assertEqual(len(permit.calls), 1)
                self.assert_permit_call(permit.calls[0], side, signal)
                self.assertEqual(permit.calls[0]['orders_before'], [])
                self.assertEqual(stack.state()['position']['side'], side)

    def test_allowing_permit_opens_after_the_close(self):
        for seeded, signal, close, open_ in REVERSALS:
            with self.subTest(signal=signal):
                self.fresh()
                self.seed(seeded)
                permit = S.Permit((True, ''))
                stack = self.stack(open_permit=permit)
                self.assertIsNone(stack.force(signal))
                self.assertEqual(SIM.orders(), [close, open_])
                self.assertEqual(len(permit.calls), 1)
                self.assert_permit_call(permit.calls[0], signal.lower(), signal)
                self.assertEqual(permit.calls[0]['orders_before'], [close])
                self.assertEqual(stack.state()['position']['side'], signal.lower())

    # ------------------------------------------------------------------ paths that never reach the permit
    def test_permit_not_consulted_when_the_position_is_already_held(self):
        for side, signal in (('long', 'LONG'), ('short', 'SHORT')):
            with self.subTest(signal=signal):
                self.fresh()
                self.seed(side)
                permit = S.Permit((False, 'gate_closed'))
                stack = self.stack(open_permit=permit)
                self.assertIsNone(stack.force(signal))
                self.assertEqual(permit.calls, [])
                self.assertEqual(SIM.requests, [])
                self.assertEqual(stack.state()['position']['side'], side)

    def test_model2_block_comes_before_the_permit(self):
        for seeded, signal in ((None, 'LONG'), (None, 'SHORT'), ('long', 'SHORT'), ('short', 'LONG')):
            with self.subTest(seeded=seeded, signal=signal):
                self.fresh()
                if seeded:
                    self.seed(seeded)
                S.set_model(2)
                permit = S.Permit((True, ''))
                stack = self.stack(open_permit=permit)
                self.assertIsNone(stack.force(signal))
                S.set_model(1)
                self.assertEqual(permit.calls, [])
                self.assertEqual([o[0] for o in SIM.orders()], ['close'] if seeded else [])
                self.assertEqual(SIM.positions(M), FLAT)

    def test_permit_not_consulted_when_an_untracked_position_is_claimed(self):
        # Existing behaviour (not changed by P1): with no local record, a same-side exchange position whose
        # size is within 10 % of position_size is claimed and execute_signal returns - before the permit.
        self.fresh()
        SIM.set_position(M, 'LONG', float(S.AMOUNT), entry=100.0)
        permit = S.Permit((False, 'gate_closed'))
        stack = self.stack(open_permit=permit)
        self.assertIsNone(stack.force('LONG'))
        self.assertEqual(permit.calls, [])
        self.assertEqual(SIM.requests, [])
        self.assertEqual(stack.state()['position']['side'], 'long')

    def test_stop_loss_close_does_not_consult_the_permit(self):
        for side, close_side in (('long', 'SELL'), ('short', 'BUY')):
            with self.subTest(side=side):
                self.fresh()
                qty = self.seed(side)
                permit = S.Permit((False, 'gate_closed'))
                sink = S.Sink()
                stack = self.stack(open_permit=permit, event_sink=sink)
                df = stack.fetch()
                S.arm_trailing_stop(stack.eng, float(df['close'].iloc[-1]))
                stack.eng.reconcile_state()
                self.assertIsNone(stack.eng.run_strategy(df))
                self.assertEqual(SIM.orders(), [('close', M, close_side, side.upper(), qty)])
                self.assertEqual(permit.calls, [])
                self.assertEqual(sink.kinds(), ['stop_close'])
                state = stack.state()
                self.assertIsNone(state['position'])
                self.assertEqual(state['tsm'], CLEARED_TSM)
                self.assertEqual(state['exchange'], FLAT)

    # ------------------------------------------------------------------ through the real signal / risk path
    def crossing_round(self, **engine_kwargs):
        """Real rounds (fetch -> reconcile -> run_strategy) that end in a LONG crossing; returns the last stack."""
        if self.kind == 'short':
            SIM.shape[(M, S.TF_SHORT)] = 'down'       # round 1 saves a negative DMR12, no signal yet
            self.stack(**engine_kwargs).run()
            self.assertEqual(SIM.orders(), [])
            SIM.shape[(M, S.TF_SHORT)] = 'up'         # round 2: DMR12 turns positive, long trend bullish
        else:
            SIM.shape[(M, S.TF_LONG)] = 'cross_up'    # DMR6 turns positive on the last bar
        stack = self.stack(**engine_kwargs)
        stack.run()
        return stack

    def test_real_round_refused(self):
        permit = S.Permit((False, 'gate_closed'))
        stack = self.crossing_round(open_permit=permit)
        self.assertEqual(SIM.orders(), [])
        self.assertIsNone(stack.state()['position'])
        self.assertEqual(len(permit.calls), 1)
        price = float(stack.df['close'].iloc[-1])
        self.assert_permit_call(permit.calls[0], 'long', 'LONG', price=price)

    def test_real_round_allowed(self):
        permit = S.Permit((True, ''))
        stack = self.crossing_round(open_permit=permit)
        self.assertEqual([o[:4] for o in SIM.orders()], [('open', M, 'BUY', 'LONG')])
        self.assertEqual(len(permit.calls), 1)
        price = float(stack.df['close'].iloc[-1])
        self.assert_permit_call(permit.calls[0], 'long', 'LONG', price=price)
        position = stack.state()['position']
        self.assertEqual((position['side'], position['amount'], position['entry_price']),
                         ('long', S.AMOUNT / price, price))


class ShortEnginePermitTests(PermitCases, S.P1TestCase):
    kind = 'short'

    def test_close_signals_do_not_consult_the_permit(self):
        cases = (('long', 'CLOSE_LONG', ('close', M, 'SELL', 'LONG', QTY)),
                 ('short', 'CLOSE_SHORT', ('close', M, 'BUY', 'SHORT', QTY)))
        for side, signal, order in cases:
            with self.subTest(signal=signal):
                self.fresh()
                self.seed(side)
                permit = S.Permit((False, 'gate_closed'))
                sink = S.Sink()
                stack = self.stack(open_permit=permit, event_sink=sink)
                self.assertIsNone(stack.force(signal))
                self.assertEqual(SIM.orders(), [order])
                self.assertEqual(permit.calls, [])
                self.assertEqual(sink.kinds(), ['close'])
                self.assertIsNone(stack.state()['position'])
                self.assertEqual(SIM.positions(M), FLAT)


class LongEnginePermitTests(PermitCases, S.P1TestCase):
    kind = 'long'


class GlobalConfigPermitTests(S.P1TestCase):
    """The permit does not depend on config injection: engines built with the pre-change call shape."""

    def test_no_argument_engine_opens_and_reverses_as_before(self):
        for kind in ('short', 'long'):
            with self.subTest(kind=kind):
                SIM.reset()
                S.clean_global_state()
                qty = KINDS[kind]['global_config']['position_size'] / S.PRICE
                stack = S.build(kind)
                self.assertIsNone(stack.eng.open_permit)
                self.assertIsNone(stack.eng.event_sink)
                self.assertIs(stack.eng._config_injected, False)
                stack.force('LONG')
                S.build(kind).force('SHORT')
                self.assertEqual(SIM.orders(), [('open', G, 'BUY', 'LONG', qty), ('close', G, 'SELL', 'LONG', qty),
                                                ('open', G, 'SELL', 'SHORT', qty)])

    def test_permit_with_the_global_config(self):
        for kind in ('short', 'long'):
            with self.subTest(kind=kind):
                SIM.reset()
                S.clean_global_state()
                config = KINDS[kind]['global_config']
                qty = S.seed(kind, None, None, 'long')
                del SIM.requests[:]
                permit = S.Permit((False, 'gate_closed'))
                stack = S.build(kind, open_permit=permit)
                self.assertIs(stack.eng._config_injected, False)
                stack.force('SHORT')
                self.assertEqual(SIM.orders(), [('close', G, 'SELL', 'LONG', qty)])
                self.assertEqual(len(permit.calls), 1)
                call = permit.calls[0]
                self.assertEqual((call['symbol'], call['side'], call['notional_usdt']),
                                 (config['symbol'], 'short', config['position_size']))
                self.assertEqual(call['info'], {'program': KINDS[kind]['program'], 'signal': 'SHORT',
                                                'price': S.PRICE, 'quantity': config['position_size'] / S.PRICE})
                self.assertIsNone(stack.state()['position'])


if __name__ == '__main__':
    H.main(__file__)

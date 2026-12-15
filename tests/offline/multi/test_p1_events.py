# -*- coding: utf-8 -*-
"""BM-06 - the event sink of the two strategy engines (contract section 5.3).

Real engines against the simulated exchange. Checked:
  * each event kind is emitted at the documented point with exactly the documented keys
    (plus symbol / program / timeframe): signal, open, open_failed, open_denied, close (reverse and
    signal), stop_close, claim;
  * ``open`` is emitted after the position record was written, ``close`` after it was removed;
  * a sink that raises does not disturb the strategy, and without a sink nothing changes: the same
    script of rounds produces the same order requests and the same files under no sink, a recording
    sink and a raising sink.
The ``fetch`` / ``error`` events of the entry functions are in test_p1_entries.py.
"""
import json
import os
import time
import unittest

import pandas as pd

import p1_harness as H
import p1_support as S
from p1_support import KINDS, SIM

M = S.MARKET_ID
QTY = S.AMOUNT / S.PRICE
SIGNAL_KEYS = {'prev_dmr', 'dmr', 'long_trend', 'long_dmr', 'cross_signal', 'final_signal',
               'correction_signal', 'signal', 'source'} | S.COMMON_EVENT_KEYS
NO_SIGNAL = {'prev_dmr': None, 'dmr': None, 'long_trend': None, 'long_dmr': None, 'cross_signal': None,
             'final_signal': None, 'correction_signal': None, 'signal': None, 'source': None}


class EventCases:
    kind = None

    def setUp(self):
        super().setUp()
        self.k = KINDS[self.kind]
        self.fresh()

    def fresh(self):
        SIM.reset()
        S.set_model(1)
        self.root = H.fresh_dir('%s-%s' % (self.kind, self._testMethodName[:40]))
        self.cfg, self.lcfg = S.configs_for(self.kind, self.root)
        self.common = {'symbol': S.SYMBOL, 'program': self.k['program'], 'timeframe': self.cfg['timeframe']}

    def stack(self, **engine_kwargs):
        return S.build(self.kind, self.cfg, self.lcfg, **engine_kwargs)

    def seed(self, side):
        qty = S.seed(self.kind, self.cfg, self.lcfg, side)
        del SIM.requests[:]
        return qty

    def with_sink(self, **engine_kwargs):
        """(stack, sink); the sink also records whether the position record exists when it is called."""
        sink = S.Sink()
        stack = self.stack(event_sink=sink, **engine_kwargs)
        sink.probe = lambda: os.path.exists(stack.eng.position_file)
        return stack, sink

    def event(self, **payload):
        return dict(self.common, **payload)

    # ------------------------------------------------------------------ open / open_failed / open_denied
    def test_open_event(self):
        for signal, side in (('LONG', 'long'), ('SHORT', 'short')):
            with self.subTest(signal=signal):
                self.fresh()
                stack, sink = self.with_sink()
                stack.force(signal)
                order_id = SIM.requests[-1]['order_id']
                self.assertEqual(sink.events, [('open', self.event(side=side, quantity=QTY, price=S.PRICE,
                                                                   signal=signal, order_id=order_id))])
                self.assertIsInstance(order_id, str)
                self.assertEqual(sink.probes, [True])      # after the position record was updated

    def test_open_failed_event(self):
        for signal, side in (('LONG', 'long'), ('SHORT', 'short')):
            with self.subTest(signal=signal):
                self.fresh()
                SIM.fail['open'] = 1                       # the exchange rejects the open order
                stack, sink = self.with_sink()
                stack.force(signal)
                self.assertEqual(sink.events, [('open_failed', self.event(side=side, quantity=QTY, price=S.PRICE,
                                                                          signal=signal))])
                self.assertEqual(len(SIM.orders()), 1)
                self.assertEqual(SIM.orders(filled_only=True), [])
                self.assertIsNone(stack.state()['position'])

    def test_open_denied_event(self):
        for signal, side in (('LONG', 'long'), ('SHORT', 'short')):
            with self.subTest(signal=signal):
                self.fresh()
                stack, sink = self.with_sink(open_permit=S.Permit((False, 'max_positions')))
                stack.force(signal)
                self.assertEqual(sink.events, [('open_denied', self.event(side=side, reason='max_positions',
                                                                          signal=signal))])
                self.assertEqual(SIM.requests, [])

    # ------------------------------------------------------------------ close on a reversal
    def test_reverse_emits_close_then_open(self):
        for seeded, signal in (('long', 'SHORT'), ('short', 'LONG')):
            with self.subTest(signal=signal):
                self.fresh()
                self.seed(seeded)
                stack, sink = self.with_sink()
                stack.force(signal)
                close_request, open_request = SIM.requests
                self.assertEqual(sink.events, [
                    ('close', self.event(side=seeded, quantity=QTY, price=S.PRICE, signal=signal,
                                         reason='reverse', order_id=close_request['order_id'])),
                    ('open', self.event(side=signal.lower(), quantity=QTY, price=S.PRICE, signal=signal,
                                        order_id=open_request['order_id'])),
                ])
                self.assertNotEqual(close_request['order_id'], open_request['order_id'])
                self.assertEqual(sink.probes, [False, True])   # record removed before 'close', written before 'open'

    def test_reverse_with_refused_open_emits_close_then_open_denied(self):
        self.seed('long')
        stack, sink = self.with_sink(open_permit=S.Permit((False, 'gate_closed')))
        stack.force('SHORT')
        self.assertEqual(sink.kinds(), ['close', 'open_denied'])
        self.assertEqual(sink.of('close')[0]['reason'], 'reverse')
        self.assertEqual(sink.of('open_denied')[0], self.event(side='short', reason='gate_closed', signal='SHORT'))

    def test_failed_reverse_close_emits_nothing(self):
        self.seed('long')
        SIM.fail['close'] = 1
        stack, sink = self.with_sink()
        stack.force('SHORT')
        self.assertEqual(sink.events, [])
        self.assertEqual(SIM.orders(filled_only=True), [])
        self.assertEqual(stack.state()['position']['side'], 'long')   # position kept for the next round

    # ------------------------------------------------------------------ stop-loss close
    def test_stop_close_event(self):
        for side in ('long', 'short'):
            with self.subTest(side=side):
                self.fresh()
                self.seed(side)
                stack, sink = self.with_sink()
                df = stack.fetch()
                price = float(df['close'].iloc[-1])
                stop = S.arm_trailing_stop(stack.eng, price)
                stack.eng.reconcile_state()
                stack.eng.run_strategy(df)
                self.assertEqual(sink.events, [('stop_close', self.event(side=side, quantity=QTY, price=price,
                                                                         stop_price=stop,
                                                                         order_id=SIM.requests[-1]['order_id']))])
                self.assertEqual(sink.probes, [False])
                self.assertEqual(len(SIM.orders(filled_only=True)), 1)

    # ------------------------------------------------------------------ takeover (model 2)
    def test_claim_event(self):
        S.set_model(2)
        SIM.set_position(M, 'LONG', 5.0, entry=100.0)      # opened by hand on the exchange
        stack, sink = self.with_sink()
        stack.eng.claim_manager.infer_method = 'MARKET_PRICE'
        started = time.time()
        stack.run()
        S.set_model(1)
        self.assertEqual(sink.kinds(), ['claim'])
        payload = sink.of('claim')[0]
        self.assertEqual(set(payload), {'side', 'quantity', 'entry_price', 'entry_time', 'source'}
                         | S.COMMON_EVENT_KEYS)
        self.assertEqual({k: payload[k] for k in ('side', 'quantity', 'entry_price', 'source')},
                         {'side': 'long', 'quantity': 5.0, 'entry_price': 100.0, 'source': 'EXTERNAL'})
        self.assertEqual({k: payload[k] for k in S.COMMON_EVENT_KEYS}, self.common)
        self.assertIsInstance(payload['entry_time'], str)
        self.assertLess(abs(float(payload['entry_time']) - started), 120)
        self.assertEqual(sink.probes, [True])              # after the takeover record was written
        self.assertEqual(SIM.orders(), [])

    # ------------------------------------------------------------------ sink must not matter
    def run_script(self, sink):
        """The same rounds under a given sink. Returns (orders and files after each step, error log lines)."""
        self.fresh()
        kwargs = {} if sink is None else {'event_sink': sink}
        trace, errors = [], []

        def snapshot(stack):
            state = stack.state()
            if state['position']:
                state['position'] = {k: v for k, v in state['position'].items() if k != 'timestamp'}
            trace.append((SIM.orders(), state))

        def forced(signal, fail_open=False):
            stack = self.stack(**kwargs)
            if fail_open:
                SIM.fail['open'] = 1
            with S.Records(stack.eng.logger) as log:
                self.assertIsNone(stack.force(signal))
            errors.extend(log.messages())
            snapshot(stack)

        forced('LONG')                       # open
        forced('SHORT')                      # close + open
        forced('LONG', fail_open=True)       # close, open rejected by the exchange -> flat
        forced('LONG')                       # open
        stack = self.stack(**kwargs)         # stop-loss close
        df = stack.fetch()
        S.arm_trailing_stop(stack.eng, float(df['close'].iloc[-1]))
        with S.Records(stack.eng.logger) as log:
            stack.eng.reconcile_state()
            self.assertIsNone(stack.eng.run_strategy(df))
        errors.extend(log.messages())
        snapshot(stack)
        stack = self.stack(**kwargs)         # an ordinary real round on a flat book
        with S.Records(stack.eng.logger) as log:
            self.assertIsNone(stack.run())
        errors.extend(log.messages())
        snapshot(stack)
        return trace, errors

    def test_raising_sink_and_no_sink_change_nothing(self):
        recording = S.Sink()
        raising = S.Sink(raises=RuntimeError('sink is down'))
        trace_none, errors_none = self.run_script(None)
        trace_recording, errors_recording = self.run_script(recording)
        trace_raising, errors_raising = self.run_script(raising)
        self.assertEqual(trace_recording, trace_none)
        self.assertEqual(trace_raising, trace_none)
        self.assertEqual((errors_none, errors_recording, errors_raising), ([], [], []))
        # the script did trade, and both sinks were really called at every point
        self.assertEqual(len(trace_none[-1][0]), 7)        # open, close, open, close, open(rejected), open, close
        self.assertEqual(recording.kinds()[:7],
                         ['open', 'close', 'open', 'close', 'open_failed', 'open', 'stop_close'])
        self.assertEqual(recording.kinds()[7:], ['signal'])
        self.assertEqual(raising.kinds(), recording.kinds())
        for kind, payload in recording.events:
            json.dumps(payload)                            # plain values only (raises TypeError otherwise)

    def test_engine_without_sink_has_none(self):
        self.assertIsNone(self.stack().eng.event_sink)
        self.assertIsNone(S.build(self.kind).eng.event_sink)


class ShortEngineEventTests(EventCases, S.P1TestCase):
    kind = 'short'

    def test_close_signal_events(self):
        for side, signal in (('long', 'CLOSE_LONG'), ('short', 'CLOSE_SHORT')):
            with self.subTest(signal=signal):
                self.fresh()
                self.seed(side)
                stack, sink = self.with_sink()
                stack.force(signal)
                self.assertEqual(sink.events, [('close', self.event(side=side, quantity=QTY, price=S.PRICE,
                                                                    signal=signal, reason='signal',
                                                                    order_id=SIM.requests[-1]['order_id']))])
                self.assertEqual(sink.probes, [False])

    def test_close_signal_without_position_emits_nothing(self):
        for signal in ('CLOSE_LONG', 'CLOSE_SHORT'):
            with self.subTest(signal=signal):
                self.fresh()
                stack, sink = self.with_sink()
                stack.force(signal)
                self.assertEqual(sink.events, [])
                self.assertEqual(SIM.requests, [])

    def test_failed_close_signal_emits_nothing(self):
        self.seed('long')
        SIM.fail['close'] = 1
        stack, sink = self.with_sink()
        stack.force('CLOSE_LONG')
        self.assertEqual(sink.events, [])
        self.assertEqual(stack.state()['position']['side'], 'long')

    def round(self, short_shape, long_shape='up'):
        SIM.shape[(M, S.TF_SHORT)] = short_shape
        SIM.shape[(M, S.TF_LONG)] = long_shape
        stack, sink = self.with_sink()
        stack.run()
        return stack, sink

    def dmr(self, stack):
        return float(stack.df['dmr_%d' % self.cfg['dmr_period']].iloc[-1])

    def test_signal_event_first_round_has_no_previous_value(self):
        stack, sink = self.round('up')
        self.assertEqual(sink.kinds(), ['signal'])
        payload = sink.of('signal')[0]
        self.assertEqual(set(payload), SIGNAL_KEYS)
        self.assertEqual(payload, self.event(prev_dmr=None, dmr=self.dmr(stack), long_trend='BULLISH',
                                             long_dmr=payload['long_dmr'], cross_signal=None, final_signal=None,
                                             correction_signal=None, signal=None, source=None))
        self.assertAlmostEqual(payload['long_dmr'], 0.001, places=9)
        self.assertAlmostEqual(payload['dmr'], 0.001, places=9)

    def test_signal_event_crossing(self):
        first, first_sink = self.round('down')
        previous = first_sink.of('signal')[0]['dmr']
        self.assertLess(previous, 0)
        stack, sink = self.round('up')
        self.assertEqual(sink.kinds(), ['signal', 'open'])
        payload = sink.of('signal')[0]
        self.assertEqual(payload, self.event(prev_dmr=previous, dmr=self.dmr(stack), long_trend='BULLISH',
                                             long_dmr=payload['long_dmr'], cross_signal='LONG',
                                             final_signal='LONG', correction_signal=None, signal='LONG',
                                             source='cross'))
        self.assertGreater(payload['dmr'], 0)
        self.assertEqual(sink.of('open')[0]['signal'], 'LONG')

    def test_signal_event_crossing_filtered_by_the_long_trend(self):
        self.round('up')                                   # saves a positive value
        stack, sink = self.round('down')                   # crossing down while the long trend is bullish, no position
        self.assertEqual(sink.kinds(), ['signal'])
        payload = sink.of('signal')[0]
        self.assertEqual((payload['cross_signal'], payload['final_signal'], payload['correction_signal'],
                          payload['signal'], payload['source'], payload['long_trend']),
                         ('SHORT', None, None, None, None, 'BULLISH'))
        self.assertEqual(SIM.orders(), [])

    def test_signal_event_crossing_turned_into_close_long(self):
        self.round('up')
        self.seed('long')
        stack, sink = self.round('down')                   # bullish long trend + long position -> CLOSE_LONG
        self.assertEqual(sink.kinds(), ['signal', 'close'])
        payload = sink.of('signal')[0]
        self.assertEqual((payload['cross_signal'], payload['final_signal'], payload['signal'], payload['source']),
                         ('SHORT', 'CLOSE_LONG', 'CLOSE_LONG', 'cross'))
        self.assertEqual(payload['correction_signal'], 'SHORT')   # computed as well, the crossing has priority
        close = sink.of('close')[0]
        self.assertEqual((close['side'], close['reason'], close['signal']), ('long', 'signal', 'CLOSE_LONG'))

    def test_signal_event_correction(self):
        self.round('up')                                   # saves a positive value
        self.seed('short')                                 # a short position against a positive DMR12
        stack, sink = self.round('up')                     # no crossing; the correction asks for LONG
        self.assertEqual(sink.kinds(), ['signal', 'close', 'open'])
        payload = sink.of('signal')[0]
        self.assertEqual((payload['cross_signal'], payload['final_signal'], payload['correction_signal'],
                          payload['signal'], payload['source']), (None, None, 'LONG', 'LONG', 'correction'))
        self.assertGreater(payload['prev_dmr'], 0)

    def test_signal_event_on_empty_data(self):
        stack, sink = self.with_sink()
        self.assertIsNone(stack.eng.detect_signal(pd.DataFrame()))
        self.assertEqual(sink.events, [('signal', self.event(**NO_SIGNAL))])


class LongEngineEventTests(EventCases, S.P1TestCase):
    kind = 'long'

    def round(self, shape):
        SIM.shape[(M, S.TF_LONG)] = shape
        stack, sink = self.with_sink()
        stack.run()
        return stack, sink

    def dmr(self, stack, row):
        return float(stack.df['dmr_%d' % self.cfg['dmr_period']].iloc[row])

    def test_signal_event_without_signal(self):
        stack, sink = self.round('up')
        self.assertEqual(sink.kinds(), ['signal'])
        payload = sink.of('signal')[0]
        self.assertEqual(set(payload), SIGNAL_KEYS)
        self.assertEqual(payload, self.event(prev_dmr=self.dmr(stack, -2), dmr=self.dmr(stack, -1),
                                             long_trend=None, long_dmr=None, cross_signal=None,
                                             final_signal=None, correction_signal=None, signal=None, source=None))

    def test_signal_event_crossing(self):
        for shape, signal in (('cross_up', 'LONG'), ('cross_down', 'SHORT')):
            with self.subTest(shape=shape):
                self.fresh()
                stack, sink = self.round(shape)
                self.assertEqual(sink.kinds(), ['signal', 'open'])
                payload = sink.of('signal')[0]
                self.assertEqual(payload, self.event(prev_dmr=self.dmr(stack, -2), dmr=self.dmr(stack, -1),
                                                     long_trend=None, long_dmr=None, cross_signal=signal,
                                                     final_signal=signal, correction_signal=None, signal=signal,
                                                     source='cross'))
                self.assertEqual(payload['dmr'] > 0, signal == 'LONG')
                self.assertEqual(payload['prev_dmr'] < 0, signal == 'LONG')
                self.assertEqual(sink.of('open')[0]['side'], signal.lower())

    def test_signal_event_correction(self):
        self.seed('short')                                 # a short position against a positive DMR6
        stack, sink = self.round('up')                     # no crossing; the correction asks for LONG
        self.assertEqual(sink.kinds(), ['signal', 'close', 'open'])
        payload = sink.of('signal')[0]
        self.assertEqual((payload['cross_signal'], payload['final_signal'], payload['correction_signal'],
                          payload['signal'], payload['source']), (None, None, 'LONG', 'LONG', 'correction'))

    def test_signal_event_on_too_little_data(self):
        stack, sink = self.with_sink()
        df = stack.fetch()
        self.assertIsNone(stack.eng.detect_signal(df.iloc[:1]))
        self.assertEqual(sink.events, [('signal', self.event(**NO_SIGNAL))])


class GlobalConfigEventTests(S.P1TestCase):
    """The sink does not depend on config injection: the common fields come from the global config."""

    def test_events_with_the_global_config(self):
        for kind in ('short', 'long'):
            with self.subTest(kind=kind):
                SIM.reset()
                S.clean_global_state()
                config = KINDS[kind]['global_config']
                sink = S.Sink()
                S.build(kind, event_sink=sink).force('LONG')
                self.assertEqual(sink.kinds(), ['open'])
                payload = sink.of('open')[0]
                self.assertEqual((payload['symbol'], payload['program'], payload['timeframe']),
                                 (config['symbol'], KINDS[kind]['program'], config['timeframe']))
                self.assertEqual(payload['quantity'], config['position_size'] / S.PRICE)


if __name__ == '__main__':
    H.main(__file__)

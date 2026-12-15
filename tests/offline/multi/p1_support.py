# -*- coding: utf-8 -*-
"""Fixtures for the P1 multi-coin tests.

* A simulated Binance behind a REAL ccxt.binance client (dummy key, every HTTP call answered locally,
  no network fallback) - the approach of tests/offline/drive_bit_offline.py, but symbol-aware, so a
  test can tell an order for the injected coin (CYS/USDT) from one for the global coin (MAVIA/USDT).
  Klines are generated relative to the wall clock so that the real get_historical_data() accepts them.
* Per-symbol configs built the way make_symbol_config builds them (deep copy of the global dict).
* Builders that construct the REAL strategy classes exactly as bit_*_main.py does, either with no new
  argument (global config) or with an injected config and the shared exchange client.

Runs only inside the staged copy (p1_harness.assert_sandbox).
"""
import contextlib
import copy
import json
import logging
import os
import time
import unittest
import urllib.parse
from datetime import datetime, timedelta
from unittest import mock

import p1_harness as H

H.assert_sandbox()

import ccxt  # noqa: E402

from bit.config import bit_config  # noqa: E402  (synthetic fixture written by prepare.py)
from bit.config import feature_switches as FS  # noqa: E402
from bit.config.bit_long_term_config import LONG_TERM_CONFIG  # noqa: E402
from bit.config.bit_short_term_config import SHORT_TERM_CONFIG  # noqa: E402
from bit.strategy.bit_long_term import data_fetcher as lt_fetcher_mod  # noqa: E402
from bit.strategy.bit_long_term import order_executor as lt_executor_mod  # noqa: E402
from bit.strategy.bit_long_term import position_manager as lt_position_mod  # noqa: E402
from bit.strategy.bit_long_term import risk_manager as lt_risk_mod  # noqa: E402
from bit.strategy.bit_long_term import strategy_engine as lt_engine_mod  # noqa: E402
from bit.strategy.bit_short_term import data_fetcher as st_fetcher_mod  # noqa: E402
from bit.strategy.bit_short_term import order_executor as st_executor_mod  # noqa: E402
from bit.strategy.bit_short_term import position_manager as st_position_mod  # noqa: E402
from bit.strategy.bit_short_term import risk_manager as st_risk_mod  # noqa: E402
from bit.strategy.bit_short_term import strategy_engine as st_engine_mod  # noqa: E402

# The synthetic bit_config of prepare.py only lists the two global timeframes; the real file lists all
# fifteen. Complete it for the injected 30m/2h pair, otherwise get_historical_data() waits and retries.
bit_config.TIMEFRAME_MINUTES.update({'30m': 30, '2h': 120})

ISOLATED = os.path.join(H.E, 'isolated')
GLOBAL_POSITIONS_DIR = os.path.join(ISOLATED, 'bit', 'data', 'bit_positions')
GLOBAL_CSV_DIR = {'short': os.path.join(ISOLATED, 'bit', 'data', 'bit_short_term'),
                  'long': os.path.join(ISOLATED, 'bit', 'data', 'bit_long_term')}
RUNTIME_STATE_DIR = os.path.join(ISOLATED, 'data', 'runtime_state')

SYMBOL, MARKET_ID, SAFE_SYMBOL = 'CYS/USDT', 'CYSUSDT', 'CYS_USDT'           # the injected coin
GLOBAL_SYMBOL, GLOBAL_MARKET_ID, GLOBAL_SAFE = 'MAVIA/USDT', 'MAVIAUSDT', 'MAVIA_USDT'  # the global coin
AMOUNT, TF_SHORT, TF_LONG = 37, '30m', '2h'
PRICE = 100.0
BASES = ('MAVIA', 'CYS', 'ABC')
TF_MS = {'1m': 60000, '5m': 300000, '15m': 900000, '30m': 1800000, '1h': 3600000, '2h': 7200000,
         '4h': 14400000}

KINDS = {
    'short': {
        'program': 'short_term', 'prefix': 'bit_short_term', 'claim': 'short_term_claim',
        'csv': 'short_term_data.csv', 'ledger': 'bit_short_term', 'global_config': SHORT_TERM_CONFIG,
        'Fetcher': st_fetcher_mod.ShortTermDataFetcher, 'Position': st_position_mod.ShortTermPositionManager,
        'Executor': st_executor_mod.ShortTermOrderExecutor, 'Risk': st_risk_mod.ShortTermRiskManager,
        'Engine': st_engine_mod.ShortTermDMRStrategy,
        'fetcher_mod': st_fetcher_mod, 'executor_mod': st_executor_mod, 'engine_mod': st_engine_mod,
        'names': {'fetcher': 'ShortTermDataFetcher', 'risk': 'ShortTermRiskManager', 'engine': 'ShortTermStrategy'},
        'get_config': 'get_short_term_config', 'log_pattern': '短周期策略DMR12计算完成，当前DMR12值: ',
    },
    'long': {
        'program': 'long_term', 'prefix': 'bit_long_term', 'claim': 'long_term_claim',
        'csv': 'long_term_data.csv', 'ledger': 'bit_long_term', 'global_config': LONG_TERM_CONFIG,
        'Fetcher': lt_fetcher_mod.LongTermDataFetcher, 'Position': lt_position_mod.LongTermPositionManager,
        'Executor': lt_executor_mod.LongTermOrderExecutor, 'Risk': lt_risk_mod.LongTermRiskManager,
        'Engine': lt_engine_mod.LongTermDMRStrategy,
        'fetcher_mod': lt_fetcher_mod, 'executor_mod': lt_executor_mod, 'engine_mod': lt_engine_mod,
        'names': {'fetcher': 'LongTermDataFetcher', 'risk': 'LongTermRiskManager', 'engine': 'LongTermStrategy'},
        'get_config': 'get_long_term_config', 'log_pattern': '长周期策略DMR6计算完成，当前DMR6值: ',
    },
}


# ------------------------------------------------------------------ simulated exchange
def _market(base):
    return {
        'id': base + 'USDT', 'symbol': base + '/USDT:USDT', 'base': base, 'quote': 'USDT', 'settle': 'USDT',
        'baseId': base, 'quoteId': 'USDT', 'settleId': 'USDT', 'type': 'swap', 'spot': False, 'swap': True,
        'future': False, 'option': False, 'contract': True, 'linear': True, 'inverse': False, 'active': True,
        'contractSize': 1, 'precision': {'amount': 0.001, 'price': 0.001},
        'limits': {'amount': {'min': 0.001, 'max': 1000000}, 'price': {'min': 0.001, 'max': 1000000},
                   'cost': {'min': 5, 'max': None}},
        'info': {'orderTypes': ['MARKET', 'LIMIT', 'STOP_MARKET'],
                 'filters': [{'filterType': 'LOT_SIZE', 'stepSize': '0.001', 'minQty': '0.001', 'maxQty': '1000000'},
                             {'filterType': 'PRICE_FILTER', 'tickSize': '0.001', 'minPrice': '0.001',
                              'maxPrice': '1000000'}]}}


REAL_BINANCE = ccxt.binance
EX = REAL_BINANCE({'apiKey': 'DUMMYKEYDUMMYKEY', 'secret': 'DUMMYSECRETDUMMYSECRET', 'enableRateLimit': False,
                   'options': {'defaultType': 'future', 'recvWindow': 10000, 'fetchCurrencies': False}})


class Sim:
    """Local stand-in for the exchange. Records every write request; never talks to the network."""

    def __init__(self):
        self.next_order = 7000000001
        self.next_algo = 4000000001
        self.reset()

    def reset(self):
        self.equity = 10000.0
        self.pos = {}        # market id -> {'LONG': qty, 'SHORT': qty}
        self.entry = {}      # market id -> {'LONG': price, 'SHORT': price}
        self.price = {}      # market id -> last price (default PRICE)
        self.shape = {}      # (market id, interval) -> 'up' | 'down' | 'cross_up' | 'cross_down'
        self.klines_down = set()   # (market id, interval) for which the klines request fails
        self.algo = {}
        self.requests = []   # every non-GET request, in order
        self.gets = []       # (path, symbol, interval) of every GET
        self.fail = {}       # 'open' | 'close' -> number of order requests still to reject
        self.unhandled = []  # requests the simulator has no answer for (must stay empty)

    # -- helpers for tests
    def positions(self, market_id):
        return self.pos.setdefault(market_id, {'LONG': 0.0, 'SHORT': 0.0})

    def set_position(self, market_id, side, qty, entry=PRICE):
        self.positions(market_id)[side] = float(qty)
        self.entry.setdefault(market_id, {'LONG': 0.0, 'SHORT': 0.0})[side] = float(entry)

    def last_price(self, market_id):
        return self.price.get(market_id, PRICE)

    def orders(self, filled_only=False):
        """Normalised order requests in arrival order: (kind, market id, side, positionSide, quantity).

        Includes rejected requests unless ``filled_only``. Ids and timestamps are left out on purpose so
        that two runs of the same scenario can be compared.
        """
        return [(r['kind'], r['symbol'], r['side'], r['positionSide'], r['quantity'])
                for r in self.requests
                if r['kind'] in ('open', 'close') and (not filled_only or r.get('result') == 'FILLED')]

    def writes(self):
        """(kind, market id, result) of every non-GET request, including stop orders and cancels."""
        return [(r['kind'], r['symbol'], r.get('result')) for r in self.requests]

    def klines(self, market_id, interval, limit):
        tf = TF_MS[interval]
        shape = self.shape.get((market_id, interval), 'up')
        step = {'up': 1.001, 'down': 0.999, 'cross_up': 0.999, 'cross_down': 1.001}[shape]
        closes = [100.0]
        for _ in range(limit - 1):
            closes.append(closes[-1] * step)
        if shape == 'cross_up':
            closes[-1] = closes[-2] * 1.02
        elif shape == 'cross_down':
            closes[-1] = closes[-2] * 0.98
        last_open = (int(time.time() * 1000) // tf) * tf
        rows = []
        for i, close in enumerate(closes):
            opened = last_open - (limit - 1 - i) * tf
            rows.append([opened, repr(close), repr(close * 1.0005), repr(close * 0.9995), repr(close), '1000',
                         opened + tf - 1, '0', 1, '0', '0', '0'])
        return rows

    def err(self, code, msg, url, method, headers, body):
        resp = {'code': code, 'msg': msg}
        txt = json.dumps(resp)
        EX.handle_errors(400, 'Bad Request', url, method, {}, txt, resp, headers, body)
        raise ccxt.ExchangeError(EX.id + ' ' + txt)

    def handle(self, method, path, q, url, headers, body):
        sym = q.get('symbol')
        now_ms = int(time.time() * 1000)
        if method == 'GET':
            self.gets.append((path, sym, q.get('interval')))
            if path.endswith('/fapi/v1/time'):
                return {'serverTime': now_ms}
            if path.endswith('/klines'):
                if (sym, q.get('interval')) in self.klines_down:
                    raise ccxt.NetworkError('SIM: klines unavailable for %s %s' % (sym, q.get('interval')))
                return self.klines(sym, q.get('interval'), int(q.get('limit', 500)))
            if path.endswith('/ticker/24hr'):
                return {'symbol': sym, 'lastPrice': repr(self.last_price(sym)),
                        'closeTime': now_ms, 'openTime': now_ms - 86400000}
            if path.endswith('/leverageBracket'):
                return [{'symbol': base + 'USDT',
                         'brackets': [{'bracket': 1, 'initialLeverage': 20, 'notionalCap': 50000, 'notionalFloor': 0,
                                       'maintMarginRatio': 0.02, 'cum': 0.0}]} for base in BASES]
            if path.endswith('/positionRisk'):
                out = []
                for market_id, sides in sorted(self.pos.items()):
                    for ps in ('LONG', 'SHORT'):
                        if sides[ps] > 1e-12:
                            amt = sides[ps] if ps == 'LONG' else -sides[ps]
                            price = self.last_price(market_id)
                            entry = self.entry.get(market_id, {}).get(ps, price)
                            out.append({'symbol': market_id, 'positionSide': ps, 'positionAmt': repr(amt),
                                        'entryPrice': repr(entry), 'breakEvenPrice': '0', 'markPrice': repr(price),
                                        'unRealizedProfit': '0', 'liquidationPrice': '0', 'isolatedMargin': '0',
                                        'notional': repr(amt * price), 'marginAsset': 'USDT', 'isolatedWallet': '0',
                                        'initialMargin': '0', 'maintMargin': '0', 'positionInitialMargin': '0',
                                        'openOrderInitialMargin': '0', 'adl': 0, 'bidNotional': '0',
                                        'askNotional': '0', 'updateTime': now_ms})
                return out
            if path.startswith('/sapi/'):
                return []
            if '/fapi/' in path and path.endswith('/account'):
                eq = repr(self.equity)
                return {'totalWalletBalance': eq, 'totalMarginBalance': eq, 'availableBalance': eq,
                        'totalUnrealizedProfit': '0',
                        'assets': [{'asset': 'USDT', 'walletBalance': eq, 'availableBalance': eq, 'marginBalance': eq,
                                    'unrealizedProfit': '0', 'maxWithdrawAmount': eq}],
                        'positions': []}
            if '/fapi/' in path and path.endswith('/balance'):
                eq = repr(self.equity)
                return [{'asset': 'USDT', 'balance': eq, 'crossWalletBalance': eq, 'availableBalance': eq,
                         'maxWithdrawAmount': eq}]
            self.unhandled.append('GET ' + path)
            raise ccxt.ExchangeError('SIM UNHANDLED GET ' + path)

        rec = {'kind': 'other', 'method': method, 'path': path, 'symbol': sym, 'side': q.get('side'),
               'positionSide': q.get('positionSide'), 'quantity': None, 'type': q.get('type'),
               'clientOrderId': q.get('newClientOrderId')}
        self.requests.append(rec)
        if path.endswith('/fapi/v1/order') and method == 'POST':
            ps, side, qty = q.get('positionSide'), q.get('side'), float(q['quantity'])
            opening = (ps == 'LONG' and side == 'BUY') or (ps == 'SHORT' and side == 'SELL')
            rec['kind'] = 'open' if opening else 'close'
            rec['quantity'] = qty
            if self.fail.get(rec['kind'], 0) > 0:
                self.fail[rec['kind']] -= 1
                rec['result'] = 'INJECTED -2019'
                self.err(-2019, 'Margin is insufficient.', url, method, headers, body)
            pos = self.positions(sym)
            if not opening and qty > pos[ps] + 1e-9:
                rec['result'] = 'REJECTED -2022'
                self.err(-2022, 'ReduceOnly Order is rejected.', url, method, headers, body)
            price = self.last_price(sym)
            if opening:
                self.entry.setdefault(sym, {'LONG': 0.0, 'SHORT': 0.0})[ps] = price
                pos[ps] += qty
            else:
                pos[ps] = max(0.0, pos[ps] - qty)
            oid = self.next_order
            self.next_order += 1
            rec['result'] = 'FILLED'
            rec['order_id'] = str(oid)
            return {'orderId': oid, 'symbol': sym, 'status': 'FILLED', 'clientOrderId': q.get('newClientOrderId'),
                    'price': '0', 'avgPrice': repr(price), 'origQty': q['quantity'], 'executedQty': q['quantity'],
                    'cumQty': q['quantity'], 'cumQuote': repr(qty * price), 'timeInForce': 'GTC', 'type': 'MARKET',
                    'reduceOnly': False, 'closePosition': False, 'side': side, 'positionSide': ps, 'stopPrice': '0',
                    'workingType': 'CONTRACT_PRICE', 'priceProtect': False, 'origType': 'MARKET',
                    'priceMatch': 'NONE', 'selfTradePreventionMode': 'EXPIRE_MAKER', 'goodTillDate': 0,
                    'updateTime': now_ms}
        if path.endswith('/fapi/v1/algoOrder') and method == 'POST':
            rec['kind'] = 'algo_create'
            aid = self.next_algo
            self.next_algo += 1
            self.algo[str(aid)] = {'status': 'NEW', 'symbol': sym, 'side': q.get('side'),
                                   'positionSide': q.get('positionSide')}
            rec['result'] = 'NEW'
            return {'algoId': aid, 'clientAlgoId': q.get('clientAlgoId'), 'algoType': 'CONDITIONAL',
                    'orderType': q.get('type'), 'symbol': sym, 'side': q.get('side'),
                    'positionSide': q.get('positionSide'), 'timeInForce': 'GTC', 'quantity': q.get('quantity'),
                    'algoStatus': 'NEW', 'triggerPrice': q.get('triggerPrice'), 'price': '0',
                    'icebergQuantity': None, 'selfTradePreventionMode': 'EXPIRE_MAKER',
                    'workingType': 'CONTRACT_PRICE', 'priceMatch': 'NONE', 'closePosition': False,
                    'priceProtect': False, 'reduceOnly': False, 'activatePrice': '', 'callbackRate': '',
                    'createTime': now_ms, 'updateTime': now_ms, 'triggerTime': 0, 'goodTillDate': 0}
        if path.endswith('/fapi/v1/algoOrder') and method == 'DELETE':
            rec['kind'] = 'algo_cancel'
            aid = q.get('algoId')
            entry = self.algo.get(str(aid))
            if entry is None or entry['status'] != 'NEW':
                rec['result'] = '-20124'
                self.err(-20124, 'Invalid algo id or it has been completed.', url, method, headers, body)
            entry['status'] = 'CANCELED'
            rec['result'] = 'CANCELED'
            return {'algoId': int(aid), 'clientAlgoId': 'x', 'code': '200', 'msg': 'success'}
        if path.endswith('/fapi/v1/order') and method == 'DELETE':
            rec['kind'] = 'order_cancel'
            rec['result'] = '-2011'
            self.err(-2011, 'Unknown order sent.', url, method, headers, body)
        rec['result'] = 'UNHANDLED'
        self.unhandled.append(method + ' ' + path)
        raise ccxt.ExchangeError('SIM UNHANDLED ' + method + ' ' + path)


SIM = Sim()


def _fake_fetch(url, method='GET', headers=None, body=None):
    u = urllib.parse.urlsplit(url)
    q = dict(urllib.parse.parse_qsl(u.query))
    if body:
        q.update(dict(urllib.parse.parse_qsl(body)))
    return SIM.handle(method, u.path, q, url, headers, body)


EX.fetch = _fake_fetch
EX.set_markets([_market(base) for base in BASES])


@contextlib.contextmanager
def binance_factory():
    """Replace ccxt.binance by a factory that hands out the simulated client and records its arguments.

    Yields the list of (args, kwargs) the code under test called ``ccxt.binance`` with.
    """
    calls = []

    def factory(*args, **kwargs):
        calls.append((args, kwargs))
        return EX

    with mock.patch.object(ccxt, 'binance', factory):
        yield calls


# ------------------------------------------------------------------ model switch and state hygiene
def set_model(number):
    """1 = fully automatic, 2 = manual open + takeover, 3 = hybrid. Writes only the staged model_state.json."""
    if not H.inside_sandbox(FS.MODEL_STATE_FILE):
        raise AssertionError('model state file is outside the sandbox')
    FS.load_model_preset({1: FS.RunningModel.ORIGINAL, 2: FS.RunningModel.NEW, 3: FS.RunningModel.HYBRID}[number])


def clean_global_state():
    """Remove state files of the global (not injected) coin from the staged bit/data/bit_positions."""
    if not H.inside_sandbox(GLOBAL_POSITIONS_DIR):
        raise AssertionError('global positions dir is outside the sandbox')
    os.makedirs(GLOBAL_POSITIONS_DIR, exist_ok=True)
    for name in os.listdir(GLOBAL_POSITIONS_DIR):
        if name.startswith(('bit_short_term', 'bit_long_term', 'trailing_stop_')):
            os.remove(os.path.join(GLOBAL_POSITIONS_DIR, name))


def listing(directory):
    """name -> (size, mtime_ns) for the regular files directly inside ``directory`` ({} if absent)."""
    if not os.path.isdir(directory):
        return {}
    out = {}
    for name in sorted(os.listdir(directory)):
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            st = os.stat(path)
            out[name] = (st.st_size, st.st_mtime_ns)
    return out


# ------------------------------------------------------------------ per-symbol configs
def make_configs(root, symbol=SYMBOL, amount=AMOUNT, tf_short=TF_SHORT, tf_long=TF_LONG, data_root=True,
                 ledger=None):
    """(short_config, long_config) for one coin: deep copies of the global dicts with the coin's values."""
    made = []
    for name, base, tf in (('short', SHORT_TERM_CONFIG, tf_short), ('long', LONG_TERM_CONFIG, tf_long)):
        cfg = copy.deepcopy(base)
        cfg['symbol'] = symbol
        cfg['position_size'] = amount
        cfg['timeframe'] = tf
        cfg['signal_config'] = {'position_correction_enabled': True, 'correction_threshold': 0.0005,
                                'correction_min_interval': 0, 'sequence_id': 12,
                                'timeframe_combination': '%s/%s' % (tf_long, tf_short),
                                'is_matched_sequence': True}
        cfg['log_config']['log_file'] = os.path.join(root, 'logs', 'bit_multi_%s_term.log' % name)
        if data_root:
            cfg['data_root'] = root
        if ledger:
            cfg['risk_ledger_name'] = ledger
        made.append(cfg)
    os.makedirs(os.path.join(root, 'logs'), exist_ok=True)
    return made[0], made[1]


def configs_for(kind, root, **kwargs):
    """(config for this program, config of the long fetcher used by the short program or None)."""
    short_cfg, long_cfg = make_configs(root, **kwargs)
    return (short_cfg, long_cfg) if kind == 'short' else (long_cfg, None)


def market_id_of(symbol):
    return symbol.replace('/', '')


# ------------------------------------------------------------------ building the real classes
class Stack:
    """The objects of one strategy round."""

    def __init__(self, kind, fetcher, position_manager, executor, risk, engine, long_fetcher, binance_calls):
        self.kind = kind
        self.fetcher = fetcher
        self.pm = position_manager
        self.exe = executor
        self.risk = risk
        self.eng = engine
        self.long_fetcher = long_fetcher
        self.binance_calls = binance_calls
        self.df = None

    @property
    def market_id(self):
        return market_id_of(self.eng.config['symbol'])

    def fetch(self):
        self.df = self.fetcher.get_and_save_data()
        return self.df

    def force(self, signal, price=PRICE):
        """reconcile_state() + execute_signal(signal, price), like the offline driver's forced cycles."""
        self.eng.reconcile_state()
        return self.eng.execute_signal(signal, price)

    def run(self):
        """One real round: fetch, reconcile_state(), run_strategy(df) - the order used by bit_*_main."""
        df = self.fetch()
        if df is None:
            raise AssertionError('fixture: simulated klines were not accepted by get_and_save_data()')
        self.eng.reconcile_state()
        return self.eng.run_strategy(df)

    def state(self):
        eng = self.eng
        out = {'position': None, 'tsm': None, 'exchange': dict(SIM.positions(self.market_id))}
        if os.path.exists(eng.position_file):
            out['position'] = H.read_json(eng.position_file)
        manager = eng.trailing_stop_manager
        if manager is not None and os.path.exists(manager.position_file):
            data = H.read_json(manager.position_file)
            out['tsm'] = {k: data.get(k) for k in ('has_position', 'side', 'position_amount', 'entry_price',
                                                   'current_stop_loss', 'binance_stop_order_id')}
        if hasattr(eng, 'dmr_state_file'):
            out['dmr_state_exists'] = os.path.exists(eng.dmr_state_file)
        return out


def build(kind, cfg=None, lcfg=None, **engine_kwargs):
    """Construct one round's objects with the constructor calls of bit_short_term_main / bit_long_term_main.

    cfg is None  -> the pre-change calls (no new argument); ccxt.binance is replaced by the simulated client.
    cfg given    -> config / shared exchange / shared fetcher are passed as contract section 8 describes.
    engine_kwargs (open_permit, event_sink) go to the strategy engine only.
    """
    k = KINDS[kind]
    long_fetcher = None
    calls = None
    if cfg is None:
        with binance_factory() as calls:
            fetcher = k['Fetcher']()
            pm = k['Position'](fetcher.exchange)
            exe = k['Executor'](fetcher.exchange, pm)
            risk = k['Risk'](fetcher.exchange)
            if kind == 'short':
                long_fetcher = lt_fetcher_mod.LongTermDataFetcher()
        config_kwargs = {}
    else:
        fetcher = k['Fetcher'](config=cfg, exchange=EX)
        pm = k['Position'](fetcher.exchange, config=cfg)
        exe = k['Executor'](fetcher.exchange, pm, config=cfg, data_fetcher=fetcher)
        risk = k['Risk'](fetcher.exchange, config=cfg)
        if kind == 'short':
            long_fetcher = (lt_fetcher_mod.LongTermDataFetcher(config=lcfg, exchange=EX)
                            if lcfg is not None else None)
        config_kwargs = {'config': cfg}
    if kind == 'short':
        engine = k['Engine'](fetcher, exe, pm, risk, long_fetcher, **config_kwargs, **engine_kwargs)
    else:
        engine = k['Engine'](fetcher, exe, pm, risk, **config_kwargs, **engine_kwargs)
    return Stack(kind, fetcher, pm, exe, risk, engine, long_fetcher, calls)


def seed(kind, cfg, lcfg, side):
    """Open a position through the real engine (no permit, no sink) and return the opened quantity."""
    stack = build(kind, cfg, lcfg)
    stack.force('LONG' if side == 'long' else 'SHORT')
    qty = SIM.positions(stack.market_id)['LONG' if side == 'long' else 'SHORT']
    if not qty or not os.path.exists(stack.eng.position_file):
        raise AssertionError('fixture: seeding a %s position failed' % side)
    return qty


def arm_trailing_stop(engine, current_price):
    """Fixture (same idea as the offline driver's arm_trailing): make the local trailing stop trigger now.

    The entry time is moved three days back so that klines after the entry exist whatever the time zone,
    the cycle counter is set high so that the stop price is not recalculated, and the stop price is put
    on the losing side of the current price.
    """
    manager = engine.trailing_stop_manager
    data = H.read_json(manager.position_file)
    if not data.get('has_position'):
        raise AssertionError('fixture: no trailing-stop position to arm')
    data['entry_time'] = (datetime.now() - timedelta(days=3)).isoformat()
    data['current_stop_loss'] = current_price * (1.01 if data['side'] == 'long' else 0.99)
    data['kline_cycle_count'] = 9999
    with open(manager.position_file, 'w', encoding='utf-8') as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
    manager.position_data = data
    return data['current_stop_loss']


# ------------------------------------------------------------------ callbacks used as open_permit / event_sink
class Permit:
    """open_permit stand-in: records each call and what the exchange looked like at that moment."""

    def __init__(self, result=(True, ''), raises=None):
        self.result = result
        self.raises = raises
        self.calls = []

    def __call__(self, symbol, side, notional_usdt, info):
        self.calls.append({'symbol': symbol, 'side': side, 'notional_usdt': notional_usdt, 'info': dict(info),
                           'orders_before': SIM.orders(),
                           'exchange_before': dict(SIM.positions(market_id_of(symbol)))})
        if self.raises is not None:
            raise self.raises
        return self.result


class Sink:
    """event_sink stand-in: records (kind, payload copy) and whatever ``probe`` returns at that moment."""

    def __init__(self, raises=None):
        self.raises = raises
        self.events = []
        self.probes = []
        self.probe = None

    def __call__(self, kind, payload):
        self.events.append((kind, dict(payload)))
        self.probes.append(self.probe() if self.probe is not None else None)
        if self.raises is not None:
            raise self.raises

    def kinds(self):
        return [kind for kind, _ in self.events]

    def of(self, kind):
        return [payload for k, payload in self.events if k == kind]


class Records(logging.Handler):
    """Collects log records of one logger for the duration of a ``with`` block."""

    def __init__(self, logger):
        super().__init__(level=logging.DEBUG)
        self.logger = logger
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def __enter__(self):
        self.logger.addHandler(self)
        return self

    def __exit__(self, *exc):
        self.logger.removeHandler(self)
        return False

    def messages(self, level=logging.ERROR):
        return [r.getMessage() for r in self.records if r.levelno >= level]


COMMON_EVENT_KEYS = {'symbol', 'program', 'timeframe'}


# ------------------------------------------------------------------ base test case
class P1TestCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        print('\n##### %s' % self.id(), flush=True)
        SIM.reset()
        clean_global_state()
        set_model(1)
        self.root = H.fresh_dir(self._testMethodName[:48])
        self._global_before = (copy.deepcopy(SHORT_TERM_CONFIG), copy.deepcopy(LONG_TERM_CONFIG))
        self.addCleanup(self._check_invariants)
        self.addCleanup(set_model, 1)
        self.addCleanup(os.chdir, os.getcwd())

    def _check_invariants(self):
        # Never print a config dict: compare and report with a fixed message only.
        self.assertTrue(SHORT_TERM_CONFIG == self._global_before[0],
                        'the global SHORT_TERM_CONFIG dict was modified during this test')
        self.assertTrue(LONG_TERM_CONFIG == self._global_before[1],
                        'the global LONG_TERM_CONFIG dict was modified during this test')
        self.assertEqual(SIM.unhandled, [], 'the simulated exchange received a request it cannot answer')

    def configs(self, kind, **kwargs):
        return configs_for(kind, self.root, **kwargs)

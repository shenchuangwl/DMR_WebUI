# -*- coding: utf-8 -*-
"""Multi-symbol, transport-level exchange simulator for the P2 multi-coin engine tests.

What is faked is the HTTP transport of a REAL ``ccxt.binance`` object: the instance attribute ``fetch``
(the technique of tests/offline/drive_bit_offline.py and p1_support.py). Everything above it - unified
method routing, request building, signing, error mapping, response parsing - is real ccxt, and the
engine's pool wrapper and dry-run layer sit on top unchanged. There is no fallback to the network.

    sim = MultiSim(['AAA', 'BBB', 'CCC'])
    pool = ExchangePool('dry', size, ledger, balance_provider, now_ms, sim.client_factory)

* Markets are injected with ``set_markets`` (no exchangeInfo request is ever needed).
* Klines are generated relative to the wall clock (the last candle is the one that is open now), so the
  strategy's freshness check passes without sleeping. The close series of each (market id, interval) is
  scriptable: ``set_path(market_id, interval, 'up' | 'down' | 'flat' | 'cross_up' | 'cross_down')`` or a
  callable ``limit -> [close, ...]``.
* Answers per symbol: server time, klines, ticker, positionRisk, account / balance, POST order,
  POST / DELETE algoOrder, DELETE order, allOrders, userTrades, leverage brackets, position mode.
* 第二阶段（约定 E1-11），都是 GET：openAlgoOrders（``algo`` 里状态为 NEW 的项）、openOrders（``open_orders``）、
  multiAssetsMargin（``multi_assets``）、order（按 origClientOrderId / orderId 在已下的市价单里找；找不到回
  HTTP 400 + -2013）、income（``income`` 按 incomeType / startTime / limit 过滤）。positionRisk 每行带
  leverage / marginType / liquidationPrice（按合约代码取 ``leverage``、``margin_type``、``liquidation``；缺省
  "20" / "cross" / "0"）。``kline_lag_ms[合约代码]`` 让这个币最新一根 K 线比墙上时间滞后（缺省不滞后，
  K 线与改动前逐字节相同）。
* ``counts`` holds every request by ``'<METHOD> <path>'``; ``requests`` every request in arrival order;
  ``writes`` EVERY non-GET request received, recorded before it is answered (the oracle for "dry-run
  sends no write": ``assert sim.writes == []``). ``signed`` counts requests that carried a signature.
* Fault injection: ``inject_http(path_suffix, status=429, ...)`` answers a chosen path with an HTTP error
  through the client's real error mapping (429 / 418 -> ccxt.DDoSProtection, as live);
  ``fail_klines(market_id, interval)`` makes one symbol's klines request fail with ccxt.NetworkError.

Thread-safe: one lock around all state (symbols are processed on worker threads).
This module imports nothing from ``bit``; it can be imported before the staged engine.
"""
import collections
import json
import threading
import time
import urllib.parse

import ccxt

DEFAULT_PRICE = 100.0
TF_MS = {'1m': 60000, '3m': 180000, '5m': 300000, '15m': 900000, '30m': 1800000, '1h': 3600000,
         '2h': 7200000, '4h': 14400000, '6h': 21600000, '8h': 28800000, '12h': 43200000, '1d': 86400000}
SHAPES = ('up', 'down', 'flat', 'cross_up', 'cross_down')
_STEP = {'up': 1.001, 'down': 0.999, 'flat': 1.0, 'cross_up': 0.999, 'cross_down': 1.001}
_STRIP = ('signature', 'timestamp', 'recvWindow')
_HTTP_REASON = {400: 'Bad Request', 418: "I'm a teapot", 429: 'Too Many Requests', 500: 'Internal Server Error',
                503: 'Service Unavailable'}


def market(base, active=True):
    """One synthetic USDT linear perpetual in ccxt's market structure (template of drive_bit_offline.py)."""
    return {
        'id': base + 'USDT', 'symbol': base + '/USDT:USDT', 'base': base, 'quote': 'USDT', 'settle': 'USDT',
        'baseId': base, 'quoteId': 'USDT', 'settleId': 'USDT', 'type': 'swap', 'spot': False, 'swap': True,
        'future': False, 'option': False, 'contract': True, 'linear': True, 'inverse': False,
        'active': bool(active), 'contractSize': 1, 'precision': {'amount': 0.001, 'price': 0.001},
        'limits': {'amount': {'min': 0.001, 'max': 1000000}, 'price': {'min': 0.001, 'max': 1000000},
                   'cost': {'min': 5, 'max': None}},
        'info': {'orderTypes': ['MARKET', 'LIMIT', 'STOP_MARKET'],
                 'filters': [{'filterType': 'LOT_SIZE', 'stepSize': '0.001', 'minQty': '0.001', 'maxQty': '1000000'},
                             {'filterType': 'PRICE_FILTER', 'tickSize': '0.001', 'minPrice': '0.001',
                              'maxPrice': '1000000'}]}}


class MultiSim:
    """Local stand-in for Binance USDT-M futures, hedge mode, N symbols. Never talks to the network."""

    def __init__(self, bases, equity=10000.0, inactive=()):
        self.bases = tuple(bases)
        self.inactive = tuple(inactive)          # bases listed as markets but not trading
        self.lock = threading.RLock()
        self.next_order = 7000000001
        self.next_algo = 4000000001
        self.next_trade = 5000000001
        self.clients = []                        # every client handed out by make_client / client_factory
        self.factory_calls = []                  # the with_keys argument of every client_factory call
        self.reset(equity)

    def reset(self, equity=10000.0):
        with self.lock:
            self.equity = float(equity)
            self.pos = {}            # market id -> {'LONG': qty, 'SHORT': qty}
            self.entry = {}          # market id -> {'LONG': price, 'SHORT': price}
            self.price = {}          # market id -> last price (default DEFAULT_PRICE)
            self.path = {}           # (market id, interval) -> shape name or callable(limit) -> closes
            self.algo = {}           # str(algoId) -> dict
            self.orders = {}         # market id -> [raw order, ...]
            self.trades = {}         # market id -> [raw user trade, ...]
            self.counts = collections.Counter()      # '<METHOD> <path>' -> n
            self.requests = []       # every request: {'method','path','symbol','interval','signed'}
            self.writes = []         # every non-GET request received (recorded before it is answered)
            self.signed = 0          # requests that carried a signature
            self.unhandled = []      # requests the simulator has no answer for
            self.faults = []         # injected HTTP errors
            self.klines_down = {}    # (market id, interval or None) -> remaining count or None (until cleared)
            # ---- 第二阶段（约定 E1-11）----
            self.open_orders = []    # GET /fapi/v1/openOrders 回答的原始行
            self.multi_assets = False    # GET /fapi/v1/multiAssetsMargin
            self.income = []         # GET /fapi/v1/income 的原始行（按 incomeType / startTime / limit 过滤）
            self.leverage = {}       # 合约代码 -> positionRisk 行里的 leverage（缺省 "20"）
            self.margin_type = {}    # 合约代码 -> positionRisk 行里的 marginType（缺省 "cross"）
            self.liquidation = {}    # 合约代码 -> positionRisk 行里的 liquidationPrice（缺省 "0"）
            self.kline_lag_ms = {}   # 合约代码 -> 最新一根 K 线比墙上时间滞后的毫秒数（缺省 0）

    # ------------------------------------------------------------------ clients
    def markets(self):
        return [market(base, active=base not in self.inactive) for base in self.bases]

    def make_client(self, with_keys=False):
        """A real ccxt.binance whose transport is this simulator. Without keys every private call raises
        ccxt.AuthenticationError inside ccxt, before the transport is reached."""
        options = {'enableRateLimit': False,
                   'options': {'defaultType': 'future', 'recvWindow': 10000, 'fetchCurrencies': False}}
        if with_keys:
            options.update({'apiKey': 'DUMMYKEYDUMMYKEY', 'secret': 'DUMMYSECRETDUMMYSECRET'})
        client = ccxt.binance(options)

        def fake_fetch(url, method='GET', headers=None, body=None):
            return self._fetch(client, url, method, headers, body)

        client.fetch = fake_fetch
        client.set_markets(self.markets())
        with self.lock:
            self.clients.append(client)
        return client

    def client_factory(self, with_keys):
        """ExchangePool's client_factory(with_keys: bool)."""
        with self.lock:
            self.factory_calls.append(with_keys)
        return self.make_client(bool(with_keys))

    # ------------------------------------------------------------------ scripting
    def set_path(self, market_id, interval, shape):
        """Close series of one (market id, interval): a name from SHAPES or a callable(limit) -> closes."""
        if not callable(shape) and shape not in SHAPES:
            raise ValueError('unknown shape %r' % (shape,))
        with self.lock:
            self.path[(market_id, interval)] = shape

    def set_price(self, market_id, price):
        with self.lock:
            self.price[market_id] = float(price)

    def set_position(self, market_id, position_side, qty, entry=DEFAULT_PRICE):
        """An exchange-side (external / manual) position."""
        with self.lock:
            self._sides(market_id)[position_side] = float(qty)
            self.entry.setdefault(market_id, {'LONG': 0.0, 'SHORT': 0.0})[position_side] = float(entry)

    def inject_http(self, path_suffix, status=429, times=1, method=None, symbol=None, retry_after=None,
                    code=None, msg=None):
        """Answer the next ``times`` matching requests with an HTTP error (``times=None``: until cleared).

        429 / 418 raise ccxt.DDoSProtection through the client's own handle_errors, exactly as live.
        ``code`` / ``msg`` give a Binance error body, e.g. (-1003, 'Too many requests') with status 400.
        """
        fault = {'path': path_suffix, 'status': int(status), 'times': times, 'method': method, 'symbol': symbol,
                 'retry_after': retry_after, 'code': code, 'msg': msg, 'hits': 0}
        with self.lock:
            self.faults.append(fault)
        return fault

    def fail_klines(self, market_id, interval=None, times=None):
        """Klines of one symbol (one interval, or all when None) fail with ccxt.NetworkError."""
        with self.lock:
            self.klines_down[(market_id, interval)] = times

    def clear_faults(self):
        with self.lock:
            self.faults = []
            self.klines_down = {}

    # ------------------------------------------------------------------ read-outs for tests
    def count(self, method, path_suffix):
        with self.lock:
            return sum(n for key, n in self.counts.items()
                       if key.startswith(method + ' ') and key.endswith(path_suffix))

    def symbol_count(self, method, path_suffix, market_id):
        with self.lock:
            return sum(1 for r in self.requests
                       if r['method'] == method and r['path'].endswith(path_suffix) and r['symbol'] == market_id)

    def summary(self):
        with self.lock:
            return {'counts': dict(sorted(self.counts.items())), 'requests': len(self.requests),
                    'writes': len(self.writes), 'signed': self.signed, 'unhandled': list(self.unhandled),
                    'faults': [{k: v for k, v in f.items()} for f in self.faults],
                    'clients': len(self.clients), 'factory_calls': list(self.factory_calls)}

    # ------------------------------------------------------------------ internals
    def _sides(self, market_id):
        return self.pos.setdefault(market_id, {'LONG': 0.0, 'SHORT': 0.0})

    def last_price(self, market_id):
        with self.lock:
            return self.price.get(market_id, DEFAULT_PRICE)

    def last_close(self, market_id, interval):
        """The close of the newest candle of the scripted path (what the strategy sees as current price)."""
        with self.lock:
            return self.closes(market_id, interval, 2)[-1]

    def closes(self, market_id, interval, limit):
        shape = self.path.get((market_id, interval), 'up')
        if callable(shape):
            series = [float(x) for x in shape(limit)]
            if len(series) != limit:
                raise ValueError('scripted path returned %d closes, %d wanted' % (len(series), limit))
            return series
        # anchored at the END (independent of limit): the last regular close is 100.0; a cross shape
        # appends one candle 2 % above / below it, which flips the sign of the DMR mean
        cross = shape in ('cross_up', 'cross_down')
        n = limit - 1 if cross and limit > 1 else limit
        step = _STEP[shape]
        series = [100.0 * step ** (i - (n - 1)) for i in range(n)]
        if len(series) < limit:
            series.append(series[-1] * (1.02 if shape == 'cross_up' else 0.98))
        return series

    def klines(self, market_id, interval, limit):
        """Raw Binance kline rows; the last row is the candle that is open at the wall clock now."""
        tf = TF_MS[interval]
        series = self.closes(market_id, interval, limit)
        last_open = (int(time.time() * 1000) // tf) * tf
        last_open -= int(self.kline_lag_ms.get(market_id, 0))     # 第二阶段：造「K 线滞后」（缺省不滞后）
        rows = []
        for i, close in enumerate(series):
            opened = last_open - (limit - 1 - i) * tf
            rows.append([opened, repr(close), repr(close * 1.0005), repr(close * 0.9995), repr(close), '1000',
                         opened + tf - 1, '0', 1, '0', '0', '0'])
        return rows

    @staticmethod
    def _algo_row(aid, entry):
        """GET /fapi/v1/openAlgoOrders 的一行（字段同演练账簿的 open_algo_orders，约定 E1-8）。"""
        return {'algoId': str(aid), 'clientAlgoId': entry.get('clientAlgoId'), 'algoType': 'CONDITIONAL',
                'orderType': str(entry.get('type') or 'STOP_MARKET').upper(), 'symbol': entry.get('symbol'),
                'side': entry.get('side'), 'positionSide': entry.get('positionSide'),
                'quantity': entry.get('quantity'), 'triggerPrice': entry.get('triggerPrice'),
                'reduceOnly': bool(entry.get('reduceOnly', False)),
                'closePosition': bool(entry.get('closePosition', False)), 'algoStatus': 'NEW',
                'createTime': entry.get('createTime')}

    def _raise_http(self, client, status, url, method, headers, body, payload=None, retry_after=None):
        """Raise what ccxt raises for this HTTP status / Binance body (the except HTTPError branch of fetch)."""
        text = json.dumps(payload) if payload is not None else ''
        response_headers = {'Retry-After': str(retry_after)} if retry_after is not None else {}
        client.last_response_headers = response_headers
        client.last_http_response = text
        reason = _HTTP_REASON.get(status, 'Error')
        skip = client.handle_errors(status, reason, url, method, response_headers, text, payload, headers, body)
        if not skip:
            client.handle_http_status_code(status, reason, url, method, text)
        raise ccxt.ExchangeError(' '.join([client.id, method, url, str(status), text]))

    def _err(self, client, code, msg, url, method, headers, body):
        self._raise_http(client, 400, url, method, headers, body, payload={'code': code, 'msg': msg})

    def _fault_for(self, method, path, symbol):
        for fault in self.faults:
            if fault['times'] is not None and fault['times'] <= 0:
                continue
            if not path.endswith(fault['path']):
                continue
            if fault['method'] and fault['method'] != method:
                continue
            if fault['symbol'] and fault['symbol'] != symbol:
                continue
            if fault['times'] is not None:
                fault['times'] -= 1
            fault['hits'] += 1
            return fault
        return None

    def _fetch(self, client, url, method='GET', headers=None, body=None):
        u = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        if body:
            q.update(dict(urllib.parse.parse_qsl(body)))
        return self.handle(client, method, u.path, q, url, headers, body)

    def handle(self, client, method, path, q, url, headers, body):
        sym = q.get('symbol')
        now_ms = int(time.time() * 1000)
        with self.lock:
            signed = 'signature' in q
            self.counts['%s %s' % (method, path)] += 1
            rec = {'method': method, 'path': path, 'symbol': sym, 'interval': q.get('interval'), 'signed': signed}
            self.requests.append(rec)
            if signed:
                self.signed += 1
            write = None
            if method != 'GET':
                # recorded BEFORE anything else: a write that reaches the transport is always visible
                write = {'kind': 'other', 'method': method, 'path': path, 'symbol': sym, 'side': q.get('side'),
                         'positionSide': q.get('positionSide'), 'type': q.get('type'),
                         'params': {k: v for k, v in q.items() if k not in _STRIP}, 'result': None}
                self.writes.append(write)
            fault = self._fault_for(method, path, sym)
            if fault is not None:
                rec['result'] = 'HTTP %d' % fault['status']
                if write is not None:
                    write['result'] = 'INJECTED HTTP %d' % fault['status']
                payload = None
                if fault['code'] is not None:
                    payload = {'code': fault['code'], 'msg': fault['msg'] or ''}
                self._raise_http(client, fault['status'], url, method, headers, body, payload=payload,
                                 retry_after=fault['retry_after'])
            if method == 'GET':
                return self._get(client, path, q, sym, now_ms, url, headers, body)
            return self._write(client, write, method, path, q, sym, now_ms, url, headers, body)

    # ------------------------------------------------------------------ reads
    def _get(self, client, path, q, sym, now_ms, url, headers, body):
        if path.endswith('/fapi/v1/time'):
            return {'serverTime': now_ms}
        if path.endswith('/klines'):
            interval = q.get('interval')
            for key in ((sym, interval), (sym, None)):
                if key in self.klines_down:
                    left = self.klines_down[key]
                    if left is None or left > 0:
                        if left is not None:
                            self.klines_down[key] = left - 1
                        raise ccxt.NetworkError('SIM: klines unavailable for %s %s' % (sym, interval))
            return self.klines(sym, interval, int(q.get('limit', 500)))
        if path.endswith('/ticker/24hr'):
            return {'symbol': sym, 'lastPrice': repr(self.last_price(sym)), 'closeTime': now_ms,
                    'openTime': now_ms - 86400000}
        if path.endswith('/leverageBracket'):
            return [{'symbol': base + 'USDT',
                     'brackets': [{'bracket': 1, 'initialLeverage': 20, 'notionalCap': 50000, 'notionalFloor': 0,
                                   'maintMarginRatio': 0.02, 'cum': 0.0}]} for base in self.bases]
        if path.endswith('/positionRisk'):
            out = []
            for market_id, sides in sorted(self.pos.items()):
                if sym and market_id != sym:
                    continue
                for ps in ('LONG', 'SHORT'):
                    if sides[ps] > 1e-12:
                        amt = sides[ps] if ps == 'LONG' else -sides[ps]
                        price = self.last_price(market_id)
                        entry = self.entry.get(market_id, {}).get(ps, price)
                        out.append({'symbol': market_id, 'positionSide': ps, 'positionAmt': repr(amt),
                                    'entryPrice': repr(entry), 'breakEvenPrice': '0', 'markPrice': repr(price),
                                    'unRealizedProfit': repr((price - entry) * amt),
                                    'liquidationPrice': str(self.liquidation.get(market_id, '0')),
                                    'isolatedMargin': '0', 'notional': repr(amt * price), 'marginAsset': 'USDT',
                                    'isolatedWallet': '0', 'initialMargin': '0', 'maintMargin': '0',
                                    'positionInitialMargin': '0', 'openOrderInitialMargin': '0', 'adl': 0,
                                    'bidNotional': '0', 'askNotional': '0', 'updateTime': now_ms,
                                    'leverage': str(self.leverage.get(market_id, '20')),
                                    'marginType': str(self.margin_type.get(market_id, 'cross'))})
            return out
        if path.endswith('/positionSide/dual'):
            return {'dualSidePosition': True}
        # ---- 第二阶段的只读接口（约定 E1-11）----
        if path.endswith('/fapi/v1/openAlgoOrders'):
            return [self._algo_row(aid, entry) for aid, entry in sorted(self.algo.items())
                    if entry.get('status') == 'NEW']
        if path.endswith('/fapi/v1/openOrders'):
            return [dict(row) for row in self.open_orders]
        if path.endswith('/fapi/v1/multiAssetsMargin'):
            return {'multiAssetsMargin': self.multi_assets}
        if path.endswith('/fapi/v1/order'):
            cid, oid = q.get('origClientOrderId'), q.get('orderId')
            for order in reversed(self.orders.get(sym, [])):
                if (cid is not None and order.get('clientOrderId') == cid) or \
                        (oid is not None and str(order.get('orderId')) == str(oid)):
                    return dict(order)
            self._err(client, -2013, 'Order does not exist.', url, 'GET', headers, body)
        if path.endswith('/fapi/v1/income'):
            rows = [dict(r) for r in self.income
                    if q.get('incomeType') is None or r.get('incomeType') == q.get('incomeType')]
            if q.get('startTime') is not None:
                rows = [r for r in rows if int(r.get('time') or 0) >= int(q['startTime'])]
            rows.sort(key=lambda r: int(r.get('time') or 0))
            return rows[:int(q.get('limit', 100))]
        if path.endswith('/allOrders'):
            limit = int(q.get('limit', 500))
            return list(self.orders.get(sym, []))[-limit:]
        if path.endswith('/userTrades'):
            rows = list(self.trades.get(sym, []))
            if q.get('startTime') is not None:
                rows = [r for r in rows if r['time'] >= int(q['startTime'])]
            if q.get('endTime') is not None:
                rows = [r for r in rows if r['time'] <= int(q['endTime'])]
            return rows[-int(q.get('limit', 500)):]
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

    # ------------------------------------------------------------------ writes
    def _write(self, client, rec, method, path, q, sym, now_ms, url, headers, body):
        if path.endswith('/fapi/v1/order') and method == 'POST':
            ps, side, qty = q.get('positionSide'), q.get('side'), float(q['quantity'])
            opening = (ps == 'LONG' and side == 'BUY') or (ps == 'SHORT' and side == 'SELL')
            rec['kind'] = 'open' if opening else 'close'
            pos = self._sides(sym)
            if not opening and qty > pos[ps] + 1e-9:
                rec['result'] = 'REJECTED -2022'
                self._err(client, -2022, 'ReduceOnly Order is rejected.', url, method, headers, body)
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
            order = {'orderId': oid, 'symbol': sym, 'status': 'FILLED', 'clientOrderId': q.get('newClientOrderId'),
                     'price': '0', 'avgPrice': repr(price), 'origQty': q['quantity'], 'executedQty': q['quantity'],
                     'cumQty': q['quantity'], 'cumQuote': repr(qty * price), 'timeInForce': 'GTC', 'type': 'MARKET',
                     'reduceOnly': False, 'closePosition': False, 'side': side, 'positionSide': ps,
                     'stopPrice': '0', 'workingType': 'CONTRACT_PRICE', 'priceProtect': False, 'origType': 'MARKET',
                     'priceMatch': 'NONE', 'selfTradePreventionMode': 'EXPIRE_MAKER', 'goodTillDate': 0,
                     'time': now_ms, 'updateTime': now_ms}
            self.orders.setdefault(sym, []).append(order)
            tid = self.next_trade
            self.next_trade += 1
            self.trades.setdefault(sym, []).append({
                'symbol': sym, 'id': tid, 'orderId': oid, 'side': side, 'price': repr(price), 'qty': q['quantity'],
                'realizedPnl': '0', 'quoteQty': repr(qty * price), 'commission': '0', 'commissionAsset': 'USDT',
                'time': now_ms, 'positionSide': ps, 'buyer': side == 'BUY', 'maker': False})
            return order
        if path.endswith('/fapi/v1/algoOrder') and method == 'POST':
            rec['kind'] = 'algo_create'
            aid = self.next_algo
            self.next_algo += 1
            self.algo[str(aid)] = {'status': 'NEW', 'symbol': sym, 'side': q.get('side'),
                                   'positionSide': q.get('positionSide'), 'triggerPrice': q.get('triggerPrice'),
                                   'quantity': q.get('quantity'), 'type': q.get('type'),
                                   'clientAlgoId': q.get('clientAlgoId'), 'createTime': now_ms}
            rec['result'] = 'NEW'
            rec['order_id'] = str(aid)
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
                self._err(client, -20124, 'Invalid algo id or it has been completed.', url, method, headers, body)
            entry['status'] = 'CANCELED'
            rec['result'] = 'CANCELED'
            return {'algoId': int(aid), 'clientAlgoId': 'x', 'code': '200', 'msg': 'success'}
        if path.endswith('/fapi/v1/order') and method == 'DELETE':
            rec['kind'] = 'order_cancel'
            rec['result'] = '-2011'
            self._err(client, -2011, 'Unknown order sent.', url, method, headers, body)
        rec['result'] = 'UNHANDLED'
        self.unhandled.append(method + ' ' + path)
        raise ccxt.ExchangeError('SIM UNHANDLED ' + method + ' ' + path)

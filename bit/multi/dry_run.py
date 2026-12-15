"""BM-13 演练账簿 DryBook（方案 13.8 节；契约 §8）。

演练模式下，客户端池把所有「写」请求（市价单、止损单、撤单）和账户「读」请求
（持仓、余额、订单历史）交给本账簿回答，不发给交易所。账簿模拟一个双向持仓账户：
- 市价单按当前价全部成交，没有滑点、没有手续费；
- 止损单只登记，永远不会触发（只有策略每轮的本地止损判断在起作用）；
- 持仓按 (合约, LONG|SHORT) 记账，数量按交易所的步长截断，与真实下单一致；
- 状态落盘为一个 JSON 文件（原子写），重启后接着用。

约定：
- 本模块不导入 bit.config，不创建任何交易所客户端（只用到 ccxt 的异常类）。
- 订单和持仓的时间戳一律用真实时间（策略拿它和真实 K 线时间比较）。
- price_provider 等外部函数都在账簿锁之外调用；持有账簿锁时不调用任何外部函数、不碰引擎账本。
"""
import copy
import json
import logging
import math
import os
import threading
import time
from decimal import Decimal

from ccxt.base.errors import (DDoSProtection, ExchangeError, InvalidOrder,
                              OrderNotFound, RateLimitExceeded)

from bit.multi.control_reader import atomic_write_json

_log = logging.getLogger('bit.multi.dry_run')

# 策略靠异常「文本」判断订单不存在 / 平仓被拒，文本必须原样，前面不能有别的数字
UNKNOWN_ORDER_TEXT = 'binance {"code":-2011,"msg":"Unknown order sent."}'
REDUCE_ONLY_TEXT = 'binance {"code":-2022,"msg":"ReduceOnly Order is rejected."}'
POSITION_SIDE_TEXT = 'binance {"code":-4061,"msg":"Order\'s position side does not match user\'s setting."}'
ORDER_NOT_FOUND_TEXT = 'binance {"code":-2013,"msg":"Order does not exist."}'     # 第二阶段：查单查不到

FIRST_ORDER_ID = 9000000001        # 订单号是纯数字字符串
ORDER_HISTORY_MAX = 500            # 账簿里保留的成交订单条数上限
FALLBACK_BALANCE_USDT = 1000.0     # 等于 §3 的 DRY_DEFAULT_BALANCE_USDT；只在 balance_provider 失败且没有上次值时使用

_OPENING = (('buy', 'LONG'), ('sell', 'SHORT'))


def _now_ms():
    return int(time.time() * 1000)


def swap_symbol(symbol):
    """'X/USDT' -> 'X/USDT:USDT'；已经带结算币的原样返回。"""
    text = str(symbol)
    if ':' in text or '/' not in text:
        return text
    return text + ':' + text.split('/', 1)[1]


def _dec(value):
    return Decimal(str(value))


def _positive(value):
    """转成有限的正数 float；不是则返回 None。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


class DryBook:
    """模拟的双向持仓账户；线程安全；状态原子落盘。"""

    def __init__(self, path, balance_provider, price_provider, amount_precision, market_min_cost,
                 market_min_amount=None):
        self._path = str(path)
        self._balance_provider = balance_provider    # () -> float
        self._price_provider = price_provider        # (ccxt_symbol) -> float，在锁外、调用线程上执行
        self._amount_precision = amount_precision    # (ccxt_symbol, amount) -> float
        self._market_min_cost = market_min_cost      # (ccxt_symbol) -> float | None
        self._market_min_amount = market_min_amount  # (ccxt_symbol) -> float | None；第二阶段 E1-8，None = 不查
        self._lock = threading.Lock()
        self._last_base = FALLBACK_BALANCE_USDT
        self._state = {'version': 1, 'next_id': FIRST_ORDER_ID, 'realized_pnl': 0.0,
                       'positions': {}, 'stops': {}, 'orders': [], 'last_prices': {}}
        self._load()

    # ------------------------------------------------------------------ 落盘
    def _load(self):
        """读取上次的账簿；文件损坏时改名留证，从空账簿开始。"""
        try:
            with open(self._path, 'r', encoding='utf-8') as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                raise ValueError('dry book file is not an object')
        except FileNotFoundError:
            return
        except Exception as exc:
            _log.error('演练账簿文件无法读取，从空账簿开始: %s', exc)
            try:
                os.replace(self._path, self._path + '.corrupt')
            except OSError:
                pass
            return
        state = self._state
        for key, row in (data.get('positions') or {}).items():
            try:
                side = str(row['position_side']).upper()
                amount, entry = _positive(row['amount']), _positive(row['entry_price'])
                if side not in ('LONG', 'SHORT') or amount is None or entry is None:
                    raise ValueError('bad position row')
                symbol = swap_symbol(row['symbol'])
                state['positions'][self._key(symbol, side)] = {
                    'symbol': symbol, 'position_side': side, 'amount': amount,
                    'entry_price': entry, 'timestamp': int(row.get('timestamp') or _now_ms())}
            except Exception:
                _log.error('演练账簿里有一条无法识别的持仓，已忽略: %s', key)
        stops = data.get('stops')
        if isinstance(stops, dict):
            state['stops'] = {str(k): v for k, v in stops.items() if isinstance(v, dict)}
        orders = data.get('orders')
        if isinstance(orders, list):
            state['orders'] = [o for o in orders if isinstance(o, dict)][-ORDER_HISTORY_MAX:]
        prices = data.get('last_prices')
        if isinstance(prices, dict):
            state['last_prices'] = {str(k): v for k, v in prices.items() if _positive(v) is not None}
        try:
            state['realized_pnl'] = float(data.get('realized_pnl') or 0.0)
            state['next_id'] = max(FIRST_ORDER_ID, int(data.get('next_id') or FIRST_ORDER_ID))
        except (TypeError, ValueError):
            _log.error('演练账簿的累计盈亏或订单号计数无法识别，按缺省值处理')

    def _save_locked(self):
        """在持有账簿锁时调用。写盘失败只记日志：内存里的账簿仍然有效，下次写入时再试。"""
        try:
            held = {row['symbol'] for row in self._state['positions'].values()}
            self._state['last_prices'] = {s: p for s, p in self._state['last_prices'].items() if s in held}
            directory = os.path.dirname(self._path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            atomic_write_json(self._path, self._state)
        except Exception as exc:
            _log.error('演练账簿写盘失败: %s', exc)

    # ------------------------------------------------------------------ 小工具
    @staticmethod
    def _key(symbol, position_side):
        return f'{symbol}|{position_side}'

    def _next_id_locked(self):
        order_id = int(self._state['next_id'])
        self._state['next_id'] = order_id + 1
        return str(order_id)

    def _truncate(self, symbol, amount):
        """按交易所步长截断数量（和真实下单时 ccxt 做的一样）；截断后为零则拒绝。"""
        result = _positive(self._amount_precision(symbol, float(amount)))
        if result is None:
            raise InvalidOrder(f'binance amount of {symbol} must be greater than minimum amount precision')
        return result

    def _fill_price(self, symbol):
        """取成交价：锁外调用 price_provider；它抛出的异常原样上抛。"""
        price = _positive(self._price_provider(symbol))
        if price is None:
            raise ExchangeError(f'dry book: no usable price for {symbol}')
        return price

    def _check_held_locked(self, key, amount):
        held = (self._state['positions'].get(key) or {}).get('amount', 0.0)
        if amount > held + 1e-12:
            raise InvalidOrder(REDUCE_ONLY_TEXT)

    def _apply_open_locked(self, symbol, position_side, amount, price, ts):
        key = self._key(symbol, position_side)
        row = self._state['positions'].get(key)
        if row:
            total = float(_dec(row['amount']) + _dec(amount))
            row['entry_price'] = (row['amount'] * row['entry_price'] + amount * price) / total
            row['amount'] = total
            row['timestamp'] = ts
        else:
            self._state['positions'][key] = {'symbol': symbol, 'position_side': position_side,
                                             'amount': amount, 'entry_price': price, 'timestamp': ts}

    def _record_order_locked(self, symbol, side, position_side, amount, price, ts, client_order_id, extra=None):
        info = {'updateTime': ts, 'positionSide': position_side, 'dry': True}
        if extra:
            info.update(extra)
        order = {'id': self._next_id_locked(), 'clientOrderId': client_order_id, 'symbol': symbol,
                 'side': side, 'type': 'market', 'amount': amount, 'filled': amount,
                 'price': price, 'average': price, 'status': 'closed',
                 'timestamp': ts, 'lastTradeTimestamp': ts, 'info': info}
        orders = self._state['orders']
        orders.append(order)
        if len(orders) > ORDER_HISTORY_MAX:
            del orders[:len(orders) - ORDER_HISTORY_MAX]
        return order

    def _mark_locked(self, row):
        return _positive(self._state['last_prices'].get(row['symbol'])) or row['entry_price']

    @staticmethod
    def _unrealized(row, mark):
        diff = mark - row['entry_price']
        return (diff if row['position_side'] == 'LONG' else -diff) * row['amount']

    def _rows_locked(self, wanted=None):
        rows = []
        for row in self._state['positions'].values():
            try:
                if wanted is not None and row['symbol'] not in wanted:
                    continue
                amount = float(row['amount'])
                if amount <= 0:
                    continue
                is_long = row['position_side'] == 'LONG'
                mark = self._mark_locked(row)
                rows.append({
                    'symbol': row['symbol'],
                    'contracts': amount,
                    'side': 'long' if is_long else 'short',
                    'entryPrice': float(row['entry_price']),
                    'markPrice': mark,
                    'notional': amount * mark,
                    'unrealizedPnl': self._unrealized(row, mark),
                    'timestamp': int(row['timestamp']),
                    'info': {'positionSide': row['position_side'],
                             'positionAmt': str(amount if is_long else -amount), 'dry': True},
                })
            except Exception:
                _log.exception('演练账簿：有一条持仓无法输出')
        return rows

    @staticmethod
    def _symbol_set(symbols):
        if not symbols:
            return None
        if isinstance(symbols, str):
            symbols = [symbols]
        return {swap_symbol(s) for s in symbols}

    # ------------------------------------------------------------------ 写
    def create_market_order(self, symbol, side, amount, price=None, params=None):
        """模拟市价单：按当前价全部成交。检查顺序：截断 → 最小下单数量（只查开仓，第二阶段 E1-8）→
        最小下单金额（只查开仓）→ 平仓不得超过持仓。"""
        params = params or {}
        sym = swap_symbol(symbol)
        side = str(side).lower()
        position_side = str(params.get('positionSide') or '').upper()
        if side not in ('buy', 'sell'):
            raise InvalidOrder(f'dry book: invalid order side {side!r}')
        if position_side not in ('LONG', 'SHORT'):
            raise InvalidOrder(POSITION_SIDE_TEXT)   # 双向持仓账户必须指明 positionSide
        opening = (side, position_side) in _OPENING
        amt = self._truncate(sym, amount)
        if opening and self._market_min_amount is not None:
            # 平仓不判：真实交易所对平仓单是否豁免最小值尚未核实（OD-10），演练维持现状
            min_qty = self._market_min_amount(sym)
            if min_qty is not None and amt < min_qty:
                raise InvalidOrder('binance {"code":-1013,"msg":"Filter failure: LOT_SIZE (dry book: quantity %s '
                                   'below minQty %s)"}' % (amt, min_qty))
        key = self._key(sym, position_side)
        if not opening:
            with self._lock:                         # 先查一次，省掉注定被拒的订单的取价请求
                self._check_held_locked(key, amt)
        fill = self._fill_price(sym)
        if opening:
            min_cost = self._market_min_cost(sym)
            if min_cost is not None and amt * fill < float(min_cost):
                raise InvalidOrder('binance {"code":-4164,"msg":"Order\'s notional must be no smaller than %s '
                                   '(unless you choose reduce only)."}' % min_cost)
        ts = _now_ms()
        with self._lock:
            state = self._state
            if opening:
                self._apply_open_locked(sym, position_side, amt, fill, ts)
            else:
                self._check_held_locked(key, amt)
                row = state['positions'][key]
                diff = fill - row['entry_price']
                state['realized_pnl'] += (diff if position_side == 'LONG' else -diff) * amt
                remaining = float(_dec(row['amount']) - _dec(amt))
                if remaining <= 1e-12:
                    del state['positions'][key]
                else:
                    row['amount'] = remaining
                    row['timestamp'] = ts
            state['last_prices'][sym] = fill
            order = self._record_order_locked(sym, side, position_side, amt, fill, ts,
                                              params.get('clientOrderId'))
            self._save_locked()
            return copy.deepcopy(order)

    def create_stop_order(self, symbol, type, side, amount, price=None, params=None):
        """登记一张止损单（挂着，不会触发）。触发价取 params['stopPrice']。"""
        params = params or {}
        sym = swap_symbol(symbol)
        side = str(side).lower()
        position_side = str(params.get('positionSide') or '').upper()
        if side not in ('buy', 'sell'):
            raise InvalidOrder(f'dry book: invalid order side {side!r}')
        if position_side not in ('LONG', 'SHORT'):
            raise InvalidOrder(POSITION_SIDE_TEXT)
        stop_price = _positive(params.get('stopPrice', params.get('triggerPrice', price)))
        if stop_price is None:
            raise InvalidOrder('binance createOrder() requires a stopPrice extra param for a STOP_MARKET order')
        amt = self._truncate(sym, amount)
        ts = _now_ms()
        with self._lock:
            order_id = self._next_id_locked()
            self._state['stops'][order_id] = {
                'id': order_id, 'symbol': sym, 'type': str(type), 'side': side, 'position_side': position_side,
                'amount': amt, 'stop_price': stop_price, 'timestamp': ts}
            self._save_locked()
        return {'id': order_id, 'clientOrderId': None, 'symbol': sym, 'type': str(type).lower(), 'side': side,
                'amount': amt, 'price': None, 'stopPrice': stop_price, 'triggerPrice': stop_price,
                'status': 'open', 'timestamp': ts,
                'info': {'algoId': order_id, 'positionSide': position_side, 'dry': True}}

    def cancel_order(self, id, symbol=None, params=None):
        """撤掉一张登记过的止损单；不认识的订单号按交易所的原文报「订单不存在」。"""
        order_id = str(id)
        with self._lock:
            stop = self._state['stops'].pop(order_id, None)
            if stop is None:
                raise OrderNotFound(UNKNOWN_ORDER_TEXT)
            self._save_locked()
        return {'id': order_id, 'symbol': stop.get('symbol'), 'status': 'canceled',
                'info': {'algoId': order_id, 'dry': True}}

    def inject_position(self, symbol, side, amount, entry_price=None):
        """放进一笔「外部」持仓（演练专用）。entry_price 为 None 时取当前价。
        同时在订单历史里留一条对应的成交单（真实账户的订单历史里也会有这笔外部订单）。"""
        sym = swap_symbol(symbol)
        side = str(side).lower()
        if side not in ('long', 'short'):
            raise ValueError(f'side must be long or short, got {side!r}')
        position_side = 'LONG' if side == 'long' else 'SHORT'
        amt = self._truncate(sym, amount)
        if entry_price is None:
            entry = self._fill_price(sym)
        else:
            entry = _positive(entry_price)
            if entry is None:
                raise ValueError('entry_price must be a positive number')
        ts = _now_ms()
        with self._lock:
            self._apply_open_locked(sym, position_side, amt, entry, ts)
            self._state['last_prices'].setdefault(sym, entry)
            self._record_order_locked(sym, 'buy' if side == 'long' else 'sell', position_side, amt, entry, ts,
                                      None, {'injected': True})
            self._save_locked()

    # ------------------------------------------------------------------ 读
    def fetch_positions(self, symbols=None, params=None):
        """不发任何请求，绝不抛异常。接受 'X/USDT' 和 'X/USDT:USDT'；只返回要的合约（None = 全部）；空仓返回 []。"""
        try:
            wanted = self._symbol_set(symbols)
            with self._lock:
                return self._rows_locked(wanted)
        except Exception:
            _log.exception('演练账簿 fetch_positions 出错')
            return []

    def open_algo_orders(self):
        """挂着的模拟止损单，换成交易所条件单原始行的形状（第二阶段 E1-8；给轮前挂单核对用）。不发请求。"""
        with self._lock:
            stops = [dict(stop) for stop in self._state['stops'].values()]
        rows = []
        for stop in stops:
            try:
                rows.append({
                    'algoId': str(stop.get('id')),
                    'clientAlgoId': None,
                    'algoType': 'CONDITIONAL',
                    'orderType': str(stop.get('type') or '').upper(),
                    'symbol': str(stop.get('symbol') or '').split(':', 1)[0].replace('/', ''),
                    'side': str(stop.get('side') or '').upper(),
                    'positionSide': stop.get('position_side'),
                    'quantity': str(stop.get('amount')),
                    'triggerPrice': str(stop.get('stop_price')),
                    'reduceOnly': False,
                    'closePosition': False,
                    'algoStatus': 'NEW',
                    'createTime': stop.get('timestamp'),
                    'dry': True,
                })
            except Exception:
                _log.exception('演练账簿：有一张止损单无法输出')
        return rows

    @staticmethod
    def _order_row(order):
        amount = order.get('amount')
        return {'orderId': order.get('id'), 'clientOrderId': order.get('clientOrderId'), 'status': 'FILLED',
                'executedQty': str(amount), 'origQty': str(amount), 'avgPrice': str(order.get('price')),
                'type': 'MARKET', 'origType': 'MARKET', 'updateTime': order.get('timestamp'), 'dry': True}

    def _find_order(self, symbol, match):
        sym = swap_symbol(symbol)
        with self._lock:
            for order in reversed(self._state['orders']):
                if swap_symbol(order.get('symbol') or '') == sym and match(order):
                    return self._order_row(order)
        raise OrderNotFound(ORDER_NOT_FOUND_TEXT)

    def order_by_client_id(self, symbol, client_order_id):
        """按 clientOrderId 在模拟成交的订单里找（交易所 GET order 的原始行形状）；找不到抛 OrderNotFound（-2013）。"""
        wanted = str(client_order_id)
        return self._find_order(symbol, lambda o: o.get('clientOrderId') is not None
                                and str(o.get('clientOrderId')) == wanted)

    def order_by_id(self, symbol, order_id):
        """按订单号在模拟成交的订单里找；找不到抛 OrderNotFound（-2013）。"""
        wanted = str(order_id)
        return self._find_order(symbol, lambda o: str(o.get('id')) == wanted)

    def refresh_prices(self, symbols=None):
        """刷新缓存的最新价（轮前检查用）。某个合约取价失败就保留旧值。绝不抛异常。"""
        try:
            if symbols is None:
                with self._lock:
                    targets = sorted({row['symbol'] for row in self._state['positions'].values()})
            else:
                targets = sorted(self._symbol_set(symbols) or ())
            for sym in targets:
                try:
                    price = self._fill_price(sym)
                except Exception as exc:
                    _log.warning('演练账簿刷新价格失败 %s: %s', sym, type(exc).__name__)
                    if isinstance(exc, (DDoSProtection, RateLimitExceeded)):
                        break            # 已被限频：不再继续请求
                    continue
                with self._lock:
                    self._state['last_prices'][sym] = price
        except Exception:
            _log.exception('演练账簿 refresh_prices 出错')

    def _totals(self):
        """返回 (权益, 累计已实现盈亏)。权益 = 投入资金 + 已实现盈亏 + 未实现盈亏。"""
        try:
            base = float(self._balance_provider())
            if not math.isfinite(base) or base < 0:
                raise ValueError('bad balance')
            self._last_base = base
        except Exception as exc:
            base = self._last_base
            _log.warning('演练账簿读取投入资金失败，沿用上次的值: %s', type(exc).__name__)
        with self._lock:
            realized = float(self._state['realized_pnl'])
            unrealized = sum(self._unrealized(row, self._mark_locked(row))
                             for row in self._state['positions'].values())
        return base + realized + unrealized, realized

    def fetch_balance(self, params=None):
        """total = 投入资金 + 已实现盈亏 + 未实现盈亏；free = total；used = 0。绝不抛异常。"""
        try:
            total = self._totals()[0]
        except Exception:
            _log.exception('演练账簿 fetch_balance 出错')
            total = self._last_base
        return {'USDT': {'total': total, 'free': total, 'used': 0.0},
                'total': {'USDT': total}, 'free': {'USDT': total}, 'used': {'USDT': 0.0},
                'info': {'dry': True}}

    def fetch_orders(self, symbol=None, since=None, limit=None, params=None):
        """模拟成交的市价单，按时间从旧到新（止损单不在其中，和交易所一致）。"""
        sym = swap_symbol(symbol) if symbol else None
        with self._lock:
            orders = [copy.deepcopy(o) for o in self._state['orders']
                      if (sym is None or o.get('symbol') == sym)
                      and (since is None or (o.get('timestamp') or 0) >= since)]
        if limit:
            orders = orders[-int(limit):]
        return orders

    def snapshot(self):
        """{'positions': [...], 'balance': 权益, 'realized_pnl': 累计已实现盈亏, 'open_stops': 挂着的止损单数}。"""
        try:
            balance, realized = self._totals()
            with self._lock:
                return {'positions': self._rows_locked(), 'balance': balance, 'realized_pnl': realized,
                        'open_stops': len(self._state['stops'])}
        except Exception:
            _log.exception('演练账簿 snapshot 出错')
            return {'positions': [], 'balance': self._last_base, 'realized_pnl': 0.0, 'open_stops': 0}

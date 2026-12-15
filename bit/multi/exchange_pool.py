"""BM-13 交易所客户端池（方案 12.6、13.8 节；契约 §8）。

- ExchangePool：全进程唯一创建交易所客户端的地方。启动时建一组客户端，市场信息只加载一次，
  其余客户端共用；每个线程固定用自己的一个客户端。
- PooledClient：策略类拿到的 `exchange`。显式方法的参数名和缺省值与 ccxt 完全一致
  （策略里有的按位置传、有的按关键字传）。每次调用先记请求权重；遇到限频错误登记冷却期，
  并把原来的异常对象原样抛出；每个写请求在引擎账本里记一条 order_event。
- 演练模式（dry）：客户端不带密钥；写请求和账户读请求由演练账簿回答，绝不转发；行情照常取真实数据。
- RateLimitState / WeightBudget：全进程共用的限频状态和每分钟权重预算。
- 本轮持仓快照（D20，仅真实模式）：调度器把轮前检查读到的账户持仓交给池；限频时，工作线程 /
  轮前检查的客户端读持仓改由这份快照回答，不让原策略把「读不到」当成「已被平仓」。
- 市场信息刷新（D23）：refresh_markets 在第一个客户端上重新取数据，再分给其余客户端。

第二阶段（约定 §3 E1）新增：
- 只读包装（E1-3）：read_open_algo_orders / read_open_orders / read_position_risk / read_multi_assets /
  read_order / read_income，全部是 GET、经 _call 记权重；演练由演练账簿回答或不发请求。
- K 线新鲜度登记（E1-4，WP-07）：fetch_ohlcv 拿到结果后按墙上时间登记，原样返回同一个对象（拦截在 E2）。
- 读持仓失败改用本轮快照（E1-5，WP-03）。
- 订单事件的发出时刻与回报状态（E1-6，WP-10）；-4061 另写 position_mode_mismatch。
- 开仓结果核实（E1-7，WP-02 池内部分）：结果不明时只读查单、写账本、通知暂停表（hold_sink，E2 装上）；
  原异常原样抛回、成功时原样返回同一个 result。
- 文字打码（E1-2，WP-11）：redact_text 只从 bit.multi.redact 导入。
- 市场信息锁（E1-12）：refresh_markets 只在「换数据」时持 markets_lock。

锁的顺序（约定 §3 E1-12 第 4 条；契约 §13）：engine_lock → markets_lock → 各币的锁 → 开仓许可的锁 →
演练账簿锁 → 账本锁。主线程刷新市场信息时持 engine_lock 再取 markets_lock（此时工作线程空闲、不持各币的锁）；
指令线程先取 markets_lock 再取各币的锁，不取 engine_lock（switch_model 只取 engine_lock、不取 markets_lock）；
工作线程处理各币时不取 markets_lock。演练账簿锁在账簿内部拿、内部放，之后才写引擎账本，两把锁不嵌套；
限频状态、权重预算、K 线登记各自的小锁里不调用任何外部函数。
"""
import collections
import logging
import os
import re
import threading
import time

import ccxt

from bit.config import bit_multi_config as multi_cfg
from bit.config.bit_config import TIMEFRAME_MINUTES
from bit.multi.dry_run import DryBook, swap_symbol
from bit.multi.redact import redact_text

_log = logging.getLogger('bit.multi.exchange_pool')

_RATE_ERRORS = (ccxt.DDoSProtection, ccxt.RateLimitExceeded)   # HTTP 418/429；返回体 -1003/-1015
_OPENING = (('buy', 'LONG'), ('sell', 'SHORT'))
_CYCLE_POSITIONS_MAX_AGE_MS = 120_000    # D20：本轮持仓快照最多用这么久
_CODE_RE = re.compile(r'"code"\s*:\s*(-?\d+)')       # Binance 错误码（异常文字里的返回体）
_POSITION_MODE_CODE = -4061                          # 持仓方向与账户设置不符
_FINAL_ORDER_STATES = ('FILLED', 'CANCELED', 'EXPIRED', 'EXPIRED_IN_MATCH', 'REJECTED')
_NOT_FILLED_STATES = ('CANCELED', 'EXPIRED', 'REJECTED', 'EXPIRED_IN_MATCH')


def _real_now_ms():
    return int(time.time() * 1000)


def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _strategy_symbol(symbol):
    """账本里的合约写法：'XXX/USDT'（去掉 ':USDT'）。"""
    return str(symbol).split(':', 1)[0] if symbol else None


def _fmt(value):
    """明细里的数字一律 %.10g；空值写 '-'。"""
    if value is None:
        return '-'
    try:
        return '%.10g' % float(value)
    except (TypeError, ValueError):
        return str(value)


def _error_code(text):
    """异常文字里的 Binance 错误码（int）；没有就是 None。"""
    try:
        found = _CODE_RE.search(str(text))
        return int(found.group(1)) if found else None
    except Exception:
        return None


def classify_open_error(exc) -> tuple:
    """开仓写请求的异常 → ('rejected' | 'unknown', Binance 错误码 int 或 None)（约定 §3 E1-7）。

    判定顺序（先命中先用）：① 错误码在 UNKNOWN_OUTCOME_CODES → unknown、在 REJECTED_CODES → rejected；
    ② 限频 → rejected；③ 其余网络错误 → unknown；④ InvalidOrder / InsufficientFunds / BadRequest /
    AuthenticationError（含子类）→ rejected；⑤ 其余 → unknown。不抛异常。
    """
    code = None
    try:
        code = _error_code(exc)
        if code is not None:
            if code in multi_cfg.UNKNOWN_OUTCOME_CODES:
                return 'unknown', code
            if code in multi_cfg.REJECTED_CODES:
                return 'rejected', code
        if isinstance(exc, _RATE_ERRORS):
            return 'rejected', code
        if isinstance(exc, ccxt.NetworkError):
            return 'unknown', code
        if isinstance(exc, (ccxt.InvalidOrder, ccxt.InsufficientFunds, ccxt.BadRequest, ccxt.AuthenticationError)):
            return 'rejected', code
    except Exception:
        _log.exception('判定开仓异常的类别出错')
    return 'unknown', code


class KlineFreshness:
    """WP-07：各（币, 周期）最近一次取到的 K 线是否新鲜（约定 §3 E1-4）。一把锁；不抛异常。

    判据与原代码 data_fetcher.py 相同：最后一根 K 线的开盘时刻与「现在」相差的分钟数 <= 周期分钟数。
    「现在」由调用方传入：PooledClient.fetch_ohlcv 传墙上时间（与原代码、假交易所同一个时钟来源）。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._entries = {}        # (引擎写法币种, 周期) -> {'fresh','lag_min','limit_min','last_open_ms','checked_ms'}

    def note(self, symbol, timeframe, rows, now_ms):
        try:
            key = (_strategy_symbol(symbol), timeframe)
            limit = TIMEFRAME_MINUTES.get(timeframe)
            now = int(now_ms)
            last_open = None
            if rows is not None and len(rows) > 0 and isinstance(rows[-1], (list, tuple)):
                try:
                    last_open = int(rows[-1][0])
                except (TypeError, ValueError, IndexError):
                    last_open = None
            lag = None if last_open is None else (now - last_open) / 60000.0
            if limit is None:                       # 表里没有这个周期：不判
                entry = {'fresh': True, 'lag_min': lag, 'limit_min': None, 'last_open_ms': last_open,
                         'checked_ms': now}
            elif lag is None:                       # 空行或形状不对：过期
                entry = {'fresh': False, 'lag_min': None, 'limit_min': limit, 'last_open_ms': None,
                         'checked_ms': now}
            else:
                entry = {'fresh': lag <= limit, 'lag_min': lag, 'limit_min': limit, 'last_open_ms': last_open,
                         'checked_ms': now}
            with self._lock:
                self._entries[key] = entry
        except Exception:
            _log.exception('登记 K 线新鲜度出错')

    def state(self, symbol) -> dict:
        """{周期: 登记项副本}；symbol 两种写法都认。"""
        try:
            wanted = _strategy_symbol(symbol)
            with self._lock:
                return {tf: dict(entry) for (sym, tf), entry in self._entries.items() if sym == wanted}
        except Exception:
            _log.exception('读 K 线新鲜度出错')
            return {}

    def clear(self):
        try:
            with self._lock:
                self._entries = {}
        except Exception:
            _log.exception('清掉 K 线新鲜度登记出错')


class PoolHooks:
    """一个池一个；池建客户端时传给每个 PooledClient（约定 §3 E1-3）。

    hold_sink(symbol, reason, detail, cid, sent_ms, filled) -> None：暂停表（E2 装上；为空时开仓核实整个跳过）
    margin_listener(symbol, cid) -> None：开仓许可的 note_insufficient_funds（E2 装上）
    klines：WP-07 的 K 线新鲜度登记
    """

    def __init__(self):
        self.hold_sink = None
        self.margin_listener = None
        self.klines = KlineFreshness()


class RateLimitState:
    """限频冷却期；全进程共用；线程安全。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.until_ms = 0

    def note_limit(self, now_ms, cooldown_s):
        """登记一次限频。返回 True 表示由此开始一段新的冷却期（调用方据此写闸门事件 rate_limit_hit）。"""
        try:
            now = int(now_ms)
            until = now + int(float(cooldown_s) * 1000)
            with self._lock:
                started = now >= self.until_ms
                if until > self.until_ms:
                    self.until_ms = until
                return started
        except Exception:
            _log.exception('RateLimitState.note_limit 出错')
            return False

    def limited(self, now_ms):
        try:
            return int(now_ms) < self.until_ms
        except Exception:
            return False


class WeightBudget:
    """所有客户端合用的 60 秒滚动窗口权重预算；线程安全。"""

    def __init__(self, limit_per_min=1200, window_ms=60_000, step_s=0.25, max_wait_s=60.0, sleep=None):
        self._limit = int(limit_per_min)
        self._window_ms = int(window_ms)
        self._step_s = float(step_s)
        self._max_wait_s = float(max_wait_s)
        self._sleep = sleep or time.sleep
        self._lock = threading.Lock()
        self._events = collections.deque()    # (时间 ms, 权重)
        self._used = 0

    def _prune_locked(self, now):
        events = self._events
        while events and events[0][0] <= now - self._window_ms:
            self._used -= events.popleft()[1]

    def spend(self, weight, now_ms, block=True):
        """记一笔权重。block=True 时窗口满了就小步睡眠等待（最多约 60 秒，到时照记）；block=False 只记不等。"""
        try:
            weight = max(0, int(weight))
            if weight == 0:
                return
            now = int(now_ms)
            waited = 0.0
            while True:
                with self._lock:
                    self._prune_locked(now)
                    if (not block or self._used == 0 or self._used + weight <= self._limit
                            or waited >= self._max_wait_s):
                        self._events.append((now, weight))
                        self._used += weight
                        return
                self._sleep(self._step_s)
                waited += self._step_s
                now += int(self._step_s * 1000)   # 按睡过的时间推进，不依赖外部时钟
        except Exception:
            _log.exception('WeightBudget.spend 出错')

    def used(self, now_ms):
        try:
            with self._lock:
                self._prune_locked(int(now_ms))
                return self._used
        except Exception:
            return 0


class CyclePositions:
    """D20：本轮轮前检查读到的账户持仓（ccxt 的原始行）；全进程共用；线程安全。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._rows = None
        self._at_ms = 0
        self._announced = False

    def set(self, rows, now_ms):
        rows = [dict(row) for row in (rows or []) if isinstance(row, dict)]
        with self._lock:
            self._rows, self._at_ms, self._announced = rows, int(now_ms), False

    def clear(self):
        with self._lock:
            self._rows, self._at_ms, self._announced = None, 0, False

    def answer(self, symbols, now_ms):
        """(只含所要合约的行, 是不是本轮第一次用快照)；没有快照或快照超过 120 秒时是 (None, False)。

        symbols 接受 'X/USDT' 和 'X/USDT:USDT' 两种写法；None = 全部。
        """
        wanted = None if symbols is None else {swap_symbol(s) for s in symbols}
        with self._lock:
            if self._rows is None or not 0 <= int(now_ms) - self._at_ms <= _CYCLE_POSITIONS_MAX_AGE_MS:
                return None, False
            first, self._announced = not self._announced, True
            return [dict(row) for row in self._rows
                    if wanted is None or swap_symbol(row.get('symbol') or '') in wanted], first


class PooledClient:
    """包在 ccxt 客户端外面的一层；一个客户端只给一个线程用。不定义 __len__/__bool__（必须为真值）。"""

    def __init__(self, raw, mode, ledger, budget, rate, dry_book=None, now_ms=None, cycle_positions=None,
                 hooks=None):
        self.raw = raw
        self.mode = mode
        self._ledger = ledger
        self._budget = budget
        self._rate = rate
        self._dry_book = dry_book
        self._cycle_positions = cycle_positions    # D20：池里共用的本轮持仓快照（可以没有）
        self._hooks = hooks if hooks is not None else PoolHooks()     # 第二阶段：池共用的钩子（缺省是空的）
        self._now = now_ms or _real_now_ms
        self._sleep = time.sleep
        self._ctx_symbol = None
        self._ctx_cycle_id = None
        self._ctx_reason = None
        self._non_blocking = False
        self._in_write = False
        self._order_event_ids = []

    def __getattr__(self, name):
        # 其余属性和方法（markets、amount_to_precision……）都交给原客户端
        if name == 'raw' or name.startswith('__'):
            raise AttributeError(name)
        return getattr(object.__getattribute__(self, 'raw'), name)

    # ------------------------------------------------------------------ 上下文
    def set_context(self, symbol=None, cycle_id=None, reason=None, non_blocking=False):
        """设置本客户端后续订单事件的归属；non_blocking=True 表示权重预算只记不等（指令线程用）。"""
        self._ctx_symbol = symbol
        self._ctx_cycle_id = cycle_id
        self._ctx_reason = reason
        self._non_blocking = bool(non_blocking)

    def pop_order_event_ids(self):
        """取走上次调用以来本客户端记下的 order_event 编号。"""
        ids, self._order_event_ids = self._order_event_ids, []
        return ids

    # ------------------------------------------------------------------ 内部
    def _dry(self):
        if self.mode != 'dry':
            return None
        if self._dry_book is None:
            raise RuntimeError('dry mode without a dry book: request refused')   # 演练模式绝不转发
        return self._dry_book

    def _spend(self, name, write=False):
        try:
            block = not (write or self._non_blocking or self._in_write)   # 写请求、指令客户端从不等待
            self._budget.spend(multi_cfg.REQUEST_WEIGHTS.get(name, 1), self._now(), block=block)
        except Exception:
            _log.exception('记请求权重出错')

    def _retry_after_s(self):
        try:
            headers = getattr(self.raw, 'last_response_headers', None) or {}
            for key, value in headers.items():
                if str(key).lower() == 'retry-after':
                    return float(value)
        except Exception:
            pass
        return 0.0

    def _note_rate_limit(self, name, exc):
        """登记限频冷却期；开始新的冷却期时写一条闸门事件。绝不抛异常。"""
        try:
            now = self._now()
            cooldown = max(float(multi_cfg.RATE_LIMIT_COOLDOWN_S), self._retry_after_s())
            started = self._rate.note_limit(now, cooldown)
            if self._ledger is not None:
                self._ledger.set_state('rate_limited_until_ms', str(self._rate.until_ms))
                if started:
                    self._ledger.add_gate_event(
                        'rate_limit_hit', symbol=_strategy_symbol(self._ctx_symbol),
                        detail=f'{name} {type(exc).__name__} cooldown_s={int(cooldown)}',
                        cycle_id=self._ctx_cycle_id)
        except Exception:
            _log.exception('登记限频出错')

    def _call(self, name, func, write=False):
        """记权重 → 调用 → 限频错误登记后把原异常原样抛出。"""
        self._spend(name, write)
        try:
            return func()
        except _RATE_ERRORS as exc:
            self._note_rate_limit(name, exc)
            raise

    def _error_text(self, exc):
        """异常文本：先抹掉密钥原值，再打码签名类参数（WP-11），再截 500 字。"""
        text = f'{type(exc).__name__}: {exc}'
        for attr in ('apiKey', 'secret'):
            value = getattr(self.raw, attr, None)
            if value and isinstance(value, str):
                text = text.replace(value, '***')
        return redact_text(text)[:500]

    def _gate_event(self, reason, symbol, detail):
        """写一条闸门事件（本客户端的轮次）。绝不抛异常。"""
        try:
            if self._ledger is not None:
                self._ledger.add_gate_event(reason, symbol=symbol, detail=detail, cycle_id=self._ctx_cycle_id)
        except Exception:
            _log.exception('写闸门事件出错: %s', reason)

    def _record(self, row, result, exc):
        """记一条 order_event。返回写入的 order_event 编号（int）；没写或失败是 None。绝不抛异常。"""
        try:
            if self._ledger is None:
                return None
            row = dict(row)
            row.update({'ts_ms': self._now(), 'cycle_id': self._ctx_cycle_id,
                        'reason': self._ctx_reason or 'unknown', 'mode': self.mode})
            if not row.get('symbol'):
                row['symbol'] = _strategy_symbol(self._ctx_symbol)
            if self.mode == 'dry':
                row['result'] = 'dry'
            else:
                row['result'] = 'ok' if exc is None else 'failed'
            if exc is not None:
                row['error'] = self._error_text(exc)
            if isinstance(result, dict):
                if result.get('id') is not None and not row.get('exchange_order_id'):
                    row['exchange_order_id'] = str(result.get('id'))
                average = result.get('average')
                row['avg_price'] = _to_float(average if average is not None else result.get('price'))
                row['filled'] = _to_float(result.get('filled'))
                info = result.get('info')
                if isinstance(info, dict) and info.get('status') is not None:
                    row['exchange_status'] = str(info.get('status'))
                elif result.get('status') is not None:
                    row['exchange_status'] = str(result.get('status'))
            event_id = self._ledger.add_order_event(row)
            if (self.mode == 'live' and exc is not None
                    and _error_code(row.get('error') or str(exc)) == _POSITION_MODE_CODE):
                self._gate_event('position_mode_mismatch', row.get('symbol'),
                                 'category=%s cid=%s' % (row.get('category'), row.get('client_order_id') or '-'))
            if isinstance(event_id, int) and event_id >= 0:
                self._order_event_ids.append(event_id)
                return event_id
            return None
        except Exception:
            _log.exception('记订单事件出错')
            return None

    def _write(self, name, row, func):
        """写请求：权重只记不等；成功或失败都记一条 order_event；异常原样抛出、成功时原样返回同一个结果。"""
        self._in_write = True
        try:
            row = dict(row)
            row['sent_ms'] = self._now()                # WP-10：请求发出前的时刻
            try:
                result = self._call(name, func, write=True)
            except Exception as exc:
                event_id = self._record(row, None, exc)
                if self.mode == 'live' and row.get('category') == 'open':
                    try:
                        self._after_open_error(row, exc, event_id)
                    except Exception:
                        _log.exception('核实开仓结果出错')
                raise                                   # 原异常原样抛回原策略
            event_id = self._record(row, result, None)
            if self.mode == 'live' and row.get('category') == 'open':
                try:
                    self._after_open_ok(row, result, event_id)
                except Exception:
                    _log.exception('复核开仓成交出错')
            return result
        finally:
            self._in_write = False

    # ------------------------------------------------------------------ 开仓结果核实（WP-02，仅真实模式）
    def _after_open_error(self, row, exc, event_id):
        """开仓写请求出了异常：拒单只看保证金；结果不明时按 clientOrderId 查一次单（约定 §3 E1-7）。"""
        hooks = self._hooks
        if hooks.hold_sink is None or type(exc).__name__ == 'RescueGuardError':
            return                                      # 应急通道的池、没装外包层的池；挡板拒绝不核实
        symbol = row.get('symbol') or _strategy_symbol(self._ctx_symbol)
        cid = row.get('client_order_id')
        verdict, code = classify_open_error(exc)
        if verdict == 'rejected':
            if code == -2019 or isinstance(exc, ccxt.InsufficientFunds):
                self._gate_event('margin_halt', symbol, 'symbol=%s cid=%s code=%s' % (
                    symbol, cid or '-', '-' if code is None else code))
                if hooks.margin_listener is not None:
                    try:
                        hooks.margin_listener(symbol, cid)
                    except Exception:
                        _log.exception('通知开仓许可保证金不足出错')
            return
        status, executed, read_error = None, None, None
        if not cid:
            result = 'no_client_order_id'
        else:
            try:
                answer = self.read_order(symbol, client_order_id=cid)
            except ccxt.OrderNotFound:
                result = 'not_found'
            except Exception as read_exc:
                result, read_error = 'read_failed', type(read_exc).__name__
            else:
                answer = answer if isinstance(answer, dict) else {}
                status = str(answer.get('status') or '').upper() or None
                executed = _to_float(answer.get('executedQty') or 0)
                executed = 0.0 if executed is None else executed
                if status == 'FILLED':
                    result = 'filled'
                elif executed > 0:
                    result = 'partially_filled'
                elif status in _NOT_FILLED_STATES:
                    result = 'not_filled'
                else:
                    result = 'open'
        detail = redact_text('cid=%s exc=%s code=%s verify=%s filled=%s status=%s' % (
            cid or '-', type(exc).__name__, '-' if code is None else code, result, _fmt(executed), status or '-'))
        verify_detail = detail if read_error is None else '%s read_error=%s' % (detail, read_error)
        if event_id is not None and self._ledger is not None:
            self._ledger.set_order_fields([event_id], {'verify_result': result,
                                                       'verify_detail': redact_text(verify_detail)[:300]})
        self._gate_event('open_outcome_unknown', symbol, detail)
        if result != 'not_filled':
            hooks.hold_sink(symbol, 'open_outcome_unknown', detail, cid, row.get('sent_ms'),
                            filled=result in ('filled', 'partially_filled'))

    def _after_open_ok(self, row, result, event_id):
        """开仓成功：成交数量与截断后的申请数量差半个步长以上时复查一次（约定 §3 E1-7）。不修改 result。"""
        hooks = self._hooks
        if hooks.hold_sink is None:
            return
        symbol = row.get('symbol') or _strategy_symbol(self._ctx_symbol)
        try:
            market_symbol = swap_symbol(symbol)
            step = float(self.raw.market(market_symbol)['precision']['amount'])
            trunc = float(self.raw.amount_to_precision(market_symbol, row['req_amount']))
        except Exception as exc:
            _log.warning('开仓成交复核：取不到 %s 的步长或截断数量（%s），这一笔不判', symbol, type(exc).__name__)
            return
        filled = _to_float(result.get('filled')) if isinstance(result, dict) else None
        status = result.get('status') if isinstance(result, dict) else None
        if status == 'closed' and filled is not None and abs(filled - trunc) < step * 0.5:
            return                                      # 一致：不写 verify_*
        cid = row.get('client_order_id')
        again_status, executed, read_error = None, None, None
        if not cid:
            read_error = 'no_client_order_id'
        else:
            try:
                answer = self.read_order(symbol, client_order_id=cid)
                answer = answer if isinstance(answer, dict) else {}
                again_status = str(answer.get('status') or '').upper() or None
                executed = _to_float(answer.get('executedQty') or 0)
                executed = 0.0 if executed is None else executed
            except Exception as exc:
                read_error = type(exc).__name__
        if read_error is None and again_status == 'FILLED' and abs(executed - trunc) < step * 0.5:
            if event_id is not None and self._ledger is not None:
                self._ledger.set_order_fields([event_id], {'verify_result': 'filled_confirmed'})
            return
        if read_error is not None or again_status not in _FINAL_ORDER_STATES:
            # 复查仍不是终态（或复查失败）：只记 pending，不写事件、不进暂停表；下一轮的数量核对兜底
            if event_id is not None and self._ledger is not None:
                self._ledger.set_order_fields([event_id], {
                    'verify_result': 'pending',
                    'verify_detail': redact_text('status=%s executed=%s' % (
                        again_status if read_error is None else 'read_failed:%s' % read_error,
                        _fmt(executed)))[:300]})
            return
        detail = redact_text('cid=%s req=%s trunc=%s filled=%s status=%s step=%s' % (
            cid or '-', _fmt(row.get('req_amount')), _fmt(trunc), _fmt(executed), again_status, _fmt(step)))
        if event_id is not None and self._ledger is not None:
            self._ledger.set_order_fields([event_id], {'verify_result': 'fill_mismatch',
                                                       'verify_detail': detail[:300]})
        self._gate_event('fill_mismatch', symbol, detail)
        hooks.hold_sink(symbol, 'fill_mismatch', detail, cid, row.get('sent_ms'), filled=True)

    # ------------------------------------------------------------------ 行情（两种模式都转发）
    def load_markets(self, reload=False, params={}):
        return self._call('load_markets', lambda: self.raw.load_markets(reload, params))

    def fetch_time(self, params={}):
        return self._call('fetch_time', lambda: self.raw.fetch_time(params))

    def fetch_ohlcv(self, symbol, timeframe='1m', since=None, limit=None, params={}):
        rows = self._call('fetch_ohlcv', lambda: self.raw.fetch_ohlcv(symbol, timeframe, since, limit, params))
        try:
            # WP-07：按墙上时间登记（与原代码 pd.Timestamp.now、假交易所同一个时钟来源，约定 E1-4 D-I-5）
            self._hooks.klines.note(_strategy_symbol(symbol), timeframe, rows, int(time.time() * 1000))
        except Exception:
            _log.exception('登记 K 线新鲜度出错')
        return rows                                     # 原样返回同一个对象

    def fetch_ticker(self, symbol, params={}):
        return self._call('fetch_ticker', lambda: self.raw.fetch_ticker(symbol, params))

    # ------------------------------------------------------------------ 账户读（演练：账簿回答）
    def fetch_positions(self, symbols=None, params={}):
        book = self._dry()
        if book is not None:
            return self._call('fetch_positions', lambda: book.fetch_positions(symbols, params))
        # 真实模式。D20：已在限频冷却期内，而且有本轮持仓快照：不发请求，由快照回答
        if self._rate.limited(self._now()):
            rows = self._positions_from_snapshot(symbols, 'rate_limited')
            if rows is not None:
                return rows
        # 遇到不是限频的网络错误（超时、5xx、连接重置）再试两次；只对读请求这样做
        delays = tuple(multi_cfg.POSITION_READ_RETRY_DELAYS_S)
        attempt = 0
        while True:
            try:
                return self._call('fetch_positions', lambda: self.raw.fetch_positions(symbols, params))
            except _RATE_ERRORS as exc:
                rows = self._positions_from_snapshot(symbols, type(exc).__name__)    # D20：原样
                if rows is not None:
                    return rows
                raise
            except ccxt.NetworkError as exc:            # D16：原样重试；用完之后不再直接抛，走下面的兜底
                if attempt < len(delays):
                    self._sleep(delays[attempt])
                    attempt += 1
                    continue
                return self._positions_fallback(symbols, exc)
            except Exception as exc:                    # WP-03：任何非限频异常（OperationFailed、BadResponse、鉴权……）
                return self._positions_fallback(symbols, exc)

    def _positions_fallback(self, symbols, exc):
        """WP-03（裁定 ③ 选 a）：读持仓失败时，本轮 120 秒内的快照可用就用快照；否则原异常原样抛出。

        真实模式、不是指令客户端、并且有币种上下文（轮前检查没有）时，抛出之前写一条 positions_read_failed。
        """
        rows = self._positions_from_snapshot(symbols, 'fallback:%s' % type(exc).__name__)
        if rows is not None:
            return rows
        if self.mode == 'live' and not self._non_blocking and self._ctx_symbol:
            self._gate_event('positions_read_failed', _strategy_symbol(self._ctx_symbol),
                             '%s no_snapshot' % type(exc).__name__)
        raise exc

    def _positions_from_snapshot(self, symbols, why):
        """D20：限频时由本轮持仓快照回答读持仓。返回 None = 不能用快照（照原样抛出 / 照原样发请求）。

        只用于真实模式里会等待的客户端（工作线程、轮前检查）；指令线程的客户端（non_blocking）从不使用。
        每一轮只记一条警告日志、写一条闸门事件 positions_from_snapshot。绝不抛异常。
        """
        try:
            if self.mode != 'live' or self._non_blocking or self._cycle_positions is None:
                return None
            rows, first = self._cycle_positions.answer(symbols, self._now())
            if rows is None:
                return None
            if first:
                _log.warning('限频（%s）：本轮读持仓改用轮前检查的账户持仓快照回答（D20）', why)
                if self._ledger is not None:
                    self._ledger.add_gate_event(
                        'positions_from_snapshot', symbol=_strategy_symbol(self._ctx_symbol),
                        detail=f'fetch_positions {why}', cycle_id=self._ctx_cycle_id)
            return rows
        except Exception:
            _log.exception('用本轮持仓快照回答读持仓出错')
            return None

    def fetch_balance(self, params={}):
        book = self._dry()
        if book is not None:
            return self._call('fetch_balance', lambda: book.fetch_balance(params))
        return self._call('fetch_balance', lambda: self.raw.fetch_balance(params))

    def fetch_orders(self, symbol=None, since=None, limit=None, params={}):
        book = self._dry()
        if book is not None:
            return self._call('fetch_orders', lambda: book.fetch_orders(symbol, since, limit, params))
        return self._call('fetch_orders', lambda: self.raw.fetch_orders(symbol, since, limit, params))

    def fetch_my_trades(self, symbol=None, since=None, limit=None, params={}):
        if self._dry() is not None:
            return self._call('fetch_my_trades', lambda: [])
        return self._call('fetch_my_trades', lambda: self.raw.fetch_my_trades(symbol, since, limit, params))

    def fetch_position_mode(self, symbol=None, params={}):
        if self._dry() is not None:
            return self._call('fetch_position_mode', lambda: {'hedged': True})
        return self._call('fetch_position_mode', lambda: self.raw.fetch_position_mode(symbol, params))

    # ------------------------------------------------------------------ 第二阶段只读包装（约定 §3 E1-3；全部 GET）
    def read_open_algo_orders(self):
        """交易所的条件单（原始行的列表）。演练：演练账簿回答（照账户读的口径记权重，不发请求）。"""
        book = self._dry()
        if book is not None:
            return self._call('read_open_algo_orders', book.open_algo_orders)

        def fetch():
            answer = self.raw.fapiPrivateGetOpenAlgoOrders({})
            if isinstance(answer, list):
                return answer
            if isinstance(answer, dict):
                for key in ('orders', 'data'):
                    if isinstance(answer.get(key), list):
                        return answer[key]
            return []
        return self._call('read_open_algo_orders', fetch)

    def read_open_orders(self):
        """交易所的普通挂单（原始行的列表）。演练：不发请求、不记权重，直接返回 []。"""
        if self._dry() is not None:
            return []
        return self._call('read_open_orders', lambda: self.raw.fapiPrivateGetOpenOrders({}))

    def read_position_risk(self):
        """V2 持仓风险（带 leverage、marginType）。演练不查：不发请求、不记权重，返回 None。"""
        if self._dry() is not None:
            return None
        return self._call('read_position_risk', lambda: self.raw.fapiPrivateV2GetPositionRisk({}))

    def read_multi_assets(self):
        """联合保证金开关（bool）。演练不查：返回 None。"""
        if self._dry() is not None:
            return None

        def fetch():
            answer = self.raw.fapiPrivateGetMultiAssetsMargin({})
            if not isinstance(answer, dict) or 'multiAssetsMargin' not in answer:
                raise ccxt.ExchangeError('multiAssetsMargin missing')
            value = answer['multiAssetsMargin']
            if isinstance(value, str):
                return value.strip().lower() == 'true'
            return bool(value)
        return self._call('read_multi_assets', fetch)

    def read_order(self, symbol, client_order_id=None, order_id=None):
        """查一张订单（原始行）；两个参数恰好给一个。查不到时抛 OrderNotFound（-2013）。演练：演练账簿回答。"""
        if (client_order_id is None) == (order_id is None):
            raise ValueError('read_order: give exactly one of client_order_id / order_id')
        book = self._dry()
        if book is not None:
            if client_order_id is not None:
                return book.order_by_client_id(symbol, client_order_id)
            return book.order_by_id(symbol, order_id)
        market_id = self.raw.market(swap_symbol(symbol))['id']
        if client_order_id is not None:
            request = {'symbol': market_id, 'origClientOrderId': client_order_id}
        else:
            request = {'symbol': market_id, 'orderId': order_id}
        return self._call('read_order', lambda: self.raw.fapiPrivateGetOrder(request))

    def read_income(self, income_type, start_ms, limit=1000):
        """资金流水（原始行的列表）。演练：不发请求、不记权重，返回 []。"""
        if self._dry() is not None:
            return []
        request = {'incomeType': income_type, 'startTime': int(start_ms), 'limit': int(limit)}
        return self._call('read_income', lambda: self.raw.fapiPrivateGetIncome(request))

    # ------------------------------------------------------------------ 写（演练：账簿回答，绝不转发）
    def _market_row(self, symbol, side, amount, params):
        params = params or {}
        position_side = str(params.get('positionSide') or '').upper() or None
        side = str(side).lower()
        return {'symbol': _strategy_symbol(symbol), 'side': side, 'position_side': position_side,
                'category': 'open' if (side, position_side) in _OPENING else 'close',
                'req_amount': _to_float(amount), 'ref_price': None,
                'client_order_id': params.get('clientOrderId')}

    def create_market_order(self, symbol, side, amount, price=None, params={}):
        book = self._dry()
        if book is not None:
            func = lambda: book.create_market_order(symbol, side, amount, price, params)
        else:
            func = lambda: self.raw.create_market_order(symbol, side, amount, price, params)
        return self._write('create_market_order', self._market_row(symbol, side, amount, params), func)

    def create_order(self, symbol, type, side, amount, price=None, params={}):
        book = self._dry()
        if str(type).lower() == 'market':
            # 经 create_order 下的市价单：按市价单记账（演练时也按市价单成交，不当成止损单）
            row = self._market_row(symbol, side, amount, params)
            if book is not None:
                func = lambda: book.create_market_order(symbol, side, amount, price, params)
            else:
                func = lambda: self.raw.create_order(symbol, type, side, amount, price, params)
            return self._write('create_order', row, func)
        row = {'symbol': _strategy_symbol(symbol), 'side': str(side).lower(),
               'position_side': str((params or {}).get('positionSide') or '').upper() or None,
               'category': 'stop_place', 'req_amount': _to_float(amount),
               'ref_price': _to_float((params or {}).get('stopPrice')),
               'client_order_id': (params or {}).get('clientOrderId')}
        if book is not None:
            func = lambda: book.create_stop_order(symbol, type, side, amount, price, params)
        else:
            func = lambda: self.raw.create_order(symbol, type, side, amount, price, params)
        return self._write('create_order', row, func)

    def cancel_order(self, id, symbol=None, params={}):
        row = {'symbol': _strategy_symbol(symbol), 'category': 'stop_cancel', 'exchange_order_id': str(id)}
        book = self._dry()
        if book is not None:
            func = lambda: book.cancel_order(id, symbol, params)
        else:
            func = lambda: self.raw.cancel_order(id, symbol, params)
        return self._write('cancel_order', row, func)


def _default_client_factory(with_keys):
    """和原代码 data_fetcher.py 里创建客户端的那一段完全一样；with_keys=False 时不放 apiKey / secret。"""
    from bit.config.bit_short_term_config import SHORT_TERM_CONFIG as cfg   # 只读取，不修改
    options = {
        'sandbox': False,
        'enableRateLimit': cfg['data_config']['rate_limit'],
        'options': {
            'defaultType': 'future',
            'recvWindow': cfg['data_config']['recv_window'],
        },
    }
    if with_keys:
        options['apiKey'] = cfg['api_key']
        options['secret'] = cfg['api_secret']
    return ccxt.binance(options)


class ExchangePool:
    """一组客户端 + 共用的限频状态、权重预算和（演练模式的）演练账簿。"""

    def __init__(self, mode, size, ledger, balance_provider, now_ms=None, client_factory=None):
        if mode not in ('dry', 'live'):
            raise ValueError(f'mode must be dry or live, got {mode!r}')
        self.mode = mode
        self.size = int(size)
        self._ledger = ledger
        self._now = now_ms or _real_now_ms
        self._factory = client_factory or _default_client_factory
        self.rate = RateLimitState()
        self.budget = WeightBudget(multi_cfg.WEIGHT_BUDGET_PER_MIN)
        self.hooks = PoolHooks()                    # 第二阶段：暂停表、保证金通知（E2 装上）、K 线登记
        self.markets_lock = threading.RLock()       # E1-12：刷新市场信息「换数据」时持有；指令线程取客户端前持有
        self.dry_book = None
        if mode == 'dry':
            self.dry_book = DryBook(os.path.join(multi_cfg.DRY_DATA_ROOT, 'dry_book.json'),
                                    balance_provider, self.price, self._amount_precision, self._market_min_cost,
                                    market_min_amount=self._market_min_amount)
        self._lock = threading.Lock()
        self._local = threading.local()
        self._clients = []
        self._next = 0
        self._cycle_positions = CyclePositions()    # D20：只有真实模式的客户端会用

    # ---- 给演练账簿用的四个函数：都在调用线程自己的客户端上执行 ----
    def price(self, ccxt_symbol):
        """最新成交价（真实行情）；在调用线程自己的客户端上取。失败时抛异常。"""
        return float(self.client_for_thread().fetch_ticker(ccxt_symbol)['last'])

    def _amount_precision(self, ccxt_symbol, amount):
        return float(self.client_for_thread().raw.amount_to_precision(ccxt_symbol, amount))

    def _market_min_cost(self, ccxt_symbol):
        market = self.client_for_thread().raw.market(ccxt_symbol)
        value = ((market.get('limits') or {}).get('cost') or {}).get('min')
        return float(value) if value is not None else None

    def _market_min_amount(self, ccxt_symbol):
        """合约的最小下单数量（limits.amount.min）；取不到是 None（演练账簿的开仓检查用，E1-8）。"""
        market = self.client_for_thread().raw.market(ccxt_symbol)
        value = ((market.get('limits') or {}).get('amount') or {}).get('min')
        return float(value) if value is not None else None

    # ---- 第二阶段：钩子与市场信息的读取（E1-3）----
    def kline_state(self, symbol) -> dict:
        """{周期: K 线新鲜度登记项}（转给 hooks.klines.state）。"""
        return self.hooks.klines.state(symbol)

    def clear_kline_state(self) -> None:
        self.hooks.klines.clear()

    def market_step(self, ccxt_symbol):
        """第一个客户端上这个合约的数量步长（market['precision']['amount']）；取不到是 None。不抛异常。"""
        try:
            clients = self._clients
            if not clients:
                return None
            value = clients[0].raw.market(swap_symbol(ccxt_symbol))['precision']['amount']
            return None if value is None else float(value)
        except Exception:
            return None

    # ---- 生命周期 ----
    def start(self):
        """创建 size 个客户端；第一个加载市场信息（只加载这一次），其余共用。"""
        with self._lock:
            if self._clients:
                return
            if self.size < 1:
                raise ValueError('pool size must be at least 1')
            with_keys = self.mode == 'live'
            clients = []
            for _ in range(self.size):
                raw = self._factory(with_keys)
                if not with_keys and (getattr(raw, 'apiKey', None) or getattr(raw, 'secret', None)):
                    raise RuntimeError('dry mode: the client factory returned a client that carries credentials')
                clients.append(PooledClient(raw, self.mode, self._ledger, self.budget, self.rate,
                                            dry_book=self.dry_book, now_ms=self._now,
                                            cycle_positions=self._cycle_positions, hooks=self.hooks))
            clients[0].load_markets()
            for other in clients[1:]:
                other.raw.set_markets_from_exchange(clients[0].raw)
            self._clients = clients

    def client_for_thread(self):
        """调用线程固定使用的客户端；线程数超过客户端数时报错。"""
        client = getattr(self._local, 'client', None)
        if client is not None:
            return client
        with self._lock:
            if not self._clients:
                raise RuntimeError('exchange pool is not started')
            if self._next >= len(self._clients):
                raise RuntimeError(f'exchange pool exhausted: more than {len(self._clients)} threads asked for a client')
            client = self._clients[self._next]
            self._next += 1
        self._local.client = client
        return client

    # ---- 本轮持仓快照（D20）----
    def set_cycle_positions(self, rows, now_ms):
        """调度器在轮前检查读到账户持仓之后调用：rows = fetch_positions() 的原始行，now_ms = 读到的时刻。

        只在真实模式下保存（演练模式的持仓读取由演练账簿回答，从不用快照）。绝不抛异常。
        """
        try:
            if self.mode == 'live':
                self._cycle_positions.set(rows, now_ms)
        except Exception:
            _log.exception('保存本轮持仓快照出错')

    def clear_cycle_positions(self):
        """一轮结束时调用。绝不抛异常。"""
        try:
            self._cycle_positions.clear()
        except Exception:
            _log.exception('清掉本轮持仓快照出错')

    # ---- 市场信息刷新（D23）----
    def refresh_markets(self):
        """在第一个客户端上重新取市场信息，再分给其余客户端。成功返回 True。

        分两段（约定 §3 E1-12，v1.2 D-S-4 做法 (a)）：
        - 取数据（不持锁）：经第一个客户端的 _call('load_markets', …)（权重名与权重都不变），照 ccxt 4.5.78
          load_markets(reload=True) 的顺序取 currencies、markets；只改 raw.options 里的辅助键，不动 markets、
          markets_by_id，网络请求期间旧的市场信息完好。失败 → 沿用原来的市场信息，返回 False。
        - 换数据（持 markets_lock，最多等 MARKETS_LOCK_WAIT_S 秒）：set_markets，再分给其余客户端；
          等不到锁（指令线程还在用交易所客户端）→ 这次不换（取到的数据丢掉），返回 False。
        正在限频冷却期内不发请求，返回 False。绝不抛异常。
        调度器在换日后的第一轮、定范围之前调用（此时工作线程都空闲）。
        """
        try:
            clients = self._clients
            if not clients:
                return False
            if self.rate.limited(self._now()):
                _log.warning('刷新市场信息：正在限频冷却期内，这次不刷新，沿用原来的市场信息')
                return False
            first = clients[0]
            raw = first.raw

            def fetch():
                try:
                    currencies = raw.fetch_currencies() if raw.has['fetchCurrencies'] is True else None
                    raw.options['cachedCurrencies'] = currencies
                    markets = raw.fetch_markets()
                finally:
                    if 'cachedCurrencies' in raw.options:
                        del raw.options['cachedCurrencies']
                return markets, currencies

            try:
                markets, currencies = first._call('load_markets', fetch)
            except Exception as exc:
                _log.warning('刷新市场信息失败，沿用原来的市场信息: %s', type(exc).__name__)
                return False
            if not self.markets_lock.acquire(timeout=multi_cfg.MARKETS_LOCK_WAIT_S):
                _log.warning('指令线程还在用交易所客户端，这次不换市场信息')
                return False
            try:
                raw.set_markets(markets, currencies)
                for other in clients[1:]:
                    other.raw.set_markets_from_exchange(raw)
            finally:
                self.markets_lock.release()
            _log.info('市场信息已刷新')
            return True
        except Exception as exc:
            _log.warning('刷新市场信息失败，沿用原来的市场信息: %s', type(exc).__name__)
            return False

    def has_market(self, ccxt_symbol):
        """'<BASE>/USDT:USDT' 存在、是 U 本位永续合约且在交易中。绝不抛异常。"""
        try:
            clients = self._clients
            if not clients:
                return False
            market = (clients[0].raw.markets or {}).get(swap_symbol(ccxt_symbol))
            return bool(market and market.get('swap') and market.get('linear') and market.get('active')
                        and market.get('quote') == 'USDT' and market.get('settle') == 'USDT')
        except Exception:
            return False

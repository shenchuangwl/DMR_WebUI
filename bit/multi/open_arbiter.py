# -*- coding: utf-8 -*-
"""BM-15 开仓许可（方案 12.5、13.3、13.4 节；契约 §9，决定 D1、D13、D15、D19）。

引擎里账户级的唯一把关点，只回答一个问题：「现在允许这个币新开一笔仓吗」。
开多还是开空、开多少、什么时候开，全部由原策略决定；本模块不看名单方向、分数，也不看 side（DV-02）。

检查顺序（先不过的先拒绝）：
  0 本轮自检结论                          self_check_failed
  1 设置文件（每次询问重新读）            settings_stale / settings_invalid / live_not_confirmed
  2 已解锁（D15）且开仓闸为「运行中」     gate_closed
  3 名单（每次询问重新读）                list_invalid / not_in_list
  4 没有限频                              rate_limited
  5 名额（名额紧张时先等入选更早的币）    no_slot / slot_wait_timeout
  6 总杠杆                                leverage_unknown / leverage_cap
  7 可用保证金（仅真实）                  margin_insufficient

第二阶段（约定 §3 E2-2、E2-5）新增：
- precheck(symbol)：检查 0–4 的只读版（不记事件、不加拦截次数、不等名额、不改解锁状态），给外包层 open_guard
  决定「这一次要不要做系统保护检查」；内部出错返回 None（外包层照常检查，偏保守）。
- 检查 7 可用保证金（仅真实模式）：本轮开始时读到的可用余额 − 本轮已批的保证金 < 这一笔的名义 / 交易所杠杆 → 拒绝；
  杠杆读不到或可用余额读不到不判；本轮开始时本程序已有持仓的币（反手）不判；不设任何缓冲比例（OD-01）。
  联合保证金开着时可用余额只取 USDT，账户里若有其他抵押资产，这一检查会比交易所严（只会少开）。
- note_insufficient_funds(symbol, cid)：池收到开仓的 -2019 / InsufficientFunds 时调用，本轮其余开仓一律拒绝。
- _approved_symbols 在 end_cycle 和 _reset_cycle 清空；_approved_notional、_approved_margin 只在 _reset_cycle
  （下一轮 begin_cycle）清空。两轮之间 _active=False，任何询问都被拒，残留额度不起作用。

- 判断和「记一笔已批准」在同一把锁里完成（条件变量用的也是这把锁）。
- 名额上限、杠杆上限、投入资金、单笔金额取本轮开始时的设置快照；每次询问重新读的只用来判断
  读不读得到、新不新鲜、周期是否合法、开仓闸和真实模式确认。
- 锁的顺序（契约 §13）：engine_lock → symbol_lock → 本模块的锁 → 演练账簿锁 → 账本锁。
  持有本模块的锁时只读桥接文件、调用 held_provider()、写账本，不拿前面两把锁。
- 公开方法都不抛异常；许可内部出错时按不允许处理（permit_error）。
- 导入时不导入 bit.config（契约 A1），不写文件，不起线程。
"""
import logging
import math
import threading
import time

_log = logging.getLogger(__name__)

SLOT_WAIT_TIMEOUT_S = 30        # 与 bit_multi_config.SLOT_WAIT_TIMEOUT_S 相同


def _real_now_ms():
    return int(time.time() * 1000)


def _num(value):
    """有限的数值 → float；其他（None、布尔、NaN、无穷、转不了的）→ None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _sym(symbol):
    """统一成策略写法 'XXX/USDT'（去掉 ':USDT'）。"""
    return str(symbol).split(':', 1)[0]


class OpenArbiter:
    """开仓许可。全进程一个实例，各工作线程共用。"""

    def __init__(self, mode, control_reader, rate_state, ledger, held_provider, now_ms=None,
                 slot_wait_timeout_s=None):
        # held_provider() -> set[str]：本程序此刻有持仓的币（D17）。它在本模块的锁里被调用，不能去拿 engine_lock / symbol_lock
        self.mode = mode
        self._reader = control_reader
        self._rate = rate_state
        self._ledger = ledger
        self._held_provider = held_provider
        self._now_ms = now_ms or _real_now_ms
        self._wait_s = self._resolve_wait_s(slot_wait_timeout_s)
        self._lock = threading.Lock()                       # 唯一的一把锁
        self._cond = threading.Condition(self._lock)
        self._armed = False                                 # D15：启动后读到过一次新鲜的「已停止」才算解锁
        self._blocked = False                               # 杠杆闸是否处于拦截状态
        self._gen = 0                                       # 轮次代号：begin_cycle 每次加一
        self._reset_cycle()
        try:
            self._blocked = ledger.get_state('leverage_blocked') == '1'     # 上次留下的状态，用来判断有没有变化
        except Exception:
            _log.exception('开仓许可：读取上次的杠杆拦截状态出错，按未拦截处理')
        self._set_states({'gate_armed': False})

    @staticmethod
    def _resolve_wait_s(value):
        try:
            if value is None:
                try:
                    from bit.config import bit_multi_config as cfg      # 延迟导入（A1）
                    value = cfg.SLOT_WAIT_TIMEOUT_S
                except Exception:
                    value = SLOT_WAIT_TIMEOUT_S
            value = float(value)
            return value if math.isfinite(value) and value >= 0 else float(SLOT_WAIT_TIMEOUT_S)
        except Exception:
            return float(SLOT_WAIT_TIMEOUT_S)

    def _reset_cycle(self):
        """回到「没有进行中的轮次」：任何询问都拒绝。调用方已持锁（构造时除外）。"""
        self._active = False
        self._cycle_id = None
        self._program = None
        self._model = None
        self._selfcheck_ok = False
        self._selfcheck_detail = ''
        self._snapshot_ok = False
        self._max_symbols = 0
        self._leverage_cap = None
        self._capital = None            # 本轮的总资金（begin_cycle 时定下，轮内不变）
        self._gross = None              # 本轮开始时的持仓总市值
        self._leverage = None
        self._pending = ()              # 本轮开始时没有持仓的币，按入选先后
        self._pending_index = {}
        self._done = set()
        self._approved_symbols = set()
        self._approved_notional = 0.0
        # 第二阶段 E2-5：可用保证金预检（仅真实模式）
        self._available = None          # 本轮开始时读到的可用余额
        self._leverage_of = {}          # {币: 交易所杠杆}（演练为空）
        self._approved_margin = 0.0     # 本轮已批准的开仓占用的保证金（名义 / 杠杆）
        self._margin_halt = None        # 本轮已有开仓被交易所以保证金不足拒绝：(币, cid)
        self._held_at_begin = frozenset()   # 本轮开始时本程序有持仓的币（反手不预检保证金）

    # ------------------------------------------------------------------ 小工具（都不抛异常）

    def _now(self):
        try:
            return int(self._now_ms())
        except Exception:
            return _real_now_ms()

    def _set_states(self, mapping):
        try:
            self._ledger.set_states(mapping)
        except Exception:
            _log.exception('开仓许可：写 engine_state 出错')

    def _event(self, reason, symbol=None, detail=None):
        try:
            self._ledger.add_gate_event(reason, symbol, detail, self._cycle_id)
        except Exception:
            _log.exception('开仓许可：写闸门事件出错')

    def _record_denial(self, reason, symbol, detail):
        """每一次拒绝：一条闸门事件 + 当日拦截次数加一。调用方已持锁。"""
        self._event(reason, symbol, detail)
        try:
            self._ledger.incr_state('denials_today')
        except Exception:
            _log.exception('开仓许可：累加 denials_today 出错')
        _log.info('开仓许可未通过 %s: %s（%s）', symbol, reason, detail)

    def _held(self):
        """本程序此刻有持仓的币；取不到时返回 None（名额检查按没有名额处理）。"""
        try:
            return {_sym(s) for s in self._held_provider()}
        except Exception:
            _log.exception('开仓许可：读取持仓币种出错')
            return None

    def _note_settings_locked(self, settings):
        """D15：读到一份格式正确、新鲜、开仓闸为「已停止」的设置，就解锁。调用方已持锁。"""
        if self._armed or settings is None:
            return
        if (getattr(settings, 'ok', False) is True and getattr(settings, 'fresh', False) is True
                and getattr(settings, 'gate', None) == 'stopped'):
            self._armed = True
            self._set_states({'gate_armed': True})
            _log.info('开仓许可：已读到「已停止」的开仓闸，解锁（D15）')

    def _set_blocked_locked(self, blocked, symbol, detail):
        """杠杆闸状态变化时写一条事件（允许→拦截、拦截→允许各一条）。调用方已持锁。"""
        if blocked == self._blocked:
            return
        self._blocked = blocked
        self._set_states({'leverage_blocked': blocked})
        self._event('leverage_block' if blocked else 'leverage_resume', symbol, detail)
        _log.info('杠杆闸%s：%s', '开始拦截' if blocked else '恢复允许', detail)

    # ------------------------------------------------------------------ 轮次

    def begin_cycle(self, cycle_id, program, model, selfcheck_ok: bool, selfcheck_detail: str,
                    account: dict, pending_order: list, settings) -> None:
        """一轮开始：记下自检结论、账户数字、设置快照和无持仓币的先后次序；更新杠杆闸状态。"""
        try:
            with self._cond:
                self._gen += 1
                self._reset_cycle()                         # 中途出错时停在「拒绝一切」的状态
                self._cycle_id = cycle_id
                self._program = program
                self._model = model
                self._selfcheck_ok = selfcheck_ok is True
                self._selfcheck_detail = str(selfcheck_detail or '')

                pending = []
                for item in (pending_order or ()):
                    symbol = _sym(item)
                    if symbol not in pending:
                        pending.append(symbol)
                self._pending = tuple(pending)
                self._pending_index = {s: i for i, s in enumerate(pending)}

                self._note_settings_locked(settings)
                snapshot_ok = settings is not None and getattr(settings, 'ok', False) is True
                trade_notional = None
                capital_set = None
                if snapshot_ok:
                    self._max_symbols = int(settings.max_symbols)
                    self._leverage_cap = _num(settings.leverage_cap)
                    # 轮初「是否在拦截」的杠杆闸标记仍按全局单笔金额算（约定 E2-10）：逐笔的总杠杆检查（检查 6）
                    # 本来就用原策略传来的 position_size，单币种金额在那里自然生效
                    trade_notional = _num(settings.trade_notional_usdt)
                    capital_set = _num(settings.capital_usdt)
                self._snapshot_ok = snapshot_ok

                # 第二阶段 E2-5：可用余额、各币交易所杠杆、本轮开始时有持仓的币
                if isinstance(account, dict):
                    self._available = _num(account.get('available'))
                    self._leverage_of = dict(account.get('leverage_of') or {})
                self._held_at_begin = frozenset(self._held() or ())

                # 总资金 = 账户权益；填了投入资金时取两者里较小的一个（DV-01）
                equity = None
                if isinstance(account, dict) and account.get('ok') is True:
                    equity = _num(account.get('equity'))
                    self._gross = _num(account.get('gross_notional'))
                if equity is not None:
                    self._capital = min(equity, capital_set) if capital_set is not None else equity

                # 杠杆闸状态：只有总资金算得出来时才更新；算不出来时保持上次的状态
                if (snapshot_ok and self._capital is not None and self._capital > 0 and self._gross is not None
                        and self._leverage_cap is not None and trade_notional is not None):
                    self._leverage = self._gross / self._capital
                    blocked = (self._gross + trade_notional) / self._capital > self._leverage_cap
                    detail = 'leverage=%.4f gross=%.4f capital=%.4f cap=%g' % (
                        self._leverage, self._gross, self._capital, self._leverage_cap)
                    self._set_states({'leverage': self._leverage, 'leverage_blocked': blocked,
                                      'capital_basis': self._capital, 'gross_notional': self._gross})
                    self._set_blocked_locked(blocked, None, detail)

                self._active = True
                self._cond.notify_all()
        except Exception:
            _log.exception('开仓许可：begin_cycle 出错，本轮不批准任何开仓')

    def mark_done(self, symbol) -> None:
        """这个币本轮处理完了（不论结果）。排在它后面等名额的币据此继续。"""
        try:
            with self._cond:
                self._done.add(_sym(symbol))
                self._cond.notify_all()
        except Exception:
            _log.exception('开仓许可：mark_done 出错')

    def end_cycle(self) -> None:
        """一轮结束：之后的询问一律拒绝；已批准的开仓此时都已落到持仓记录上（或没有成交），不再占名额。"""
        try:
            with self._cond:
                self._active = False
                self._approved_symbols = set()
                self._pending = ()
                self._pending_index = {}
                self._done = set()
                self._cond.notify_all()
        except Exception:
            _log.exception('开仓许可：end_cycle 出错')

    def note_settings(self, settings) -> None:
        """把一次设置读取结果交给 D15 的解锁判断（只可能把「未解锁」变成「已解锁」，不影响其他检查）。"""
        try:
            with self._cond:
                self._note_settings_locked(settings)
        except Exception:
            _log.exception('开仓许可：note_settings 出错')

    def note_insufficient_funds(self, symbol, cid) -> None:
        """池收到开仓的 -2019 / InsufficientFunds（约定 E2-5）：本轮在进行中时记下，本轮其余开仓一律拒绝。

        不写事件（池已写 margin_halt）；换轮时由 _reset_cycle 清掉。不抛异常。"""
        try:
            with self._cond:
                if self._active:
                    self._margin_halt = (_sym(symbol), cid)
        except Exception:
            _log.exception('开仓许可：note_insufficient_funds 出错')

    def precheck(self, symbol):
        """检查 0–4 的只读版（约定 E2-2，v1.1 I-M4）：返回第一个不通过的 (原因码, 说明)，都通过返回 None。

        与 _ask 的区别：不调用 _note_settings_locked（不改解锁状态）、不写事件、不加 denials_today、不等名额、
        不判名额和总杠杆。symbol 为 None（币种写法不对）→ None，交给后面的检查与原许可去拒（permit_error）。
        内部出错 → 记日志、返回 None（于是外包层照常检查，偏保守的一侧）。"""
        if symbol is None:
            return None
        try:
            with self._cond:
                return self._checks_0_to_4(_sym(symbol), note=False)
        except Exception:
            _log.exception('开仓许可：precheck 出错，按「检查 0–4 通过」交给外包层')
            return None

    def status(self) -> dict:
        """当前数字。capital_basis / gross_notional / leverage 是本轮开始时的值，算不出来时为 None。"""
        try:
            with self._cond:
                held = self._held()
                return {
                    'leverage': self._leverage,
                    'leverage_blocked': self._blocked,
                    'slots_used': None if held is None else len(held | self._approved_symbols),
                    'slots_max': self._max_symbols if self._snapshot_ok else None,
                    'capital_basis': self._capital,
                    'gross_notional': self._gross,
                    'approved_notional': self._approved_notional,
                    'gate_armed': self._armed,
                }
        except Exception:
            _log.exception('开仓许可：status 出错')
            return {'leverage': None, 'leverage_blocked': self._blocked, 'slots_used': None, 'slots_max': None,
                    'capital_basis': None, 'gross_notional': None, 'approved_notional': None,
                    'gate_armed': self._armed}

    # ------------------------------------------------------------------ 许可

    def permit_for(self, symbol):
        """返回给原策略的开仓许可回调：open_permit(symbol, side, notional_usdt, info) -> (bool, str)。"""
        bound = _sym(symbol) if isinstance(symbol, str) and symbol else None     # 不是币种写法：一律 permit_error

        def open_permit(symbol=None, side=None, notional_usdt=None, info=None):
            # side 和 info 不参与任何判断（DV-02）
            return self._permit(bound, symbol, notional_usdt)

        return open_permit

    def _permit(self, bound, asked, notional_usdt):
        try:
            if bound is None or _sym(asked) != bound:
                with self._cond:
                    self._record_denial('permit_error', bound, 'symbol_mismatch: %s' % (asked,))
                return False, 'permit_error'
            return self._ask(bound, _num(notional_usdt))
        except Exception as exc:
            _log.exception('开仓许可内部出错，按不允许处理: %s', bound)
            try:
                with self._cond:
                    self._record_denial('permit_error', bound, type(exc).__name__)
            except Exception:
                pass
            return False, 'permit_error'

    def _ask(self, symbol, notional):
        with self._cond:
            gen = self._gen
            denial = self._checks_0_to_4(symbol)
            if denial is None:
                waited, denial = self._wait_for_turn(symbol, gen)
                if denial is None and waited:
                    denial = self._checks_0_to_4(symbol)    # 等待时放开过锁：设置、名单、限频重新看一遍
            if denial is None:
                denial = self._check_slots(symbol)
            if denial is None:
                denial = self._check_leverage(symbol, notional)
            need = None
            if denial is None:
                denial, need = self._check_margin(symbol, notional)
            if denial is None:
                self._approved_symbols.add(symbol)
                self._approved_notional += notional
                if need is not None:
                    self._approved_margin += need
                return True, ''
            self._record_denial(denial[0], symbol, denial[1])
            return False, denial[0]

    def _checks_0_to_4(self, symbol, note=True):
        """返回 None（都通过）或 (原因码, 说明)。调用方已持锁。

        note=False（precheck 用）：不调用 _note_settings_locked，读到「已停止」也不解锁。"""
        # 0 本轮自检
        if not self._active:
            return 'self_check_failed', 'no_active_cycle'
        if not self._selfcheck_ok:
            return 'self_check_failed', self._selfcheck_detail or 'unknown'

        # 1 设置：现在重新读
        try:
            settings = self._reader.read_settings()
        except Exception:
            _log.exception('开仓许可：读设置出错')
            settings = None
        if note:
            self._note_settings_locked(settings)
        if settings is None or getattr(settings, 'ok', False) is not True:
            return 'settings_stale', str(getattr(settings, 'problem', None) or 'unreadable')
        if getattr(settings, 'fresh', False) is not True:
            return 'settings_stale', 'not_fresh'
        if not self._snapshot_ok:       # 本轮开始时没有可用的设置：名额、杠杆上限无从取值
            return 'settings_stale', 'cycle_snapshot_not_ok'
        if getattr(settings, 'timeframes_valid', False) is not True:
            return 'settings_invalid', 'timeframes=%s|%s' % (
                getattr(settings, 'timeframe_short', None), getattr(settings, 'timeframe_long', None))
        if self.mode != 'dry' and getattr(settings, 'live_confirm', False) is not True:
            return 'live_not_confirmed', None

        # 2 已解锁并且开仓闸为「运行中」
        if not self._armed:
            return 'gate_closed', 'not_armed'
        if getattr(settings, 'gate', None) != 'running':
            return 'gate_closed', 'gate=%s' % (getattr(settings, 'gate', None),)

        # 3 名单：现在重新读
        now = self._now()
        try:
            watchlist = self._reader.read_watchlist()
            usable = watchlist.usable(now) is True
        except Exception:
            _log.exception('开仓许可：读名单出错')
            watchlist, usable = None, False
        if not usable:
            return 'list_invalid', 'problem=%s fresh=%s valid=%s business_date=%s' % (
                getattr(watchlist, 'problem', 'unreadable'), getattr(watchlist, 'fresh', None),
                getattr(watchlist, 'valid', None), getattr(watchlist, 'business_date', None))
        if watchlist.contains(symbol) is not True:
            return 'not_in_list', None

        # 4 限频
        try:
            limited = bool(self._rate.limited(now))
        except Exception:
            _log.exception('开仓许可：读限频状态出错，按限频处理')
            limited = True
        if limited:
            return 'rate_limited', None
        return None

    def _wait_for_turn(self, symbol, gen):
        """名额紧张时，等入选比它早的币都处理完。返回 (是否等待过, None 或拒绝)。调用方已持锁。"""
        index = self._pending_index.get(symbol)
        if not index:                   # 不在本轮的无持仓币里（第一组的反手，D19），或者排在最前面
            return False, None
        held = self._held()
        if held is None:
            return False, None          # 交给名额检查去拒绝
        free = self._max_symbols - len((held | self._approved_symbols) - {symbol})
        not_done = sum(1 for s in self._pending if s not in self._done)
        if free >= not_done:
            return False, None
        ahead = self._pending[:index]
        deadline = time.monotonic() + self._wait_s
        waited = False
        while True:
            if self._gen != gen or not self._active:
                return True, ('slot_wait_timeout', 'cycle_ended')
            left = [s for s in ahead if s not in self._done]
            if not left:
                return waited, None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True, ('slot_wait_timeout', 'waiting_for=%s' % ','.join(left[:5]))
            self._cond.wait(remaining)
            waited = True

    def _check_slots(self, symbol):
        """5 名额：已占 = 有持仓记录的币 ∪ 本轮已批准的币，去掉自己。调用方已持锁。"""
        held = self._held()
        if held is None:
            return 'no_slot', 'held_unknown'
        used = len((held | self._approved_symbols) - {symbol})
        if used < self._max_symbols:
            return None
        return 'no_slot', 'slots_used=%d max=%d' % (used, self._max_symbols)

    def _check_leverage(self, symbol, notional):
        """6 总杠杆：（本轮开始时的总市值 + 本轮已批准 + 这一笔）/ 总资金 不超过上限。调用方已持锁。"""
        capital, gross, cap = self._capital, self._gross, self._leverage_cap
        if capital is None or capital <= 0 or gross is None or cap is None:
            return 'leverage_unknown', 'capital=%s gross=%s' % (capital, gross)
        if notional is None or notional <= 0:
            return 'leverage_unknown', 'notional_invalid'
        total = gross + self._approved_notional + notional
        if total / capital > cap:
            detail = 'gross=%.4f approved=%.4f notional=%.4f capital=%.4f cap=%g' % (
                gross, self._approved_notional, notional, capital, cap)
            self._set_blocked_locked(True, symbol, detail)
            return 'leverage_cap', detail
        return None

    def _check_margin(self, symbol, notional):
        """7 可用保证金（约定 E2-5，仅真实模式）。返回 (None 或 (原因码, 说明), 这一笔要占的保证金或 None)。调用方已持锁。

        不判的情形：演练；本轮开始时本程序已有持仓的币（反手：刚平掉那笔释放的保证金不在轮前的可用余额里，
        预检会比交易所严，只靠 -2019 之后的本轮停开）；交易所杠杆读不到；可用余额读不到。不设缓冲比例（OD-01）。"""
        if self.mode != 'live':
            return None, None
        if self._margin_halt is not None:
            return ('margin_insufficient', 'after_margin_halt cid=%s' % (self._margin_halt[1] or '-',)), None
        if symbol in self._held_at_begin:
            return None, None
        leverage, available = _num(self._leverage_of.get(symbol)), self._available
        if leverage is None or leverage <= 0 or available is None:
            return None, None
        need = notional / leverage
        if available - self._approved_margin < need:
            return ('margin_insufficient', 'need=%.10g available=%.10g approved_margin=%.10g leverage=%.10g' % (
                need, available, self._approved_margin, leverage)), None
        return None, need

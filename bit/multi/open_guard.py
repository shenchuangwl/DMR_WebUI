# -*- coding: utf-8 -*-
"""第二阶段开仓前系统保护外包层（约定 §3 E2：E2-1 … E2-4、E2-6）。

两个类：
- HoldStore：暂停表（engine_state.open_holds）。「该币暂停新开」的清单，引擎重启后仍有效；只拦新开，
  不影响已有持仓的止损与平仓。一个币可以因几个原因同时暂停，每个原因一项、各自解除。
- OpenGuard：把开仓许可 OpenArbiter.permit_for(symbol) 给出的回调包一层（wrap）。原许可的检查 0–4 都会通过时
  （原许可预检 precheck），先做系统保护检查 ⓪–⑤，全部通过才交给原许可；原许可本来就会拒的时段照原样交给原许可，
  记原来的原因码（v1.1 I-M4）。主控裁定 R-2 的竞态补丁：预检说会拒、原许可却批了时，外包层照常检查。
  另做轮前核对（reconcile）：交易所挂单 / 条件单核对、止损缺失、数量核对、账户设置后处理、暂停表自动解除。

检查顺序（_check，先不过的先拒；都过才问原许可）：
  ⓪ 本轮状态没就绪                        guard_error（guard_cycle_not_ready）
  ① 暂停表里有这个币                      open_hold
  ② 模型一，本轮未记录仓位里有这个币      untracked_position
  ③ 本轮这个币的 K 线有过期的周期          data_stale
  ④ 真实模式且设了期望值：杠杆、保证金模式、联合保证金不符或读不到   leverage_mismatch
  ⑤ 交易所下单规则（只拦确定会被交易所拒绝的）                        exchange_rule
  任何一项抛异常                          guard_error

- 只拦新开、记录、告警、展示、对账：不撤单、不补挂止损、不平仓、不改数量、不提高金额、不改交易所账户设置；
  新加的交易所请求全部是 GET（read_open_algo_orders、read_open_orders、read_position_risk、read_multi_assets、
  read_order），都经 PooledClient 的显式方法。
- 演练模式：暂停表不进新项（§0.3 补决定 2）；④ 不判；账户设置「演练不查」。
- 导入约定同 open_arbiter.py：模块顶部不导入 bit.config（契约 A1），常量在构造函数里延迟导入、导不进来用同值字面量；
  导入时不写文件、不起线程。调度器模块里的状态文件函数用 importlib 在函数里取（同 commands.py）。
- 锁的位置：开仓许可的锁之后、演练账簿锁之前。本模块两把锁：OpenGuard 的本轮状态锁（只做赋值和字典查找）、
  HoldStore 的锁（锁里只调账本）；两把锁不嵌套，也不在持有它们时去拿开仓许可的锁。
"""
import glob
import importlib
import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN

from ccxt.base.errors import DDoSProtection, InvalidOrder, OrderNotFound, RateLimitExceeded

from bit.multi.control_reader import to_ccxt_symbol
from bit.multi.dry_run import swap_symbol
from bit.multi.open_arbiter import _sym
from bit.multi.redact import redact_text

_log = logging.getLogger('bit.multi.open_guard')

# 与 bit_multi_config 里的同名常量相同（构造时延迟导入；导不进来时用这里的值）
OPEN_VERIFY_NOT_FOUND_GRACE_S = 60
HOLD_CLEAN_CYCLES = 2
STOP_RECORD_RACE_MS = 2000

_SIDES = ('long', 'short')
_NOT_FILLED_STATES = ('CANCELED', 'EXPIRED', 'REJECTED', 'EXPIRED_IN_MATCH')
_ITEM_FIELDS = ('filled', 'clean_cycles', 'checks', 'ref_ids')      # update_item 只改这几个
_RATE_ERRORS = (DDoSProtection, RateLimitExceeded)


def _real_now_ms():
    return int(time.time() * 1000)


def _num(value):
    """有限的数值 → float；其他（None、布尔、NaN、无穷、转不了的）→ None。numpy 标量照样转。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _int_or_none(value):
    number = _num(value)
    return None if number is None else int(number)


def _fmt(value):
    """明细里的值：数字 %.10g，布尔 true/false，空值 '-'。"""
    if value is None:
        return '-'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    number = _num(value)
    if number is not None:
        return '%.10g' % number
    return str(value)


def _flag(value):
    """交易所回的布尔字段（true/false 或 'true'/'false'）→ bool；认不出来是 None。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ('true', 'false'):
        return value.strip().lower() == 'true'
    return None


def _utc(ms):
    try:
        return datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    except Exception:
        return '-'


def _dispatcher_module():
    """调度器模块（state_dir、read_json_tolerant 等）。用到时才导入：它会导入 bit.config。"""
    return importlib.import_module('bit.multi.dispatcher')


def _symbol_from_safe(safe):
    """文件名里的 'CYS_USDT' → 'CYS/USDT'；不是这种写法返回 None（与调度器的同名函数同一规则）。"""
    if not safe.endswith('_USDT'):
        return None
    base = safe[:-len('_USDT')]
    if not base or not base.isalnum():
        return None
    return base + '/USDT'


def _ledger_errors(ledger):
    """账本本进程累计的错误次数（EngineLedger.errors）；取不到（替身账本没有这个属性）返回 None。"""
    try:
        value = getattr(ledger, 'errors', None)
    except Exception:
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _read_state(ledger, key, tries=2):
    """(读成功, 值)。EngineLedger.get_state 经 _run 吞掉一切异常、返回 None，与「键不存在」分不开（修复第 1 轮
    E2-S-1）。这里：读到非空值一定是从账本里读出来的，算成功；读到 None 时，读之前记下的账本错误次数增加了
    （或 get_state 抛异常）就算这一次读失败、再试，没增加才算「键不存在」。共试 tries 次（缺省 = 重试一次）。"""
    for attempt in range(tries):
        before = _ledger_errors(ledger)
        try:
            raw = ledger.get_state(key)
        except Exception as exc:
            _log.warning('读取 engine_state.%s 出错（第 %d 次）: %s', key, attempt + 1, type(exc).__name__)
            continue
        if raw is not None:
            return True, raw
        after = _ledger_errors(ledger)
        if before is not None and after is not None and after > before:
            _log.warning('读取 engine_state.%s 出错（第 %d 次；账本错误次数 %d → %d）', key, attempt + 1, before, after)
            continue
        return True, None
    return False, None


# ====================================================================================================== 暂停表

class HoldStore:
    """暂停表（约定 §3 E2-1、§2.2 open_holds）。全部方法在一把锁里；锁里只调账本。
    公开方法不抛异常，get 除外：get 出错时抛出，由外包层第 ① 项按 guard_error 拒绝（不得改成出错返回 None，
    那样读不了暂停表时第 ① 项会静默放行）。"""

    def __init__(self, ledger, now_ms=None):
        self._ledger = ledger
        self._now_ms = now_ms or _real_now_ms
        self._lock = threading.Lock()
        self.rebuilt = False            # 启动时 open_holds 读不出来、按空表重建（v1.1 m1）
        self._table = {}                # {'XXX/USDT': [项, …]}（按先后）
        read_ok, raw = _read_state(ledger, 'open_holds')
        if not read_ok:
            # 修复第 1 轮 E2-S-1：读取出错（重试一次仍出错）与「解析不了」同样处理——按空表开始、rebuilt=True、
            # 写 open_holds_unreadable（raw_len=-1 表示读取出错、没有拿到内容），随后照约定 persist 一次
            self.rebuilt = True
            try:
                ledger.add_gate_event('open_holds_unreadable', None, 'raw_len=-1', None)
            except Exception:
                _log.exception('暂停表：写 open_holds_unreadable 事件出错')
            _log.error('暂停表：读取 engine_state.open_holds 出错（重试一次仍出错），按空表开始；'
                       '之前暂停的币需要人工核对')
        elif raw is not None:
            table, ok = self._parse(raw)
            self._table = table
            if not ok:
                self.rebuilt = True
                try:
                    ledger.add_gate_event('open_holds_unreadable', None, 'raw_len=%d' % len(str(raw)), None)
                except Exception:
                    _log.exception('暂停表：写 open_holds_unreadable 事件出错')
                _log.error('暂停表：engine_state.open_holds 不是合法的 JSON 对象（长度 %d），已按能读出的部分重建',
                           len(str(raw)))
        with self._lock:
            self._persist_locked()      # 无论如何写一次：让 open_holds 的更新时间晚于本次启动（内核才采信）

    # ---- 内部 ----

    def _now(self):
        try:
            return int(self._now_ms())
        except Exception:
            return _real_now_ms()

    def _parse(self, raw):
        """(表, 是否完整读出)。整体不是 JSON 对象 → ({}, False)；个别项读不出来 → 丢掉那一项、(…, False)。"""
        try:
            data = json.loads(raw)
        except Exception:
            return {}, False
        if not isinstance(data, dict):
            return {}, False
        table, ok = {}, True
        now = self._now()
        for key, entry in data.items():
            items = entry.get('items') if isinstance(entry, dict) else None
            if not isinstance(key, str) or not key or not isinstance(items, list):
                ok = False
                continue
            clean = []
            for item in items:
                one = self._clean_item(item, now)
                if one is None:
                    ok = False
                    continue
                clean.append(one)
            if clean:
                table[_sym(key)] = clean
        return table, ok

    @staticmethod
    def _clean_item(item, now):
        if not isinstance(item, dict) or not isinstance(item.get('reason'), str) or not item.get('reason'):
            return None
        refs = item.get('ref_ids')
        since = _int_or_none(item.get('since_ms'))
        return {'reason': item['reason'], 'since_ms': since if since is not None else now,
                'detail': str(item.get('detail') or ''),
                'cid': None if item.get('cid') is None else str(item.get('cid')),
                'sent_ms': _int_or_none(item.get('sent_ms')),
                'ref_ids': [str(x) for x in refs if x is not None] if isinstance(refs, list) else [],
                'filled': item.get('filled') is True,
                'clean_cycles': _int_or_none(item.get('clean_cycles')) or 0,
                'checks': _int_or_none(item.get('checks')) or 0}

    def _doc_locked(self):
        return {symbol: {'since_ms': items[0]['since_ms'], 'items': [dict(i, ref_ids=list(i['ref_ids'])) for i in items]}
                for symbol, items in sorted(self._table.items()) if items}

    def _persist_locked(self):
        try:
            self._ledger.set_state('open_holds', self._doc_locked())
        except Exception:
            _log.exception('暂停表：写 engine_state.open_holds 出错')

    def _cleared_event(self, symbol, item, by, after_cycles, operator):
        try:
            self._ledger.add_gate_event('open_hold_cleared', symbol, 'reason=%s by=%s after_cycles=%d operator=%s' % (
                item['reason'], by, int(after_cycles or 0), operator or '-'), None)
        except Exception:
            _log.exception('暂停表：写 open_hold_cleared 事件出错')

    # ---- 对外 ----

    def get(self, symbol):
        """这个币的暂停项（副本）{'since_ms', 'items'}；没有是 None。symbol 两种写法都认。
        出错时抛出（本类唯一会抛的公开方法）：外包层第 ① 项据此按 guard_error 拒绝。"""
        try:
            with self._lock:
                items = self._table.get(_sym(symbol))
                if not items:
                    return None
                return {'since_ms': items[0]['since_ms'], 'items': [dict(i, ref_ids=list(i['ref_ids'])) for i in items]}
        except Exception:
            _log.exception('暂停表：get 出错')
            raise

    def all(self):
        """整张表的副本 {币: {'since_ms', 'items'}}。"""
        try:
            with self._lock:
                return self._doc_locked()
        except Exception:
            _log.exception('暂停表：all 出错')
            return {}

    def put(self, symbol, reason, detail, *, cid=None, sent_ms=None, ref_ids=(), filled=False) -> bool:
        """新增一项返回 True；同原因已有项 → 只把新单号并进去、clean_cycles 归 0，返回 False。每次改动都写账本。"""
        try:
            key = _sym(symbol)
            refs = [str(x) for x in (ref_ids or ()) if x is not None]
            with self._lock:
                items = self._table.setdefault(key, [])
                for item in items:
                    if item['reason'] == reason:
                        for ref in refs:
                            if ref not in item['ref_ids']:
                                item['ref_ids'].append(ref)
                        item['clean_cycles'] = 0
                        self._persist_locked()
                        return False
                items.append({'reason': str(reason), 'since_ms': self._now(), 'detail': str(detail or '')[:500],
                              'cid': None if cid is None else str(cid), 'sent_ms': _int_or_none(sent_ms),
                              'ref_ids': refs, 'filled': filled is True, 'clean_cycles': 0, 'checks': 0})
                self._persist_locked()
            _log.warning('暂停表：%s 暂停新开（%s）', key, reason)
            return True
        except Exception:
            _log.exception('暂停表：put 出错 %s %s', symbol, reason)
            return False

    def update_item(self, symbol, reason, **fields) -> None:
        """只改 filled / clean_cycles / checks / ref_ids；不写账本（调用方改完一批后 persist()）。"""
        try:
            with self._lock:
                for item in self._table.get(_sym(symbol)) or []:
                    if item['reason'] != reason:
                        continue
                    for name in _ITEM_FIELDS:
                        if name not in fields:
                            continue
                        value = fields[name]
                        if name == 'filled':
                            item[name] = value is True
                        elif name == 'ref_ids':
                            item[name] = [str(x) for x in (value or ()) if x is not None]
                        else:
                            item[name] = int(value)
                    return
        except Exception:
            _log.exception('暂停表：update_item 出错 %s %s', symbol, reason)

    def clear_item(self, symbol, reason, by, after_cycles=0):
        """解除这个币的一项。返回删掉的项（副本）；没有这一项是 None。写账本、写一条 open_hold_cleared。"""
        try:
            key = _sym(symbol)
            with self._lock:
                items = self._table.get(key) or []
                for index, item in enumerate(items):
                    if item['reason'] == reason:
                        removed = items.pop(index)
                        if not items:
                            self._table.pop(key, None)
                        self._persist_locked()
                        self._cleared_event(key, removed, by, after_cycles, None)
                        break
                else:
                    return None
            _log.info('暂停表：%s 的 %s 已解除（%s）', key, reason, by)
            return dict(removed, ref_ids=list(removed['ref_ids']))
        except Exception:
            _log.exception('暂停表：clear_item 出错 %s %s', symbol, reason)
            return None

    def clear(self, symbol, by, operator=None):
        """整个币解除（人工解除用）。返回删掉的 {'since_ms', 'items'}；这个币不在表里是 None。每删一项写一条事件。"""
        try:
            key = _sym(symbol)
            with self._lock:
                items = self._table.pop(key, None)
                if not items:
                    return None
                self._persist_locked()
                for item in items:
                    self._cleared_event(key, item, by, item.get('clean_cycles') or 0, operator)
            _log.info('暂停表：%s 整个解除（%s，操作员 %s）', key, by, operator or '-')
            return {'since_ms': items[0]['since_ms'], 'items': [dict(i, ref_ids=list(i['ref_ids'])) for i in items]}
        except Exception:
            _log.exception('暂停表：clear 出错 %s', symbol)
            return None

    def persist(self) -> None:
        try:
            with self._lock:
                self._persist_locked()
        except Exception:
            _log.exception('暂停表：persist 出错')


# ====================================================================================================== 外包层

class _Known:
    """轮前核对第 2 步：引擎状态目录里的止损记录。"""

    def __init__(self):
        self.live_ids = set()           # 各记录的 binance_stop_order_id（不为空的）
        self.live_map = {}              # 单号 → 币
        self.pending = {}               # 待撤单号 → (币, 方向)
        self.held = []                  # has_position 为真的记录：(路径, 币, 方向, 止损单号, 止损价, 文件修改时刻 ms)
        # 主控裁定 §10 R-17 ②（修复第 2 轮 E2-S-3）：本轮不可信的币 = 止损记录读不出来的币 ∪ 止损记录修改时刻
        # ≥ orders.read_ms − STOP_RECORD_RACE_MS 的币（挂单快照早于这次扫描，其间可能平仓 / 换止损）。
        # 修复第 3 轮 E2-R2-1（§10 R-19 ①）：「读不出来」只算连续第 1 轮的（OpenGuard._unreadable_rounds）
        self.untrusted = set()


class OpenGuard:
    """开仓前系统保护外包层（约定 §3 E2）。全进程一个实例。"""

    def __init__(self, mode, program, pool, ledger, holds, now_ms=None, *, arbiter=None, cid_prefixes=()):
        # arbiter：给原许可预检（v1.1 I-M4）；cid_prefixes：引擎在途单的 clientOrderId 前缀（v1.1 m8；运行时就是
        # ('DMR12_SHORT_', 'DMR6_LONG_')，由入口按 STRATEGY_ID_* 常量拼出）
        self.mode = mode
        self.program = program
        self.pool = pool
        self.ledger = ledger
        self.holds = holds
        self._arbiter = arbiter
        self.cid_prefixes = tuple(str(p) for p in (cid_prefixes or ()) if p)
        self._now_ms = now_ms or _real_now_ms
        self._grace_s, self._clean_cycles, self._race_ms = self._resolve_constants()
        self._lock = threading.Lock()   # 本轮状态（只做赋值和字典查找）
        # ---- 本轮状态（begin_cycle 赋值，end_cycle 清掉；v1.2 D-S-9）
        self._cycle_ready = False
        self._cycle_id = None
        self._model = None
        self._untracked = {}            # {币: {方向: 张数}}
        self._config = None             # 本轮账户设置读取结果（read_account_config）
        self._expected = (None, None, None)     # (expected_leverage_max, expected_margin_mode, expected_multi_assets)
        # ---- 跨轮状态（内存；需要的从 engine_state 接上）
        self._read_fail = {'algo': 0, 'normal': 0}
        self._suspect_written = False
        self._qty_bad = set()           # 上一轮数量不一致的（币, 方向）
        self._last_step = {}            # （币, 方向）→ 上一次核对用的步长（v1.1 I-m16）
        self._last_config_status = None
        self._algo_verified = False
        self._verified_unknown = False  # 构造时 algo_id_verified 读取出错（修复第 1 轮 E2-S-1）：之后再读一次
        self._verified_pending = None   # 本进程自证成功、还没确认 / 写进账本的 algo_id_verified 值
        self._prev_stop_missing = []
        self._prev_orders = None
        read_ok, raw = _read_state(ledger, 'algo_id_verified')
        if read_ok:
            self._algo_verified = raw is not None
        else:
            self._verified_unknown = True
            _log.error('外包层：读取 engine_state.algo_id_verified 出错（重试一次仍出错），先按未核实处理；'
                       '之后每轮轮前核对再读，写这个键之前先确认账本里没有它')
        self._prev_stop_missing = self._state_json('stop_missing', list) or []
        self._prev_orders = self._state_json('exchange_orders', dict)
        # 修复第 1 轮 E2-C-2 / E2-S-2 B（v1.2 D-S-1）：上一份外来条件单是在哪个 mapping 下判的。只在条件单读成功、
        # 第 4 步跑完时更新为本轮 mapping；条件单读失败沿用上一轮的项时不变。engine_state.exchange_orders 的写法不动
        self._algo_reported_mapping = (self._prev_orders or {}).get('mapping')
        # 修复第 2 轮 E2-S-3（§10 R-17 ②）：上一轮因「不可信的币」原样沿用、却还没在当前口径下报过的外来条件单号
        # （核实那一轮或重建后第一轮沿用的项）。下一轮条件单读成功时这些单号不算「已报过」；条件单读失败的轮不变
        self._algo_unreported = set()
        # 修复第 3 轮 E2-R2-1（§10 R-19 ①）：{币: 止损记录连续读不出来的轮数}。只有连续第 1 轮按 R-17 ② 算不可信；
        # 连续第 2 轮起照 E2-4 第 4 步原规则判；读成功（或这一轮没扫到这个币的记录）清零。引擎重启后从 0 起
        self._unreadable_rounds = {}
        # 修复第 1 轮 E2-S-2 A（v1.1 m1）：暂停表重建后「上一轮的外来单当作空」还没消耗的挂单种类（None = 还没开始）
        self._rebuild_pending = None

    @staticmethod
    def _resolve_constants():
        grace, clean, race = OPEN_VERIFY_NOT_FOUND_GRACE_S, HOLD_CLEAN_CYCLES, STOP_RECORD_RACE_MS
        try:
            from bit.config import bit_multi_config as cfg      # 延迟导入（A1）
            grace = float(cfg.OPEN_VERIFY_NOT_FOUND_GRACE_S)
            clean = int(cfg.HOLD_CLEAN_CYCLES)
            race = int(cfg.STOP_RECORD_RACE_MS)
        except Exception:
            _log.warning('外包层：读不到 bit_multi_config 的常量，用同值字面量')
        return grace, clean, race

    # ------------------------------------------------------------------ 小工具

    def _now(self):
        try:
            return int(self._now_ms())
        except Exception:
            return _real_now_ms()

    def _state_json(self, key, kind):
        try:
            raw = self.ledger.get_state(key)
            if raw is None:
                return None
            value = json.loads(raw)
            return value if isinstance(value, kind) else None
        except Exception:
            return None

    def _event(self, reason, symbol, detail, cycle_id):
        try:
            self.ledger.add_gate_event(reason, symbol, detail, cycle_id)
        except Exception:
            _log.exception('外包层：写闸门事件出错 %s', reason)

    def _set_state(self, key, value):
        try:
            self.ledger.set_state(key, value)
        except Exception:
            _log.exception('外包层：写 engine_state.%s 出错', key)

    def _data_root(self):
        dmod = _dispatcher_module()
        return dmod.multi_cfg.DRY_DATA_ROOT if self.mode == 'dry' else None

    def _limited(self):
        try:
            return bool(self.pool.rate.limited(self._now()))
        except Exception:
            return False

    # ------------------------------------------------------------------ 池的 hold_sink（E2-3）

    def hold_from_pool(self, symbol, reason, detail, cid, sent_ms, filled=False) -> None:
        """开仓结果不明 / 成交不符时池调用。演练什么都不做（§0.3 补决定 2）。不抛异常。"""
        try:
            if self.mode != 'live':
                return
            self.holds.put(symbol, reason, detail, cid=cid, sent_ms=sent_ms, ref_ids=[cid] if cid else [],
                           filled=filled)
        except Exception:
            _log.exception('外包层：hold_from_pool 出错 %s', symbol)

    # ------------------------------------------------------------------ 轮前读取（主线程）

    def read_exchange_orders(self, client) -> dict:
        """E2-4：轮前、读持仓之前。先读条件单、后读普通挂单，各自 try；条件单遇到限频时不再读普通挂单。"""
        read_ms = self._now()
        result = {'algo': None, 'normal': None, 'read_ms': read_ms, 'errors': []}
        if self._limited():
            result['errors'] = [('algo', 'rate_limited'), ('normal', 'rate_limited')]
            return result
        try:
            result['algo'] = [row for row in (client.read_open_algo_orders() or []) if isinstance(row, dict)]
        except _RATE_ERRORS as exc:
            result['errors'] = [('algo', type(exc).__name__), ('normal', 'rate_limited')]
            return result
        except Exception as exc:
            result['errors'].append(('algo', type(exc).__name__))
        try:
            result['normal'] = [row for row in (client.read_open_orders() or []) if isinstance(row, dict)]
        except Exception as exc:
            result['errors'].append(('normal', type(exc).__name__))
        return result

    def read_account_config(self, client) -> dict:
        """E2-6：轮前、读余额之后。演练不查；限频冷却期内不读；任一读取失败 → read_failed。"""
        now = self._now()
        empty = {'checked_ms': now, 'multi_assets': None, 'all': {}, 'positions': {}}
        if self.mode != 'live':
            return dict(empty, status='dry_not_checked')
        if self._limited():
            return dict(empty, status='read_failed', error='rate_limited')
        try:
            risk = client.read_position_risk()
            multi = client.read_multi_assets()
        except Exception as exc:
            return dict(empty, status='read_failed', error=type(exc).__name__)
        try:
            return self._parse_account_config(empty, risk, multi)
        except Exception as exc:
            # 修复第 1 轮 E2-C-1（较小一处）：整理出错也按 read_failed 返回并带异常类名，不抛给调度器的 _safe
            # （被 _safe 吞掉时明细只能写 not_read，不是 §2.4 要的类名）
            _log.exception('外包层：整理账户设置出错')
            return dict(empty, status='read_failed', error=type(exc).__name__)

    @staticmethod
    def _parse_account_config(empty, risk, multi):
        every, positions = {}, {}
        for row in risk or []:
            if not isinstance(row, dict):
                continue
            symbol = to_ccxt_symbol(row.get('symbol'))
            if symbol is None:
                continue
            try:
                leverage = int(float(row.get('leverage')))
            except (TypeError, ValueError, OverflowError):
                leverage = None
            margin_type = str(row.get('marginType') or '').lower()
            margin_mode = margin_type if margin_type in ('cross', 'isolated') else None
            every[symbol] = {'leverage': leverage, 'margin_mode': margin_mode}
            amount = _num(row.get('positionAmt'))
            if amount:
                side = str(row.get('positionSide') or '').lower()
                if side not in _SIDES:
                    side = 'long' if amount > 0 else 'short'
                liq = _num(row.get('liquidationPrice'))
                positions[(symbol, side)] = {'liquidation_price': liq if liq and liq > 0 else None,
                                             'leverage': leverage, 'margin_mode': margin_mode}
        return dict(empty, status='ok', multi_assets=multi, all=every, positions=positions)

    # ------------------------------------------------------------------ 轮前核对（E2-4 / E2-6 / E2-3）

    def reconcile(self, ctx, account, extras, client) -> None:
        """定范围之后、开仓许可开轮之前（主线程）。各步各自兜住异常（出错只记日志、本轮照常）。"""
        now = self._now()
        account = account if isinstance(account, dict) else {}
        extras = extras if isinstance(extras, dict) else {}
        if not isinstance(getattr(ctx, 'qty_check', None), dict):
            ctx.qty_check = {}
        orders = account.get('orders') if isinstance(account.get('orders'), dict) else None
        positions = {}
        for row in account.get('positions') or []:
            if isinstance(row, dict):
                positions[(_sym(row.get('symbol')), row.get('side'))] = row
        cycle_id = getattr(ctx, 'cycle_id', None)
        # v1.1 m1 暂停表重建后的「第一轮把上一轮当作空」。修复第 1 轮 E2-S-2 A：挂单按种类消耗——某一种只有在本轮
        # 读成功、第 4 步跑完时才算用掉（读失败、orders 为空、第 2 步失败时留到下一轮）；两种都用掉才把
        # holds.rebuilt 置回 False。数量核对照旧只在第一轮当作空（qty_first）。
        rebuilt = bool(getattr(self.holds, 'rebuilt', False))
        qty_first = False
        if rebuilt and self._rebuild_pending is None:
            self._rebuild_pending = {'algo', 'normal'}
            qty_first = True
        rebuild_kinds = frozenset(self._rebuild_pending or ()) if rebuilt else frozenset()
        try:
            self._note_read_failures(orders, cycle_id)                  # 第 1 步
        except Exception:
            _log.exception('轮前核对：读失败事件出错')
        known, current = None, None
        read_ms = _int_or_none((orders or {}).get('read_ms'))
        try:
            known = self._scan_trailing(now if read_ms is None else read_ms)        # 第 2 步
        except Exception:
            _log.exception('轮前核对：扫止损记录出错，本轮不做挂单核对')
        if known is not None:
            try:
                self._check_stops(orders, known, positions, now, cycle_id)      # 第 3 步
            except Exception:
                _log.exception('轮前核对：止损缺失核对出错')
            try:
                current = self._check_orders(account, orders, known, positions, now, cycle_id, rebuild_kinds)  # 第 4 步
            except Exception:
                _log.exception('轮前核对：挂单核对出错')
        try:
            self._check_quantities(ctx, account, positions, client, now, cycle_id, qty_first)    # 第 5 步
        except Exception:
            _log.exception('轮前核对：数量核对出错')
        try:
            self._after_config(ctx, account, extras, known, positions, now, cycle_id)   # 第 6 步
        except Exception:
            _log.exception('轮前核对：账户设置后处理出错')
        if self.mode == 'live':
            try:
                self._auto_release(ctx, extras, positions, current, client, now)       # 第 7 步
            except Exception:
                _log.exception('轮前核对：暂停表自动解除出错')
        if rebuilt and not self._rebuild_pending:
            self.holds.rebuilt = False
            self._rebuild_pending = None

    # ---- 第 1 步 ----

    def _note_read_failures(self, orders, cycle_id):
        errors = dict((kind, name) for kind, name in (orders or {}).get('errors') or ())
        for kind in ('algo', 'normal'):
            failed = orders is None or orders.get(kind) is None
            if not failed:
                self._read_fail[kind] = 0
                continue
            self._read_fail[kind] += 1
            if self._read_fail[kind] == 2:
                self._event('open_orders_read_failed', None, '%s %s' % (kind, errors.get(kind) or 'unknown'), cycle_id)

    # ---- 第 2 步 ----

    def _scan_trailing(self, read_ms):
        """read_ms：本轮挂单快照的时刻（读挂单之前记的；没有时用本轮时刻）。修复第 2 轮 E2-S-3（§10 R-17 ②）另记
        「本轮不可信的币」：记录读不出来（含扫到之后又不见了），或文件修改时刻读不到、≥ read_ms − STOP_RECORD_RACE_MS。
        修复第 3 轮 E2-R2-1（§10 R-19 ①）：「读不出来」按币记连续轮数（_unreadable_rounds，一个币有几份记录时任一份
        读不出来就算这一轮读不出来），只有连续第 1 轮算不可信；连续第 2 轮起不再因此算不可信，第 4 步照原规则判（这个
        币的条件单不在 live_ids 里，会判成外来）。按修改时刻判的不可信不变：读不出来的记录同样看修改时刻。"""
        dmod = _dispatcher_module()
        known = _Known()
        directory = dmod.state_dir(self._data_root())
        prefix = 'trailing_stop_'
        unreadable = set()
        for path in sorted(glob.glob(os.path.join(glob.escape(directory), prefix + '*_*.json'))):
            safe = os.path.basename(path)[len(prefix):-len('.json')].rpartition('_')[0]
            symbol = _symbol_from_safe(safe)
            if symbol is None:
                continue
            status, data = dmod.read_json_tolerant(path)
            try:
                mtime_ms = int(os.path.getmtime(path) * 1000)
            except OSError:
                mtime_ms = None
            if mtime_ms is None or mtime_ms >= read_ms - self._race_ms:
                known.untrusted.add(symbol)             # R-17 ②：快照前后的竞态窗口内改过（或读不到修改时刻）
            if status != 'ok':
                unreadable.add(symbol)                  # R-17 ② / R-19 ①：读不出来（扫完再按连续轮数定）
                continue
            side = str(data.get('side') or '').lower()
            stop_id = data.get('binance_stop_order_id')
            stop_id = None if stop_id is None or str(stop_id) == '' else str(stop_id)
            if stop_id is not None:
                known.live_ids.add(stop_id)
                known.live_map.setdefault(stop_id, symbol)
            for pending in data.get('pending_cancel_order_ids') or []:
                if pending is not None and str(pending) != '':
                    known.pending.setdefault(str(pending), (symbol, side))
            if data.get('has_position'):
                known.held.append((path, symbol, side, stop_id, _num(data.get('current_stop_loss')), mtime_ms))
        # R-19 ①：扫完才更新连续轮数（扫描中途出错时这一轮既不计数也不清零）；这一轮没读不出来的币清零
        rounds = {symbol: self._unreadable_rounds.get(symbol, 0) + 1 for symbol in unreadable}
        self._unreadable_rounds = rounds
        late = sorted(symbol for symbol, count in rounds.items() if count >= 2)
        for symbol, count in rounds.items():
            if count == 1:
                known.untrusted.add(symbol)             # 连续第 1 轮读不出来：R-17 ② 不可信
        if late:
            _log.warning('轮前核对：止损记录连续多轮读不出来的币（%s）不再按「读不出来」推迟判定，照原规则核对挂单'
                         '（它的条件单可能判成外来；本轮刚被改写过的仍推迟一轮）；记录需人工修复或重建',
                         ','.join('%s×%d' % (symbol, rounds[symbol]) for symbol in late))
        return known

    # ---- 第 3 步：止损缺失 ----

    def _check_stops(self, orders, known, positions, now, cycle_id):
        algo = orders.get('algo') if orders else None
        if algo is None:
            return                                      # 条件单读失败：stop_missing 不动
        algo_ids = {str(row.get('algoId')) for row in algo if row.get('algoId') is not None}
        self._self_verify(known, algo_ids, now)        # v1.1 M3：先自证「引擎记的单号 = 交易所的 algoId」
        mapping = 'verified' if self._algo_verified else 'unverified'
        read_ms = _int_or_none(orders.get('read_ms'))
        read_ms = now if read_ms is None else read_ms
        found, seen = [], set()
        for _path, symbol, side, stop_id, stop_price, mtime_ms in known.held:
            if stop_id is None:
                continue                                # 首个止损还没挂（KB-02）：不算缺失
            if mtime_ms is None or mtime_ms >= read_ms - self._race_ms:
                continue                                # 竞态窗口内改过：这一轮不判
            if stop_id in algo_ids:
                continue
            contracts = _num((positions.get((symbol, side)) or {}).get('contracts')) or 0.0
            if contracts <= 0 or (symbol, side, stop_id) in seen:
                continue
            seen.add((symbol, side, stop_id))
            found.append((symbol, side, stop_id, stop_price, contracts))
        prev = [i for i in self._prev_stop_missing if isinstance(i, dict)]
        since_of = {(i.get('symbol'), i.get('side'), str(i.get('stop_order_id'))): i.get('since_ms') for i in prev}
        reported = {(i.get('symbol'), i.get('side'), str(i.get('stop_order_id'))) for i in prev
                    if i.get('mapping') == mapping}     # v1.2 D-S-1：mapping 相同才算报过
        items = []
        for symbol, side, stop_id, stop_price, contracts in found:
            key = (symbol, side, stop_id)
            since = since_of.get(key)
            items.append({'symbol': symbol, 'side': side, 'stop_order_id': stop_id, 'stop_price': stop_price,
                          'exchange_contracts': contracts,
                          'since_ms': since if isinstance(since, int) and not isinstance(since, bool) else now,
                          'mapping': mapping})
            if key not in reported:
                detail = 'side=%s stop_id=%s stop_price=%s exch_contracts=%s' % (
                    side, stop_id, _fmt(stop_price), _fmt(contracts))
                if mapping == 'unverified':
                    detail += ' mapping=unverified'
                self._event('stop_missing', symbol, detail, cycle_id)
        self._set_state('stop_missing', items)
        self._prev_stop_missing = items
        if mapping == 'unverified' and items and not self._suspect_written:
            first = items[0]
            self._event('algo_id_mapping_suspect', None, 'missing=%d algo_count=%d sample=%s:%s:%s' % (
                len(items), len(algo_ids), first['symbol'], first['side'], first['stop_order_id']), cycle_id)
            self._suspect_written = True

    def _self_verify(self, known, algo_ids, now):
        """第 3 步开头的对应关系自证（v1.1 M3），含修复第 1 轮 E2-S-1：
        - 构造时 algo_id_verified 读取出错：每轮再读一次，读到就按已核实处理（与「启动时已核实」相同）；
        - 还没核实而 live_ids ∩ algo_ids 非空：本进程起按已核实处理；
        - 写 algo_id_verified 之前先确认账本里确实没有它：已有就不改写（§2.2「写一次，之后不改」）；
          确认时读取出错就这一轮不写，下一轮再确认。"""
        if not self._algo_verified and self._verified_unknown:
            read_ok, raw = _read_state(self.ledger, 'algo_id_verified')
            if read_ok:
                self._verified_unknown = False
                if raw is not None:
                    self._algo_verified = True
                    _log.info('外包层：重新读到了账本里的 algo_id_verified，按已核实处理')
        if not self._algo_verified:
            hits = sorted(known.live_ids & algo_ids)
            if hits:
                self._algo_verified = True
                self._verified_pending = {'ms': now, 'symbol': known.live_map.get(hits[0]), 'id': hits[0]}
                _log.info('条件单号对应关系已核实：在交易所条件单里看到了引擎记录的止损单号 %s（%s）',
                          hits[0], known.live_map.get(hits[0]))
        if self._verified_pending is None:
            return
        read_ok, raw = _read_state(self.ledger, 'algo_id_verified')
        if not read_ok:
            _log.warning('外包层：确认账本里有没有 algo_id_verified 时读取出错，这一轮不写，下一轮再确认')
            return
        if raw is None:
            self._set_state('algo_id_verified', self._verified_pending)
        else:
            _log.info('外包层：账本里已有 algo_id_verified（本进程启动时没读出来），不改写')
        self._verified_pending = None

    # ---- 第 4 步：非引擎挂单 ----

    def _check_orders(self, account, orders, known, positions, now, cycle_id, rebuild_kinds=frozenset()):
        mapping = 'verified' if self._algo_verified else 'unverified'
        prev = self._prev_orders if isinstance(self._prev_orders, dict) else {}
        prev_foreign = [i for i in prev.get('foreign') or [] if isinstance(i, dict)]
        prev_stale = [i for i in prev.get('stale_stops') or [] if isinstance(i, dict)]
        prev_inflight = [i for i in prev.get('inflight') or [] if isinstance(i, dict)]
        algo = orders.get('algo') if orders else None
        normal = orders.get('normal') if orders else None
        since_of = {(i.get('kind'), str(i.get('id'))): i.get('since_ms') for i in prev_foreign}
        stale_since = {str(i.get('id')): i.get('since_ms') for i in prev_stale}
        # 「新出现」：v1.1 m1 暂停表重建后、这一种还没消耗「当作空」时把上一轮当作空（修复第 1 轮 E2-S-2 A：按种类）；
        # v1.2 D-S-1 条件单类：上一份外来条件单判定时的 mapping 与本轮不同也当作空（修复第 1 轮 E2-C-2 / E2-S-2 B：
        # 与内存值 _algo_reported_mapping 比，条件单读失败沿用上一轮的那一轮不改它）
        reported_algo = set()
        if 'algo' not in rebuild_kinds and self._algo_reported_mapping == mapping:
            reported_algo = {str(i.get('id')) for i in prev_foreign if i.get('kind') == 'algo'}
            reported_algo -= self._algo_unreported      # 修复第 2 轮 E2-S-3：上一轮沿用、还没在当前口径下报过的
        reported_normal = set()
        if 'normal' not in rebuild_kinds:
            reported_normal = {str(i.get('id')) for i in prev_foreign if i.get('kind') == 'normal'}
        reported_stale = set(stale_since)

        def since(value):
            return value if isinstance(value, int) and not isinstance(value, bool) else now

        foreign, stale, inflight, fresh_foreign, fresh_stale = [], [], [], [], []
        ids_now = set()
        # 修复第 2 轮 E2-S-3（§10 R-17 ②）：不可信的币上本来会判成外来 / 待撤的条件单，本轮按「这一种读失败」处理
        untrusted = {_sym(symbol) for symbol in known.untrusted}
        prev_algo_item = {str(i.get('id')): i for i in prev_foreign if i.get('kind') == 'algo'}
        prev_stale_item = {str(i.get('id')): i for i in prev_stale}
        unreported, deferred = set(), []
        if algo is not None:
            for row in algo:
                if row.get('algoId') is None:
                    continue
                aid = str(row.get('algoId'))
                ids_now.add(aid)
                if aid in known.live_ids:
                    continue                            # 引擎当前的止损单
                raw_symbol = row.get('symbol')
                if _sym(to_ccxt_symbol(raw_symbol) or raw_symbol) in untrusted:
                    # 上一轮已有的同号项原样沿用（不写事件、不 put）；上一轮没有的这一轮不记
                    deferred.append(aid)
                    if aid in prev_algo_item:
                        foreign.append(dict(prev_algo_item[aid]))
                        if aid not in reported_algo:
                            unreported.add(aid)         # 沿用的项还没在当前口径下报过：下一轮仍按「新出现」判
                    elif aid in prev_stale_item:
                        stale.append(dict(prev_stale_item[aid]))
                    continue
                if aid in known.pending:                # v1.1 m9 / v1.2 D-S-3：待撤的旧止损单
                    symbol, side = known.pending[aid]
                    item = {'symbol': symbol, 'side': side, 'id': aid, 'since_ms': since(stale_since.get(aid))}
                    stale.append(item)
                    if aid not in reported_stale:
                        fresh_stale.append((item, _num(row.get('triggerPrice'))))
                    continue
                item = self._foreign_item('algo', row, aid, since(since_of.get(('algo', aid))))
                foreign.append(item)
                if aid not in reported_algo:
                    fresh_foreign.append(item)
        else:                                           # v1.2 D-S-14：条件单读失败，沿用上一轮的同类项
            foreign.extend(dict(i) for i in prev_foreign if i.get('kind') == 'algo')
            stale = [dict(i) for i in prev_stale]
        if normal is not None:
            for row in normal:
                oid = row.get('orderId')
                if oid is None:
                    continue
                oid = str(oid)
                ids_now.add(oid)
                client_id = row.get('clientOrderId')
                if (str(row.get('type') or '').upper() == 'MARKET' and isinstance(client_id, str)
                        and any(client_id.startswith(prefix) for prefix in self.cid_prefixes)):
                    raw_symbol = row.get('symbol')      # v1.1 m8：引擎在途单
                    inflight.append({'symbol': to_ccxt_symbol(raw_symbol) or raw_symbol, 'id': oid,
                                     'client_id': client_id, 'side': row.get('side'),
                                     'position_side': row.get('positionSide')})
                    continue
                item = self._foreign_item('normal', row, oid, since(since_of.get(('normal', oid))))
                foreign.append(item)
                if oid not in reported_normal:
                    fresh_foreign.append(item)
        else:                                           # v1.2 D-S-14：普通挂单读失败，沿用上一轮的同类项
            foreign.extend(dict(i) for i in prev_foreign if i.get('kind') == 'normal')
            inflight = [dict(i) for i in prev_inflight]
        read_ok = algo is not None and normal is not None
        doc = {'checked_ms': now, 'ok_ms': now if read_ok else prev.get('ok_ms'), 'read_ok': read_ok,
               'algo_count': None if algo is None else len(algo),
               'open_count': None if normal is None else len(normal),
               'mapping': mapping, 'foreign': foreign, 'inflight': inflight, 'stale_stops': stale}
        self._set_state('exchange_orders', doc)
        account['orders_summary'] = doc
        self._prev_orders = doc
        marks = {}
        for (symbol, _side), row in positions.items():
            if _num(row.get('mark_price')) is not None:
                marks.setdefault(symbol, _num(row.get('mark_price')))
        for item in fresh_foreign:
            mark = marks.get(_sym(item['symbol'])) if item.get('symbol') else None
            notional = None if mark is None or item.get('qty') is None else item['qty'] * mark
            detail = ('kind=%s id=%s client_id=%s side=%s position_side=%s type=%s reduce_only=%s close_position=%s '
                      'qty=%s trigger=%s notional_est=%s') % (
                item['kind'], item['id'], item.get('client_id') or '-', _fmt(item.get('side')),
                _fmt(item.get('position_side')), _fmt(item.get('type')), _fmt(item.get('reduce_only')),
                _fmt(item.get('close_position')), _fmt(item.get('qty')), _fmt(item.get('trigger_price')),
                _fmt(notional))
            unverified_algo = item['kind'] == 'algo' and mapping == 'unverified'
            if unverified_algo:
                detail += ' mapping=unverified'
            symbol = item.get('symbol') or '-'
            self._event('foreign_order', symbol, detail, cycle_id)
            if self.mode == 'live' and not unverified_algo:     # v1.1 M3：条件单类未核实时不进暂停表
                self.holds.put(symbol, 'foreign_order', detail, ref_ids=[item['id']])
        for item, trigger in fresh_stale:
            self._event('stale_stop_pending', item['symbol'], 'side=%s id=%s trigger=%s' % (
                item.get('side') or '-', item['id'], _fmt(trigger)), cycle_id)
        if deferred:
            _log.info('轮前核对：止损记录读不出来或刚改过的币（%s）上的条件单 %s 本轮不判外来 / 待撤（下一轮再判）',
                      ','.join(sorted(untrusted)), ','.join(sorted(deferred)))
        # 第 4 步跑完：读成功的那一种才更新「上一份按哪个 mapping 判的」、才算用掉重建后的「当作空」
        if algo is not None:
            self._algo_reported_mapping = mapping
            self._algo_unreported = unreported
        if self._rebuild_pending:
            if algo is not None:
                self._rebuild_pending.discard('algo')
            if normal is not None:
                self._rebuild_pending.discard('normal')
        return {'read_ok': read_ok, 'ids': ids_now, 'foreign': foreign,
                'untrusted': untrusted if algo is not None else set()}

    @staticmethod
    def _foreign_item(kind, row, order_id, since_ms):
        raw_symbol = row.get('symbol')
        if kind == 'algo':
            order_type, qty, trigger, client_id = (row.get('orderType') or row.get('type'), row.get('quantity'),
                                                   row.get('triggerPrice'), row.get('clientAlgoId'))
        else:
            order_type, qty, trigger, client_id = (row.get('type'), row.get('origQty'), row.get('stopPrice'),
                                                   row.get('clientOrderId'))
        trigger = _num(trigger)
        return {'symbol': to_ccxt_symbol(raw_symbol) or raw_symbol, 'kind': kind, 'id': order_id,
                'side': row.get('side'), 'position_side': row.get('positionSide'), 'type': order_type,
                'reduce_only': _flag(row.get('reduceOnly')), 'close_position': _flag(row.get('closePosition')),
                'qty': _num(qty), 'trigger_price': trigger if trigger else None,
                'client_id': None if client_id is None else str(client_id), 'since_ms': since_ms}

    # ---- 第 5 步：数量核对 ----

    def _check_quantities(self, ctx, account, positions, client, now, cycle_id, qty_first):
        dmod = _dispatcher_module()
        data_root = self._data_root()
        read_ms = _int_or_none(account.get('positions_read_ms'))
        read_ms = now if read_ms is None else read_ms
        for symbol in sorted(dmod.held_symbols(data_root, self.program)):
            record = dmod.read_position_record(data_root, self.program, symbol)
            if record is None:
                continue
            side = record['side']
            key = (symbol, side)
            try:
                mtime_ms = int(os.path.getmtime(dmod.position_record_path(data_root, self.program, symbol)) * 1000)
            except OSError:
                ctx.qty_check[key] = None
                continue
            if mtime_ms >= read_ms - self._race_ms:     # 读持仓之后指令线程可能刚改过：这一轮不判
                ctx.qty_check[key] = None
                continue
            exchange = _num((positions.get(key) or {}).get('contracts'))
            if not exchange or exchange <= 0:           # 交易所这一方向没有仓：外部平仓由原策略自己处理
                ctx.qty_check[key] = None
                continue
            amount = _num(record.get('amount'))
            step = self.pool.market_step(symbol)
            if amount is None or step is None or step <= 0:
                ctx.qty_check[key] = None
                continue
            try:
                trunc = float(client.raw.amount_to_precision(swap_symbol(symbol), float(amount)))
            except InvalidOrder:
                trunc = 0.0
            except Exception:
                ctx.qty_check[key] = None
                continue
            consistent = abs(trunc - exchange) < step * 0.5
            step_prev = self._last_step.get(key)
            if not consistent and step_prev is not None and step_prev != step and step_prev > 0:
                old = Decimal(str(step_prev))           # v1.1 I-m16：刷新后交易所改了步长，按旧步长再截一次
                trunc_old = float((Decimal(str(amount)) / old).to_integral_value(rounding=ROUND_DOWN) * old)
                consistent = abs(trunc_old - exchange) < step_prev * 0.5
            self._last_step[key] = step
            ctx.qty_check[key] = consistent
            bad_before = key in self._qty_bad and not qty_first
            if consistent:
                self._qty_bad.discard(key)
                continue
            self._qty_bad.add(key)
            if bad_before:
                continue
            detail = 'side=%s engine=%s engine_trunc=%s exchange=%s step=%s step_prev=%s' % (
                side, _fmt(amount), _fmt(trunc), _fmt(exchange), _fmt(step), _fmt(step_prev))
            self._event('qty_mismatch', symbol, detail, cycle_id)
            if self.mode == 'live':
                self.holds.put(symbol, 'qty_mismatch', detail)

    # ---- 第 6 步：账户设置后处理（E2-6） ----

    def _after_config(self, ctx, account, extras, known, positions, now, cycle_id):
        live = self.mode == 'live'
        config = account.get('config')
        if not isinstance(config, dict):
            # 只是防御：read_account_config 自己兜住了全部异常（修复第 1 轮 E2-C-1），调度器装了外包层时这里总是字典；
            # 拿不到读取结果时没有异常类名可写，明细只能是 not_read（报告「与约定不一致之处」已列、已上报）
            config = {'status': 'read_failed' if live else 'dry_not_checked', 'error': 'not_read',
                      'checked_ms': now, 'multi_assets': None, 'all': {}, 'positions': {}}
        every = config.get('all') if isinstance(config.get('all'), dict) else {}
        exch = config.get('positions') if isinstance(config.get('positions'), dict) else {}
        seen_ms = account.get('positions_read_ms')
        ctx.symbol_config = dict(every)
        account_ext, positions_ext = {}, []
        for (symbol, side), row in sorted(positions.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1]))):
            own = exch.get((symbol, side)) or {}
            general = every.get(symbol) or {}
            leverage = own.get('leverage', general.get('leverage')) if live else None
            margin_mode = own.get('margin_mode', general.get('margin_mode')) if live else None
            liq = own.get('liquidation_price') if own.get('liquidation_price') is not None else row.get('liquidation_price')
            ext = {'exchange_qty': row.get('contracts'), 'exchange_seen_ms': seen_ms}
            if live:
                ext.update(leverage=leverage, margin_mode=margin_mode, liquidation_price=liq)
            account_ext[(symbol, side)] = ext
            positions_ext.append({'symbol': symbol, 'side': side, 'contracts': row.get('contracts'),
                                  'mark_price': row.get('mark_price'), 'notional': row.get('notional'),
                                  'unrealized_pnl': row.get('unrealized_pnl'), 'leverage': leverage,
                                  'margin_mode': margin_mode, 'liquidation_price': liq,
                                  'initial_margin': row.get('initial_margin')})
        ctx.account_ext = account_ext
        account['positions_ext'] = positions_ext
        # engine_state.account_config
        status = config.get('status')
        expected = getattr(ctx, 'expected', None)
        expected = expected if isinstance(expected, dict) else {}
        symbols = {}
        if live:
            dmod = _dispatcher_module()
            wanted = set(getattr(ctx, 'listed', ()) or ())
            wanted |= set(dmod.held_symbols(self._data_root(), self.program))
            wanted |= {_sym(i.get('symbol')) for i in extras.get('untracked') or [] if isinstance(i, dict)}
            for symbol in sorted(wanted):
                general = every.get(symbol) or {}
                symbols[symbol] = {'leverage': general.get('leverage'), 'margin_mode': general.get('margin_mode')}
        self._set_state('account_config', {
            'checked_ms': config.get('checked_ms', now), 'status': status,
            'multi_assets': config.get('multi_assets') if live else None, 'symbols': symbols,
            'expected': {'leverage_max': expected.get('leverage_max'), 'margin_mode': expected.get('margin_mode'),
                         'multi_assets': expected.get('multi_assets')}})
        if not live:
            self._last_config_status = status
            return
        if status == 'read_failed' and self._last_config_status != 'read_failed':
            self._event('account_config_read_failed', None, str(config.get('error') or 'unknown'), cycle_id)
        self._last_config_status = status
        # 强平价在止损价之前（只记录、告警）
        if known is None:
            return
        previous = self._state_json('liq_warnings', list) or []
        current = []
        for _path, symbol, side, _stop_id, stop_price, _mtime in known.held:
            own = exch.get((symbol, side)) or {}
            liq = own.get('liquidation_price')
            if liq is None:
                liq = _num((positions.get((symbol, side)) or {}).get('liquidation_price'))
            if not liq or not stop_price or side not in _SIDES:
                continue
            if (side == 'long' and liq >= stop_price) or (side == 'short' and liq <= stop_price):
                key = '%s|%s' % (symbol, side)
                if key in current:
                    continue
                current.append(key)
                if key not in previous:
                    self._event('liq_before_stop', symbol, 'side=%s liq=%s stop=%s' % (
                        side, _fmt(liq), _fmt(stop_price)), cycle_id)
        self._set_state('liq_warnings', sorted(current))

    # ---- 第 7 步：暂停表自动解除（E2-3，只在真实模式） ----

    def _auto_release(self, ctx, extras, positions, current, client, now):
        table = self.holds.all()
        if not table:
            return
        untracked = {_sym(i.get('symbol')) for i in extras.get('untracked') or [] if isinstance(i, dict)}
        orders_ok = isinstance(current, dict) and current.get('read_ok') is True
        ids_now = current.get('ids', set()) if orders_ok else set()
        foreign_symbols = {_sym(i.get('symbol')) for i in (current.get('foreign') or [])} if orders_ok else set()
        untrusted_symbols = set(current.get('untrusted') or ()) if orders_ok else set()
        changed = False
        for symbol, entry in sorted(table.items()):
            for item in entry.get('items') or []:
                reason = item.get('reason')
                if reason == 'open_outcome_unknown' and not item.get('filled') and item.get('cid'):
                    changed = self._verify_unknown(symbol, item, client, now) or changed
                    continue
                if reason == 'open_outcome_unknown':
                    clean, rule = symbol not in untracked, 'no_untracked'
                elif reason in ('fill_mismatch', 'qty_mismatch'):
                    clean, rule = self._quantity_clean(symbol, ctx, positions), 'qty_consistent'
                elif reason == 'foreign_order':
                    if not orders_ok:
                        continue                        # 有一种读失败：不变
                    if symbol in untrusted_symbols:
                        continue                        # 修复第 2 轮 E2-S-3（§10 R-17 ②）：不可信的币本轮不变
                    refs = set(item.get('ref_ids') or ())
                    clean, rule = not (refs & ids_now) and symbol not in foreign_symbols, 'orders_gone'
                else:
                    continue
                if clean is None:
                    continue
                if clean:
                    cycles = int(item.get('clean_cycles') or 0) + 1
                    if cycles >= self._clean_cycles:
                        self.holds.clear_item(symbol, reason, 'auto:%s' % rule, after_cycles=cycles)
                    else:
                        self.holds.update_item(symbol, reason, clean_cycles=cycles)
                        changed = True
                elif item.get('clean_cycles'):
                    self.holds.update_item(symbol, reason, clean_cycles=0)
                    changed = True
        if changed:
            self.holds.persist()

    def _verify_unknown(self, symbol, item, client, now) -> bool:
        """结果不明、还没确认成交的开仓：查一次订单。返回是否改了这一项（解除的另算，已写账本）。"""
        checks = int(item.get('checks') or 0)
        if self._limited():
            self.holds.update_item(symbol, 'open_outcome_unknown', checks=checks + 1)
            return True
        try:
            row = client.read_order(symbol, client_order_id=item['cid'])
        except OrderNotFound:
            sent = _int_or_none(item.get('sent_ms'))
            if sent is not None and now - sent >= self._grace_s * 1000:
                self.holds.clear_item(symbol, 'open_outcome_unknown', 'auto:not_filled', after_cycles=checks)
                return False
            self.holds.update_item(symbol, 'open_outcome_unknown', checks=checks + 1)
            return True
        except Exception as exc:
            _log.warning('暂停表：查 %s 的开仓单 %s 出错: %s', symbol, item.get('cid'), type(exc).__name__)
            self.holds.update_item(symbol, 'open_outcome_unknown', checks=checks + 1)
            return True
        row = row if isinstance(row, dict) else {}
        status = str(row.get('status') or '').upper()
        executed = _num(row.get('executedQty')) or 0.0
        if status in _NOT_FILLED_STATES and executed == 0:
            self.holds.clear_item(symbol, 'open_outcome_unknown', 'auto:not_filled', after_cycles=checks)
            return False
        if status == 'FILLED' or executed > 0:
            self.holds.update_item(symbol, 'open_outcome_unknown', filled=True, clean_cycles=0)
            return True
        self.holds.update_item(symbol, 'open_outcome_unknown', checks=checks + 1)
        return True

    def _quantity_clean(self, symbol, ctx, positions):
        """fill_mismatch / qty_mismatch：True 干净、False 不一致（归 0）、None 这一轮没判（不变）。"""
        dmod = _dispatcher_module()
        record = dmod.read_position_record(self._data_root(), self.program, symbol)
        if record is not None:
            value = (getattr(ctx, 'qty_check', None) or {}).get((symbol, record['side']))
            return None if value is None else value is True
        held = any((_num((positions.get((symbol, side)) or {}).get('contracts')) or 0) > 0 for side in _SIDES)
        return not held

    # ------------------------------------------------------------------ 轮次（主线程）

    def begin_cycle(self, ctx, extras, account, settings) -> None:
        """记下本轮的轮次、模型、未记录仓位、账户设置和三个期望值；全部赋值成功之后最后一步才置 _cycle_ready。
        出错时照样抛给调用方；调度器经 _safe('外包层开轮', …) 调用（主控裁定 §10 R-17 ③，取代 v1.2 D-S-9「不得包进
        _safe」）：_cycle_ready 保持假，本轮各币新开由第 ⓪ 项一律按 guard_error guard_cycle_not_ready 拒绝，原许可照常
        开轮、平仓照常。修复第 2 轮（E2-S-4）：轮次号在第一步就记下，这样本轮 guard_error 事件带的是本轮轮次。"""
        with self._lock:
            self._cycle_ready = False
            self._cycle_id = getattr(ctx, 'cycle_id', None)
        untracked = {}
        for item in (extras or {}).get('untracked') or []:
            symbol, side = _sym(item['symbol']), item['side']
            sides = untracked.setdefault(symbol, {})
            sides[side] = sides.get(side, 0.0) + (_num(item.get('contracts')) or 0.0)
        config = account.get('config') if isinstance(account, dict) else None
        if getattr(settings, 'ok', False) is True:
            expected = (settings.expected_leverage_max, settings.expected_margin_mode, settings.expected_multi_assets)
        else:
            expected = (None, None, None)
        with self._lock:
            self._cycle_id = ctx.cycle_id
            self._model = ctx.model
            self._untracked = untracked
            self._config = config if isinstance(config, dict) else None
            self._expected = expected
            self._cycle_ready = True

    def end_cycle(self) -> None:
        with self._lock:
            self._cycle_ready = False
            self._untracked = {}
            self._expected = (None, None, None)
            self._config = None

    # ------------------------------------------------------------------ 许可（工作线程）

    def wrap(self, permit, symbol, client):
        """返回与原许可签名相同的回调（约定 E2-2；含主控裁定 R-2 的竞态补丁）。"""
        # 写法与 OpenArbiter.permit_for 相同（v1.2 D-I-13）：不是币种写法 → None
        bound = _sym(symbol) if isinstance(symbol, str) and symbol else None

        def open_permit(symbol_asked=None, side=None, notional_usdt=None, info=None):
            # v1.1（I-M4）：原许可的检查 0–4 本来就会拒 → 直接交给原许可，由它照原样拒绝、记原来的原因码
            if self._arbiter is not None and self._arbiter.precheck(bound) is not None:
                result = permit(symbol_asked, side, notional_usdt, info)
                if not (isinstance(result, tuple) and result and result[0] is True):
                    return result                # 正常情况：原许可照原样拒绝
                # 主控裁定 R-2：预检拒、原许可却批了（两次之间放开过锁，例如恰好按了「启动」）。
                # 外包层不能因此被跳过：照常做 ①–⑤；拒绝时原许可已记下的名额与名义额度留到下一轮开始
                # （open_arbiter 的 _approved_symbols 在 end_cycle 和 _reset_cycle 清，_approved_notional 和
                # _approved_margin 只在 _reset_cycle（下一轮 begin_cycle）清；两轮之间 _active=False，任何询问
                # 都被拒，残留额度不起作用），只会让本轮少开、不会多开。
                try:
                    denial = self._check(bound, side, notional_usdt, info, client)
                except Exception as exc:
                    denial = ('guard_error', '%s: %s' % (type(exc).__name__, redact_text(str(exc))[:200]))
                if denial is not None:
                    self._deny(bound, *denial)
                    return False, denial[0]
                return result
            try:
                denial = self._check(bound, side, notional_usdt, info, client)
            except Exception as exc:
                denial = ('guard_error', '%s: %s' % (type(exc).__name__, redact_text(str(exc))[:200]))
            if denial is not None:
                self._deny(bound, *denial)       # gate_event + denials_today 加一 + 一行 info 日志
                return False, denial[0]
            return permit(symbol_asked, side, notional_usdt, info)

        return open_permit

    def _deny(self, symbol, reason, detail):
        with self._lock:
            cycle_id = self._cycle_id
        try:
            self.ledger.add_gate_event(reason, symbol, str(detail)[:500], cycle_id)
        except Exception:
            _log.exception('外包层：写闸门事件出错 %s', reason)
        try:
            self.ledger.incr_state('denials_today')
        except Exception:
            _log.exception('外包层：累加 denials_today 出错')
        _log.info('开仓许可未通过（外包层）%s: %s（%s）', symbol, reason, detail)

    def _check(self, symbol, side, notional_usdt, info, client):
        """⓪–⑤，返回 None（都通过）或 (原因码, 明细)。抛异常由调用处按 guard_error 拒绝。"""
        with self._lock:                                                    # ⓪ v1.2 D-S-9
            if not self._cycle_ready:
                raise RuntimeError('guard_cycle_not_ready')
            model, untracked, config = self._model, dict(self._untracked), self._config
            expected = self._expected
        if symbol is None:
            return None                     # 币种写法不对：交给原许可去拒（permit_error）
        hold = self.holds.get(symbol)                                       # ① 暂停表
        if hold:
            items = hold.get('items') or []
            return 'open_hold', 'hold_reasons=%s since=%s cid=%s' % (
                ','.join(i.get('reason') or '?' for i in items), _utc(hold.get('since_ms')),
                (items[0].get('cid') if items else None) or '-')
        if model == 'm1' and symbol in untracked:                           # ② 模型一的未记录仓位
            sides = untracked[symbol]
            return 'untracked_position', 'sides=long:%s,short:%s model=m1' % (
                _fmt(sides.get('long', 0.0)), _fmt(sides.get('short', 0.0)))
        for timeframe, entry in sorted((self.pool.kline_state(symbol) or {}).items()):     # ③ K 线过期
            if not isinstance(entry, dict) or entry.get('fresh') is not True:
                entry = entry if isinstance(entry, dict) else {}
                return 'data_stale', 'tf=%s lag_min=%s limit_min=%s' % (
                    timeframe, _fmt(entry.get('lag_min')), _fmt(entry.get('limit_min')))
        if self.mode == 'live' and any(value is not None for value in expected):          # ④ 期望值
            denial = self._check_expected(symbol, config, expected)
            if denial is not None:
                return denial
        return self._check_exchange_rule(symbol, notional_usdt, info, client)              # ⑤ 交易所规则

    @staticmethod
    def _check_expected(symbol, config, expected):
        lev_max, margin_expect, multi_expect = expected
        config = config if isinstance(config, dict) else {}
        status = 'ok' if config.get('status') == 'ok' else 'read_failed'
        every = config.get('all') if isinstance(config.get('all'), dict) else {}
        own = every.get(symbol) or {}
        leverage, margin_mode, multi = own.get('leverage'), own.get('margin_mode'), config.get('multi_assets')
        bad = status != 'ok'
        if not bad and lev_max is not None and (leverage is None or leverage > lev_max):
            bad = True
        if not bad and margin_expect is not None and (margin_mode is None or margin_mode != margin_expect):
            bad = True
        if not bad and multi_expect is not None and (multi is None or multi != multi_expect):
            bad = True
        if not bad:
            return None
        return 'leverage_mismatch', ('leverage=%s max=%s margin_mode=%s expect_margin=%s multi_assets=%s '
                                     'expect_multi=%s status=%s') % (
            _fmt(leverage), _fmt(lev_max), _fmt(margin_mode), _fmt(margin_expect), _fmt(multi), _fmt(multi_expect),
            status)

    @staticmethod
    def _check_exchange_rule(symbol, notional_usdt, info, client):
        """⑤ 只拦确定会被交易所拒绝的；不设任何安全余量。数量一律先 float()（原策略的数量可能是 numpy.float64）。"""
        if not isinstance(info, dict):
            return None
        price, qty = _num(info.get('price')), _num(info.get('quantity'))
        if price is None or qty is None or price <= 0 or qty <= 0:
            return None                                 # 不判（交给交易所）

        def rule(name, need, got, trunc):
            return 'exchange_rule', 'rule=%s need=%s got=%s price=%s qty_req=%s qty_trunc=%s notional=%s' % (
                name, _fmt(need), _fmt(got), _fmt(price), _fmt(qty), _fmt(trunc), _fmt(notional_usdt))

        market_symbol = swap_symbol(symbol)
        raw = client.raw
        try:
            market = raw.market(market_symbol)
        except Exception:
            market = None
        if not isinstance(market, dict):
            return rule('no_market', None, None, None)
        precision = market.get('precision') if isinstance(market.get('precision'), dict) else {}
        try:
            trunc = float(raw.amount_to_precision(market_symbol, float(qty)))
        except InvalidOrder:
            return rule('precision_zero', precision.get('amount'), qty, None)
        except Exception:
            return None                                 # 别的异常：不判
        if trunc <= 0:
            return rule('precision_zero', precision.get('amount'), qty, trunc)
        limits = market.get('limits') if isinstance(market.get('limits'), dict) else {}

        def limit(group, key):
            node = limits.get(group)
            return _num(node.get(key)) if isinstance(node, dict) else None

        amount_min = limit('amount', 'min')
        if amount_min is not None and trunc < amount_min:
            return rule('min_qty', amount_min, trunc, trunc)
        market_min = limit('market', 'min')
        if market_min is not None and trunc < market_min:
            return rule('market_min_qty', market_min, trunc, trunc)
        market_max = limit('market', 'max')
        if market_max is not None and trunc > market_max:
            return rule('market_max_qty', market_max, trunc, trunc)
        market_info = market.get('info') if isinstance(market.get('info'), dict) else {}
        filters = market_info.get('filters') if isinstance(market_info.get('filters'), list) else []
        for item in filters:
            if not isinstance(item, dict) or item.get('filterType') != 'MARKET_LOT_SIZE':
                continue
            try:
                step = Decimal(str(item.get('stepSize')))
            except Exception:
                continue
            if step > 0 and Decimal(str(trunc)) % step != 0:
                return rule('market_step', float(step), trunc, trunc)
        cost_min = limit('cost', 'min')
        if cost_min is not None and trunc * price < cost_min:
            return rule('min_notional', cost_min, trunc * price, trunc)
        return None

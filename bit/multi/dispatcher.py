# -*- coding: utf-8 -*-
"""BM-16 多币种调度器（方案 11.1、12.3、12.4、12.8、12.9 节；契约 §10，决定 D5、D6、D7、D14、D17、D19；
§17 的 D20、D21、D22、D23）。

每一轮做的事：读设置和名单 → 自检 → 查一次全账户 → 定出本轮要处理的币 → 有持仓的币先跑、
没持仓的币按入选先后跑 → 逐币把结果写进引擎账本 → 写本轮汇总和账户快照。

- 交易只通过原入口 run_short_term_strategy / run_long_term_strategy 逐币执行（传入逐币配置副本、
  共用的交易所客户端、开仓许可、事件回调）。本模块没有任何信号、仓位大小、止损、反手的判断。
- 不调用 get_short_term_config / get_long_term_config / set_timeframe_combination，不修改全局配置字典；
  不打印、不记录配置字典。
- 状态文件的路径和文件名与原策略代码一致（见 state_dir 等几个函数）。
- 锁的顺序（契约 §13）：engine_lock → symbol_lock(币) → 开仓许可的锁 → 演练账簿锁 → 账本锁。
  held_symbols 等模块级函数只读文件、不拿任何锁，可以在开仓许可的锁里调用。
- run_cycle 绝不抛异常。导入时不写文件、不起线程、不发网络请求（本模块会导入 bit.config）。

第二阶段（约定 §3 E2）新增，guard（外包层 open_guard.OpenGuard）为空时都走原路径（应急通道和现有测试都不传）：
- 轮前：读持仓之前读挂单 / 条件单（E2-4），读余额之后读账户设置（E2-6）；定范围之后做轮前核对（_safe 兜住），
  再 guard.begin_cycle（主控裁定 §10 R-17 ③ 起也经 _safe：它出错时外包层 _cycle_ready 保持假，本轮各币新开一律
  guard_error guard_cycle_not_ready，信号平仓、移动止损更新照常执行；取代 v1.2 D-S-9「不包 _safe」），再开原许可的轮。
- 开仓许可回调外面包外包层（D21 只平不开那一支不包）；一轮结束清掉 K 线登记、外包层收轮。
- 市场信息节流刷新（E2-7，WP-08）：满 MARKETS_REFRESH_S 秒，或名单里查不到合约的成员集合变了且距上次尝试满
  MARKETS_MISSING_RETRY_S 秒；连续第 2 次失败写 markets_refresh_failed。换日刷新照旧。
- 交易所拒单在「没开仓的原因」里可见（E2-9）：symbol_cycle.action = open_failed。
- 单币种金额（E2-10，WP-20）：settings.notional_by_symbol 里有的币按表里金额建逐币配置；表为空时与原来完全一样。
- 账户快照多三列：positions_ext、exchange_orders、holds。

第二阶段（约定 §3 E3）记账，只记录、不影响下单与平仓：
- 持仓行带开仓字段与本轮交易所值，逐笔带开仓字段、exit_cycle_id、est_*、cost_note（E3-1，WP-10）。
- 崩溃窗口补记（E3-2）：账本有持仓行、调用前后的状态文件都没有这一方向、也没记过逐笔 → 补记一笔 unrecorded 并写
  unrecorded_exit 事件（_drop_stale_positions 删行之前同样）。
- 真实成本（E3-3，WP-09，只在真实模式）：成交回补之后给在外部被平掉的逐笔配上平仓订单并查订单类型（GET），再按成交
  重算成本；每轮收尾读资金费流水（GET income），再把整账本的真实逐笔补算一遍。演练逐笔一律是估算（dry_estimate）。
"""
import glob
import json
import logging
import math
import os
import sqlite3
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from types import SimpleNamespace

from bit.multi.control_reader import safe_symbol, to_ccxt_symbol, valid_timeframe_pair
from bit.multi.engine_ledger import POSITION_ENTRY_KEYS, trade_fields_from_position
from bit.multi.redact import redact_text
from bit.config import bit_multi_config as multi_cfg
from bit.config import bit_long_term_config as long_term_config
from bit.config import bit_short_term_config as short_term_config
from bit.config import feature_switches as fs
from bit.config.bit_config import SUPPORTED_TIMEFRAMES, TIMEFRAME_MINUTES
from bit.bit_long_term_main import run_long_term_strategy
from bit.bit_short_term_main import run_short_term_strategy
from bit.strategy.bit_long_term.data_fetcher import LongTermDataFetcher
from bit.strategy.bit_long_term.order_executor import LongTermOrderExecutor
from bit.strategy.bit_long_term.position_manager import LongTermPositionManager
from bit.strategy.bit_long_term.risk_manager import LongTermRiskManager
from bit.strategy.bit_long_term.strategy_engine import LongTermDMRStrategy
from bit.strategy.bit_short_term.data_fetcher import ShortTermDataFetcher
from bit.strategy.bit_short_term.order_executor import ShortTermOrderExecutor
from bit.strategy.bit_short_term.position_manager import ShortTermPositionManager
from bit.strategy.bit_short_term.risk_manager import ShortTermRiskManager
from bit.strategy.bit_short_term.strategy_engine import ShortTermDMRStrategy
from common.balance_helper import extract_usdt_balance

_log = logging.getLogger('bit.multi.dispatcher')

WORKERS = multi_cfg.WORKERS
_SIDES = ('long', 'short')
_QUOTE_SUFFIX = '_USDT'
_MODEL_NAMES = {'ORIGINAL': 'm1', 'NEW': 'm2', 'HYBRID': 'm3'}
_BACKFILL_STATE_KEY = 'backfill_pending'    # engine_state 里本模块自己的键：{币: 从哪个时刻起回补}
_BACKFILL_MARGIN_MS = 60_000
_JSON_RETRY_S = 0.02
_DAY_MS = 86_400_000
_FUNDING_PAGE = 1000                        # E3-3：资金费流水每页最多几行（Binance income 的 limit 上限）


def _real_now_ms():
    return int(time.time() * 1000)


def _num(value):
    """有限的数值 → float；其他 → None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _text(value):
    return None if value is None else str(value)


def _sym(symbol):
    """统一成策略写法 'XXX/USDT'（去掉 ':USDT'）。"""
    return str(symbol).split(':', 1)[0]


def _g(value):
    """闸门事件明细里的数字（%.10g）；空值写 '-'。"""
    number = _num(value)
    return '-' if number is None else '%.10g' % number


def classify_external_exit(raw) -> str:
    """在外部被平掉的那一笔平仓订单（交易所原始行）→ exit_reason（约定 §3 E3-3）。"""
    raw = raw if isinstance(raw, dict) else {}
    order_type = str(raw.get('origType') or raw.get('type') or '').upper()
    client_id = str(raw.get('clientOrderId') or '')
    if order_type == 'STOP_MARKET':
        return 'external_stop'
    if order_type == 'LIQUIDATION' or client_id.startswith('autoclose-'):
        return 'external_liquidation'
    if client_id.startswith('adl_autoclose'):
        return 'external_adl'
    return 'external_other'


def _to_ms(value):
    """开仓时间 → 毫秒。数字按 unix 秒（已经是毫秒的原样）；字符串按本地时间的 ISO 写法。"""
    try:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            number = float(value)
            if not math.isfinite(number) or number <= 0:
                return None
            return int(number if number > 1e11 else number * 1000)
        if isinstance(value, str) and value.strip():
            return int(datetime.fromisoformat(value.strip()).timestamp() * 1000)
    except Exception:
        pass
    return None


def engine_model():
    """引擎当前的模型（内存里的功能开关）：'m1' | 'm2' | 'm3'。"""
    mode = fs.FEATURE_SWITCHES['running_model']['mode']
    return _MODEL_NAMES.get(mode, str(mode))


# ---------------------------------------------------------------- 状态文件路径（与原策略代码一致）

def state_dir(data_root) -> str:
    """持仓记录、DMR 前值、止损记录所在目录。原策略用 `if data_root:` 判断，这里相同。"""
    if data_root:
        return os.path.join(data_root, 'bit_positions')
    return os.path.join(multi_cfg.BIT_DIR, 'data', 'bit_positions')


def position_record_path(data_root, program, ccxt_symbol) -> str:
    return os.path.join(state_dir(data_root), 'bit_%s_term_position_%s.json' % (program, safe_symbol(ccxt_symbol)))


def dmr_state_path(data_root, program, ccxt_symbol) -> str:
    """DMR 前值文件（只有短周期程序有）。"""
    return os.path.join(state_dir(data_root), 'bit_%s_term_dmr_state_%s.json' % (program, safe_symbol(ccxt_symbol)))


def trailing_record_path(data_root, ccxt_symbol, timeframe) -> str:
    return os.path.join(state_dir(data_root), 'trailing_stop_%s_%s.json' % (safe_symbol(ccxt_symbol), timeframe))


def trailing_record_paths(data_root, ccxt_symbol) -> list:
    """这个币所有周期的止损记录文件（文件名里带周期；文件从不删除，有没有持仓要看 has_position）。"""
    pattern = os.path.join(glob.escape(state_dir(data_root)), 'trailing_stop_%s_*.json' % safe_symbol(ccxt_symbol))
    return sorted(glob.glob(pattern))


def read_json_tolerant(path) -> tuple:
    """('ok', dict) | ('missing', None) | ('unreadable', None)。解析失败时重试一次（原策略的写入不是原子的）。"""
    for attempt in (0, 1):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            return 'missing', None
        except ValueError:                      # 含 JSONDecodeError、UnicodeDecodeError
            if attempt == 0:
                time.sleep(_JSON_RETRY_S)
                continue
            return 'unreadable', None
        except OSError:
            return 'unreadable', None
        if isinstance(data, dict):
            return 'ok', data
        return 'unreadable', None               # 能解析但不是对象：同样按读不出来处理
    return 'unreadable', None


def read_position_record(data_root, program, ccxt_symbol) -> 'dict | None':
    """持仓记录；只有 side 是 'long' / 'short' 时才返回。"""
    status, data = read_json_tolerant(position_record_path(data_root, program, ccxt_symbol))
    if status == 'ok' and data.get('side') in _SIDES:
        return data
    return None


def _symbol_from_safe(safe):
    """文件名里的 'CYS_USDT' → 'CYS/USDT'；不是这种写法返回 None。"""
    if not safe.endswith(_QUOTE_SUFFIX):
        return None
    base = safe[:-len(_QUOTE_SUFFIX)]
    if not base or not base.isalnum():
        return None
    return base + '/USDT'


def _scan_state(data_root, program) -> dict:
    """扫一遍状态目录。返回 {币: {'sides', 'record', 'unreadable', 'trailing'}}，里面的每个币都算有持仓（D17）。"""
    found = {}

    def entry(symbol):
        return found.setdefault(symbol, {'sides': set(), 'record': False, 'unreadable': False, 'trailing': False})

    directory = glob.escape(state_dir(data_root))
    prefix = 'bit_%s_term_position_' % program
    for path in glob.glob(os.path.join(directory, prefix + '*.json')):
        symbol = _symbol_from_safe(os.path.basename(path)[len(prefix):-len('.json')])
        if symbol is None:
            continue
        status, data = read_json_tolerant(path)
        if status == 'ok' and data.get('side') in _SIDES:
            item = entry(symbol)
            item['record'] = True
            item['sides'].add(data['side'])
        elif status == 'unreadable':
            entry(symbol)['unreadable'] = True          # 文件在但读不出来：保守地算有持仓
    prefix = 'trailing_stop_'
    for path in glob.glob(os.path.join(directory, prefix + '*_*.json')):
        safe = os.path.basename(path)[len(prefix):-len('.json')].rpartition('_')[0]
        symbol = _symbol_from_safe(safe)
        if symbol is None:
            continue
        status, data = read_json_tolerant(path)
        if status == 'ok' and data.get('has_position'):
            item = entry(symbol)
            item['trailing'] = True
            side = str(data.get('side') or '').lower()
            if side in _SIDES:
                item['sides'].add(side)
    return found


def held_symbols(data_root, program) -> set:
    """本程序此刻有持仓的币（D17）：持仓记录有效，或任一止损记录 has_position 为真，或记录文件在但读不出来。"""
    return set(_scan_state(data_root, program))


def held_anomalies(data_root, program) -> list:
    """状态文件里的异常：记录读不出来；只有止损记录、没有持仓记录。供账户快照和自检说明用。"""
    return _anomalies(_scan_state(data_root, program))


def _anomalies(scan) -> list:
    result = []
    for symbol in sorted(scan):
        item = scan[symbol]
        if item['unreadable']:
            result.append({'kind': 'record_unreadable', 'symbol': symbol})
        elif item['trailing'] and not item['record']:
            result.append({'kind': 'trailing_only', 'symbol': symbol})
    return result


def _is_held(data_root, program, ccxt_symbol) -> bool:
    """单个币的 D17 判断（不扫整个目录）。"""
    status, data = read_json_tolerant(position_record_path(data_root, program, ccxt_symbol))
    if status == 'unreadable' or (status == 'ok' and data.get('side') in _SIDES):
        return True
    for path in trailing_record_paths(data_root, ccxt_symbol):
        status, data = read_json_tolerant(path)
        if status == 'ok' and data.get('has_position'):
            return True
    return False


def _supported(timeframe):
    return timeframe if isinstance(timeframe, str) and timeframe in SUPPORTED_TIMEFRAMES else None


def _settings_pair(settings) -> tuple:
    """设置里的 (短周期, 长周期)；settings 可以是 Settings，也可以是二元组。不合法时用缺省的 30m / 2h。"""
    if isinstance(settings, (tuple, list)) and len(settings) == 2:
        short, long = settings
    else:
        short, long = getattr(settings, 'timeframe_short', None), getattr(settings, 'timeframe_long', None)
    try:
        if valid_timeframe_pair(short, long):
            return short, long
    except Exception:
        pass
    return multi_cfg.DEFAULT_TIMEFRAME_SHORT, multi_cfg.DEFAULT_TIMEFRAME_LONG


def _trailing_timeframe(data_root, ccxt_symbol):
    """has_position 为真的止损记录里，最近修改的那个文件的周期。"""
    prefix_len = len('trailing_stop_%s_' % safe_symbol(ccxt_symbol))
    best, best_mtime = None, -1.0
    for path in trailing_record_paths(data_root, ccxt_symbol):
        timeframe = _supported(os.path.basename(path)[prefix_len:-len('.json')])
        if timeframe is None:
            continue
        status, data = read_json_tolerant(path)
        if status != 'ok' or not data.get('has_position'):
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime > best_mtime:
            best, best_mtime = timeframe, mtime
    return best


def effective_timeframes(data_root, program, ccxt_symbol, settings) -> tuple:
    """这个币实际使用的 (短周期, 长周期)（D7，逐个字段决定）。

    短周期程序：短周期 = 持仓记录里的 → 有持仓的止损记录文件名里的 → 设置；长周期 = 持仓记录里的 → 设置。
    长周期程序：长周期 = 持仓记录里的 → 止损记录文件名里的 → 设置；短周期始终用设置（DV-08）。
    """
    base_short, base_long = _settings_pair(settings)
    record = read_position_record(data_root, program, ccxt_symbol) or {}
    record_short, record_long = _supported(record.get('timeframe_short')), _supported(record.get('timeframe_long'))
    if program == 'long':
        return base_short, record_long or _trailing_timeframe(data_root, ccxt_symbol) or base_long
    return record_short or _trailing_timeframe(data_root, ccxt_symbol) or base_short, record_long or base_long


def slot_time_ms(now_ms, timeframe) -> int:
    """本轮对应的 K 线开盘时刻：周期不超过 1 小时的，把当前时间向下取整到周期长度；更长的周期用当前时间。"""
    now = int(now_ms() if callable(now_ms) else now_ms)
    minutes = TIMEFRAME_MINUTES.get(timeframe) if isinstance(timeframe, str) else None
    if minutes and minutes <= 60:
        return now - now % (minutes * 60_000)
    return now


# ---------------------------------------------------------------- 事件 → 行

def _digest(events) -> dict:
    """把一次调用收到的事件按种类归拢。每项是 (收到时刻, payload)。"""
    d = {'fetch': None, 'signal': None, 'error': None, 'denied': None,
         'opens': [], 'open_failed': [], 'closes': [], 'stop_closes': [], 'claims': []}
    for ts, kind, payload, _ids in events:
        item = (ts, payload)
        if kind == 'fetch':
            if d['fetch'] is None:
                d['fetch'] = item
        elif kind == 'signal':
            d['signal'] = item
        elif kind == 'error':
            if d['error'] is None:
                d['error'] = item
        elif kind == 'open_denied':
            d['denied'] = item
        elif kind == 'open':
            d['opens'].append(item)
        elif kind == 'open_failed':
            d['open_failed'].append(item)
        elif kind == 'close':
            d['closes'].append(item)
        elif kind == 'stop_close':
            d['stop_closes'].append(item)
        elif kind == 'claim':
            d['claims'].append(item)
    return d


def _action(digest, exc_text, appeared) -> tuple:
    """(action, error)。优先级：error > stop_close > reverse > close > open > claim > none。"""
    error = None
    if exc_text:
        error = exc_text                                    # 异常从入口函数里冒出来
    elif digest['error'] is not None:
        error = _text(digest['error'][1].get('error')) or 'error'
    elif digest['fetch'] is None:
        error = 'strategy_internal'
    elif not digest['fetch'][1].get('ok'):
        error = 'fetch_failed'
    elif not (digest['signal'] or digest['stop_closes'] or digest['claims']):
        error = 'strategy_internal'                         # 取数成功，但策略内部出错被它自己吞掉了
    if error:
        return 'error', error[:500]
    if digest['stop_closes']:
        return 'stop_close', None
    if any(payload.get('reason') == 'reverse' for _ts, payload in digest['closes']):
        return 'reverse', None
    if digest['closes']:
        return 'close', None
    if digest['opens']:
        return 'open', None
    if digest['claims'] or appeared:                        # 没有 open 事件却多出一条持仓记录：认领
        return 'claim', None
    return 'none', None


def _order_categories(db_path, ids) -> dict:
    """查这些 order_event 的类别（单独的只读连接，不占账本锁）。查不到返回 {}。"""
    if not db_path or not ids:
        return {}
    try:
        uri = 'file:%s?mode=ro' % urllib.parse.quote(os.path.abspath(str(db_path)))
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            marks = ','.join('?' * len(ids))
            rows = conn.execute('SELECT id, category FROM order_event WHERE id IN (%s)' % marks, list(ids)).fetchall()
            return dict(rows)
        finally:
            conn.close()
    except Exception:
        return {}


def _read_rss_kb() -> tuple:
    """(VmRSS, VmHWM)，单位 kB；读不到的为 None。"""
    rss = peak = None
    try:
        with open('/proc/self/status', 'r', encoding='utf-8') as f:
            for line in f:
                if line.startswith('VmRSS:'):
                    rss = int(line.split()[1])
                elif line.startswith('VmHWM:'):
                    peak = int(line.split()[1])
    except Exception:
        pass
    return rss, peak


# ---------------------------------------------------------------- 调度器

class Dispatcher:
    """多币种调度器。全进程一个实例；run_cycle 在主线程里调用，逐币处理在工作线程里。"""

    def __init__(self, program, mode, pool, ledger, arbiter, control_reader, daily_reset, selfcheck,
                 now_ms=None, workers=WORKERS, guard=None):
        if program not in ('short', 'long'):
            raise ValueError("program 只能是 'short' 或 'long'")
        if mode not in ('dry', 'live'):
            raise ValueError("mode 只能是 'dry' 或 'live'")
        self.program = program
        self.mode = mode
        self.pool = pool
        self.ledger = ledger
        self.arbiter = arbiter
        self.control_reader = control_reader
        self.daily_reset = daily_reset
        self.selfcheck = selfcheck                      # refresh(settings, watchlist) -> dict；ok；detail
        self._now_ms = now_ms or _real_now_ms
        self.engine_lock = threading.Lock()             # run_cycle 全程持有；switch_model 也要拿
        self.data_root = multi_cfg.DRY_DATA_ROOT if mode == 'dry' else None
        self._locks_guard = threading.Lock()
        self._symbol_locks = {}
        # 只建这一个线程池，每一轮都复用：工作线程和客户端的绑定在整个进程期间不变
        self._executor = ThreadPoolExecutor(max_workers=max(1, int(workers)), thread_name_prefix='bit-multi')
        # 配置用的「上一次合法的值」：第一轮之前是缺省值
        self._pair = (multi_cfg.DEFAULT_TIMEFRAME_SHORT, multi_cfg.DEFAULT_TIMEFRAME_LONG)
        self._notional = float(multi_cfg.DEFAULT_NOTIONAL_USDT)
        self._tf_stored = None                          # D14：账本读不到时用的内存副本
        self._rss_peak_kb = 0
        self._fill_lock = threading.Lock()
        self._fill_marks = self._load_fill_marks()      # 仅真实模式：下过单、还没做成交回补的币
        # ---- 第二阶段（约定 §3 E2）
        self.guard = guard                              # 外包层；为空时走原路径
        self._notional_table = {}                       # E2-10：单币种单笔金额 {'XXX/USDT': 金额}（上一次合格设置里的）
        self._markets_ok_ms = self._now()               # E2-7：池启动时刚加载过市场信息
        self._markets_try_ms = self._now()
        self._markets_fail_streak = 0
        self._markets_missing_seen = frozenset()        # 上一次刷新时「名单里查不到合约的成员」集合
        # ---- 第二阶段（约定 §3 E3-3）
        self._funding_last_ok = True                    # 上一次资金费读取成功（失败事件只在成功之后第一次失败时写）

    # ------------------------------------------------------------------ 小工具

    def _now(self):
        try:
            return int(self._now_ms())
        except Exception:
            return _real_now_ms()

    def _safe(self, what, fn, *args, default=None):
        """调用一个不该影响主流程的函数；出错只记日志。"""
        try:
            return fn(*args)
        except Exception:
            _log.exception('调度器：%s出错', what)
            return default

    def symbol_lock(self, ccxt_symbol) -> threading.Lock:
        """每个币一把锁；工作线程和指令线程处理这个币之前都要先拿。"""
        key = _sym(ccxt_symbol)
        with self._locks_guard:
            lock = self._symbol_locks.get(key)
            if lock is None:
                lock = self._symbol_locks[key] = threading.Lock()
            return lock

    def _own(self, pair):
        """(短, 长) 里本程序自己的那个周期。"""
        return pair[0] if self.program == 'short' else pair[1]

    def notional_for(self, symbol) -> float:
        """E2-10：这个币的单笔名义金额（上一次合格设置里的单币种表有就用它，否则全局单笔金额）。"""
        return self._notional_table.get(_sym(symbol), self._notional)

    @staticmethod
    def _ctx_notional(ctx, symbol) -> float:
        """E2-10：本轮快照里这个币的单笔名义金额。"""
        return ctx.notional_table.get(_sym(symbol), ctx.notional)

    def _refresh_pair(self, settings) -> tuple:
        """设置读得到且周期合法时更新「上一次合法的周期」；否则沿用旧值（D7）。"""
        if getattr(settings, 'ok', False) is True and getattr(settings, 'timeframes_valid', False) is True:
            self._pair = (settings.timeframe_short, settings.timeframe_long)
        return self._pair

    def active_timeframes(self) -> set:
        """需要排进调度表的周期：设置里本程序的周期（合法时）∪ 各持仓币实际使用的周期。不抛异常。"""
        frames = {self._own(self._pair)}
        try:
            pair = self._refresh_pair(self.control_reader.read_settings())
            frames = {self._own(pair)}
            for symbol in held_symbols(self.data_root, self.program):
                frames.add(self._own(effective_timeframes(self.data_root, self.program, symbol, pair)))
        except Exception:
            _log.exception('调度器：计算需要调度的周期出错')
        return frames

    # ------------------------------------------------------------------ 逐币配置和对象

    def make_configs(self, ccxt_symbol, tf_short, tf_long, notional) -> tuple:
        """(短周期配置副本, 长周期配置副本)。演练：状态放到演练目录、风控账本用演练账本名、密钥置空（D2）。"""
        symbol = _sym(ccxt_symbol)
        dry = self.mode == 'dry'
        short_kwargs = {'log_file': multi_cfg.multi_log_file('short', dry)}
        long_kwargs = {'log_file': multi_cfg.multi_log_file('long', dry)}
        if dry:
            short_kwargs.update(data_root=self.data_root, risk_ledger_name=multi_cfg.DRY_RISK_LEDGER_SHORT)
            long_kwargs.update(data_root=self.data_root, risk_ledger_name=multi_cfg.DRY_RISK_LEDGER_LONG)
        cfg = short_term_config.make_symbol_config(symbol, notional, tf_short, tf_long, **short_kwargs)
        long_cfg = long_term_config.make_symbol_config(symbol, notional, tf_short, tf_long, **long_kwargs)
        if dry:
            for one in (cfg, long_cfg):
                one['api_key'] = ''
                one['api_secret'] = ''
        return cfg, long_cfg

    def build_symbol_objects(self, ccxt_symbol, client, event_sink=None) -> dict:
        """给指令执行用：按原入口的顺序建好这个币的各个对象（不带开仓许可），并已加载持仓记录。

        调用方必须已经拿着 symbol_lock(币)。周期按 D7 取，金额取上一次合法设置里的单笔金额（单币种表里有就用它）。
        """
        symbol = _sym(ccxt_symbol)
        tf_short, tf_long = effective_timeframes(self.data_root, self.program, symbol, self._pair)
        cfg, long_cfg = self.make_configs(symbol, tf_short, tf_long, self.notional_for(symbol))
        if self.program == 'short':
            program_cfg = cfg
            fetcher = ShortTermDataFetcher(config=cfg, exchange=client)
            pm = ShortTermPositionManager(fetcher.exchange, config=cfg)
            oe = ShortTermOrderExecutor(fetcher.exchange, pm, config=cfg, data_fetcher=fetcher)
            rm = ShortTermRiskManager(fetcher.exchange, config=cfg)
            long_fetcher = LongTermDataFetcher(config=long_cfg, exchange=client)
            engine = ShortTermDMRStrategy(fetcher, oe, pm, rm, long_fetcher, config=cfg,
                                          open_permit=None, event_sink=event_sink)
        else:
            program_cfg = long_cfg
            fetcher = LongTermDataFetcher(config=long_cfg, exchange=client)
            pm = LongTermPositionManager(fetcher.exchange, config=long_cfg)
            oe = LongTermOrderExecutor(fetcher.exchange, pm, config=long_cfg, data_fetcher=fetcher)
            rm = LongTermRiskManager(fetcher.exchange, config=long_cfg)
            long_fetcher = None
            engine = LongTermDMRStrategy(fetcher, oe, pm, rm, config=long_cfg,
                                         open_permit=None, event_sink=event_sink)
        engine._load_strategy_position()        # 构造函数不加载持仓记录，这一步必须有
        return {'cfg': cfg, 'long_cfg': long_cfg, 'program_cfg': program_cfg, 'fetcher': fetcher, 'pm': pm,
                'oe': oe, 'rm': rm, 'engine': engine, 'long_fetcher': long_fetcher,
                'timeframes': (tf_short, tf_long)}

    # ------------------------------------------------------------------ 成交回补的记号（仅真实模式）

    def _load_fill_marks(self) -> dict:
        try:
            if self.mode != 'live':
                return {}
            data = json.loads(self.ledger.get_state(_BACKFILL_STATE_KEY) or '{}')
            return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_fill_marks(self):
        with self._fill_lock:
            snapshot = dict(self._fill_marks)
        self._safe('保存回补记号', self.ledger.set_state, _BACKFILL_STATE_KEY, snapshot)

    def note_orders(self, ccxt_symbol, since_ms=None) -> None:
        """记下「这个币下过单，下次要做成交回补」。指令执行下单后也可以调用。不抛异常。"""
        try:
            if self.mode != 'live':
                return
            symbol = _sym(ccxt_symbol)
            since = int(since_ms) if since_ms is not None else self._now() - _BACKFILL_MARGIN_MS
            with self._fill_lock:
                old = self._fill_marks.get(symbol)
                self._fill_marks[symbol] = since if old is None else min(old, since)
            self._save_fill_marks()
        except Exception:
            _log.exception('调度器：记录回补记号出错')

    def _backfill(self, client, symbol) -> None:
        """这个币上次回补之后下过单：回补成交，再把估算的交易行改成实际值。回补失败时记号保留。

        第二阶段 E3-3：回补成功之后、删记号之前，先给在外部被平掉的逐笔配上平仓订单并查订单类型（GET，每笔一次），
        再按成交重算成本（apply_costs）。限频冷却期内不查订单：没查完的留到下次（记号保留）。
        """
        with self._fill_lock:
            since = self._fill_marks.get(symbol)
        if since is None:
            return
        if self.ledger.backfill_fills(client, symbol, since) == -1:
            return
        done = self._safe('外部平仓归类', self._classify_external_exits, client, symbol, default=True)
        self._apply_costs(symbol)
        if done is False:
            return                                  # 限频冷却期内没查完：记号保留，下次接着查
        with self._fill_lock:
            if self._fill_marks.get(symbol) == since:   # 期间又下过单的话记号会变小，那就留着
                del self._fill_marks[symbol]
        self._save_fill_marks()

    # ------------------------------------------------------------------ 第二阶段 E3-3：真实成本记账（WP-09）

    def _rate_limited(self) -> bool:
        rate = getattr(self.pool, 'rate', None)
        return bool(rate is not None and rate.limited(self._now()))

    def _classify_external_exits(self, client, symbol) -> bool:
        """在外部被平掉的逐笔配上平仓订单（账本按成交找），查订单类型定 exit_reason；查不到 → 'external' 并带
        exit_kind_unknown。返回 False = 限频冷却期内停下、没查完（不发请求，留到下次）。"""
        for item in self.ledger.external_exit_candidates(symbol) or []:
            if self._rate_limited():
                return False
            note = None
            try:
                raw = client.read_order(symbol, order_id=item['order_id'])
                if not isinstance(raw, dict):
                    raise TypeError('order answer is not an object')
                reason = classify_external_exit(raw)
            except Exception as exc:
                if self._rate_limited():                # 这一次碰上限频：不算查不到，留到下次
                    return False
                _log.warning('外部平仓的订单类型查不到 %s %s: %s', symbol, item['order_id'], type(exc).__name__)
                reason, note = 'external', 'exit_kind_unknown'
            self.ledger.set_trade_exit(item['trade_id'], item['order_id'], reason, note)
        return True

    def _apply_costs(self, symbol) -> None:
        """按已回补的成交重算这个币的成本。扩展不可用时走 v1 的原逻辑（约定 §2.3 第 4 步：apply_fills_to_trades）。"""
        if getattr(self.ledger, 'ext_ready', False) is True:
            self.ledger.apply_costs(symbol, now_ms=self._now(), funding_checked_ms=self.ledger.funding_checked_ms(),
                                    retry_days=multi_cfg.COST_RETRY_DAYS)
        else:
            self.ledger.apply_fills_to_trades(symbol)

    @staticmethod
    def _funding_row(raw):
        """资金流水原始行 → (funding 表的一行, 是否坏行)。

        币种换算不了 → (None, False)：跳过、不入库，照常可以判读完（约定「换算不了的行跳过」指币种）。
        不是字典、或币能换算但 tranId / income / time 解析不了 → (None, True)：同样不入库，但这一轮不算读完、
        不写 funding_checked_ms（R-25 ② / E3-V-4 第 2 点：否则这一行资金费永远缺了，后续可能判 actual）。
        """
        if not isinstance(raw, dict):
            return None, True
        symbol = to_ccxt_symbol(raw.get('symbol'))
        if symbol is None:
            return None, False
        try:
            tran_id = raw['tranId']
            if tran_id is None or str(tran_id).strip() == '':
                raise ValueError('empty tranId')
            amount = float(raw['income'])
            if not math.isfinite(amount):
                raise ValueError('income is not finite')
            return {'tran_id': str(tran_id), 'symbol': symbol, 'amount': amount,
                    'asset': raw.get('asset'), 'ts_ms': int(raw['time']), 'mode': 'live'}, False
        except (KeyError, TypeError, ValueError, OverflowError):
            return None, True

    def _fetch_funding(self, client, cycle_id=None) -> None:
        """真实模式读资金费流水（GET income，FUNDING_FEE）存进 funding 表（按 tran_id 去重）。

        起点 = max(已入库的最大时刻 + 1, 现在 − FUNDING_LOOKBACK_DAYS 天)；一页 1000 行，最多 FUNDING_MAX_CALLS 页；
        某一页不满 1000 行 = 读完，才写 funding_checked_ms（这一次读取发出前的时刻）。限频冷却期内不读。
        出错：上一次是成功的才写一条 funding_read_failed；本轮不写 funding_checked_ms。
        R-25 ② / E3-V-4：回答不是列表 → 按读取失败处理；有坏行（_funding_row）→ 这一轮不写 funding_checked_ms；
        每一页发出之前都复查限频冷却期，冷却中就返回（不写 funding_checked_ms、不算失败）。
        """
        if self.mode != 'live' or self._rate_limited():
            return
        began = self._now()
        start = max((self.ledger.max_funding_ts() or 0) + 1, began - int(multi_cfg.FUNDING_LOOKBACK_DAYS) * _DAY_MS)
        broken = 0
        try:
            for _call in range(int(multi_cfg.FUNDING_MAX_CALLS)):
                if self._rate_limited():
                    return                              # 中途别的线程碰上限频：后面几页留到下一轮
                rows = client.read_income('FUNDING_FEE', start, _FUNDING_PAGE)
                if not isinstance(rows, list):
                    raise TypeError('income answer is not a list')
                parsed = [self._funding_row(raw) for raw in rows]
                stored = [item for item, _bad in parsed if item is not None]
                broken += sum(1 for _item, bad in parsed if bad)
                if stored:
                    self.ledger.add_funding_rows(stored)
                if len(rows) < _FUNDING_PAGE:
                    if broken:
                        _log.warning('资金费流水有 %d 行解析不了，这一轮不算读完', broken)
                    else:
                        self.ledger.set_state('funding_checked_ms', began)
                    break
                times = [int(_num(raw.get('time'))) for raw in rows
                         if isinstance(raw, dict) and _num(raw.get('time')) is not None]
                following = max(times) if times else start
                if following <= start:
                    break                               # 同一毫秒里超过一页：不再往下取，也不算读完
                start = following                       # 同一毫秒的行靠 tran_id 去重
        except Exception as exc:
            _log.warning('读取资金费流水失败: %s', type(exc).__name__)
            if self._funding_last_ok:
                self.ledger.add_gate_event('funding_read_failed', None, type(exc).__name__, cycle_id)
            self._funding_last_ok = False
            return
        self._funding_last_ok = True

    # ------------------------------------------------------------------ 一轮

    def run_cycle(self, timeframe, trigger_ms=None) -> dict:
        """跑一轮。绝不抛异常；返回本轮汇总。"""
        summary = {'cycle_id': -1, 'program': self.program, 'mode': self.mode, 'timeframe': timeframe,
                   'trigger_ms': trigger_ms, 'started_ms': None, 'finished_ms': None, 'model': None,
                   'symbols': 0, 'ok': 0, 'errors': 0, 'skipped': 0, 'opens': 0, 'closes': 0, 'note': None}
        try:
            with self.engine_lock:
                self._run_cycle_locked(timeframe, trigger_ms, summary)
        except Exception:
            _log.exception('调度器：本轮出错（%s）', timeframe)
            summary['note'] = summary.get('note') or 'cycle_error'
        return summary

    def _run_cycle_locked(self, timeframe, trigger_ms, summary):
        # ---- 步骤 1：时刻、换日、设置和名单（本轮快照）
        started = self._now()
        trigger_ms = int(trigger_ms) if trigger_ms is not None else slot_time_ms(started, timeframe)
        summary['started_ms'], summary['trigger_ms'] = started, trigger_ms
        rolled = self._safe('换日检查', self.daily_reset.check) is True
        if rolled:
            # D23：换日后的第一轮，定范围之前刷新一次市场信息（失败时池里沿用原来的，只记警告）
            self._markets_try_ms = self._now()
            if self._safe('刷新市场信息', self.pool.refresh_markets) is True:
                self._markets_ok_ms = self._now()       # E2-7：记下结果
        settings = self.control_reader.read_settings()
        watchlist = self.control_reader.read_watchlist()
        self._safe('节流刷新市场信息', self._maybe_refresh_markets, watchlist, rolled)     # E2-7（WP-08）
        pair = self._refresh_pair(settings)             # 设置不可用时沿用上一次合法的值；开仓由开仓许可拦住
        settings_ok = getattr(settings, 'ok', False) is True
        if settings_ok:
            self._notional = float(settings.trade_notional_usdt)
            self._notional_table = dict(getattr(settings, 'notional_by_symbol', ()) or ())     # E2-10
        model = self._safe('读取模型', engine_model)
        summary['model'] = model
        cycle_id = self.ledger.begin_cycle({
            'program': self.program, 'timeframe': timeframe, 'trigger_ms': trigger_ms, 'started_ms': started,
            'settings_version': settings.settings_version if settings_ok else None,
            'business_date': self._safe('业务日', self.daily_reset.business_date), 'model': model, 'mode': self.mode})
        if not isinstance(cycle_id, int) or cycle_id <= 0:
            cycle_id = None                             # 账本写不进去：本轮照常做，各行不带轮次号
        else:
            summary['cycle_id'] = cycle_id
        ctx = SimpleNamespace(cycle_id=cycle_id, timeframe=timeframe, trigger_ms=trigger_ms, pair=pair,
                              notional=self._notional, model=model, listed=set(), account={}, ledger_rows={},
                              # 第二阶段（E2-10、E2-4、E2-6）
                              notional_table=dict(self._notional_table),
                              settings_version=settings.settings_version if settings_ok else None,
                              account_ext={}, qty_check={}, symbol_config={},
                              expected=self._expected_values(settings))
        account, extras, results, began = None, {'untracked': [], 'anomalies': []}, [], False
        try:
            # ---- 步骤 2：自检；周期变更处理（D14）
            selfcheck_ok, selfcheck_detail = self._selfcheck(settings, watchlist)
            self._safe('周期变更处理', self._timeframe_change, settings, cycle_id)
            # ---- 步骤 3：轮前检查（D6）
            client = self.pool.client_for_thread()
            client.set_context(None, cycle_id, 'unknown')
            account = self._preflight(client, started)
            if account['positions'] is None:
                summary['note'] = account['note']       # 持仓读不到：整轮跳过
            else:
                # ---- 步骤 4、5：跟踪范围和分组
                group1, group2 = self._scope(ctx, watchlist, account, extras, results, started)
                if self.guard is not None:
                    # E2-4：轮前核对出错只记日志。外包层开轮也经 _safe（主控裁定 §10 R-17 ③，取代 v1.2 D-S-9「不包
                    # _safe」）：它出错时 _cycle_ready 保持假，外包层第 ⓪ 项让本轮各币新开一律 guard_error
                    # guard_cycle_not_ready（并写 guard_error 事件），②④ 不会因状态缺失静默放行；原许可照常开轮，
                    # 信号平仓、移动止损更新照常执行（X-08：外包层出错只拒新开、不挡平仓）
                    self._safe('轮前核对', self.guard.reconcile, ctx, account, extras, client)
                    self._safe('外包层开轮', self.guard.begin_cycle, ctx, extras, account, settings)
                self.arbiter.begin_cycle(
                    cycle_id, self.program, model, selfcheck_ok, selfcheck_detail,
                    {'ok': True, 'equity': account['equity'], 'gross_notional': account['gross'],
                     'available': account['available'], 'leverage_of': account.get('leverage_of') or {}},
                    list(group2), settings)             # 交给开仓许可的是这一次真实读到的设置
                began = True
                # ---- 步骤 6、7：先跑有持仓的一组并等它做完，再按入选先后提交没持仓的一组
                results.extend(self._run_group(ctx, group1, 1))
                results.extend(self._run_group(ctx, group2, 2))
                if self.mode == 'live':
                    self._safe('补做成交回补', self._backfill_others, client, {r['symbol'] for r in results})
                self._safe('清理账本里多余的持仓行', self._drop_stale_positions, ctx, {r['symbol'] for r in results})
        except Exception:
            _log.exception('调度器：本轮中途出错（%s）', timeframe)
            summary['note'] = summary.get('note') or 'cycle_error'
        finally:
            self._safe('清掉本轮持仓快照', self.pool.clear_cycle_positions)      # D20
            self._safe('清掉 K 线登记', self.pool.clear_kline_state)            # E2-11（WP-07）
            if self.guard is not None:
                self._safe('外包层收轮', self.guard.end_cycle)
            # ---- 步骤 8：收尾
            if began:
                self.arbiter.end_cycle()
            self._safe('本轮收尾', self._finish_cycle, ctx, settings, account, extras, results, summary)

    @staticmethod
    def _expected_values(settings) -> dict:
        """本轮设置里的三个期望值（设置不合格时全为 None）。"""
        if getattr(settings, 'ok', False) is not True:
            return {'leverage_max': None, 'margin_mode': None, 'multi_assets': None}
        return {'leverage_max': getattr(settings, 'expected_leverage_max', None),
                'margin_mode': getattr(settings, 'expected_margin_mode', None),
                'multi_assets': getattr(settings, 'expected_multi_assets', None)}

    def _maybe_refresh_markets(self, watchlist, rolled) -> None:
        """E2-7（WP-08）：市场信息节流刷新。换日那一轮已刷过：只记下此刻查不到合约的成员集合。"""
        now = self._now()
        missing = None
        try:
            if watchlist.usable(now) is True:
                missing = frozenset(m.symbol for m in watchlist.ordered() if not self.pool.has_market(m.symbol))
        except Exception:
            _log.exception('调度器：计算名单里查不到合约的成员出错')
        if rolled:
            if missing is not None:
                self._markets_missing_seen = missing
            return
        due = now - self._markets_ok_ms >= multi_cfg.MARKETS_REFRESH_S * 1000
        if not due and missing and missing != self._markets_missing_seen \
                and now - self._markets_try_ms >= multi_cfg.MARKETS_MISSING_RETRY_S * 1000:
            due = True                                  # 名单有币查不到合约，且这个集合和上一次刷新时不同
        if not due:
            return
        self._markets_try_ms = now
        if missing is not None:
            self._markets_missing_seen = missing
        limited = self._safe('读限频状态', self.pool.rate.limited, now, default=False)
        ok = self.pool.refresh_markets()                # 不抛异常；失败沿用旧的
        if ok is True:
            self._markets_ok_ms = now
            self._markets_fail_streak = 0
            return
        self._markets_fail_streak += 1
        if self._markets_fail_streak == 2:
            self.ledger.add_gate_event('markets_refresh_failed', None, '%s last_ok_ms=%d' % (
                'rate_limited' if limited else 'refresh_failed', self._markets_ok_ms), None)

    def _selfcheck(self, settings, watchlist) -> tuple:
        try:
            self.selfcheck.refresh(settings, watchlist, per_cycle=True)     # E2-6：每轮复查（持仓模式放宽只在这里）
            return self.selfcheck.ok is True, str(self.selfcheck.detail or '')
        except Exception:
            _log.exception('调度器：自检出错，本轮不允许新开仓')
            return False, 'selfcheck_error'

    def _timeframe_change(self, settings, cycle_id) -> None:
        """D14：设置里的周期和账本里记的不一样时，删掉没有持仓的币的 DMR 前值文件（回到首次运行的状态）。"""
        if not (getattr(settings, 'ok', False) is True and getattr(settings, 'timeframes_valid', False) is True):
            return
        new = '%s|%s' % (settings.timeframe_short, settings.timeframe_long)
        stored = self.ledger.get_state('tf_pair') or self._tf_stored
        if stored == new:
            self._tf_stored = new
            return
        if stored:                                      # 第一次运行、还没存过：只存，不删
            removed = 0
            held = held_symbols(self.data_root, self.program)
            prefix = 'bit_%s_term_dmr_state_' % self.program
            pattern = os.path.join(glob.escape(state_dir(self.data_root)), prefix + '*.json')
            for path in sorted(glob.glob(pattern)):
                symbol = _symbol_from_safe(os.path.basename(path)[len(prefix):-len('.json')])
                if symbol is None or symbol in held:
                    continue
                with self.symbol_lock(symbol):
                    if _is_held(self.data_root, self.program, symbol):
                        continue
                    try:
                        os.remove(path)
                        removed += 1
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        _log.warning('周期变更：删除 DMR 前值文件失败 %s: %s', symbol, type(exc).__name__)
            self.ledger.add_gate_event('timeframe_change', None,
                                       '%s -> %s dmr_state_removed=%d' % (stored, new, removed), cycle_id)
            _log.info('周期变更 %s -> %s：已删除 %d 个没有持仓的币的 DMR 前值文件', stored, new, removed)
        self.ledger.set_state('tf_pair', new)
        self._tf_stored = new

    def _preflight(self, client, now) -> dict:
        """一次全账户读取。positions 为 None 表示持仓读不到（整轮跳过）；equity 为 None 表示余额读不到。"""
        account = {'positions': None, 'equity': None, 'available': None, 'gross': None, 'note': None,
                   'orders': None, 'config': None, 'leverage_of': {}, 'positions_read_ms': None}
        if self.mode == 'dry':
            if self.pool.dry_book is not None and not self.pool.rate.limited(now):
                self.pool.dry_book.refresh_prices()     # 取真实行情刷新账簿里的最新价；之后的读取都由账簿回答
        elif self.pool.rate.limited(now):
            account['note'] = 'rate_limited'            # 限频冷却期内不再发请求
            return account
        if self.guard is not None:
            # E2-4：先读挂单、后读持仓（止损单在两次读取之间触发时，不会误报「止损缺失」）
            account['orders'] = self._safe('读挂单', self.guard.read_exchange_orders, client, default=None)
        account['positions_read_ms'] = self._now()      # E2-4 第 5 步：数量核对用
        raw_rows = None
        for _attempt in range(2):
            try:
                raw_rows = client.fetch_positions()
                account['positions'] = self._account_rows(raw_rows)
                break
            except Exception as exc:
                _log.warning('轮前检查：读取账户持仓失败: %s', type(exc).__name__)
                if self.pool.rate.limited(self._now()):
                    break
        if account['positions'] is None:
            account['note'] = 'account_unreachable'
            return account
        if self.mode == 'live':
            # D20：把这次读到的账户持仓交给池；本轮里限频时，各币读持仓由它回答（一轮结束时清掉）
            self._safe('交出本轮持仓快照', self.pool.set_cycle_positions, raw_rows, self._now())
        try:
            balance = extract_usdt_balance(client.fetch_balance())
            account['equity'], account['available'] = _num(balance['total']), _num(balance['free'])
        except Exception as exc:
            _log.warning('轮前检查：读取账户余额失败，本轮不允许新开仓: %s', type(exc).__name__)
        if self.guard is not None:
            # E2-6：读余额之后读账户设置（演练不查）；各币交易所杠杆交给开仓许可的保证金预检（E2-5）
            config = self._safe('读账户设置', self.guard.read_account_config, client, default=None)
            account['config'] = config
            if isinstance(config, dict) and isinstance(config.get('all'), dict):
                account['leverage_of'] = {symbol: item['leverage'] for symbol, item in config['all'].items()
                                          if isinstance(item, dict) and item.get('leverage') is not None}
        notionals = [row['notional'] for row in account['positions']]
        account['gross'] = None if any(n is None for n in notionals) else float(sum(notionals))
        return account

    @staticmethod
    def _account_rows(positions) -> list:
        """账户里数量不为零的 U 本位（USDT）合约持仓，整理成统一的几个字段。"""
        rows = []
        for pos in positions or []:
            raw_symbol = str(pos.get('symbol') or '')
            if not raw_symbol.endswith(':USDT') or '/USDT' not in raw_symbol:
                continue
            info = pos.get('info') if isinstance(pos.get('info'), dict) else {}
            contracts = _num(pos.get('contracts'))
            signed = _num(info.get('positionAmt'))
            if contracts is None:
                contracts = signed
            if contracts is None or abs(contracts) == 0:
                continue
            side = str(pos.get('side') or '').lower()
            if side not in _SIDES:
                side = str(info.get('positionSide') or '').lower()
            if side not in _SIDES:
                side = 'short' if (signed if signed is not None else contracts) < 0 else 'long'
            mark = _num(pos.get('markPrice'))
            notional = abs(contracts * mark) if mark else None
            if notional is None and _num(pos.get('notional')) is not None:
                notional = abs(_num(pos.get('notional')))
            liquidation = _num(pos.get('liquidationPrice'))
            rows.append({'symbol': _sym(raw_symbol), 'side': side, 'contracts': abs(contracts),
                         'mark_price': mark, 'notional': notional,
                         'unrealized_pnl': _num(pos.get('unrealizedPnl')),
                         # 第二阶段 E2-6：账户快照 positions_ext 用（强平价 0 当空）
                         'liquidation_price': liquidation if liquidation else None,
                         'initial_margin': _num(pos.get('initialMargin'))})
        return rows

    def _scope(self, ctx, watchlist, account, extras, results, now) -> tuple:
        """步骤 4、5：定出本轮要处理的币，分成有持仓的一组和没持仓的一组（按入选先后）。"""
        scan = _scan_state(self.data_root, self.program)
        held = set(scan)
        ordered = [m.symbol for m in watchlist.ordered()] if watchlist.usable(now) else []
        ctx.listed = set(ordered)
        ctx.account = {(row['symbol'], row['side']): row for row in account['positions']}
        ctx.ledger_rows = {(row.get('symbol'), row.get('side')): row
                           for row in self.ledger.list_positions(self.program)}
        # 账户里有、但本程序没有记录的持仓；状态文件里的异常
        for row in account['positions']:
            item = scan.get(row['symbol'])
            tracked = item is not None and (item['unreadable'] or row['side'] in item['sides']
                                            or (item['trailing'] and not item['sides']))
            if not tracked:
                extras['untracked'].append({'symbol': row['symbol'], 'side': row['side'],
                                            'contracts': row['contracts'], 'notional': row['notional']})
        extras['anomalies'] = _anomalies(scan)
        # 模型二：账户里有持仓的 U 本位永续合约也在范围内（会被原策略接管）
        account_symbols = set()
        if ctx.model == 'm2':
            account_symbols = {row['symbol'] for row in account['positions'] if self.pool.has_market(row['symbol'])}
        first = held | account_symbols
        group1, group2 = [], []
        for symbol in sorted(first) + [s for s in ordered if s not in first]:
            pair = effective_timeframes(self.data_root, self.program, symbol, ctx.pair) if symbol in held else ctx.pair
            if self._own(pair) != ctx.timeframe:
                continue                                # 这个币用的是别的周期，由那个周期的轮次处理
            if symbol in held and not self.pool.has_market(symbol):
                # 有持仓的币即使合约清单里查不到（或已停止交易）也不跳过：照常交给原策略管理，并留一条记录供人工处理
                extras['anomalies'].append({'symbol': symbol, 'kind': 'held_no_market'})
                self.ledger.add_gate_event('held_no_market', symbol, 'held symbol has no active market', ctx.cycle_id)
            elif not self.pool.has_market(symbol):
                row = {'cycle_id': ctx.cycle_id, 'symbol': symbol, 'program': self.program,
                       'timeframe': ctx.timeframe, 'timeframe_long': pair[1],
                       'group_no': 1 if symbol in first else 2, 'in_list': 1 if symbol in ctx.listed else 0,
                       'started_ms': now}
                results.append(self._close_row(row, 'skipped', 'no_market'))
                continue
            (group1 if symbol in first else group2).append(symbol)
        return group1, group2

    def _run_group(self, ctx, symbols, group_no) -> list:
        futures = [(symbol, self._executor.submit(self._process_symbol, ctx, symbol, group_no)) for symbol in symbols]
        results = []
        for symbol, future in futures:
            try:
                results.append(future.result())
            except Exception:
                _log.exception('调度器：工作线程出错 %s', symbol)
                results.append({'symbol': symbol, 'action': 'error', 'opens': 0, 'closes': 0})
        return results

    # ------------------------------------------------------------------ 逐币（工作线程）

    def _process_symbol(self, ctx, symbol, group_no) -> dict:
        """处理一个币（步骤 6、7），全程拿着这个币的锁。绝不抛异常。"""
        result = None
        try:
            with self.symbol_lock(symbol):
                result = self._process_locked(ctx, symbol, group_no)
        except Exception as exc:
            _log.exception('调度器：处理 %s 出错', symbol)
            now = self._now()
            row = {'cycle_id': ctx.cycle_id, 'symbol': symbol, 'program': self.program, 'timeframe': ctx.timeframe,
                   'group_no': group_no, 'in_list': 1 if symbol in ctx.listed else 0, 'started_ms': now}
            result = self._safe('写出错行', self._close_row, row, 'error',
                                ('dispatcher: %s: %s' % (type(exc).__name__, exc))[:500])
        finally:
            self.arbiter.mark_done(symbol)              # 不论结果都要报告「这个币做完了」
        return result or {'symbol': symbol, 'action': 'error', 'opens': 0, 'closes': 0}

    def _close_row(self, row, action, error) -> dict:
        row['action'], row['error'] = action, error
        row['duration_ms'] = max(0, self._now() - row['started_ms'])
        self.ledger.add_symbol_cycle(row)
        return {'symbol': row['symbol'], 'action': action, 'opens': 0, 'closes': 0}

    def _process_locked(self, ctx, symbol, group_no) -> dict:
        started = self._now()
        row = {'cycle_id': ctx.cycle_id, 'symbol': symbol, 'program': self.program, 'timeframe': ctx.timeframe,
               'group_no': group_no, 'in_list': 1 if symbol in ctx.listed else 0, 'started_ms': started}
        if self.pool.rate.limited(started):
            return self._close_row(row, 'skipped', 'rate_limited')      # D5：限频后还没开始的币整个跳过
        client = self.pool.client_for_thread()
        tf_short, tf_long = effective_timeframes(self.data_root, self.program, symbol, ctx.pair)
        own_tf = tf_short if self.program == 'short' else tf_long
        row['timeframe_long'] = tf_long
        if own_tf != ctx.timeframe:
            return self._close_row(row, 'skipped', 'timeframe_changed')  # 定范围之后持仓被指令平掉了
        client.set_context(symbol, ctx.cycle_id, 'unknown')
        client.pop_order_event_ids()                    # 清掉这个客户端上残留的编号
        if self.mode == 'live':
            self._safe('成交回补', self._backfill, client, symbol)
            if self.pool.rate.limited(self._now()):
                return self._close_row(row, 'skipped', 'rate_limited')
        cfg, long_cfg = self.make_configs(symbol, tf_short, tf_long, self._ctx_notional(ctx, symbol))     # E2-10
        if cfg is None or long_cfg is None:
            raise RuntimeError('逐币配置没有生成')
        before, _unreadable = self._position_view(symbol, own_tf)
        events = []

        def sink(kind, payload):
            # 收到的时刻就是事件的时刻；顺手取走到此刻为止的订单编号，订单就能按事件分段
            events.append((self._now(), kind, dict(payload or {}), client.pop_order_event_ids()))

        off_pair = (tf_short, tf_long) != tuple(ctx.pair)     # 这个币（有持仓）还在用旧的周期组合
        if off_pair:
            permit = self._permit_timeframe_changed(ctx, symbol, tf_short, tf_long)     # D21：只平不开（原样，不包）
        else:
            permit = self.arbiter.permit_for(symbol)
            if self.guard is not None:
                permit = self.guard.wrap(permit, symbol, client)    # E2-11：client = 本工作线程的那一个
        exc_text = None
        try:
            # 交易只走原入口；所有参数每次都传
            if self.program == 'short':
                run_short_term_strategy(config=cfg, long_config=long_cfg, exchange=client,
                                        open_permit=permit, event_sink=sink)
            else:
                run_long_term_strategy(config=long_cfg, exchange=client, open_permit=permit, event_sink=sink)
        except Exception as exc:
            exc_text = ('%s: %s' % (type(exc).__name__, exc))[:500]
            _log.error('原入口抛出异常 %s: %s', symbol, type(exc).__name__)
        finally:
            self.arbiter.mark_done(symbol)
        leftover = client.pop_order_event_ids()
        client.set_context(None, ctx.cycle_id, None)
        if off_pair:                                    # 步骤 7（D22），仍然拿着这个币的锁
            self._safe('删除旧周期的 DMR 前值', self._drop_old_pair_dmr, symbol, tf_short, tf_long, ctx.pair)
        return self._record(ctx, symbol, row, events, leftover, exc_text, before, own_tf, tf_short, tf_long)

    def _permit_timeframe_changed(self, ctx, symbol, tf_short, tf_long):
        """D21：这个币实际使用的周期组合和现在设置里的不一样（旧周期上的持仓）。

        返回的开仓许可一律回答 (False, 'timeframe_changed')，不去问开仓许可模块；平仓不受影响。
        这样反手时只平不开，下一次开仓就用新的周期组合（DV-08：旧周期只用到平仓为止）。
        """
        detail = '%s|%s -> %s|%s' % (tf_short, tf_long, ctx.pair[0], ctx.pair[1])

        def open_permit(symbol_asked=None, side=None, notional_usdt=None, info=None):
            try:
                self.ledger.add_gate_event('timeframe_changed', symbol, detail, ctx.cycle_id)
                self.ledger.incr_state('denials_today')
                _log.info('开仓许可未通过 %s: timeframe_changed（%s）', symbol, detail)
            except Exception:
                _log.exception('调度器：记录 timeframe_changed 出错 %s', symbol)
            return False, 'timeframe_changed'

        return open_permit

    def _drop_old_pair_dmr(self, symbol, tf_short, tf_long, pair) -> None:
        """D22：调用前在旧的周期组合上有持仓、调用后已经没有持仓：删掉这个币的 DMR 前值文件。

        原策略在平仓后的同一次调用里会把旧周期算出的 DMR 存成前值；不删的话，下一轮按新周期跑时
        会拿两个周期的值比较（和 D14 同样的问题）。删掉之后等同于首次运行 / D14 之后的状态。
        """
        if _is_held(self.data_root, self.program, symbol):
            return
        try:
            os.remove(dmr_state_path(self.data_root, self.program, symbol))
        except FileNotFoundError:
            return
        _log.info('%s 在旧周期 %s|%s 上的持仓已经没有了：已删除它的 DMR 前值文件（现在的周期 %s|%s）',
                  symbol, tf_short, tf_long, pair[0], pair[1])

    def _position_view(self, symbol, timeframe) -> tuple:
        """读持仓记录和本周期的止损记录 → (持仓概况 | None, 持仓记录读不出来)。"""
        status, record = read_json_tolerant(position_record_path(self.data_root, self.program, symbol))
        if not (status == 'ok' and record.get('side') in _SIDES):
            record = None
        t_status, trailing = read_json_tolerant(trailing_record_path(self.data_root, symbol, timeframe))
        if not (t_status == 'ok' and trailing.get('has_position')):
            trailing = None
        rec, tr = record or {}, trailing or {}
        side = rec.get('side') if record else str(tr.get('side') or '').lower()
        if side not in _SIDES:
            return None, status == 'unreadable'
        amount, entry_price = _num(rec.get('amount')), _num(rec.get('entry_price'))
        stop_id, cycles = tr.get('binance_stop_order_id'), tr.get('kline_cycle_count')
        return {
            'side': side,
            'amount': amount if amount is not None else _num(tr.get('position_amount')),
            'entry_price': entry_price if entry_price is not None else _num(tr.get('entry_price')),
            'entry_ms': _to_ms(rec.get('entry_time')) or _to_ms(tr.get('entry_time')) or _to_ms(rec.get('timestamp')),
            'claimed': rec.get('source') == 'CLAIMED',
            'stop_price': _num(tr.get('current_stop_loss')),
            'stop_order_id': None if stop_id is None else str(stop_id),
            'kline_cycle_count': cycles if isinstance(cycles, int) and not isinstance(cycles, bool) else None,
        }, False

    def _record(self, ctx, symbol, row, events, leftover, exc_text, before, own_tf, tf_short, tf_long) -> dict:
        """步骤 7：由事件和状态文件的前后变化得出这个币本轮的各行，写进账本。"""
        now = self._now()
        digest = _digest(events)
        after, after_unreadable = self._position_view(symbol, own_tf)
        appeared = after is not None and (before is None or before['side'] != after['side'])
        action, error = _action(digest, exc_text, appeared)
        if action == 'none' and digest['open_failed']:
            # E2-9（WP-01 第 4 条）：这个币本次调用唯一做过的事是一次失败的开仓 → 拒单文字在「没开仓的原因」里可见。
            # _digest 不留订单编号，编号直接从事件取（每项第 4 个元素是事件收到时取走的订单编号）
            ids = [i for (_ts, kind, _p, event_ids) in events if kind == 'open_failed' for i in event_ids]
            ids += list(leftover or [])
            action = 'open_failed'
            error = redact_text(self.ledger.open_failure_text(ids) or 'open_failed')[:200]
        if digest['fetch'] is not None:
            row['fetch_delay_ms'] = digest['fetch'][0] - ctx.trigger_ms
        if digest['signal'] is not None:
            payload = digest['signal'][1]
            row.update({'prev_dmr': _num(payload.get('prev_dmr')), 'dmr': _num(payload.get('dmr')),
                        'long_dmr': _num(payload.get('long_dmr')), 'long_trend': _text(payload.get('long_trend')),
                        'cross_signal': _text(payload.get('cross_signal')),
                        'final_signal': _text(payload.get('final_signal')),
                        'signal': _text(payload.get('signal')), 'source': _text(payload.get('source'))})
        if digest['opens'] or digest['open_failed']:
            row['permit'] = 'granted'
        elif digest['denied'] is not None:
            row['permit'], row['permit_reason'] = 'denied', _text(digest['denied'][1].get('reason'))
        row['action'], row['error'] = action, error
        row['duration_ms'] = max(0, now - row['started_ms'])
        self.ledger.add_symbol_cycle(row)
        # 订单事件补上原因和参考价
        labelled = self._safe('订单归因', self._label_orders, events, leftover, before, default=0)
        if labelled and self.mode == 'live':
            self.note_orders(symbol, row['started_ms'] - _BACKFILL_MARGIN_MS)
        # 账本里的持仓、止损历史、交易记录跟着状态文件走；记录读不出来时这一轮不动它
        if not (after is None and after_unreadable):
            self._safe('持仓同步', self._sync_position, ctx, symbol, before, after, appeared, digest,
                       tf_short, tf_long, now)
        for _ in digest['opens']:
            self.ledger.incr_state('opens_today')
        return {'symbol': symbol, 'action': action, 'opens': len(digest['opens']),
                'closes': len(digest['closes']) + len(digest['stop_closes'])}

    def _label_orders(self, events, leftover, before) -> int:
        """给本次调用里的 order_event 补 reason 和 ref_price；返回订单事件条数。

        事件回调每次都取走「到此刻为止」的订单编号，所以订单按事件分成几段：
        signal 之前的（止损检查、状态核对）→ stop；stop_close → stop；close → reverse / signal；
        open / open_failed → 反手的开仓那一步是 reverse，否则看信号来源（correction / signal）。
        止损单的挂、撤（stop_place / stop_cancel）不论在哪一段都记 stop。
        """
        segments = []                                   # (编号列表, 原因, 参考价)
        signal_seen, reversed_seen, source, signal_value = False, False, None, None

        def phase():
            if not signal_seen:
                return 'stop'
            if reversed_seen:
                return 'reverse'
            return 'correction' if source == 'correction' else 'signal'

        for _ts, kind, payload, ids in events:
            reason, price = phase(), None
            if kind == 'signal':
                signal_seen, source, signal_value = True, payload.get('source'), payload.get('signal')
            elif kind == 'stop_close':
                reason, price = 'stop', payload.get('price')
            elif kind == 'close':
                reason = 'reverse' if payload.get('reason') == 'reverse' else 'signal'
                price = payload.get('price')
                reversed_seen = reversed_seen or reason == 'reverse'
            elif kind in ('open', 'open_failed'):
                price = payload.get('price')
            if ids:
                segments.append((ids, reason, _num(price)))
        if leftover:
            reason = phase()
            if (signal_seen and not reversed_seen and before is not None
                    and (signal_value, before['side']) in (('LONG', 'short'), ('SHORT', 'long'))):
                reason = 'reverse'                      # 反手时平仓那一步没有成功（没有 close 事件）
            segments.append((leftover, reason, None))
        all_ids = [order_id for ids, _reason, _price in segments for order_id in ids]
        if not all_ids:
            return 0
        categories = _order_categories(getattr(self.ledger, 'db_path', None), all_ids)
        batches = {}
        for ids, reason, price in segments:
            for order_id in ids:
                category = categories.get(order_id)
                if category in ('stop_place', 'stop_cancel'):
                    key = ('stop', None)
                elif category in ('open', 'close'):
                    key = (reason, price)
                else:
                    key = (reason, None)                # 类别查不到：只补原因，不动参考价
                batches.setdefault(key, []).append(order_id)
        for (reason, price), ids in batches.items():
            fields = {'reason': reason}
            if price is not None:
                fields['ref_price'] = price
            self.ledger.set_order_fields(ids, fields)
        return len(all_ids)

    def _sync_position(self, ctx, symbol, before, after, appeared, digest, tf_short, tf_long, now) -> None:
        gone = before is not None and (after is None or after['side'] != before['side'])
        if gone:
            self._add_trade(ctx, symbol, before, digest, now)
        for side in _SIDES:
            if after is not None and after['side'] == side:
                continue
            in_ledger = (symbol, side) in ctx.ledger_rows
            if in_ledger and not (before is not None and before['side'] == side):
                # E3-2（WP-10）：账本有持仓行，而调用前后的状态文件都没有这一方向（崩溃窗口）：没记过逐笔就补记一笔
                self._safe('补记未记录的平仓', self._add_unrecorded_trade, ctx, symbol, side, now)
            if in_ledger or (before is not None and before['side'] == side):
                self.ledger.delete_position(symbol, side, self.program)
        if after is None:
            return
        side = after['side']
        previous = None if appeared else ctx.ledger_rows.get((symbol, side))
        if after['claimed']:
            origin = 'claimed'
        elif appeared:
            origin = 'strategy' if digest['opens'] else 'claimed'
        else:
            origin = (previous or {}).get('origin') or 'strategy'
        entry_ms = after['entry_ms'] if after['entry_ms'] is not None else (previous or {}).get('entry_ms')
        account_row = ctx.account.get((symbol, side)) or {}
        # upsert_position 是整行覆盖，所以每次都把整行给全（第二阶段 E3-1：连同开仓字段和本轮交易所值）
        row = {
            'symbol': symbol, 'side': side, 'program': self.program, 'amount': after['amount'],
            'entry_price': after['entry_price'], 'entry_ms': entry_ms, 'origin': origin,
            'timeframe_short': tf_short, 'timeframe_long': tf_long, 'stop_price': after['stop_price'],
            'stop_order_id': after['stop_order_id'], 'kline_cycle_count': after['kline_cycle_count'],
            'mark_price': account_row.get('mark_price'), 'unrealized_pnl': account_row.get('unrealized_pnl'),
            'in_list': 1 if symbol in ctx.listed else 0, 'updated_ms': now}
        # R-25 ② / E3-V-5：这两个只用于记录的字段函数出错 = 新字段为空，基础整行与止损历史照写
        row.update(self._safe('持仓行开仓字段', self._position_entry_fields, ctx, symbol, appeared, digest, previous,
                              default={}))
        row.update(self._safe('持仓行交易所值', self._position_exchange_fields, ctx, symbol, side, previous,
                              default={}))
        self.ledger.upsert_position(row)
        old_stop = _num((previous or {}).get('stop_price'))
        if after['stop_price'] is not None and after['stop_price'] != old_stop:
            self.ledger.add_stop_history({'symbol': symbol, 'side': side, 'program': self.program,
                                          'stop_price': after['stop_price'], 'ts_ms': now})

    def _add_trade(self, ctx, symbol, before, digest, now) -> None:
        """调用前有、调用后没有的持仓：记一笔交易。盈亏按开仓参考价、平仓参考价和数量估算。"""
        if digest['stop_closes']:
            ts, payload = digest['stop_closes'][0]
            reason = 'stop'
        elif digest['closes']:
            ts, payload = digest['closes'][0]
            reason = 'reverse' if payload.get('reason') == 'reverse' else 'signal'
        else:
            ts, payload, reason = now, {}, 'external'   # 没有平仓事件：在外部被平掉了（交易所止损单成交、人工平仓）
        exit_price = _num(payload.get('price')) if payload else before['stop_price']
        amount, entry_price = before['amount'], before['entry_price']
        gross = None
        if exit_price is not None and entry_price is not None and amount is not None:
            gross = (exit_price - entry_price) * amount * (1.0 if before['side'] == 'long' else -1.0)
        previous = ctx.ledger_rows.get((symbol, before['side'])) or {}
        order_id = payload.get('order_id')
        trade = {
            'symbol': symbol, 'side': before['side'], 'program': self.program, 'model': ctx.model,
            'origin': previous.get('origin') or ('claimed' if before['claimed'] else 'strategy'),
            'amount': amount, 'entry_price': entry_price,
            'entry_ms': before['entry_ms'] if before['entry_ms'] is not None else previous.get('entry_ms'),
            'exit_price': exit_price, 'exit_ms': ts, 'exit_reason': reason,
            'exit_order_id': None if order_id is None else str(order_id),
            'gross_pnl': gross, 'fee': None, 'net_pnl': gross, 'pnl_is_estimate': 1, 'mode': self.mode}
        # 第二阶段 E3-1：开仓字段（取账本持仓行）、平仓那一轮、记账时的估算原值、成本口径（演练的成交价是模拟的）
        trade.update(trade_fields_from_position(previous))
        trade.update({'exit_cycle_id': ctx.cycle_id, 'est_exit_price': exit_price, 'est_gross_pnl': gross,
                      'cost_note': 'dry_estimate' if self.mode == 'dry' else 'estimate'})
        self.ledger.add_trade(trade)
        if self.mode == 'live' and reason == 'external':
            # 让成交回补去找交易所止损单（或人工平仓）那一笔平仓成交（E3-3 external_exit_candidates）
            self.note_orders(symbol, max(before['entry_ms'] or 0, now - 7 * _DAY_MS) - _BACKFILL_MARGIN_MS)

    def _position_entry_fields(self, ctx, symbol, appeared, digest, previous) -> dict:
        """E3-1：持仓行的开仓字段（POSITION_ENTRY_KEYS）。本次开仓按事件定；认领只记 claimed；其余原样取账本里的值。"""
        if appeared and digest['opens']:
            if any(payload.get('reason') == 'reverse' for _ts, payload in digest['closes']):
                reason = 'reverse'
            elif digest['signal'] is not None and digest['signal'][1].get('source') == 'correction':
                reason = 'correction'
            else:
                reason = 'signal'
            return {'entry_order_id': _text(digest['opens'][-1][1].get('order_id')), 'entry_cycle_id': ctx.cycle_id,
                    'entry_reason': reason,
                    'signal_ms': digest['signal'][0] if digest['signal'] is not None else ctx.trigger_ms,
                    'notional_usdt': self._ctx_notional(ctx, symbol), 'settings_version': ctx.settings_version}
        if appeared:
            fields = dict.fromkeys(POSITION_ENTRY_KEYS)
            fields.update(entry_reason='claimed', entry_cycle_id=ctx.cycle_id, settings_version=ctx.settings_version)
            return fields
        previous = previous or {}
        return {key: previous.get(key) for key in POSITION_ENTRY_KEYS}

    @staticmethod
    def _position_exchange_fields(ctx, symbol, side, previous) -> dict:
        """E3-1：持仓行的交易所值（POSITION_EXCHANGE_KEYS）。本轮轮前读到这笔仓就用读到的（演练只有数量和时刻）；
        没读到（例如本轮新开）时杠杆、保证金模式取本币的账户设置（没有就沿用），其余沿用账本里的值。"""
        previous = previous or {}
        ext = (getattr(ctx, 'account_ext', None) or {}).get((symbol, side))
        if ext:
            fields = {key: ext.get(key) for key in ('leverage', 'margin_mode', 'liquidation_price', 'exchange_qty',
                                                    'exchange_seen_ms')}
        else:
            config = (getattr(ctx, 'symbol_config', None) or {}).get(symbol)
            config = config if isinstance(config, dict) else {}
            fields = {key: previous.get(key) for key in ('liquidation_price', 'exchange_qty', 'exchange_seen_ms')}
            for key in ('leverage', 'margin_mode'):
                fields[key] = config.get(key) if config.get(key) is not None else previous.get(key)
        checked = (getattr(ctx, 'qty_check', None) or {}).get((symbol, side))
        fields['qty_consistent'] = {True: 1, False: 0}.get(checked) if isinstance(checked, bool) else None   # 没核对是 None
        return fields

    def _add_unrecorded_trade(self, ctx, symbol, side, now) -> None:
        """E3-2（WP-10）：账本有持仓行、状态文件已没有、这笔平仓没记过逐笔（崩溃窗口）→ 补记一笔 unrecorded。"""
        row = self.ledger.get_position(symbol, side, self.program)
        if not row:
            return                                      # 指令线程已经处理过（它记逐笔并删行）
        if self.ledger.has_trade(symbol, side, self.program, row.get('entry_ms'),
                                 (row.get('updated_ms') or now) - 60_000):
            return
        event = self.ledger.last_close_event(symbol, side.upper(), row.get('entry_ms') or 0)
        if event:
            exit_price, exit_ms = _num(event.get('avg_price')), event.get('ts_ms')
            exit_order_id, source = _text(event.get('exchange_order_id')), 'close_event:%d' % int(event['id'])
        else:
            exit_price, exit_ms, exit_order_id, source = None, now, None, 'none'
        amount, entry_price = _num(row.get('amount')), _num(row.get('entry_price'))
        gross = None
        if exit_price is not None and entry_price is not None and amount is not None:
            gross = (exit_price - entry_price) * amount * (1.0 if side == 'long' else -1.0)
        trade = {'symbol': symbol, 'side': side, 'program': self.program, 'model': ctx.model,
                 'origin': row.get('origin'), 'amount': amount, 'entry_price': entry_price,
                 'entry_ms': row.get('entry_ms'), 'exit_price': exit_price,
                 'exit_ms': exit_ms if exit_ms is not None else now, 'exit_reason': 'unrecorded',
                 'exit_order_id': exit_order_id, 'gross_pnl': gross, 'fee': None, 'net_pnl': gross,
                 'pnl_is_estimate': 1, 'mode': self.mode}
        trade.update(trade_fields_from_position(row))
        trade.update({'exit_cycle_id': ctx.cycle_id, 'est_exit_price': exit_price, 'est_gross_pnl': gross,
                      'cost_note': 'unrecorded'})
        self.ledger.add_trade(trade)
        self.ledger.add_gate_event('unrecorded_exit', symbol, 'side=%s amount=%s exit_price=%s source=%s' % (
            side, _g(amount), _g(exit_price), source), ctx.cycle_id)
        _log.warning('补记了一笔没有记过的平仓 %s %s（%s）', symbol, side, source)
        if self.mode == 'live':
            self.note_orders(symbol, (row.get('entry_ms') or now - 7 * _DAY_MS) - _BACKFILL_MARGIN_MS)

    # ------------------------------------------------------------------ 一轮的收尾（主线程）

    def _backfill_others(self, client, processed) -> None:
        """仅真实模式：下过单、但这一轮没有处理到的币（例如平仓后已不在范围内）也要做成交回补。"""
        with self._fill_lock:
            pending = sorted(set(self._fill_marks) - set(processed))
        for symbol in pending:
            if self.pool.rate.limited(self._now()):
                break
            with self.symbol_lock(symbol):
                client.set_context(symbol, None, None)
                self._safe('成交回补', self._backfill, client, symbol)
        client.set_context(None, None, None)

    def _drop_stale_positions(self, ctx, processed) -> None:
        """账本里有持仓行、但这个币已经没有持仓、这一轮也没处理到：把这些行删掉。

        第二阶段 E3-2：删每一行之前，这笔平仓没记过逐笔的补记一笔 unrecorded（崩溃窗口）。
        """
        symbols = {symbol for symbol, _side in ctx.ledger_rows} - set(processed)
        for symbol in sorted(s for s in symbols if s):
            with self.symbol_lock(symbol):
                if _is_held(self.data_root, self.program, symbol):
                    continue
                for side in _SIDES:
                    if (symbol, side) in ctx.ledger_rows:
                        self._safe('补记未记录的平仓', self._add_unrecorded_trade, ctx, symbol, side, self._now())
                        self.ledger.delete_position(symbol, side, self.program)

    def _finish_cycle(self, ctx, settings, account, extras, results, summary) -> None:
        finished = self._now()
        actions = [r.get('action') for r in results]
        summary.update({
            'finished_ms': finished, 'symbols': len(results),
            'errors': sum(1 for a in actions if a == 'error'),
            'skipped': sum(1 for a in actions if a == 'skipped'),
            'opens': sum(int(r.get('opens') or 0) for r in results),
            'closes': sum(int(r.get('closes') or 0) for r in results)})
        summary['ok'] = summary['symbols'] - summary['errors'] - summary['skipped']
        if finished - summary['started_ms'] > multi_cfg.CYCLE_WARN_S * 1000:
            summary['note'] = 'slow' if not summary['note'] else '%s,slow' % summary['note']
            self.ledger.add_gate_event('cycle_slow', None, 'duration_ms=%d symbols=%d' % (
                finished - summary['started_ms'], summary['symbols']), ctx.cycle_id)
            _log.warning('本轮用时 %d 毫秒，超过 %d 秒', finished - summary['started_ms'], multi_cfg.CYCLE_WARN_S)
        self.ledger.end_cycle(ctx.cycle_id, {key: summary[key] for key in (
            'finished_ms', 'symbols', 'ok', 'errors', 'skipped', 'opens', 'closes', 'note')})
        status = self._safe('读取开仓许可状态', self.arbiter.status) or {}
        if account is not None and account['positions'] is not None:
            held_now = self._safe('读取持仓币种', held_symbols, self.data_root, self.program)
            self.ledger.add_account_snapshot({
                'ts_ms': finished, 'cycle_id': ctx.cycle_id, 'equity': account['equity'],
                'available': account['available'], 'gross_notional': account['gross'],
                'capital_basis': status.get('capital_basis'), 'leverage': status.get('leverage'),
                'symbols_held': None if held_now is None else len(held_now),
                'untracked_positions': extras['untracked'], 'anomalies': extras['anomalies'], 'mode': self.mode,
                # 第二阶段 E2-11：这一轮的持仓扩展、挂单核对副本、暂停表副本
                'positions_ext': account.get('positions_ext'), 'exchange_orders': account.get('orders_summary'),
                'holds': self.guard.holds.all() if self.guard is not None else None})
        states = {}
        for key in ('leverage', 'slots_used', 'slots_max'):
            if status.get(key) is not None:             # 算不出来的不写，保留上一次的值
                states[key] = status[key]
        if ctx.cycle_id is not None:
            states['last_cycle_id'] = ctx.cycle_id
        if ctx.model is not None:
            states['model'] = ctx.model
        if getattr(settings, 'ok', False) is True:
            states['settings_version'] = settings.settings_version
        rss, peak = _read_rss_kb()
        if rss is not None:
            self._rss_peak_kb = max(self._rss_peak_kb, rss, peak or 0)
            states['rss_kb'], states['rss_peak_kb'] = rss, self._rss_peak_kb
        self.ledger.set_states(states)
        if (self.mode == 'live' and account is not None and account['positions'] is not None
                and getattr(self.ledger, 'ext_ready', False) is True):
            # 第二阶段 E3-3（WP-09）：资金费流水（GET income），再把整账本的真实逐笔补算一遍成本（只记录）。
            # 扩展不可用时 funding 表不存在、apply_costs 恒为 0：两步都不做（不发请求）
            self._safe('资金费', self._fetch_funding, self.pool.client_for_thread(), ctx.cycle_id)
            now = self._now()
            checked = self._safe('读取资金费时刻', self.ledger.funding_checked_ms)
            self._safe('成本补算', lambda: self.ledger.apply_costs(None, now_ms=now, funding_checked_ms=checked,
                                                               retry_days=multi_cfg.COST_RETRY_DAYS))

    def shutdown(self) -> None:
        """停掉线程池（等正在处理的币做完）。不抛异常。"""
        try:
            self._executor.shutdown(wait=True, cancel_futures=True)
        except Exception:
            _log.exception('调度器：关闭线程池出错')

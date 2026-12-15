# -*- coding: utf-8 -*-
"""BM-14 桥接目录读取器：设置、名单、指令、回执。

- 引擎和替身内核（control_stub）写的每一个 JSON 文件都走 atomic_write_json（同目录临时文件 + os.replace）。
- 本模块在导入时不导入 bit.config 的任何模块（导入 bit.config 会把 .env 读进进程，见契约 A1）；
  需要配置常量的地方都在函数内部延迟导入。
- 导入时不写文件、不起线程、不发网络请求。ControlReader 没有可变状态，可以在多个线程里共用，不需要锁。
"""
import itertools
import json
import logging
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone

_log = logging.getLogger('bit.multi.control_reader')
_TMP_COUNTER = itertools.count()
_QUOTE = 'USDT'
_OP_ID_RE = re.compile(r'^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}$')   # 回执文件名用，防止路径穿越
_COMMAND_NAME_RE = re.compile(r'^\d+-(.+)$')
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_GATES = ('running', 'stopped')
_MODELS = ('m1', 'm2')
# 第二阶段（约定 §2.1）：settings.json 末尾追加的 4 个键，对引擎全部可选（旧内核不写 = 空值语义）
_S2_KEYS = ('trade_notional_by_symbol', 'expected_leverage_max', 'expected_margin_mode', 'expected_multi_assets')
_MARGIN_MODES = ('cross', 'isolated')
_SYMBOL_AMOUNTS_MAX = 200       # 与 bit_multi_config.SETTINGS_SYMBOL_AMOUNTS_MAX 相同（本模块不导入 bit.config）
_LEVERAGE_MIN, _LEVERAGE_MAX = 1, 125


def _real_now_ms():
    return int(time.time() * 1000)


# ---------------------------------------------------------------- 文件

def atomic_write_json(path, obj) -> None:
    """先写同目录的临时文件再改名，读的一方不会读到半截内容。失败时抛异常，并清掉临时文件。"""
    path = os.path.abspath(os.fspath(path))
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    # 临时文件以 '.' 开头、以 '.tmp' 结尾：list_commands 不会把它当成指令
    tmp = os.path.join(directory, '.%s.%d.%d.%d.tmp' % (
        os.path.basename(path), os.getpid(), threading.get_ident(), next(_TMP_COUNTER)))
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def bridge_layout(bridge_dir) -> dict:
    """桥接目录里各文件的绝对路径（唯一实现；bit_multi_config.bridge_paths 转调这里）。纯函数。"""
    root = os.path.abspath(os.fspath(bridge_dir))
    control = os.path.join(root, 'control')
    commands = os.path.join(control, 'commands')
    return {
        'root': root,
        'control': control,
        'settings': os.path.join(control, 'settings.json'),
        'watchlist': os.path.join(control, 'watchlist.json'),
        'commands': commands,
        'commands_done': os.path.join(commands, 'done'),
        'acks': os.path.join(control, 'acks'),
        'stub_overrides': os.path.join(control, 'stub_overrides.json'),
        'db_live': os.path.join(root, 'engine.sqlite'),
        'db_dry': os.path.join(root, 'engine_dry.sqlite'),
        'pointer': os.path.join(root, 'engine_current.json'),
    }


def _load_json(path):
    """返回 (内容, 问题)。问题：None | 'missing' | 'unreadable'（读不了）| 'malformed'（不是合法 JSON）。"""
    try:
        with open(path, 'rb') as f:
            raw = f.read()
    except FileNotFoundError:
        return None, 'missing'
    except OSError:
        return None, 'unreadable'
    try:
        return json.loads(raw.decode('utf-8')), None
    except ValueError:      # 含 JSONDecodeError、UnicodeDecodeError
        return None, 'malformed'


# ---------------------------------------------------------------- 币种写法

def to_ccxt_symbol(list_symbol: str) -> 'str | None':
    """'CYSUSDT' -> 'CYS/USDT'。不是以 USDT 结尾、或前半段不是纯字母数字（会进文件名）时返回 None。"""
    if not isinstance(list_symbol, str) or not list_symbol.endswith(_QUOTE):
        return None
    base = list_symbol[:-len(_QUOTE)]
    if not base or not base.isalnum():
        return None
    return base + '/' + _QUOTE


def to_list_symbol(ccxt_symbol: str) -> str:
    """'CYS/USDT' 或 'CYS/USDT:USDT' -> 'CYSUSDT'。"""
    return str(ccxt_symbol).split(':', 1)[0].replace('/', '')


def safe_symbol(ccxt_symbol: str) -> str:
    """'CYS/USDT' -> 'CYS_USDT'（和原策略的状态文件名写法一致）。"""
    return str(ccxt_symbol).split(':', 1)[0].replace('/', '_')


# ---------------------------------------------------------------- 周期

def timeframe_minutes(tf: str) -> 'int | None':
    from bit.config.bit_config import TIMEFRAME_MINUTES     # 延迟导入（A1）
    if not isinstance(tf, str):
        return None
    return TIMEFRAME_MINUTES.get(tf)


def valid_timeframe_pair(short: str, long: str) -> bool:
    """两个周期都在 SUPPORTED_TIMEFRAMES 里，且长周期的分钟数大于短周期。注意参数顺序是 (short, long)。"""
    from bit.config.bit_config import SUPPORTED_TIMEFRAMES  # 延迟导入（A1）
    if not isinstance(short, str) or not isinstance(long, str):
        return False
    if short not in SUPPORTED_TIMEFRAMES or long not in SUPPORTED_TIMEFRAMES:
        return False
    short_min, long_min = timeframe_minutes(short), timeframe_minutes(long)
    return short_min is not None and long_min is not None and long_min > short_min


# ---------------------------------------------------------------- 数据类型

def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_fresh(written_ms, now_ms, stale_s, skew_s):
    """0 <= 现在 - 写入时间 <= stale_s；写入时间最多允许超前 skew_s（两个进程的时钟误差）。"""
    if not _is_int(written_ms):
        return False
    age_ms = now_ms - written_ms
    return -skew_s * 1000 <= age_ms <= stale_s * 1000


@dataclass(frozen=True)
class Settings:
    """settings.json 的一次读取结果。缺省值都取「不开仓」的一侧；ok 为 False 时其余字段不可用。"""
    written_ms: int = 0
    settings_version: int = 0
    gate: str = 'stopped'
    model: str = ''
    trade_notional_usdt: float = 0.0
    capital_usdt: 'float | None' = None
    timeframe_short: str = ''
    timeframe_long: str = ''
    max_symbols: int = 1
    leverage_cap: float = 1.0
    live_confirm: bool = False
    long_program: bool = False
    kernel_boot_id: str = ''
    ok: bool = False                    # 读得到且格式正确
    fresh: bool = False                 # 写入时间在有效期内
    timeframes_valid: bool = False
    problem: 'str | None' = None        # 'missing' | 'unreadable' | 'malformed' | None
    # ---- 第二阶段（约定 §2.1）：都有缺省值；文件里没有这个键 = 缺省值 ----
    notional_by_symbol: 'tuple[tuple[str, float], ...]' = ()   # (('XXX/USDT', 金额), …)，按币种排序
    expected_leverage_max: 'int | None' = None
    expected_margin_mode: 'str | None' = None
    expected_multi_assets: 'bool | None' = None
    s2_keys: bool = False               # 4 个新键都在文件里（只给引擎日志用）

    def notional_for(self, ccxt_symbol) -> float:
        """这个币的单笔名义金额：单币种表里有就用它（按 'XXX/USDT' 比较，输入可带 ':USDT'），否则用全局金额。"""
        wanted = str(ccxt_symbol).split(':', 1)[0]
        for symbol, amount in self.notional_by_symbol:
            if symbol == wanted:
                return amount
        return self.trade_notional_usdt


@dataclass(frozen=True)
class Member:
    symbol: str                 # ccxt 写法 'X/USDT'
    list_symbol: str            # 名单写法 'XUSDT'
    first_selected_ms: int
    direction: str
    score: float


@dataclass(frozen=True)
class Watchlist:
    ok: bool = False
    fresh: bool = False
    valid: bool = False
    business_date: 'str | None' = None
    valid_until_ms: int = 0
    members: 'tuple[Member, ...]' = ()
    problem: 'str | None' = None

    def usable(self, now_ms) -> bool:
        """读得到、新鲜、有效、没过有效期，并且业务日期就是 now_ms 所在的 UTC 日期。"""
        try:
            if not (self.ok and self.fresh and self.valid):
                return False
            if now_ms > self.valid_until_ms:
                return False
            today = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).strftime('%Y-%m-%d')
            return self.business_date == today
        except Exception:
            return False

    def contains(self, ccxt_symbol) -> bool:
        if not isinstance(ccxt_symbol, str):
            return False
        wanted = to_list_symbol(ccxt_symbol)
        return any(m.list_symbol == wanted for m in self.members)

    def ordered(self) -> 'tuple[Member, ...]':
        """首次入选时间早的在前；时间相同的分数高的在前（DV-04）；再相同按币种名，保证次序确定。"""
        return tuple(sorted(self.members, key=lambda m: (m.first_selected_ms, -m.score, m.list_symbol)))


def _s2_values(raw) -> 'dict | None':
    """settings.json 第二阶段 4 个键的合格判定与取值（约定 §2.1、§3 E1-10）。

    只在键存在时判；任何一个在而不合格返回 None（调用方按 malformed 处理）。合格时返回 Settings 的字段：
    notional_by_symbol（键换成引擎写法 'XXX/USDT'、值 float、按币种排序的二元组）、三个期望值、s2_keys。
    引擎不判单币种金额的 6 到上限范围（那是内核的事），只要求是正数。
    """
    out = {}
    if 'trade_notional_by_symbol' in raw:
        table = raw['trade_notional_by_symbol']
        if not isinstance(table, dict) or len(table) > _SYMBOL_AMOUNTS_MAX:
            return None
        pairs = []
        for key, value in table.items():
            symbol = to_ccxt_symbol(key)
            if symbol is None or not (_is_number(value) and value > 0):
                return None
            pairs.append((symbol, float(value)))
        out['notional_by_symbol'] = tuple(sorted(pairs))
    if 'expected_leverage_max' in raw:
        value = raw['expected_leverage_max']
        if not (value is None or (_is_int(value) and _LEVERAGE_MIN <= value <= _LEVERAGE_MAX)):
            return None
        out['expected_leverage_max'] = value
    if 'expected_margin_mode' in raw:
        value = raw['expected_margin_mode']
        if not (value is None or (isinstance(value, str) and value in _MARGIN_MODES)):
            return None
        out['expected_margin_mode'] = value
    if 'expected_multi_assets' in raw:
        value = raw['expected_multi_assets']
        if not (value is None or isinstance(value, bool)):
            return None
        out['expected_multi_assets'] = value
    out['s2_keys'] = all(key in raw for key in _S2_KEYS)
    return out


# ---------------------------------------------------------------- 读取器

class ControlReader:
    """读设置、名单和指令，写回执。每次调用都重新读文件，自己不缓存。"""

    def __init__(self, bridge_dir=None, now_ms=None, settings_stale_s=None, watchlist_stale_s=None,
                 clock_skew_s=None, hard_max_symbols=None, hard_leverage_cap=None):
        if None in (bridge_dir, settings_stale_s, watchlist_stale_s, clock_skew_s,
                    hard_max_symbols, hard_leverage_cap):
            from bit.config import bit_multi_config as cfg      # 延迟导入：只有缺参数时才碰 bit.config（A1）
            bridge_dir = cfg.BRIDGE_DIR if bridge_dir is None else bridge_dir
            settings_stale_s = cfg.SETTINGS_STALE_S if settings_stale_s is None else settings_stale_s
            watchlist_stale_s = cfg.WATCHLIST_STALE_S if watchlist_stale_s is None else watchlist_stale_s
            clock_skew_s = cfg.CLOCK_SKEW_TOLERANCE_S if clock_skew_s is None else clock_skew_s
            hard_max_symbols = cfg.HARD_MAX_SYMBOLS if hard_max_symbols is None else hard_max_symbols
            hard_leverage_cap = cfg.HARD_LEVERAGE_CAP if hard_leverage_cap is None else hard_leverage_cap
        self.paths = bridge_layout(bridge_dir)
        self.bridge_dir = self.paths['root']
        self._now_ms = now_ms or _real_now_ms
        self._settings_stale_s = settings_stale_s
        self._watchlist_stale_s = watchlist_stale_s
        self._clock_skew_s = clock_skew_s
        self._hard_max_symbols = int(hard_max_symbols)
        self._hard_leverage_cap = float(hard_leverage_cap)

    # ---- 设置 ----

    def read_settings(self) -> Settings:
        """不抛异常。任何问题都返回 ok=False 的 Settings（缺省值全在「不开仓」一侧）。"""
        try:
            return self._read_settings()
        except Exception:
            return Settings(problem='unreadable')

    def _read_settings(self):
        raw, problem = _load_json(self.paths['settings'])
        if problem:
            return Settings(problem=problem)
        if not isinstance(raw, dict):
            return Settings(problem='malformed')
        written_ms = raw.get('written_ms')
        fresh = _is_fresh(written_ms, self._now_ms(), self._settings_stale_s, self._clock_skew_s)
        capital = raw.get('capital_usdt')
        well_formed = (
            _is_int(written_ms)
            and _is_int(raw.get('settings_version'))
            and raw.get('gate') in _GATES
            and raw.get('model') in _MODELS
            and _is_number(raw.get('trade_notional_usdt')) and raw['trade_notional_usdt'] > 0
            and 'capital_usdt' in raw and (capital is None or (_is_number(capital) and capital > 0))
            and isinstance(raw.get('timeframe_short'), str)
            and isinstance(raw.get('timeframe_long'), str)
            and _is_int(raw.get('max_symbols'))
            and _is_number(raw.get('leverage_cap'))
            and isinstance(raw.get('live_confirm'), bool)
            and isinstance(raw.get('long_program'), bool)
            and isinstance(raw.get('kernel_boot_id'), str)
        )
        if not well_formed:
            return Settings(written_ms=written_ms if _is_int(written_ms) else 0, fresh=fresh,
                            problem='malformed')
        s2 = _s2_values(raw)                # 第二阶段的 4 个键：只在键存在时判；任何一个在而不合格 → 整份 malformed
        if s2 is None:
            return Settings(written_ms=written_ms, fresh=fresh, problem='malformed')
        try:
            timeframes_valid = valid_timeframe_pair(raw['timeframe_short'], raw['timeframe_long'])
        except Exception:
            timeframes_valid = False        # 配置模块导不进来：按周期无效处理（不开仓）
        return Settings(
            **s2,
            written_ms=written_ms,
            settings_version=raw['settings_version'],
            gate=raw['gate'],
            model=raw['model'],
            trade_notional_usdt=float(raw['trade_notional_usdt']),
            capital_usdt=None if capital is None else float(capital),
            timeframe_short=raw['timeframe_short'],
            timeframe_long=raw['timeframe_long'],
            max_symbols=min(max(raw['max_symbols'], 1), self._hard_max_symbols),            # 读入时收紧
            leverage_cap=min(max(float(raw['leverage_cap']), 1.0), self._hard_leverage_cap),
            live_confirm=raw['live_confirm'],
            long_program=raw['long_program'],
            kernel_boot_id=raw['kernel_boot_id'],
            ok=True, fresh=fresh, timeframes_valid=timeframes_valid, problem=None,
        )

    # ---- 名单 ----

    def read_watchlist(self) -> Watchlist:
        """不抛异常。任何一个成员缺字段，整份名单 ok=False（RK-07）。"""
        try:
            return self._read_watchlist()
        except Exception:
            return Watchlist(problem='unreadable')

    def _read_watchlist(self):
        raw, problem = _load_json(self.paths['watchlist'])
        if problem:
            return Watchlist(problem=problem)
        if not isinstance(raw, dict):
            return Watchlist(problem='malformed')
        written_ms = raw.get('written_ms')
        fresh = _is_fresh(written_ms, self._now_ms(), self._watchlist_stale_s, self._clock_skew_s)
        business_date = raw.get('business_date')
        members = self._parse_members(raw.get('members'))
        well_formed = (
            _is_int(written_ms)
            and isinstance(raw.get('valid'), bool)
            and _is_int(raw.get('valid_until_ms'))
            and 'business_date' in raw
            and (business_date is None or (isinstance(business_date, str) and _DATE_RE.match(business_date)))
            and members is not None
        )
        if not well_formed:
            return Watchlist(fresh=fresh, problem='malformed')
        return Watchlist(ok=True, fresh=fresh, valid=raw['valid'], business_date=business_date,
                         valid_until_ms=raw['valid_until_ms'], members=members, problem=None)

    @staticmethod
    def _parse_members(items):
        """返回成员元组；有任何一个成员不合格（缺字段、类型不对、币种不合格或重复）就返回 None。"""
        if not isinstance(items, list):
            return None
        members, seen = [], set()
        for item in items:
            if not isinstance(item, dict):
                return None
            list_symbol = item.get('symbol')
            symbol = to_ccxt_symbol(list_symbol)
            if (symbol is None or list_symbol in seen
                    or not _is_int(item.get('first_selected_ms'))
                    or not isinstance(item.get('direction'), str)
                    or not _is_number(item.get('score'))):
                return None
            seen.add(list_symbol)
            members.append(Member(symbol=symbol, list_symbol=list_symbol,
                                  first_selected_ms=item['first_selected_ms'],
                                  direction=item['direction'], score=float(item['score'])))
        return tuple(members)

    # ---- 指令和回执 ----

    def list_commands(self) -> 'list[tuple[str, dict]]':
        """待执行的指令，按文件名排序。不抛异常；目录不存在或读不了时返回空列表。

        解析不了、不是对象、或 op_id 不能当文件名用的，返回 {'_malformed': True, 'op_id': 文件名里的操作号}。
        """
        try:
            directory = self.paths['commands']
            try:
                names = sorted(os.listdir(directory))
            except OSError:
                return []
            result = []
            for name in names:
                if name.startswith('.') or not name.endswith('.json'):
                    continue
                path = os.path.join(directory, name)
                try:
                    if not os.path.isfile(path):
                        continue
                    raw, problem = _load_json(path)
                    if problem == 'missing':        # 列目录之后被别人归档了
                        continue
                    if (problem or not isinstance(raw, dict) or not isinstance(raw.get('op_id'), str)
                            or not _OP_ID_RE.match(raw['op_id'])):
                        raw = {'_malformed': True, 'op_id': self._op_id_from_name(name)}
                except Exception as exc:
                    # 这一个文件解析时出了别的错（例如嵌套太深 RecursionError、文件太大 MemoryError）：
                    # 只把它自己当作解析不了的指令，后面的文件照常列出（§17）
                    _log.error('指令文件解析出错，按解析不了处理: %s: %s', name, type(exc).__name__)
                    raw = {'_malformed': True, 'op_id': self._op_id_from_name(name)}
                result.append((path, raw))
            return result
        except Exception:
            _log.exception('列出指令文件出错')
            return []

    @staticmethod
    def _op_id_from_name(name):
        stem = name[:-len('.json')] if name.endswith('.json') else name
        m = _COMMAND_NAME_RE.match(stem)
        return m.group(1) if m else stem

    def write_ack(self, op_id, ack: dict) -> None:
        """写 control/acks/{op_id}.json。op_id 不能当文件名用时抛 ValueError；写失败抛 OSError。"""
        op_id = str(op_id)
        if os.path.basename(op_id) != op_id or op_id in ('', '.', '..'):
            raise ValueError('op_id 不能用作文件名')
        atomic_write_json(os.path.join(self.paths['acks'], op_id + '.json'), ack)

    def archive_command(self, path) -> None:
        """把处理完的指令文件移到 control/commands/done/。文件已经不在了就什么也不做。"""
        src = os.path.abspath(os.fspath(path))
        if os.path.dirname(src) != self.paths['commands']:
            raise ValueError('不是指令目录里的文件')
        os.makedirs(self.paths['commands_done'], exist_ok=True)
        try:
            os.replace(src, os.path.join(self.paths['commands_done'], os.path.basename(src)))
        except FileNotFoundError:
            pass

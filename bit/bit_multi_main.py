# -*- coding: utf-8 -*-
"""BM-11 多币种引擎入口（方案 12.1、13.9 节；契约 §12、§13、§19，决定 D1、D3、D4、D8、D9、D15、D19、D25）。

    python bit/bit_multi_main.py [--program short|long] [--mode dry|live] [--bridge-dir DIR] [--workers N]
                                 [--run-once [--timeframe TF]] [--max-cycles N]

- 缺省是演练（dry）：不向交易所发任何写请求。真实（live）必须同时满足：命令行 --mode live，
  并且设置文件读得到、是新的、live_confirm 为 true、不是替身内核写的；否则退出码 2。
- 本入口只做编排：单实例锁、启动自检、把账本 / 客户端池 / 开仓许可 / 换日检查 / 调度器 / 指令执行器
  接起来、按原入口的调度表到点触发一轮。没有任何信号、仓位、止损、反手的判断。
- 线程（契约 §13）：主线程 = 调度表 + 每一轮；工作线程池在调度器里；指令线程；心跳线程（只写账本）。
- 退出码：0 正常结束；1 启动或运行出错；2 参数或运行模式被拒绝；3 锁被占用（本入口的锁，或真实模式下旧入口的锁；
  真实模式下读不到 /proc/locks、无法观察旧入口的锁时也是 3）。
- 导入本模块不拿锁、不切换目录、不起线程、不发网络请求；这些都在 main() 里做。
  （导入会带入 bit.config：项目 .env 进入进程环境，并读一次 model_state.json，与原入口相同。）
- 不打印、不记录配置字典和密钥；交给调度库的只有周期字符串。
"""
import os
import sys

# 和原入口一样：把项目根目录放到 sys.path 最前面
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if not sys.path or sys.path[0] != _ROOT:
    sys.path.insert(0, _ROOT)

import bit.multi  # noqa: E402,F401  必须最先导入：先把 common 固定为项目根下的包，再导入配置和策略模块

import argparse  # noqa: E402
import contextlib  # noqa: E402
import functools  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import math  # noqa: E402
import signal  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402

import schedule  # noqa: E402

from common import atomic_state  # noqa: E402
from common.atomic_state import single_instance  # noqa: E402
from common.balance_helper import extract_usdt_balance  # noqa: E402
from bit.config import bit_long_term_config  # noqa: E402  只读 STRATEGY_ID_LONG（第二阶段 E2-11）
from bit.config import bit_multi_config as multi_cfg  # noqa: E402
from bit.config import bit_short_term_config  # noqa: E402  只读 STRATEGY_ID_SHORT（第二阶段 E2-11）
from bit.config import feature_switches as fs  # noqa: E402
from bit.config.bit_config import SUPPORTED_TIMEFRAMES, TIMEFRAME_MINUTES  # noqa: E402
from bit.multi import dispatcher as dispatcher_module  # noqa: E402
from bit.multi.commands import CommandRunner  # noqa: E402
from bit.multi.control_reader import ControlReader  # noqa: E402
from bit.multi.daily_reset import DailyReset  # noqa: E402
from bit.multi.engine_ledger import EngineLedger, write_pointer  # noqa: E402
from bit.multi.exchange_pool import ExchangePool  # noqa: E402
from bit.multi.open_arbiter import OpenArbiter  # noqa: E402
from bit.multi.open_guard import HoldStore, OpenGuard  # noqa: E402
from bit.multi.redact import redact_text  # noqa: E402
from bit.bit_long_term_main import setup_long_term_schedule  # noqa: E402
from bit.bit_short_term_main import setup_short_term_schedule  # noqa: E402
from bit.utils.logger import setup_logger  # noqa: E402

_log = logging.getLogger('bit.multi.main')      # 'bit.multi' 的输出通道在 main() 里挂上

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REFUSED = 2        # 参数不对，或运行模式被拒绝（D1）
EXIT_LOCKED = 3         # 锁被占用（D3）

_PROC_LOCKS = '/proc/locks'
_MODEL_ENUMS = {'m1': fs.RunningModel.ORIGINAL, 'm2': fs.RunningModel.NEW}
# 预设值（认领孤儿持仓, 自动开仓, 自动平仓, 认领模式）：模型一、模型二
_MODEL_PRESETS = {'ORIGINAL': (False, True, True, 'DISABLED'), 'NEW': (True, False, True, 'ENABLED')}
_DETAIL_MAX_SYMBOLS = 40        # 自检说明里最多列多少个币
_BOOT_IDS_MAX = 256             # D25：最多记多少个见过的 kernel_boot_id；记满后不再因为编号变化补做自检


def _real_now_ms():
    return int(time.time() * 1000)


# ---------------------------------------------------------------- WP-11 打码（第二阶段约定 §3 E1-2）

class RedactingStream:
    """包住 sys.stdout / sys.stderr：write() 先 redact_text 再写；其余属性原样转给原流。

    覆盖 bit/ 里的 print 和 traceback.print_exc()（不改 bit/）。"""

    def __init__(self, stream):
        self._stream = stream

    def write(self, text):
        if isinstance(text, str):
            text = redact_text(text)
        return self._stream.write(text)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def __getattr__(self, name):
        if name == '_stream':
            raise AttributeError(name)
        return getattr(self._stream, name)


def _install_redaction() -> tuple:
    """装上打码：① sys.stdout、sys.stderr 换成 RedactingStream；② 日志记录工厂包一层（消息、异常文字打码）。

    返回 (旧 stdout, 旧 stderr, 旧 LogRecordFactory)，给 _uninstall_redaction 用。"""
    saved = (sys.stdout, sys.stderr, logging.getLogRecordFactory())
    previous_factory = saved[2]

    def factory(*args, **kwargs):
        record = previous_factory(*args, **kwargs)
        try:
            message = record.getMessage()
            clean = redact_text(message)
            if clean != message:
                record.msg = clean
                record.args = ()
            if record.exc_info and not record.exc_text:
                record.exc_text = redact_text(logging.Formatter().formatException(record.exc_info))
        except Exception:
            pass                                # 工厂里的任何异常都吞掉、原样返回记录
        return record

    sys.stdout = RedactingStream(saved[0])
    sys.stderr = RedactingStream(saved[1])
    logging.setLogRecordFactory(factory)
    return saved


def _uninstall_redaction(saved) -> None:
    """恢复 _install_redaction 之前的 sys.stdout、sys.stderr 和日志记录工厂。"""
    try:
        stdout, stderr, factory = saved
        sys.stdout, sys.stderr = stdout, stderr
        logging.setLogRecordFactory(factory)
    except Exception:
        pass


# ---------------------------------------------------------------- 旧入口的锁：只观察，从不去拿（D3）

def _lock_file(name) -> str:
    """锁文件路径（与 common.atomic_state.single_instance 用的是同一个文件）。只拼路径，不建目录。"""
    safe = ('instance_%s.lock' % name).replace('/', '_').replace(os.sep, '_')
    return os.path.join(str(atomic_state.STATE_ROOT), safe)


def legacy_lock_holder(name) -> 'int | None':
    """持有 instance_<name>.lock 的进程号；没有进程持有、或锁文件不存在时返回 None。绝不抛异常。

    做法：在 /proc/locks 里找 `FLOCK ADVISORY WRITE <pid> <主设备号>:<次设备号>:<inode>` 这样的行，
    和锁文件的 os.stat 对比。不调用 flock，不创建任何文件。
    注意：返回值可能是 0（持有者在别的进程空间里），判断要用 `is not None`。
    """
    try:
        try:
            st = os.stat(_lock_file(name))
        except OSError:
            return None                         # 锁文件不存在：这个入口没在本机跑过
        wanted = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
        with open(_PROC_LOCKS, 'r', encoding='ascii', errors='replace') as f:
            lines = f.readlines()
        for line in lines:
            parts = line.split()                # 例：['1:', 'FLOCK', 'ADVISORY', 'WRITE', '1234', 'fd:01:5678', '0', 'EOF']
            if len(parts) < 6 or parts[1:4] != ['FLOCK', 'ADVISORY', 'WRITE']:
                continue
            try:
                major, minor, inode = parts[5].split(':')
                if (int(major, 16), int(minor, 16), int(inode)) == wanted:
                    return int(parts[4])
            except ValueError:
                continue
        return None
    except Exception:
        _log.exception('读取 %s 出错（锁 %s）', _PROC_LOCKS, name)
        return None


def legacy_locks_observable() -> bool:
    """/proc/locks 读得到，才谈得上观察旧入口的锁（§17：读不到时真实模式拒绝启动，演练只提示）。绝不抛异常。"""
    try:
        with open(_PROC_LOCKS, 'r', encoding='ascii', errors='replace') as f:
            f.read()
        return True
    except Exception:
        return False


def legacy_lock_holders() -> dict:
    """{锁名: 进程号}：此刻被占用的旧交易入口的锁。绝不抛异常。"""
    holders = {}
    for name in multi_cfg.LEGACY_LOCK_NAMES:
        pid = legacy_lock_holder(name)
        if pid is not None:
            holders[name] = pid
    return holders


def _holders_text(holders) -> str:
    return ', '.join('%s(pid %s)' % (name, holders[name]) for name in sorted(holders))


# ---------------------------------------------------------------- 运行模式（D1）

def resolve_mode(requested, settings) -> tuple:
    """(运行模式, 拒绝原因)。拒绝原因不是 None 时不能启动（退出码 2）。

    没有 --mode live 一律演练（即使 live_confirm 为 true）。运行中不再改变。
    """
    if requested != 'live':
        return 'dry', None
    if getattr(settings, 'ok', False) is not True:
        return None, '设置文件读不到或格式不对（%s）' % (getattr(settings, 'problem', None) or 'unknown')
    if getattr(settings, 'fresh', False) is not True:
        return None, '设置文件不是新的（写入时间超出有效期）'
    if getattr(settings, 'live_confirm', False) is not True:
        return None, '设置里没有确认真实交易（live_confirm 不是 true）'
    if str(getattr(settings, 'kernel_boot_id', '') or '').startswith('stub-'):
        return None, '设置文件是替身内核（control_stub）写的，不能用于真实交易'
    return 'live', None


# ---------------------------------------------------------------- 启动自检（方案 13.9）

class SelfCheck:
    """启动自检。任何一项不通过就不允许新开仓（已有持仓照常管理）；结果写进 engine_state.selfcheck。

    items = {检查项: {'ok': bool, 'detail': str}}；ok = 全部通过；detail = 没通过的检查项名，逗号分隔。
    run_startup / refresh / poll 都不抛异常，都要在主线程调用（真实模式下会用主线程的交易所客户端）。
    """

    ITEMS = ('single_instance', 'legacy_locks', 'bridge_dir', 'model_state', 'model_supported',
             'model_agreement', 'long_program_enabled', 'hedge_mode', 'equity', 'legacy_state_files')
    # 每一轮都重新检查的项。model_state 只读内存，也放在这里（switch_model 之后说明文字才是新的）
    PER_CYCLE = ('legacy_locks', 'bridge_dir', 'model_state', 'model_supported', 'model_agreement',
                 'long_program_enabled')
    # 第二阶段 E2-6：真实模式下 refresh 也重新检查的项（每轮复查持仓模式，fetch_position_mode 权重 30）
    PER_CYCLE_LIVE = ('hedge_mode',)

    def __init__(self, mode, program, pool, ledger, control_reader, now_ms=None):
        self.mode = mode
        self.program = program
        self.pool = pool
        self.ledger = ledger
        self.control_reader = control_reader
        self._now_ms = now_ms or _real_now_ms
        self.data_root = multi_cfg.DRY_DATA_ROOT if mode == 'dry' else None
        self.items = {}
        self.ok = False
        self.detail = 'not_run'
        self._settings = None               # 启动以来最近一次读成功的设置
        self._watchlist_seen = False        # 启动以来名单是否读成功过
        # D25（见 poll）：下面三个只在主线程读写
        self._first_done = False            # 「第一次设置和名单都读成功」这个触发条件用掉了，或者已经不需要
        self._boot_ids = set()              # 见过的 kernel_boot_id
        self.reruns = 0                     # poll 一共补做了几次自检
        self._per_cycle = False             # E2-6：只在调度器每轮开始的那一次 refresh 里为真（持仓模式读失败的放宽）

    # ---- 对外 ----

    def run_startup(self) -> dict:
        """检查全部各项，写 engine_state.selfcheck。"""
        try:
            self._note(self.control_reader.read_settings(), self.control_reader.read_watchlist())
        except Exception:
            _log.exception('自检：读取设置或名单出错')
        return self._evaluate(self.ITEMS)

    def refresh(self, settings, watchlist, *, per_cycle=False) -> dict:
        """每一轮开始时调用：重新检查「每轮」的各项；其余各项只在上次没通过时重查。写 engine_state.selfcheck。

        第二阶段 E2-6：真实模式下 PER_CYCLE_LIVE（持仓模式）也每次重查。per_cycle=True 只由调度器每轮开始的那一次
        调用传入：这时持仓模式读失败、而上一次这一项通过 → 仍判通过（'last_ok; read_failed: <类名>'）。
        run_startup()、poll()（D25 补做）不传 per_cycle，读失败即不通过（v1.1 I-M5）。"""
        try:
            self._note(settings, watchlist)
            per = self.PER_CYCLE + (self.PER_CYCLE_LIVE if self.mode == 'live' else ())
            names = [name for name in self.ITEMS
                     if name in per or not (self.items.get(name) or {}).get('ok')]
        except Exception:
            _log.exception('自检：准备本轮检查出错')
            names = self.ITEMS
        self._per_cycle = per_cycle is True
        try:
            return self._evaluate(names)
        finally:
            self._per_cycle = False

    def poll(self, settings, engine_lock=None) -> bool:
        """D25：主循环每秒调用一次（主线程、两轮之间），settings 是这一秒刚读到的设置。

        下面两种情况各立刻补做一次自检，不用等下一轮开始；做法和每轮开始时完全一样（refresh，结果写进
        engine_state.selfcheck），检查项的含义和通过条件都不变：
        (a) 启动以来第一次设置和名单都读成功（引擎先于内核启动时，bridge_dir、model_agreement 两项不必再等一个周期）；
        (b) 设置里的 kernel_boot_id 换成了一个启动以来没见过的值（内核重启了）。
        不会循环：(a) 整个进程只做一次；(b) 每个没见过的编号只做一次，编号最多记 _BOOT_IDS_MAX 个，记满后不再补做
        （那时和没有 D25 一样，等下一轮开始）。「用掉了」先记、后做，所以补做中途出错也不会重来。
        engine_lock 被占着时（switch_model 指令正在改模型）这一秒不记也不做，下一秒再看。
        绝不抛异常；返回这一次有没有补做。
        """
        try:
            if getattr(settings, 'ok', False) is not True:
                return False
            known, room = self._boot_ids, len(self._boot_ids) < _BOOT_IDS_MAX
            if self._settings is not None and room:
                known.add(str(self._settings.kernel_boot_id))   # 自检见过的编号（启动时、或某一轮开始时读到的）
            boot_id = str(settings.kernel_boot_id)
            is_new = boot_id not in known
            watchlist, reasons = None, []
            if not self._first_done:
                if self._settings is not None and self._watchlist_seen:
                    self._first_done = True             # 启动自检或某一轮开始时已经都读成功过：(a) 不需要了
                else:
                    watchlist = self.control_reader.read_watchlist()
                    if getattr(watchlist, 'ok', False) is True:
                        reasons.append('first_read')
            if is_new and known and room:
                reasons.append('kernel_boot_id')
            if not reasons:
                if is_new and room:
                    known.add(boot_id)                  # 启动以来见到的第一个编号：只记下，不算「变了」
                return False
            if engine_lock is not None and not engine_lock.acquire(blocking=False):
                return False
            try:
                self._first_done = self._first_done or 'first_read' in reasons
                known.add(boot_id)
                self.reruns += 1
                if watchlist is None:
                    watchlist = self.control_reader.read_watchlist()
                self.refresh(settings, watchlist)
            finally:
                if engine_lock is not None:
                    engine_lock.release()
            _log.info('补做自检（D25，原因 %s）：%s', '+'.join(reasons),
                      '通过' if self.ok else '未通过（%s）' % self.detail)
            return True
        except Exception:
            _log.exception('补做自检出错（D25）：已忽略，下一轮开始时照常自检')
            return False

    # ---- 内部 ----

    def _now(self):
        try:
            return int(self._now_ms())
        except Exception:
            return _real_now_ms()

    def _note(self, settings, watchlist):
        """记下「读成功过」。新不新鲜不在这里判断（由开仓许可的检查 1 和 3 判断）。"""
        if getattr(settings, 'ok', False) is True:
            self._settings = settings
        if getattr(watchlist, 'ok', False) is True:
            self._watchlist_seen = True

    def _evaluate(self, names) -> dict:
        try:
            for name in names:
                self.items[name] = self._check(name)
            failing = [name for name in self.ITEMS if not (self.items.get(name) or {}).get('ok')]
            self.ok = not failing
            self.detail = ','.join(failing)
            self.ledger.set_state('selfcheck', {name: self.items[name] for name in self.ITEMS if name in self.items})
        except Exception:
            _log.exception('自检出错，按未通过处理')
            self.ok = False
            self.detail = 'selfcheck_error'
        return {name: dict(item) for name, item in self.items.items()}

    def _check(self, name) -> dict:
        try:
            ok, detail = getattr(self, '_check_' + name)()
            return {'ok': ok is True, 'detail': str(detail or '')}
        except Exception as exc:
            _log.exception('自检：检查项 %s 出错', name)
            return {'ok': False, 'detail': 'check_error: %s' % type(exc).__name__}

    def _rate_limited(self) -> bool:
        try:
            return bool(self.pool.rate.limited(self._now()))
        except Exception:
            return False

    # ---- 各检查项：返回 (是否通过, 说明) ----

    def _check_single_instance(self):
        # 用和观察旧入口同一个办法看自己的锁：这里看不到，说明这台机器上 /proc/locks 的观察不可靠
        holder = legacy_lock_holder(multi_cfg.LOCK_NAME)
        if holder == os.getpid():
            return True, '%s pid=%d' % (multi_cfg.LOCK_NAME, holder)
        if holder is None:
            return False, '在 %s 里看不到本进程持有 %s 锁，旧入口的锁也就无法可靠观察' % (_PROC_LOCKS, multi_cfg.LOCK_NAME)
        return False, '%s 锁由进程 %s 持有，不是本进程' % (multi_cfg.LOCK_NAME, holder)

    def _check_legacy_locks(self):
        holders = legacy_lock_holders()
        if not holders:
            return True, ''
        if self.mode == 'live':
            return False, '旧交易入口正在运行：%s' % _holders_text(holders)
        return True, '演练模式仅提示，旧交易入口正在运行：%s' % _holders_text(holders)

    def _check_bridge_dir(self):
        paths = self.control_reader.paths
        problems = []
        for key in ('root', 'control', 'commands', 'acks'):
            path = paths[key]
            if not os.path.isdir(path):
                problems.append('%s_missing' % key)
            elif not os.access(path, os.R_OK | os.W_OK | os.X_OK):
                problems.append('%s_not_writable' % key)
        if self._settings is None:
            problems.append('settings_never_read')
        if not self._watchlist_seen:
            problems.append('watchlist_never_read')
        # 账本和指向文件也在桥接目录里：账本用不了、或指向文件不是本次启动写的，WebUI 看到的就不是这个引擎
        if self.ledger.get_state('schema_version') != '1':
            problems.append('ledger_unusable')
        else:
            pointer = None
            try:
                with open(paths['pointer'], 'r', encoding='utf-8') as f:
                    pointer = json.load(f)
            except (OSError, ValueError):
                pass
            if (not isinstance(pointer, dict) or pointer.get('boot_id') != self.ledger.get_state('boot_id')
                    or pointer.get('db_file') != os.path.basename(str(self.ledger.db_path))):
                problems.append('pointer_mismatch')
        return not problems, ','.join(problems)

    def _check_model_state(self):
        mode = fs.FEATURE_SWITCHES['running_model']['mode']
        values = (fs.FEATURE_SWITCHES['state_sync']['claim_orphan_positions'],
                  fs.FEATURE_SWITCHES['order_execution']['auto_open'],
                  fs.FEATURE_SWITCHES['order_execution']['auto_close'],
                  fs.POSITION_CLAIM_CONFIG['claim_mode'])
        if values != _MODEL_PRESETS.get(mode):
            return False, '内存里的开关值不是模型一或模型二的预设值（mode=%s）' % mode
        if self.mode == 'live' and fs.SAFE_FALLBACK_ACTIVE:
            return False, 'model_state.json 不可信，处于安全回退状态（禁止自动开仓）'
        return True, str(mode)

    def _check_model_supported(self):
        mode = fs.FEATURE_SWITCHES['running_model']['mode']
        return mode in _MODEL_PRESETS, 'engine=%s' % dispatcher_module.engine_model()

    def _check_model_agreement(self):
        if self._settings is None:
            return False, 'settings_never_read'
        engine = dispatcher_module.engine_model()
        if self._settings.model == engine:
            return True, ''
        return False, 'settings=%s engine=%s（要用 switch_model 指令切换）' % (self._settings.model, engine)

    def _check_long_program_enabled(self):
        value = None if self._settings is None else self._settings.long_program
        if self.program != 'long':
            return True, 'long_program=%s（短周期程序只记录）' % value
        if value is True:
            return True, ''
        return False, 'settings_never_read' if self._settings is None else '设置里没有启用长周期程序'

    def _check_hedge_mode(self):
        if self.mode != 'live':
            return True, '演练账簿按双向持仓模拟'
        # E2-6：只有每轮复查、并且上一次这一项通过时，读失败（含限频）仍判通过；其余读失败照原样不通过
        lenient = self._per_cycle is True and (self.items.get('hedge_mode') or {}).get('ok') is True
        if self._rate_limited():
            return (True, 'last_ok; read_failed: rate_limited') if lenient else (False, 'read_failed: rate_limited')
        try:
            info = self.pool.client_for_thread().fetch_position_mode()
        except Exception as exc:
            if lenient:
                return True, 'last_ok; read_failed: %s' % type(exc).__name__
            return False, 'read_failed: %s' % type(exc).__name__
        if isinstance(info, dict) and info.get('hedged') is True:
            return True, ''
        return False, '账户不是双向持仓，原策略下单依赖双向持仓'

    def _check_equity(self):
        if self.mode != 'live':
            return True, '演练模式不检查'
        if self._rate_limited():
            return False, 'read_failed: rate_limited'
        try:
            total = extract_usdt_balance(self.pool.client_for_thread().fetch_balance())['total']
            readable = isinstance(total, (int, float)) and math.isfinite(total)
        except Exception as exc:
            return False, 'read_failed: %s' % type(exc).__name__
        return readable, '' if readable else '账户权益不是有效数字'

    def _check_legacy_state_files(self):
        # 只是提前列出来，始终通过（D19）；逐个和交易所核对由原策略的启动核对去做
        try:
            held = sorted(dispatcher_module.held_symbols(self.data_root, self.program))
            parts = []
            for symbol in held[:_DETAIL_MAX_SYMBOLS]:
                record = dispatcher_module.read_position_record(self.data_root, self.program, symbol)
                parts.append('%s(%s)' % (symbol, record['side'] if record else '?'))
            text = '%d 个: %s' % (len(held), ' '.join(parts)) if held else '0 个'
            if len(held) > _DETAIL_MAX_SYMBOLS:
                text += ' …'
            anomalies = dispatcher_module.held_anomalies(self.data_root, self.program)
            if anomalies:
                text += '；异常: ' + ' '.join(
                    '%s:%s' % (a.get('kind'), a.get('symbol')) for a in anomalies[:_DETAIL_MAX_SYMBOLS])
            return True, '%s 下的持仓记录 %s' % (dispatcher_module.state_dir(self.data_root), text)
        except Exception as exc:
            return True, 'list_failed: %s' % type(exc).__name__


# ---------------------------------------------------------------- 启动参数

def _parse_args(argv):
    parser = argparse.ArgumentParser(
        prog='bit_multi_main.py',
        description='DMR 多币种引擎。缺省是演练（不下真实订单）；真实交易要 --mode live，并且项目负责人已在 WebUI 设置里确认。')
    parser.add_argument('--program', choices=('short', 'long'), default='short', help='跑哪个程序（缺省 short）')
    parser.add_argument('--mode', choices=('dry', 'live'), default='dry', help='运行模式（缺省 dry = 演练）')
    parser.add_argument('--bridge-dir', default=None, help='桥接目录（缺省 <项目根>/data/bit_multi）')
    parser.add_argument('--workers', type=int, default=multi_cfg.WORKERS, help='工作线程数（缺省 %d）' % multi_cfg.WORKERS)
    parser.add_argument('--run-once', action='store_true', help='立刻跑一轮然后退出（只用于演练）')
    parser.add_argument('--timeframe', choices=tuple(SUPPORTED_TIMEFRAMES), default=None,
                        help='--run-once 跑哪个周期（缺省用设置里的周期）')
    parser.add_argument('--max-cycles', type=int, default=None, help='跑满 N 轮（按调度表触发）后退出（只用于演练）')
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error('--workers 至少是 1')
    if args.max_cycles is not None and args.max_cycles < 1:
        parser.error('--max-cycles 至少是 1')
    if args.timeframe is not None and not args.run_once:
        parser.error('--timeframe 只能和 --run-once 一起用')
    if args.mode == 'live' and (args.run_once or args.max_cycles is not None):
        parser.error('--run-once、--max-cycles 只用于演练，不能和 --mode live 一起用')      # D1，退出码 2
    return args


# ---------------------------------------------------------------- 小部件

def _balance_provider(control_reader):
    """演练账簿的本金：设置里的 capital_usdt，没有就用 DRY_DEFAULT_BALANCE_USDT；设置读不到时沿用上一次的值。"""
    last = [float(multi_cfg.DRY_DEFAULT_BALANCE_USDT)]

    def provider():
        settings = control_reader.read_settings()
        if settings.ok is True:
            last[0] = float(settings.capital_usdt or multi_cfg.DRY_DEFAULT_BALANCE_USDT)
        return last[0]

    return provider


def _settings_timeframe(settings, program) -> str:
    """设置里本程序的周期；设置不可用或周期不合法时用缺省的 30m / 2h。"""
    if getattr(settings, 'ok', False) is True and getattr(settings, 'timeframes_valid', False) is True:
        return settings.timeframe_short if program == 'short' else settings.timeframe_long
    return multi_cfg.DEFAULT_TIMEFRAME_SHORT if program == 'short' else multi_cfg.DEFAULT_TIMEFRAME_LONG


def _supported(frames) -> set:
    """只留调度表认识的周期（调度表对不认识的周期不报错，会按 5 分钟或 15 分钟去排）。"""
    return {tf for tf in frames if tf in SUPPORTED_TIMEFRAMES}


def _register_schedule(program, frames, trigger) -> None:
    """清空调度表，再用原入口的调度表函数给每个周期排上任务。只在主线程、两次 run_pending 之间调用。"""
    setup = setup_short_term_schedule if program == 'short' else setup_long_term_schedule
    schedule.clear()
    for timeframe in sorted(frames, key=lambda tf: (TIMEFRAME_MINUTES.get(tf, 0), tf)):
        setup(timeframe=timeframe, job=functools.partial(trigger, timeframe))     # 交给调度库的只有周期字符串


def _heartbeat_loop(ledger, stop_event) -> None:
    """心跳线程：只写账本。"""
    while not stop_event.wait(multi_cfg.HEARTBEAT_S):
        try:
            ledger.heartbeat()
        except Exception:
            _log.exception('写心跳出错')


def _install_signal_handlers(stop) -> dict:
    """SIGTERM / SIGINT：处理函数只置一个普通标志，主循环在当前这一轮做完后退出。返回原来的处理函数。"""
    def on_signal(signum, frame):
        stop['requested'] = True

    previous = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[sig] = signal.signal(sig, on_signal)
        except ValueError:
            _log.warning('不在主线程，信号 %s 的处理函数没有装上', sig)
    return previous


def _restore_signal_handlers(previous) -> None:
    for sig, handler in previous.items():
        try:
            if handler is not None:
                signal.signal(sig, handler)
        except (ValueError, TypeError):
            pass


def _main_loop(args, dispatcher, arbiter, control_reader, trigger, stop, counter, selfcheck=None) -> None:
    """调度主循环（契约 §12）：到点触发；每秒把设置交给开仓许可做 D15 的解锁判断，再交给自检看要不要补做（D25）；
    每隔 HEARTBEAT_S 秒看一次需要调度的周期（要扫一遍状态目录，所以不是每秒都看），变了就重新注册。"""
    registered = _supported(dispatcher.active_timeframes())
    _register_schedule(args.program, registered, trigger)
    _log.info('调度表已注册：%s', sorted(registered))
    next_check = time.monotonic() + multi_cfg.HEARTBEAT_S
    while not stop['requested']:
        try:
            schedule.run_pending()              # 一轮做完才返回
            if stop['requested'] or (args.max_cycles is not None and counter['cycles'] >= args.max_cycles):
                break
            settings = control_reader.read_settings()
            arbiter.note_settings(settings)
            if selfcheck is not None:
                selfcheck.poll(settings, dispatcher.engine_lock)    # D25：自己兜住所有异常，不影响下面的检查
            if time.monotonic() >= next_check:
                active = _supported(dispatcher.active_timeframes())
                if active == registered:
                    next_check = time.monotonic() + multi_cfg.HEARTBEAT_S
                else:
                    idle = schedule.idle_seconds()
                    if idle is None or idle > 1:    # 有任务马上到点的那一秒里不动调度表（下一秒再看）
                        _register_schedule(args.program, active, trigger)
                        _log.info('需要调度的周期变了：%s → %s', sorted(registered), sorted(active))
                        registered = active
                        next_check = time.monotonic() + multi_cfg.HEARTBEAT_S
        except Exception:
            _log.exception('主循环出错')
        time.sleep(1)


# ---------------------------------------------------------------- 启动与运行

def _run(args, now_ms, client_factory) -> int:
    """已经拿到单实例锁之后的全部流程。返回退出码。"""
    program = args.program
    control_reader = ControlReader(args.bridge_dir, now_ms)
    settings = control_reader.read_settings()       # 演练模式允许读不到：按缺省值、闸门关闭
    mode, refusal = resolve_mode(args.mode, settings)
    if refusal:
        print('启动被拒绝（--mode live）: %s' % refusal)
        return EXIT_REFUSED
    observable = legacy_locks_observable()
    if mode == 'live' and not observable:
        print('启动被拒绝: 读不到 %s，无法确认旧交易入口没有在运行' % _PROC_LOCKS)
        return EXIT_LOCKED
    holders = legacy_lock_holders()
    if mode == 'live' and holders:
        print('启动被拒绝: 旧交易入口正在运行（%s），它们会在同一个账户上下单' % _holders_text(holders))
        return EXIT_LOCKED

    # 日志：先建目录，再给短、长两个多币种日志文件建好滚动的输出通道（同一个文件第一次建通道时决定类型）
    dry = mode == 'dry'
    other = 'long' if program == 'short' else 'short'
    own_log, other_log = multi_cfg.multi_log_file(program, dry), multi_cfg.multi_log_file(other, dry)
    for path in (own_log, other_log):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    setup_logger('bit.multi', own_log, rotate=True)             # bit.multi.* 各模块的日志都进本程序的日志文件
    setup_logger('BitMultiLog[%s]' % other, other_log, rotate=True)
    pid = os.getpid()
    _log.info('多币种引擎启动：程序=%s 模式=%s 桥接目录=%s 工作线程=%d 进程=%d',
              program, mode, control_reader.bridge_dir, args.workers, pid)
    if settings.ok is not True:
        _log.warning('设置文件不可用（%s）：按缺省值运行，不会新开仓', settings.problem)
    elif settings.live_confirm is True and dry:
        _log.info('设置里已确认真实交易，但启动参数没有 --mode live：按演练运行')
    if not observable:
        _log.warning('演练模式仅提示：读不到 %s，无法观察旧交易入口的锁', _PROC_LOCKS)
    if holders:
        _log.warning('演练模式仅提示：旧交易入口正在运行（%s）', _holders_text(holders))

    # 桥接目录、账本、指向文件（D9）
    paths = control_reader.paths
    for key in ('root', 'control', 'commands', 'commands_done', 'acks'):
        try:
            os.makedirs(paths[key], exist_ok=True)
        except OSError as exc:
            _log.error('建桥接目录 %s 失败: %s', key, type(exc).__name__)
    db_path = paths['db_live'] if mode == 'live' else paths['db_dry']
    ledger = EngineLedger(db_path, mode, now_ms)
    boot_id = uuid.uuid4().hex
    ledger.start(boot_id, pid, program)
    write_pointer(paths['root'], mode, db_path, boot_id, pid, now_ms)
    if ledger.get_state('schema_version') != '1':
        _log.error('引擎账本不可用（%s）：自检项 bridge_dir 不会通过，不会新开仓', db_path)

    stop = {'requested': False}             # 信号处理函数只碰这个标志
    stop_event = threading.Event()          # 给心跳线程和指令线程；只在普通代码里置位
    counter = {'cycles': 0}
    threads, previous_handlers, dispatcher = [], {}, None
    try:
        # 演练：把设置里的模型套用一次，只改内存，不写 model_state.json（D4）；之后只有 switch_model 指令能改
        if dry:
            if settings.ok is True and settings.model in _MODEL_ENUMS:
                fs.load_model_preset(_MODEL_ENUMS[settings.model], persist=False)
            else:
                _log.warning('演练：启动时没有可用的设置，模型保持 model_state.json 里读到的值')
        ledger.set_state('model', dispatcher_module.engine_model())

        pool = ExchangePool(mode, args.workers + multi_cfg.POOL_EXTRA_CLIENTS, ledger,
                            _balance_provider(control_reader), now_ms, client_factory)
        pool.start()                        # 加载一次市场信息（公共行情请求）

        selfcheck = SelfCheck(mode, program, pool, ledger, control_reader, now_ms)
        selfcheck.run_startup()
        if selfcheck.ok:
            _log.info('启动自检通过')
        else:
            _log.warning('启动自检未通过（%s）：不会新开仓，已有持仓照常管理', selfcheck.detail)

        data_root = multi_cfg.DRY_DATA_ROOT if dry else None
        arbiter = OpenArbiter(mode, control_reader, pool.rate, ledger,
                              lambda: dispatcher_module.held_symbols(data_root, program), now_ms)
        # 第二阶段 E2-11：暂停表、外包层，接到池的钩子上
        holds = HoldStore(ledger, now_ms)
        cid_prefixes = tuple(sorted({bit_short_term_config.STRATEGY_ID_SHORT + '_',
                                     bit_long_term_config.STRATEGY_ID_LONG + '_'}))    # v1.1 m8：原策略 clientOrderId 的开头
        guard = OpenGuard(mode, program, pool, ledger, holds, now_ms, arbiter=arbiter, cid_prefixes=cid_prefixes)
        pool.hooks.hold_sink = guard.hold_from_pool
        pool.hooks.margin_listener = arbiter.note_insufficient_funds
        daily_reset = DailyReset(ledger, now_ms)
        dispatcher = dispatcher_module.Dispatcher(program, mode, pool, ledger, arbiter, control_reader,
                                                  daily_reset, selfcheck, now_ms=now_ms, workers=args.workers,
                                                  guard=guard)
        ledger.set_state('capabilities', list(multi_cfg.ENGINE_CAPABILITIES))
        ledger.write_ext_marker()           # v1.2 D-S-2：在 write_pointer 之后按 ext_ready 重写 ledger_ext 或 ledger_ext_error
        runner = CommandRunner(mode, dispatcher, pool, ledger, control_reader, now_ms)
        arbiter.note_settings(settings)     # D15：启动时读到的那一份也算一次读取

        def trigger(timeframe, trigger_ms=None):
            """调度表里的任务：跑一轮。绝不抛异常（抛了的话这个任务会一直处于到点状态，每秒重跑），返回 None。"""
            try:
                if stop['requested'] or (args.max_cycles is not None and counter['cycles'] >= args.max_cycles):
                    return None
                counter['cycles'] += 1
                summary = dispatcher.run_cycle(timeframe, trigger_ms)
                _log.info('第 %s 轮（%s）结束：币 %s 正常 %s 出错 %s 跳过 %s 开仓 %s 平仓 %s 备注 %s',
                          summary.get('cycle_id'), timeframe, summary.get('symbols'), summary.get('ok'),
                          summary.get('errors'), summary.get('skipped'), summary.get('opens'),
                          summary.get('closes'), summary.get('note'))
            except Exception:
                _log.exception('触发本轮出错（%s）', timeframe)
            return None

        previous_handlers = _install_signal_handlers(stop)
        for name, target, target_args in (('bit-multi-heartbeat', _heartbeat_loop, (ledger, stop_event)),
                                          ('bit-multi-commands', runner.run_forever, (stop_event,))):
            thread = threading.Thread(target=target, args=target_args, name=name)
            thread.start()
            threads.append(thread)

        if args.run_once:
            timeframe = args.timeframe or _settings_timeframe(control_reader.read_settings(), program)
            _log.info('--run-once：立刻跑一轮（%s）', timeframe)
            started = int(now_ms()) if now_ms else _real_now_ms()
            trigger(timeframe, started)     # 立刻跑的这一轮，触发时刻就是现在
        else:
            # 启动时不跑，等第一个到点时刻
            _main_loop(args, dispatcher, arbiter, control_reader, trigger, stop, counter, selfcheck)
        return EXIT_OK
    except Exception:
        _log.exception('多币种引擎出错退出')
        return EXIT_ERROR
    finally:
        # 停止：先让两个线程做完手上的事，再等线程池，最后关账本；锁在 main() 里最后放
        stop_event.set()
        for thread in threads:
            thread.join()
        if dispatcher is not None:
            dispatcher.shutdown()
        try:
            schedule.clear()
        except Exception:
            _log.exception('清空调度表出错')
        _restore_signal_handlers(previous_handlers)
        _log.info('多币种引擎已停止（共跑 %d 轮）', counter['cycles'])
        ledger.close()


def main(argv=None, now_ms=None, client_factory=None) -> int:
    """入口。返回退出码（见模块说明）。now_ms、client_factory 只给离线测试用，命令行不会传。"""
    try:
        start_dir = os.getcwd()
    except OSError:
        start_dir = multi_cfg.PROJECT_ROOT
    os.chdir(multi_cfg.PROJECT_ROOT)        # 只在这里切一次目录（原代码的认领日志路径是相对当前目录的，D19）
    try:
        args = _parse_args(argv)
    except SystemExit as exc:               # argparse：参数错误是 2，--help 是 0
        return exc.code if isinstance(exc.code, int) else (EXIT_OK if exc.code is None else EXIT_REFUSED)
    if args.bridge_dir:
        # 相对路径按启动时所在的目录算，不按切换后的项目根目录算
        args.bridge_dir = os.path.abspath(os.path.join(start_dir, args.bridge_dir))
    else:
        args.bridge_dir = None
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(single_instance(multi_cfg.LOCK_NAME))       # 演练和真实共用一个锁名（D3）
        except (RuntimeError, OSError) as exc:
            print('启动被拒绝: %s' % exc)
            return EXIT_LOCKED
        saved = _install_redaction()        # WP-11：拿到锁之后、_run 之前装上；离线测试会在同一进程里多次调用 main
        try:
            return _run(args, now_ms, client_factory)
        finally:
            _uninstall_redaction(saved)


if __name__ == '__main__':
    raise SystemExit(main())

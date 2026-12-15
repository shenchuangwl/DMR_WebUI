# -*- coding: utf-8 -*-
"""X1e 应急平仓通道（P4 补充约定 X1 §2；决定 X1-D1、D3、D4、D5、D7、D14、D15、D18、D23；主控裁定 V1、V5）。

    python bit/bit_multi_rescue.py [--bridge-dir DIR] [--lock-wait 秒] [--idle-exit 秒] [--max-life 秒]

- 只在引擎进程不在的时候运行，只执行三种平仓指令：close_all、close_one、partial_close。其余指令回
  refused / rescue_close_only。去重、过期、回执、记账、归档和三种平仓本身全是引擎现成的 CommandRunner 代码；
  RescueRunner 只重写 _validate、_switch_model、_reset_symbol、_dry_inject、_execute 五个方法。
- 和引擎用同一把单实例锁（instance_bit_multi.lock）：引擎在，通道等满 --lock-wait 拿不到就以 3 退出；
  通道在，引擎起不来。
- 运行模式和程序跟上一次引擎（指向文件 engine_current.json、引擎账本），调用方不能指定（X1-D3）；
  不检查设置文件新不新、真实模式确认是不是真（X1-D4）。
- 不写账本里引擎的身份和心跳、不写指向文件（X1-D5）；另写自己的状态文件 <桥接目录>/rescue_current.json。
- 只减仓，三道保证（§2.4、V1）：只收三种平仓指令；本文件不调用策略对象、订单执行器、移动止损管理器的
  任何方法（这些对象只由 CommandRunner 现成的平仓代码使用）；客户端挡板两层——池客户端的两个下单方法换成
  只放行平仓方向的包装，原客户端换成只放行名单的代理。
- 导入本模块不拿锁、不切换目录、不起线程、不发网络请求；这些都在 main() 里做（同 bit_multi_main.py）。
  导入会带入 bit.config：项目 .env 进入进程环境，并读一次 model_state.json，与引擎入口相同。
- 退出码（常量从 bit.bit_multi_main 导入，和引擎同义）：0 正常结束（空闲、到寿命、被要求停止）；
  1 出错；2 参数不对、读不到指向文件；3 拿不到锁、另一个通道在运行、真实模式下旧交易入口在运行或无法观察。
  另有 130（本文件自己的常量 EXIT_INTERRUPTED，V6 (4)）：就绪之前收到 SIGTERM / SIGINT。
- 状态文件的原因码（§2.7；lock_file_error、interrupted 由 V6 新增、V9 登记进 §2.7；exit_code 取 null|0|1|2|3|130）：
  失败 lock_busy、lock_file_error（锁文件或它的目录打不开）、interrupted（就绪之前收到停止信号）、pointer_unreadable、
  engine_running、legacy_entry_running、bridge_unwritable、ledger_missing、ledger_unavailable、exchange_unreachable、
  no_exchange_client、internal_error；
  正常结束 idle、max_life、signal。
- 不打印、不记录配置字典和密钥。
"""
import os
import sys

# 和引擎入口一样：把项目根目录放到 sys.path 最前面
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if not sys.path or sys.path[0] != _ROOT:
    sys.path.insert(0, _ROOT)

import bit.multi  # noqa: E402,F401  必须最先导入：先把 common 固定为项目根下的包，再导入配置和策略模块

import argparse  # noqa: E402
import contextlib  # noqa: E402
import inspect  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import math  # noqa: E402
import re  # noqa: E402
import signal  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

from common.atomic_state import single_instance  # noqa: E402
from bit import bit_multi_main as engine_main  # noqa: E402  只借用退出码和旧入口锁的两个观察函数，不调它的 main()
from bit.config import bit_multi_config as multi_cfg  # noqa: E402
from bit.config import feature_switches as fs  # noqa: E402
from bit.multi import dispatcher as dispatcher_module  # noqa: E402
from bit.multi.commands import CommandRunner  # noqa: E402
from bit.multi.control_reader import ControlReader, atomic_write_json  # noqa: E402
from bit.multi.engine_ledger import EngineLedger  # noqa: E402
from bit.multi.exchange_pool import ExchangePool  # noqa: E402
from bit.utils.logger import setup_logger  # noqa: E402

_log = logging.getLogger('bit.multi.rescue')     # 'bit.multi' 的输出通道在 main() 第 7 步挂上
_TAG = '[应急平仓通道] '

EXIT_OK = engine_main.EXIT_OK
EXIT_ERROR = engine_main.EXIT_ERROR
EXIT_REFUSED = engine_main.EXIT_REFUSED
EXIT_LOCKED = engine_main.EXIT_LOCKED
EXIT_INTERRUPTED = 130          # 就绪之前收到 SIGTERM / SIGINT（V6 (4)）；引擎没有这个码

CLOSE_KINDS = ('close_all', 'close_one', 'partial_close')
STATUS_FILE = 'rescue_current.json'
STATUS_SCHEMA = 1
STATUS_KEYS = ('schema', 'pid', 'started_ms', 'heartbeat_ms', 'loop_ms', 'mode', 'program', 'state', 'step',
               'reason', 'exit_code', 'engine_boot_id', 'commands_done', 'last_op_id', 'unacked_ops',
               'idle_deadline_ms', 'rss_kb')
RUNNING_STATES = ('starting', 'ready', 'busy')
HEARTBEAT_S = 5                 # 状态线程每隔这么久重写一次状态文件（§2.7）
STATUS_TICK_S = 0.25            # 状态线程看一次时钟的间隔（真实等待）；心跳按注入的单调时钟算
OTHER_ALIVE_MS = 20_000         # 另一个通道的心跳在这么久之内才算活着（§2.2 第 2 步 (a)）
LOCK_TRY_S = 0.5                # 等锁时每隔这么久试一次
POOL_START_TRIES = 3            # pool.start：第一次 + 重试 2 次
POOL_RETRY_S = 5
UNACKED_RETRIES = 5             # 退出前补写回执最多再调几次 poll_once（§2.8）
UNACKED_RETRY_S = 1
ARG_RANGES = {'lock_wait': (30.0, 0.0, 60.0), 'idle_exit': (180.0, 30.0, 900.0), 'max_life': (900.0, 60.0, 3600.0)}
_MODEL_ENUMS = {'m1': fs.RunningModel.ORIGINAL, 'm2': fs.RunningModel.NEW}
_DB_FILE_OF = {'dry': multi_cfg.ENGINE_DB_DRY, 'live': multi_cfg.ENGINE_DB_LIVE}
_COMMAND_NAME_RE = re.compile(r'^\d+-(.+)\.json$')


def _real_now_ms():
    return int(time.time() * 1000)


def _say(text):
    """第 7 步之前只打印（由单元收进 journal）。"""
    print(_TAG + text, flush=True)


def _info(fmt, *args):
    _log.info(_TAG + fmt, *args)


def _warn(fmt, *args):
    _log.warning(_TAG + fmt, *args)


def _error(fmt, *args):
    _log.error(_TAG + fmt, *args)


def _rss_kb():
    """本进程的常驻内存（kB）；读不到返回 None。"""
    try:
        with open('/proc/self/status', 'r', encoding='utf-8') as f:
            for line in f:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1])
    except Exception:
        pass
    return None


def _real_pid_alive(pid) -> bool:
    try:
        if int(pid) <= 0:                       # 0 和负数在 os.kill 里是进程组，不是一个进程
            return False
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _real_cmdline_of(pid):
    """/proc/<pid>/cmdline，参数之间用空格连起来；读不到返回 None。"""
    try:
        with open('/proc/%d/cmdline' % int(pid), 'rb') as f:
            raw = f.read()
        return raw.replace(b'\0', b' ').decode('utf-8', 'replace').strip()
    except Exception:
        return None


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _read_json(path):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


# ---------------------------------------------------------------- 只减仓的客户端挡板（§2.4 第 3 条、V1）

class RescueGuardError(RuntimeError):
    """应急平仓通道的挡板拦下了一个不是平仓方向的下单，或一个不在放行名单里的原客户端名字。"""


GUARD_MESSAGE = '应急平仓通道只许减仓'
_CLOSING = (('sell', 'LONG'), ('buy', 'SHORT'))
# 原客户端代理的放行名单（V1）。名单外的名字一律抛 RescueGuardError，请求不交给原客户端。
# 'secret' 是按 V1「少了就补、只许补只读的」补上的：客户端池在记失败订单时用它把错误文字里的密钥抹掉
# （bit/multi/exchange_pool.py:252-253 的 PooledClient._error_text）；不放行的话失败订单的 order_event 记不下来。
RAW_ALLOWED = frozenset({
    'load_markets', 'market', 'markets', 'amount_to_precision', 'price_to_precision', 'cancel_order',
    'id', 'apiKey', 'secret', 'options', 'last_response_headers', 'rateLimit', 'timeout',
})
# 以 fetch 开头的读请求放行；fetch2（带签名的通用请求）和 fetch（通用 HTTP 请求本身）不放行
RAW_FETCH_DENIED = frozenset({'fetch', 'fetch2'})
REFUSALS = []                   # 挡板拦下的名字（最多留 100 个），给日志和离线测试看


def _refuse(what):
    if len(REFUSALS) < 100:
        REFUSALS.append(str(what)[:80])
    try:
        _error('挡板拦下：%s', str(what)[:80])
    except Exception:
        pass
    raise RescueGuardError(GUARD_MESSAGE)


def _raw_allowed(name) -> bool:
    if not isinstance(name, str):
        return False
    if name in RAW_ALLOWED:
        return True
    return name.startswith('fetch') and name not in RAW_FETCH_DENIED


def _side_keys(params) -> list:
    """params 里名字是 side（不分大小写）的键。"""
    if not isinstance(params, dict):
        return []
    return sorted(key for key in params if type(key) is str and key.lower() == 'side')


def _has_non_str_key(params) -> bool:
    """params 里有不是字符串的键（V9 X1e-3 (3)）；str 的子类也算（V10：urlencode 对它调 str()，可能变成 side）。"""
    return isinstance(params, dict) and any(type(key) is not str for key in params)


def _is_closing(side, params) -> bool:
    if params is None:
        params = {}
    if not isinstance(side, str) or not isinstance(params, dict):
        return False
    if _side_keys(params):              # V6 (1)：ccxt 组请求时 params 会盖掉 side 参数，带 side 键的一律拒绝
        return False
    if _has_non_str_key(params):        # V9 X1e-3 (3)：b'side' 一类的键会被 urlencode 成 side=…，非字符串键一律拒绝
        return False
    position_side = params.get('positionSide')
    if not isinstance(position_side, str):
        return False
    return (side.lower(), position_side.upper()) in _CLOSING


def _close_only(original, where):
    """包装一个下单方法：参数表和原方法完全相同；按名字绑定参数取 side、params（位置、关键字两种写法都认）；
    不是平仓方向（含没有 positionSide、参数绑不上）就抛 RescueGuardError，不往下传。"""
    signature = inspect.signature(original)

    def guarded(*args, **kwargs):
        try:
            bound = signature.bind(*args, **kwargs)
        except TypeError:
            _refuse('%s: arguments do not bind' % where)
        arguments = bound.arguments
        if not _is_closing(arguments.get('side'), arguments.get('params')):
            side_keys = _side_keys(arguments.get('params'))
            _refuse('%s: side=%r positionSide=%r' % (
                where, arguments.get('side'),
                (arguments.get('params') or {}).get('positionSide') if isinstance(arguments.get('params'), dict)
                else None) + (' params[%s]' % ','.join(side_keys) if side_keys else '')
                + (' params[non-str key]' if _has_non_str_key(arguments.get('params')) else ''))
        return original(*args, **kwargs)

    guarded.__signature__ = signature
    guarded.__name__ = getattr(original, '__name__', where)
    return guarded


class _CloseOnlyRaw:
    """原客户端（ccxt）的代理：只放行名单里的名字（V1）。两个下单方法给带方向检查的包装；
    其余名字（含下划线开头的）一律抛 RescueGuardError，绝不交给原客户端。原客户端内部自己调自己不经这里。"""

    __slots__ = ('_raw', '_wrapped')

    def __init__(self, raw):
        object.__setattr__(self, '_raw', raw)
        object.__setattr__(self, '_wrapped', {
            'create_order': _close_only(raw.create_order, 'raw.create_order'),
            'create_market_order': _close_only(raw.create_market_order, 'raw.create_market_order'),
        })

    def __getattribute__(self, name):
        if isinstance(name, str) and name.startswith('__') and name.endswith('__'):
            return object.__getattribute__(self, name)      # Python 协议名：只在本类上找，从不转给原客户端
        wrapped = object.__getattribute__(self, '_wrapped')
        if name in wrapped:
            return wrapped[name]
        if _raw_allowed(name):
            return getattr(object.__getattribute__(self, '_raw'), name)
        _refuse('raw.%s' % name)

    def __setattr__(self, name, value):
        _refuse('set raw.%s' % name)

    def __delattr__(self, name):
        _refuse('del raw.%s' % name)

    def __repr__(self):
        return '<close-only exchange client>'


def install_close_only_guard(client):
    """在池里唯一的那个客户端上装两层挡板（§2.4 第 3 条）。pool.start() 之后、第一条指令之前调用。

    池客户端一层：实例上的 create_market_order、create_order 换成只放行平仓方向的包装（演练靠这一层）。
    原客户端一层：client.raw 换成 _CloseOnlyRaw 代理（真实模式下池客户端把请求交给 raw，经过这里）。
    """
    if isinstance(object.__getattribute__(client, 'raw'), _CloseOnlyRaw):
        return client
    client.create_market_order = _close_only(client.create_market_order, 'client.create_market_order')
    client.create_order = _close_only(client.create_order, 'client.create_order')
    client.raw = _CloseOnlyRaw(client.raw)
    return client


# ---------------------------------------------------------------- 指令（§2.6）

class RescueRunner(CommandRunner):
    """只执行三种平仓指令的 CommandRunner。只重写下面五个方法，其余全是引擎原样的代码。"""

    ledger_refused = False      # 账本记不下「已收到」时置真（实例属性），主循环随后以 1 退出

    def _validate(self, command):
        kind = command.get('kind')
        problem = super()._validate(command)
        if kind in CLOSE_KINDS:
            return problem
        if problem is not None:                 # 不认识的种类、字段不对：和引擎的答复相同
            return problem
        return 'refused', 'rescue_close_only', 'kind: %s' % kind

    def _switch_model(self, command):
        return self._ack(command, 'refused', 'rescue_close_only')

    def _reset_symbol(self, command, client, symbol):
        return self._ack(command, 'refused', 'rescue_close_only')

    def _dry_inject(self, command, client, symbol):
        return self._ack(command, 'refused', 'rescue_close_only')

    def _execute(self, command):
        # 「已收到」没有记进账本就不执行：执行途中被杀的话，下一个进程会把它当成没见过再执行一次
        op_id = str(command.get('op_id') or '')
        if self.ledger.command_status(op_id) != 'received':
            self.ledger_refused = True
            _error('账本没有记下指令 %s 的「已收到」，不执行，通道随后退出', op_id)
            return self._ack(command, 'failed', 'rescue_ledger_unwritable')
        return super()._execute(command)


# ---------------------------------------------------------------- 状态文件（§2.7、V5）

def _other_rescue_alive(path, now_ms, pid_alive, cmdline_of) -> bool:
    """状态文件说的是另一个活着的通道：在运行的状态、心跳在 20 秒内、进程号不是自己、活着、命令行含 bit_multi_rescue。"""
    data = _read_json(path)
    if not isinstance(data, dict) or data.get('state') not in RUNNING_STATES:
        return False
    pid, beat = data.get('pid'), data.get('heartbeat_ms')
    if not _is_int(pid) or not _is_int(beat) or pid == os.getpid():
        return False
    try:
        if now_ms() - beat > OTHER_ALIVE_MS:
            return False
        if not pid_alive(pid):
            return False
        return 'bit_multi_rescue' in str(cmdline_of(pid) or '')
    except Exception:
        return False


class StatusFile:
    """<桥接目录>/rescue_current.json。主线程和状态线程共用一份受锁保护的值（V5）：

    - 主线程改值时在 _lock 里改，随即写一次；状态线程只写、不改值。
    - 每次写都在 _write_lock 里「在 _lock 里取一份值 → 在 _lock 外写文件」，所以后写的一定不比先写的旧
      （主线程刚写了 busy，状态线程随后那一次写出的仍是 busy）。
    - 拿到引擎锁之前，写之前核对文件还是自己的（进程号和 started_ms 都是自己的，V6 (5)；不是就不写）；第一次写不核对。
      一旦看到别人接手了文件（taken_over），拿到锁之前就再也不写（包括没拿到锁时最后的状态，只打印）。
    """

    def __init__(self, path, now_ms, monotonic):
        self.path = path
        self._now = now_ms
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._owns_lock = False
        self._taken_over = False
        self.write_errors = 0
        started = int(now_ms())
        self._started_ms = started
        self._values = {'schema': STATUS_SCHEMA, 'pid': os.getpid(), 'started_ms': started, 'heartbeat_ms': started,
                        'loop_ms': None, 'mode': None, 'program': None, 'state': 'starting', 'step': 'lock',
                        'reason': None, 'exit_code': None, 'engine_boot_id': None, 'commands_done': 0,
                        'last_op_id': None, 'unacked_ops': [], 'idle_deadline_ms': None, 'rss_kb': None}

    def values(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self._values))

    def lock_taken(self) -> None:
        with self._lock:
            self._owns_lock = True

    @property
    def taken_over(self) -> bool:
        """拿到锁之前看到过文件已经不是自己的（V6 (5)）。"""
        return self._taken_over

    def _mine(self) -> bool:
        """文件还是本进程这一次写的：进程号和 started_ms 都是自己的。文件不在、读不出来也算（照写）。"""
        data = _read_json(self.path)
        if not isinstance(data, dict):
            return True
        return data.get('pid') == os.getpid() and data.get('started_ms') == self._started_ms

    def write(self, first=False) -> bool:
        """写一次。返回 True = 写了；False = 文件已被别的通道接手（拿到锁之前），没写。写失败抛异常。"""
        with self._write_lock:
            with self._lock:
                snapshot = json.loads(json.dumps(self._values))
                owns = self._owns_lock
            snapshot['heartbeat_ms'] = int(self._now())
            snapshot['rss_kb'] = _rss_kb()
            if not first and not owns and (self._taken_over or not self._mine()):
                self._taken_over = True
                return False
            atomic_write_json(self.path, {key: snapshot[key] for key in STATUS_KEYS})
            return True

    def update(self, **fields) -> bool:
        """主线程：改值并立即写一次。写失败只计数（状态线程下一次再写）。"""
        with self._lock:
            self._values.update(fields)
        try:
            return self.write()
        except Exception as exc:
            self.write_errors += 1
            if self.write_errors <= 5:
                _say('状态文件写失败: %s' % type(exc).__name__)
            return False

    def start_thread(self) -> None:
        self._thread = threading.Thread(target=self._loop, name='bit-multi-rescue-status', daemon=True)
        self._thread.start()

    def stop_thread(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(30)
            self._thread = None

    def _loop(self) -> None:
        """每 HEARTBEAT_S 秒重写一次（只更新心跳、内存和主线程交给的值）。不碰交易所客户端、不碰账本。"""
        try:
            next_due = self._monotonic() + HEARTBEAT_S
        except Exception:
            next_due = 0.0
        while not self._stop.wait(STATUS_TICK_S):
            try:
                now = self._monotonic()
                if now >= next_due:
                    self.write()
                    next_due = now + HEARTBEAT_S
            except Exception as exc:
                self.write_errors += 1
                if self.write_errors <= 5:
                    _say('状态线程写状态文件失败: %s' % type(exc).__name__)


# ---------------------------------------------------------------- 参数

def _seconds(name):
    default, low, high = ARG_RANGES[name]

    def parse(text):
        try:
            value = float(text)
        except (TypeError, ValueError):
            raise argparse.ArgumentTypeError('不是数字: %r' % text)
        if not math.isfinite(value) or not low <= value <= high:
            raise argparse.ArgumentTypeError('超出范围 %g–%g: %r' % (low, high, text))
        return value
    return parse


def _parse_args(argv):
    parser = argparse.ArgumentParser(
        prog='bit_multi_rescue.py',
        description='应急平仓通道：引擎没在运行时只执行平仓指令。运行模式和程序跟上一次引擎，不能指定。')
    parser.add_argument('--bridge-dir', default=None, help='桥接目录（缺省 <项目根>/data/bit_multi）')
    parser.add_argument('--lock-wait', type=_seconds('lock_wait'), default=ARG_RANGES['lock_wait'][0],
                        help='等引擎锁最多多少秒（0–60，缺省 30）')
    parser.add_argument('--idle-exit', type=_seconds('idle_exit'), default=ARG_RANGES['idle_exit'][0],
                        help='连续多少秒没有指令就退出（30–900，缺省 180）')
    parser.add_argument('--max-life', type=_seconds('max_life'), default=ARG_RANGES['max_life'][0],
                        help='就绪后最长运行多少秒（60–3600，缺省 900）')
    return parser.parse_args(argv)


# ---------------------------------------------------------------- 小部件

def _balance_provider(control_reader):
    """演练账簿的本金（只用于演练账簿算权益，不影响平仓）：设置里的 capital_usdt，没有就用 DRY_DEFAULT_BALANCE_USDT；
    设置读不到时沿用上一次的值。写法同 bit_multi_main._balance_provider，这里另写一份。"""
    last = [float(multi_cfg.DRY_DEFAULT_BALANCE_USDT)]

    def provider():
        settings = control_reader.read_settings()
        if settings.ok is True:
            last[0] = float(settings.capital_usdt or multi_cfg.DRY_DEFAULT_BALANCE_USDT)
        return last[0]

    return provider


def _read_pointer(path):
    """(mode, pid, boot_id) 或 None：mode 是 dry / live，db_file 恰好是该模式的账本文件名，pid 是整数。"""
    data = _read_json(path)
    if not isinstance(data, dict):
        return None
    mode = data.get('mode')
    if mode not in _DB_FILE_OF or data.get('db_file') != _DB_FILE_OF[mode] or not _is_int(data.get('pid')):
        return None
    boot_id = data.get('boot_id')
    return mode, data.get('pid'), (str(boot_id) if boot_id is not None else None)


def _install_signal_handlers(stop) -> dict:
    """SIGTERM / SIGINT：处理函数只置一个普通标志，手上的指令做完之后、两圈之间退出。返回原来的处理函数。"""
    def on_signal(signum, frame):
        stop['requested'] = True

    previous = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[sig] = signal.signal(sig, on_signal)
        except ValueError:
            _warn('不在主线程，信号 %s 的处理函数没有装上', sig)
    return previous


def _restore_signal_handlers(previous) -> None:
    for sig, handler in previous.items():
        try:
            if handler is not None:
                signal.signal(sig, handler)
        except (ValueError, TypeError):
            pass


def _op_of(path, command) -> str:
    op_id = command.get('op_id') if isinstance(command, dict) else None
    if isinstance(op_id, str) and op_id:
        return op_id
    m = _COMMAND_NAME_RE.match(os.path.basename(str(path)))
    return m.group(1) if m else os.path.basename(str(path))


class _Failure(Exception):
    """启动途中失败：(reason, exit_code)。"""

    def __init__(self, reason, code):
        super().__init__(reason)
        self.reason, self.code = reason, code


# ---------------------------------------------------------------- 启动与运行

class _Rescue:
    """拿到锁之后的全部流程（§2.2 第 3–13 步、§2.8）。"""

    def __init__(self, args, control_reader, status, now_ms, client_factory, pid_alive, cmdline_of, sleep, monotonic):
        self.args = args
        self.control_reader = control_reader
        self.status = status
        self.now_ms = now_ms
        self.client_factory = client_factory
        self.pid_alive = pid_alive
        self.cmdline_of = cmdline_of
        self.sleep = sleep
        self.monotonic = monotonic
        self.mode = self.program = self.boot_id = None
        self.ledger = self.pool = self.dispatcher = self.runner = None
        self.stop = {'requested': False}
        self.previous_handlers = {}
        self.logging_ready = False
        self.commands_done = 0
        self.last_op_id = None

    def note(self, text, *args):
        if self.logging_ready:
            _info(text, *args)
        else:
            _say(text % args if args else text)

    # ---- 第 3–12 步
    def prepare(self, lock_waited_s) -> None:
        self._check_stop()                              # V9 X1e-3 (1)：prepare 开头先看停止标志
        paths = self.control_reader.paths
        self.status.update(step='init')
        # 第 3 步：指向文件
        pointer = _read_pointer(paths['pointer'])
        if pointer is None:
            raise _Failure('pointer_unreadable', EXIT_REFUSED)
        self.mode, engine_pid, self.boot_id = pointer
        self.status.update(mode=self.mode, engine_boot_id=self.boot_id)
        # 第 4 步：再核一次引擎进程
        try:
            engine_alive = bool(self.pid_alive(engine_pid)) and 'bit_multi_main' in str(self.cmdline_of(engine_pid) or '')
        except Exception:
            engine_alive = False
        if engine_alive:
            raise _Failure('engine_running', EXIT_LOCKED)
        # 第 5 步：旧交易入口
        observable = engine_main.legacy_locks_observable()
        holders = engine_main.legacy_lock_holders()
        if self.mode == 'live' and (not observable or holders):
            self.note('启动被拒绝：真实模式下旧交易入口在运行或无法观察（%s）',
                      '读不到 /proc/locks' if not observable else ', '.join(sorted(holders)))
            raise _Failure('legacy_entry_running', EXIT_LOCKED)
        if not observable:
            self.note('演练模式仅提示：读不到 /proc/locks，无法观察旧交易入口的锁')
        if holders:
            self.note('演练模式仅提示：旧交易入口正在运行（%s）', ', '.join(sorted(holders)))
        # 第 6 步：目录和账本
        try:
            for key in ('commands', 'commands_done', 'acks'):
                os.makedirs(paths[key], exist_ok=True)
        except OSError as exc:
            self.note('建桥接目录失败: %s', type(exc).__name__)
            raise _Failure('bridge_unwritable', EXIT_ERROR)
        db_path = paths['db_live'] if self.mode == 'live' else paths['db_dry']
        if not os.path.isfile(db_path):               # 不许让 EngineLedger 建出一个新账本
            raise _Failure('ledger_missing', EXIT_ERROR)
        self.ledger = EngineLedger(db_path, self.mode, self.now_ms)
        if self.ledger.get_state('schema_version') != '1':
            raise _Failure('ledger_unavailable', EXIT_ERROR)
        program = self.ledger.get_state('program')
        if program not in ('short', 'long'):
            raise _Failure('ledger_unavailable', EXIT_ERROR)
        self.program = program
        self.status.update(program=program)
        # 第 7 步：日志（和引擎写同一个日志文件；此时引擎不在）
        dry = self.mode == 'dry'
        other = 'long' if program == 'short' else 'short'
        own_log, other_log = multi_cfg.multi_log_file(program, dry), multi_cfg.multi_log_file(other, dry)
        for path in (own_log, other_log):
            os.makedirs(os.path.dirname(path), exist_ok=True)
        setup_logger('bit.multi', own_log, rotate=True)
        setup_logger('BitMultiLog[%s]' % other, other_log, rotate=True)
        self.logging_ready = True
        _info('启动：模式=%s 程序=%s 桥接目录=%s 进程=%d 上一次引擎的启动编号=%s 等锁用了 %.1f 秒',
              self.mode, program, self.control_reader.bridge_dir, os.getpid(), self.boot_id, lock_waited_s)
        # 第 8 步：仅演练，模型和上一次引擎一致（只改内存）
        if dry:
            try:
                model = self.ledger.get_state('model')
                if model in _MODEL_ENUMS:
                    fs.load_model_preset(_MODEL_ENUMS[model], persist=False)
            except Exception as exc:
                _warn('演练：套用上一次引擎的模型出错: %s', type(exc).__name__)
        # 第 9 步：客户端池，只建 1 个客户端
        self.pool = ExchangePool(self.mode, 1, self.ledger, _balance_provider(self.control_reader), self.now_ms,
                                 self.client_factory)
        for attempt in range(1, POOL_START_TRIES + 1):
            self._check_stop()                          # V9 X1e-3 (1)：每次 pool.start 之前看停止标志
            try:
                self.pool.start()
                break
            except Exception as exc:
                _warn('加载市场信息失败（第 %d 次）: %s', attempt, type(exc).__name__)
                if attempt >= POOL_START_TRIES:
                    raise _Failure('exchange_unreachable', EXIT_ERROR)
                self._check_stop()                      # V6 (4)：重试之间看停止标志
                self.sleep(POOL_RETRY_S)
                self._check_stop()
        # 第 10 步：主线程的客户端 + 只减仓挡板
        try:
            client = self.pool.client_for_thread()
            install_close_only_guard(client)
            client.set_context(None, None, None, non_blocking=True)
        except Exception as exc:
            _error('拿不到交易所客户端: %s', type(exc).__name__)
            raise _Failure('no_exchange_client', EXIT_ERROR)
        # 第 11 步：调度器对象（不带开仓许可、换日检查、自检）
        try:
            self.dispatcher = dispatcher_module.Dispatcher(program, self.mode, self.pool, self.ledger, None,
                                                           self.control_reader, None, None, now_ms=self.now_ms,
                                                           workers=1)
            self.dispatcher.active_timeframes()
        except Exception as exc:
            _error('建调度器对象出错: %s', type(exc).__name__)
            raise _Failure('internal_error', EXIT_ERROR)
        # 第 12 步（SIGTERM / SIGINT 的处理函数在第 2 步 (b) 之后就由 main() 装好了，V6 (4)）
        self.runner = RescueRunner(self.mode, self.dispatcher, self.pool, self.ledger, self.control_reader,
                                   self.now_ms)
        self._check_stop()                              # 就绪之前收到的停止信号：一条指令都不执行

    def _check_stop(self) -> None:
        """就绪之前收到 SIGTERM / SIGINT → failed / interrupted，退出码 130（V6 (4)）。"""
        if self.stop['requested']:
            self.note('启动中止：就绪之前收到停止信号')
            raise _Failure('interrupted', EXIT_INTERRUPTED)

    # ---- 第 13 步：循环（§2.8）
    def loop(self) -> tuple:
        """返回 (reason, exit_code)。"""
        poll_s = float(multi_cfg.COMMAND_POLL_S)
        idle_s, life_s = float(self.args.idle_exit), float(self.args.max_life)
        ready_at = last_work = self.monotonic()
        now = int(self.now_ms())
        self.status.update(state='ready', step=None, loop_ms=now,      # V6 (2)：第一次 ready 就带 loop_ms
                           idle_deadline_ms=now + int(idle_s * 1000))
        _info('就绪：内存 %s kB，已处理指令 %d 条', _rss_kb(), self.commands_done)
        first = True
        while True:
            if not first:                               # 退出条件只在两圈之间判断
                reason = self._exit_reason(ready_at, last_work, idle_s, life_s)
                if reason is not None:
                    return reason
            first = False
            now = int(self.now_ms())
            pending = self.control_reader.list_commands()
            fields = {'loop_ms': now}
            if pending:
                fields['state'] = 'busy'
            self.status.update(**fields)
            finished = self.runner.poll_once()
            processed = [_op_of(path, command) for path, command in pending if not os.path.exists(path)]
            if finished or processed:
                last_work = self.monotonic()
                self.commands_done += int(finished)
                if processed:
                    self.last_op_id = processed[-1]
            remaining = max(0.0, idle_s - (self.monotonic() - last_work))
            now = int(self.now_ms())
            self.status.update(state='ready', commands_done=self.commands_done, last_op_id=self.last_op_id,
                               loop_ms=now,             # V6 (2)：每圈结束的 ready 带 loop_ms = 现在
                               idle_deadline_ms=now + int(remaining * 1000))
            self.sleep(poll_s)

    def _exit_reason(self, ready_at, last_work, idle_s, life_s):
        if self.runner.ledger_refused:
            return 'ledger_unavailable', EXIT_ERROR
        if self.stop['requested']:
            return 'signal', EXIT_OK
        now = self.monotonic()
        if now - ready_at >= life_s:
            return 'max_life', EXIT_OK
        if now - last_work >= idle_s and not self.control_reader.list_commands():
            return 'idle', EXIT_OK
        return None

    def drain_unacked(self) -> list:
        """执行完而回执没写成的：再调最多 5 次 poll_once（只会补写回执，不会重做）。返回仍然没写成的操作号。"""
        runner = self.runner
        if runner is None:
            return []
        for attempt in range(UNACKED_RETRIES):
            if not runner._unwritten:
                break
            runner.poll_once()
            if runner._unwritten and attempt < UNACKED_RETRIES - 1:
                self.sleep(UNACKED_RETRY_S)
        left = sorted(runner._unwritten)
        for op_id in left:
            _error('指令 %s 已执行完，但回执写不出去', op_id)
        return left


def _end_before_lock(status, previous_handlers, reason, code, text) -> int:
    """没拿到引擎锁就结束（lock_busy、lock_file_error、interrupted），或刚拿到锁、还没开始准备就收到停止信号
    （interrupted，V9 X1e-3 (1)；锁由调用方的 ExitStack 在返回时放开）：停状态线程 → 恢复信号处理函数 → 写最后的状态 →
    打印。状态文件已经不是自己写的（taken_over）就不写最后的状态，只打印（V6 (5)；拿到锁之后总是写）。返回退出码。"""
    status.stop_thread()
    _restore_signal_handlers(previous_handlers)
    written = status.update(state='failed', reason=reason, exit_code=code, step=None)
    _say(text)
    if not written and status.taken_over:
        _say('状态文件已由另一个应急平仓通道接手，最后的状态只打印、不写：failed / %s，退出码 %d' % (reason, code))
    return code


def main(argv=None, now_ms=None, client_factory=None, pid_alive=None, cmdline_of=None, sleep=None,
         monotonic=None) -> int:
    """入口。返回退出码（见模块说明）。后六个参数只给离线测试用，命令行不会传。"""
    now_ms = now_ms or _real_now_ms
    pid_alive = pid_alive or _real_pid_alive
    cmdline_of = cmdline_of or _real_cmdline_of
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    # 第 1 步：切到项目根目录；参数；ControlReader
    try:
        start_dir = os.getcwd()
    except OSError:
        start_dir = multi_cfg.PROJECT_ROOT
    os.chdir(multi_cfg.PROJECT_ROOT)
    try:
        args = _parse_args(argv)
    except SystemExit as exc:               # argparse：参数错误是 2，--help 是 0
        return exc.code if isinstance(exc.code, int) else (EXIT_OK if exc.code is None else EXIT_REFUSED)
    if args.bridge_dir:
        args.bridge_dir = os.path.abspath(os.path.join(start_dir, args.bridge_dir))
    else:
        args.bridge_dir = None
    control_reader = ControlReader(args.bridge_dir, now_ms)
    status_path = os.path.join(control_reader.paths['root'], STATUS_FILE)

    # 第 2 步 (a)：另一个通道在运行 → 不碰状态文件
    if _other_rescue_alive(status_path, now_ms, pid_alive, cmdline_of):
        _say('启动被拒绝：另一个应急平仓通道正在运行')
        return EXIT_LOCKED
    # 第 2 步 (b)：第一次状态，立刻起状态线程
    status = StatusFile(status_path, now_ms, monotonic)
    try:
        status.write(first=True)
    except Exception as exc:
        _say('启动失败：状态文件写不进去（%s）: %s' % (status_path, type(exc).__name__))
        return EXIT_ERROR
    status.start_thread()
    # V6 (4)：状态线程起来之后立即装只置标志的 SIGTERM / SIGINT 处理函数；等锁、pool.start 重试之间看这个标志
    stop = {'requested': False}
    previous_handlers = _install_signal_handlers(stop)
    rescue = None
    with contextlib.ExitStack() as stack:
        try:
            # 第 2 步 (c)：拿引擎的单实例锁，每 0.5 秒一次，最多 --lock-wait 秒
            began = monotonic()
            deadline = began + float(args.lock_wait)
            while True:
                if stop['requested']:                   # V9 X1e-3 (1)：每一次试锁之前看停止标志
                    return _end_before_lock(status, previous_handlers, 'interrupted', EXIT_INTERRUPTED,
                                            '启动中止：还没拿到引擎锁就收到停止信号')
                try:
                    stack.enter_context(single_instance(multi_cfg.LOCK_NAME))
                    break
                except RuntimeError:                    # 锁被占：照旧重试
                    pass
                except OSError as exc:                  # V6 (3)：目录或锁文件打不开，不重试
                    return _end_before_lock(status, previous_handlers, 'lock_file_error', EXIT_ERROR,
                                            '锁文件打不开：%s' % type(exc).__name__)
                if stop['requested']:
                    return _end_before_lock(status, previous_handlers, 'interrupted', EXIT_INTERRUPTED,
                                            '启动中止：还没拿到引擎锁就收到停止信号')
                if monotonic() >= deadline:
                    return _end_before_lock(status, previous_handlers, 'lock_busy', EXIT_LOCKED,
                                            '启动被拒绝：等了 %g 秒仍拿不到引擎锁（引擎可能正在运行）'
                                            % float(args.lock_wait))
                sleep(LOCK_TRY_S)
            status.lock_taken()
            if stop['requested']:                       # V9 X1e-3 (1)：拿到锁之后立即看停止标志（锁随 return 放开）
                return _end_before_lock(status, previous_handlers, 'interrupted', EXIT_INTERRUPTED,
                                        '启动中止：拿到引擎锁之后、就绪之前收到停止信号')
            waited = monotonic() - began
            rescue = _Rescue(args, control_reader, status, now_ms, client_factory, pid_alive, cmdline_of, sleep,
                             monotonic)
            rescue.stop, rescue.previous_handlers = stop, previous_handlers
            try:
                rescue.prepare(waited)
            except _Failure as failure:
                reason, code = failure.reason, failure.code
            except Exception as exc:
                reason, code = 'internal_error', EXIT_ERROR
                rescue.note('启动出错: %s', type(exc).__name__)
            else:
                try:
                    reason, code = rescue.loop()
                except Exception:
                    _log.exception(_TAG + '循环出错')
                    reason, code = 'internal_error', EXIT_ERROR
            unacked = []
            if rescue.runner is not None:
                try:
                    unacked = rescue.drain_unacked()
                except Exception:
                    _log.exception(_TAG + '补写回执出错')
                    unacked = sorted(getattr(rescue.runner, '_unwritten', {}) or {})
            # 收尾顺序同引擎：停状态线程 → dispatcher.shutdown() → 恢复信号处理函数 → 写最后一次状态 → 关账本 → 放锁
            status.stop_thread()
            if rescue.dispatcher is not None:
                rescue.dispatcher.shutdown()
            _restore_signal_handlers(rescue.previous_handlers)
            state = 'exited' if code == EXIT_OK else 'failed'
            status.update(state=state, reason=reason, exit_code=code, step=None, unacked_ops=unacked,
                          commands_done=rescue.commands_done, last_op_id=rescue.last_op_id, idle_deadline_ms=None)
            rescue.note('退出：%s，原因 %s，退出码 %d，处理指令 %d 条，内存 %s kB',
                        '正常结束' if code == EXIT_OK else '出错', reason, code, rescue.commands_done, _rss_kb())
            return code
        finally:
            status.stop_thread()
            _restore_signal_handlers(previous_handlers)     # 正常的路已经恢复过；这里只兜异常的路（重复恢复无害）
            if rescue is not None and rescue.ledger is not None:
                rescue.ledger.close()


if __name__ == '__main__':
    raise SystemExit(main())

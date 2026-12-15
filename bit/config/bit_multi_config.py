"""BM-12 多币种引擎的运行参数（缺省值）。

只有运行参数：目录、线程数、权重预算、各时间参数、演练目录；没有任何策略参数。
本模块只有常量和两个小函数，不导入 bit.config 里的其他模块，导入时不读写文件。

需要知道的事实：
- common/atomic_state.STATE_ROOT 是固定的（<项目根>/data/runtime_state/），不能按演练模式改道。
  所以演练模式下，单实例锁文件 instance_bit_multi.lock 和演练风险账本
  risk_ledger_bit_multi_dry_*.json 也建在真实的 data/runtime_state/ 里——
  用的是单独的名字，不会写到任何已有文件。
- 导入 bit.config 包里的任何模块都会执行 bit/config/__init__.py（把项目 .env 载入进程环境）。
  不想加载 .env 的进程（例如 control_stub）不要导入本模块，阈值改为显式传参。
- 「程序」在引擎、账本、文件名和命令行里写作 'short' | 'long'。
"""
import os

# ---- 目录 ----
# 用 abspath 而不是 resolve()：必须和 make_symbol_config 拼出来的路径完全一致
BIT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROJECT_ROOT = os.path.dirname(BIT_DIR)
BRIDGE_DIR = os.path.join(PROJECT_ROOT, 'data', 'bit_multi')
# 演练状态根目录：bit_positions/、bit_short_term/、bit_long_term/、claims/、logs/、dry_book.json
DRY_DATA_ROOT = os.path.join(BIT_DIR, 'data', 'dry')

# ---- 互斥锁 ----
LOCK_NAME = 'bit_multi'  # 演练和真实共用一个锁名
# 现有七个交易入口各自的锁名：只观察，从不去拿
LEGACY_LOCK_NAMES = (
    'bit_short_term',     # bit/bit_short_term_main.py
    'bit_long_term',      # bit/bit_long_term_main.py
    'first_short_term',   # first_short_term_main.py
    'first_long_term',    # first_long_term_main.py
    'legacy_short_term',  # short_term_main.py
    'legacy_long_term',   # long_term_main.py
    'main',               # main.py
)

# ---- 线程与客户端 ----
WORKERS = 6
POOL_EXTRA_CLIENTS = 2  # 额外两个：调度器的轮前检查客户端、指令线程客户端
WEIGHT_BUDGET_PER_MIN = 1200

# ---- 时间参数（秒） ----
SETTINGS_STALE_S = 60
WATCHLIST_STALE_S = 60
CLOCK_SKEW_TOLERANCE_S = 5
COMMAND_POLL_S = 2
HEARTBEAT_S = 10
SLOT_WAIT_TIMEOUT_S = 30
CYCLE_WARN_S = 120
RATE_LIMIT_COOLDOWN_S = 60
POSITION_READ_RETRY_DELAYS_S = (0.5, 1.5)

# ---- 设置文件的缺省值与硬上限 ----
DEFAULT_TIMEFRAME_SHORT = '30m'
DEFAULT_TIMEFRAME_LONG = '2h'
DEFAULT_NOTIONAL_USDT = 10
DEFAULT_MAX_SYMBOLS = 30
HARD_MAX_SYMBOLS = 35
DEFAULT_LEVERAGE_CAP = 10
HARD_LEVERAGE_CAP = 10

# ---- 演练 ----
DRY_DEFAULT_BALANCE_USDT = 1000.0
DRY_RISK_LEDGER_SHORT = 'bit_multi_dry_short_term'
DRY_RISK_LEDGER_LONG = 'bit_multi_dry_long_term'

# ---- 引擎账本文件名（都在桥接目录下） ----
ENGINE_DB_LIVE = 'engine.sqlite'
ENGINE_DB_DRY = 'engine_dry.sqlite'
ENGINE_POINTER = 'engine_current.json'

# ---- 各类请求的权重（用于权重预算统计） ----
REQUEST_WEIGHTS = {
    'load_markets': 0,
    'fetch_time': 1,
    'fetch_ohlcv': 5,
    'fetch_ticker': 1,
    'fetch_positions': 5,
    'fetch_balance': 5,
    'fetch_orders': 5,
    'create_market_order': 1,
    'create_order': 1,
    'cancel_order': 1,
    'fetch_my_trades': 5,
    'fetch_position_mode': 30,
}


def bridge_paths(bridge_dir=None):
    """桥接目录下各文件 / 子目录的路径；只拼路径，不建目录、不读写文件。

    键：root、control、settings、watchlist、commands、commands_done、acks、
    stub_overrides、db_live、db_dry、pointer。
    实现只有一份，在 bit.multi.control_reader.bridge_layout；这里在函数内才导入（修订 A1）。
    """
    from bit.multi.control_reader import bridge_layout
    return bridge_layout(bridge_dir or BRIDGE_DIR)


def multi_log_file(program, dry):
    """引擎日志文件路径；只拼路径，不建目录。program 为 'short' 或 'long'。

    真实：<BIT_DIR>/data/logs/bit_multi_<program>_term.log
    演练：<DRY_DATA_ROOT>/logs/bit_multi_<program>_term.log
    """
    if program not in ('short', 'long'):
        # 防止把 'short_term' 这类写法传进来，拼出错误的文件名
        raise ValueError("program 只能是 'short' 或 'long'")
    name = 'bit_multi_%s_term.log' % program
    if dry:
        return os.path.join(DRY_DATA_ROOT, 'logs', name)
    return os.path.join(BIT_DIR, 'data', 'logs', name)


# ---- 第二阶段（stage 2）----
REQUEST_WEIGHTS.update({            # 权重取自 ccxt 4.5.78 的接口表（binance.py:925-965，不带 symbol 的取 noSymbol）
    'read_open_algo_orders': 40, 'read_open_orders': 40, 'read_position_risk': 5,
    'read_multi_assets': 30, 'read_order': 1, 'read_income': 30,
})
MARKETS_REFRESH_S = 3600            # WP-08：市场信息节流刷新间隔
MARKETS_MISSING_RETRY_S = 900       # WP-08：名单里有币查不到合约时，两次补刷的最短间隔
OPEN_VERIFY_NOT_FOUND_GRACE_S = 60  # WP-02：查不到订单要过这么久才算「没落单」
HOLD_CLEAN_CYCLES = 2               # WP-02/04：暂停表一项连续几轮干净才自动解除
STOP_RECORD_RACE_MS = 2000          # WP-04：止损记录在读条件单前这么短时间内改过，这一轮不判
FUNDING_LOOKBACK_DAYS = 7           # WP-09：资金费第一次往回取几天
FUNDING_MAX_CALLS = 5               # WP-09：一轮最多取几页资金费
COST_RETRY_DAYS = 3                 # WP-09：平仓后几天内反复补成本，过了标 stale 不再补（engine_ledger 不导入本模块：由调用方传入，见 E3-3）
SETTINGS_SYMBOL_AMOUNTS_MAX = 200   # WP-20：单币种金额表最多几项（control_reader 不导入本模块：那里用同值字面量，见 §2.1）
MARKETS_LOCK_WAIT_S = 30            # v1.1 m5（v1.2 D-S-4）：刷新市场信息「换数据」时最多等指令线程多久，等不到这次不换
UNKNOWN_OUTCOME_CODES = (-1000, -1001, -1006, -1007, -1008)    # Binance 写明「执行状态未知」或服务端异常
REJECTED_CODES = (-1003, -1015, -1021, -1022, -1102, -1106, -1111, -1116, -1117, -2010, -2014, -2015,
                  -2019, -2022, -4003, -4004, -4005, -4061, -4131, -4164)   # 请求被拒、没有执行
ENGINE_CAPABILITIES = ('s2_guard', 'open_holds', 'clear_open_hold', 'per_symbol_notional',
                       'exchange_orders_check', 'account_config', 'kline_freshness', 'margin_precheck',
                       'cost_ledger_v2')

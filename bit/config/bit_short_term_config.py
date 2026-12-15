# 短周期策略独立配置
# 从主配置文件同步核心参数 - 实现参数统一管理
import sys
import os

# 添加项目根目录到路径
project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

# 直接导入bit_config模块
from bit.config import bit_config as main_config

# 导入所需的配置项
API_KEY = main_config.API_KEY
API_SECRET = main_config.API_SECRET
TRADE_SYMBOL = main_config.TRADE_SYMBOL
TRADE_AMOUNT = main_config.TRADE_AMOUNT
DMR_SHORT_PERIOD = main_config.DMR_SHORT_PERIOD
TIMEFRAME_SHORT = main_config.TIMEFRAME_SHORT
TIMEFRAME_LONG = main_config.TIMEFRAME_LONG
STRATEGY_ID_SHORT = main_config.STRATEGY_ID_SHORT
TRAILING_STOP_CONFIG = main_config.TRAILING_STOP_CONFIG
get_current_correction_config = main_config.get_current_correction_config
get_correction_threshold = main_config.get_correction_threshold
get_sequence_by_timeframes = main_config.get_sequence_by_timeframes
register_config_change_callback = main_config.register_config_change_callback

# === 配置同步与热更新支持 ===
# 当核心配置发生变化（如时间周期组合、交易币种、交易金额）时，自动更新本地配置

def _update_from_core():
    """从核心配置同步关键字段并重建动态信号配置"""
    global SHORT_TERM_CONFIG
    SHORT_TERM_CONFIG.update({
        'symbol': main_config.TRADE_SYMBOL,
        'position_size': main_config.TRADE_AMOUNT,
        'dmr_period': main_config.DMR_SHORT_PERIOD,
        'timeframe': main_config.TIMEFRAME_SHORT,
    })
    SHORT_TERM_CONFIG['signal_config'] = _generate_dynamic_signal_config()


def _on_core_config_change(change_type, old_value, new_value):
    """核心配置变更回调：自动同步短周期配置"""
    if change_type in ('timeframe_combination', 'trade_symbol', 'trade_amount'):
        try:
            _update_from_core()
            print(f"[short_term_config] 已同步核心配置变更: {change_type} -> {new_value}")
        except Exception as e:
            print(f"[short_term_config] 同步核心配置失败: {e}")


def enable_auto_sync():
    """启用自动同步（注册核心配置回调）"""
    try:
        register_config_change_callback(_on_core_config_change)
    except Exception as e:
        print(f"[short_term_config] 注册自动同步失败: {e}")


def disable_auto_sync():
    """禁用自动同步（取消注册回调）"""
    try:
        unregister_config_change_callback(_on_core_config_change)
    except Exception:
        pass

# 默认启用自动同步
enable_auto_sync()

unregister_config_change_callback = main_config.unregister_config_change_callback

# 短周期策略专用配置（双时间框架DMR量化策略升级版）
SHORT_TERM_CONFIG = {
    # === 策略基础信息 ===
    'strategy_name': 'ShortTerm_DMR12_Strategy',
    'strategy_version': '4.0.0',
    'strategy_type': 'short_term',
    'strategy_id': STRATEGY_ID_SHORT,  # 使用从config.py导入的策略标识

    # === 核心交易参数（自动同步自config.py）===
    'symbol': TRADE_SYMBOL,            # 自动同步交易币种
    'position_size': TRADE_AMOUNT,     # 自动同步交易金额
    'dmr_period': DMR_SHORT_PERIOD,    # 自动同步DMR周期（DMR12信号执行）
    'timeframe': TIMEFRAME_SHORT,      # 自动同步时间框架

    # === API配置（自动同步）===
    'api_key': API_KEY,
    'api_secret': API_SECRET,

    # === 策略专用配置 ===
    'data_config': {
        'data_limit': 1000,
        'sync_interval': 300000,
        'max_retries': 3,
        'recv_window': 10000,
        'rate_limit': True,
        'cache_enabled': True,
        'cache_ttl': 180,  # 短周期缓存时间更短
    },

    'order_config': {
        'open_order_type': 'limit',
        'close_order_type': 'market',
        'order_timeout': 30000,
        'slippage_tolerance': 0.001,
        'retry_attempts': 3,
        'retry_delay': 500,  # 短周期重试延迟更短
    },

    'risk_config': {
        'max_position_size': TRADE_AMOUNT * 5,  # 基于统一交易金额动态计算
        'stop_loss_pct': 0.02,
        'take_profit_pct': 0.05,
        'max_daily_trades': 25,
        'max_drawdown_pct': 0.10,
        'position_limit_check': True,
    },

    'log_config': {
        'log_file': 'short_term_strategy.log',
        'log_level': 'INFO',
        'log_format': '%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        'max_file_size': 10485760,  # 10MB
        'backup_count': 5,
    },

    # === 策略特定参数 ===
    'signal_config': None,  # 将在下面动态生成

    'performance_config': {
        'benchmark_symbol': 'BTC/USDT',
        'performance_window': 7,   # 短周期性能评估窗口更短
        'report_interval': 21600,  # 报告间隔更频繁（6小时）
    }
}

def _generate_dynamic_signal_config():
    """
    动态生成短周期策略的信号配置
    从统一纠错配置系统获取当前时间周期对应的纠错参数
    """
    # 获取当前纠错配置
    correction_config = get_current_correction_config()

    return {
        'signal_threshold': 1e-6,
        'confirmation_periods': 1,
        'signal_timeout': 1800,  # 短周期信号超时时间更短（30分钟）
        'position_correction_enabled': True,  # 启用持仓纠错功能
        'correction_threshold': correction_config['correction_threshold'],  # 从统一配置获取
        'correction_min_interval': correction_config['correction_min_interval_short'],  # 短周期间隔
        'sequence_id': correction_config['sequence_id'],  # 序列ID
        'timeframe_combination': correction_config['timeframe_combination'],  # 时间周期组合
        'is_matched_sequence': correction_config['is_matched_sequence'],  # 是否匹配序列
        'description': correction_config.get('description', '短周期策略纠错配置')
    }

# 动态生成signal_config
SHORT_TERM_CONFIG['signal_config'] = _generate_dynamic_signal_config()

# === 配置验证函数 ===
def validate_short_term_config():
    """验证短周期策略配置"""
    config = SHORT_TERM_CONFIG

    # 验证核心参数同步
    assert config['symbol'] == TRADE_SYMBOL, f"交易币种参数同步失败: {config['symbol']} != {TRADE_SYMBOL}"
    assert config['position_size'] == TRADE_AMOUNT, f"交易金额参数同步失败: {config['position_size']} != {TRADE_AMOUNT}"
    assert config['dmr_period'] == DMR_SHORT_PERIOD, f"DMR周期参数同步失败: {config['dmr_period']} != {DMR_SHORT_PERIOD}"
    assert config['timeframe'] == TIMEFRAME_SHORT, f"时间框架参数同步失败: {config['timeframe']} != {TIMEFRAME_SHORT}"

    print("短周期策略配置验证通过")
    return True

def get_short_term_config():
    """获取短周期策略配置（支持热更新与自动同步）"""
    # 不再reload核心配置模块，避免覆盖动态变更；直接从已加载模块读取
    SHORT_TERM_CONFIG.update({
        'symbol': main_config.TRADE_SYMBOL,
        'position_size': main_config.TRADE_AMOUNT,
        'dmr_period': main_config.DMR_SHORT_PERIOD,
        'timeframe': main_config.TIMEFRAME_SHORT,
    })
    # 重建动态信号配置以反映当前纠错参数
    SHORT_TERM_CONFIG['signal_config'] = _generate_dynamic_signal_config()
    return SHORT_TERM_CONFIG

# 执行验证
if __name__ == "__main__":
    validate_short_term_config()
    print("短周期策略配置摘要:", {
        'symbol': SHORT_TERM_CONFIG['symbol'],
        'position_size': SHORT_TERM_CONFIG['position_size'],
        'dmr_period': SHORT_TERM_CONFIG['dmr_period'],
        'timeframe': SHORT_TERM_CONFIG['timeframe']
    })

    print("\n=== 短周期策略纠错配置 ===")
    signal_config = SHORT_TERM_CONFIG['signal_config']
    print(f"纠错阈值: {signal_config['correction_threshold']}")
    print(f"纠错间隔: {signal_config['correction_min_interval']}秒")
    print(f"序列ID: {signal_config['sequence_id']}")
    print(f"时间周期组合: {signal_config['timeframe_combination']}")
    print(f"是否匹配序列: {signal_config['is_matched_sequence']}")
    print(f"配置描述: {signal_config['description']}")


# === 【多币种改造 BM-03】逐币配置副本 ===
import copy  # 【多币种改造 BM-03】只给下面的 make_symbol_config 用；写在文件末尾，文件原有内容和行号都不变


def make_symbol_config(symbol, amount, timeframe_short, timeframe_long, *,
                       data_root=None, risk_ledger_name=None, log_file=None):
    """【多币种改造 BM-03】生成某一个币种的短周期配置副本（供多币种引擎使用）

    深拷贝全局字典 SHORT_TERM_CONFIG，只替换下面列出的几项，其余键原样保留。
    不修改 SHORT_TERM_CONFIG，也不修改任何模块级变量；单币种运行不调用本函数。

    Args:
        symbol: 交易币种，如 'CYS/USDT'
        amount: 交易金额（USDT）
        timeframe_short: 短周期，如 '30m'
        timeframe_long: 长周期，如 '2h'
        data_root: 状态文件根目录（演练模式用）；不传时副本里没有这个键
        risk_ledger_name: 风控账本名（演练模式用）；不传时副本里没有这个键
        log_file: 日志文件路径；不传时用多币种日志文件 bit_multi_short_term.log

    Returns:
        dict: 该币种独立的短周期配置副本
    """
    symbol_config = copy.deepcopy(SHORT_TERM_CONFIG)

    symbol_config['symbol'] = symbol
    symbol_config['position_size'] = amount
    symbol_config['timeframe'] = timeframe_short
    symbol_config['risk_config']['max_position_size'] = amount * 5  # 沿用原公式：交易金额 × 5

    # 按这一组周期重新生成 signal_config：结构与上面的 _generate_dynamic_signal_config 一致，
    # 区别只是纠错参数按传入的（长周期, 短周期）取，而不是按全局周期取
    correction_config = main_config.get_adaptive_correction_config(timeframe_long, timeframe_short)
    symbol_config['signal_config'] = {
        'signal_threshold': 1e-6,
        'confirmation_periods': 1,
        'signal_timeout': 1800,
        'position_correction_enabled': True,
        'correction_threshold': correction_config['correction_threshold'],
        'correction_min_interval': correction_config['correction_min_interval_short'],
        'sequence_id': correction_config['sequence_id'],
        'timeframe_combination': correction_config['timeframe_combination'],
        'is_matched_sequence': correction_config['is_matched_sequence'],
        'description': correction_config.get('description', '短周期策略纠错配置')
    }

    # 日志文件：显式传入的优先；否则传了 data_root 就放在 data_root/logs 下；都没传时用 bit/data/logs 下的多币种日志（绝对路径）
    if log_file:
        log_file_path = log_file
    elif data_root is not None:
        log_file_path = os.path.join(data_root, 'logs', 'bit_multi_short_term.log')
    else:
        bit_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        log_file_path = os.path.join(bit_dir, 'data', 'logs', 'bit_multi_short_term.log')
    log_dir = os.path.dirname(log_file_path)
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
    symbol_config['log_config']['log_file'] = log_file_path

    # 两个可选的新键：只在传入时才写进副本，不传时副本里没有这两个键
    if data_root is not None:
        symbol_config['data_root'] = data_root
    if risk_ledger_name is not None:
        symbol_config['risk_ledger_name'] = risk_ledger_name

    return symbol_config

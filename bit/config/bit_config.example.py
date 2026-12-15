# ============================================================
# BIT 专属策略配置示例
#
# 用法： cp bit/config/bit_config.example.py bit/config/bit_config.py
#
# ⚠️  bit/config/bit_config.py 已被 .gitignore 忽略，请勿提交填好的版本。
# ⚠️  凭证只通过环境变量注入（或 .env）。
# ============================================================
import os

# 示例模板标记：tests/offline/run_multi.py 和控制台测试据此认出「从示例复制的配置」，
# 跳过按原策略配置（DMR 6/12 周期、纠错序列表）核对的测试。换成原策略的完整配置时删掉这一行。
BIT_CONFIG_IS_TEMPLATE = True

API_KEY = os.environ.get('BINANCE_API_KEY', '')
API_SECRET = os.environ.get('BINANCE_API_SECRET', '')

TRADE_SYMBOL = 'BTC/USDT'
TRADE_AMOUNT = 10

STRATEGY_ID_LONG = 'BIT_LONG'
STRATEGY_ID_SHORT = 'BIT_SHORT'

TIMEFRAME_LONG = '4h'
TIMEFRAME_SHORT = '15m'
# Binance 支持的全部 K 线周期；多币种引擎按这张表校验长短周期
SUPPORTED_TIMEFRAMES = [
    '1m', '3m', '5m', '15m', '30m',
    '1h', '2h', '4h', '6h', '8h', '12h',
    '1d', '3d', '1w', '1M',
]
TIMEFRAME_MINUTES = {
    '1m': 1, '3m': 3, '5m': 5, '15m': 15, '30m': 30,
    '1h': 60, '2h': 120, '4h': 240, '6h': 360, '8h': 480,
    '12h': 720, '1d': 1440, '3d': 4320, '1w': 10080, '1M': 43200,
}

DMR_LONG_PERIOD = 12
DMR_SHORT_PERIOD = 26

TRAILING_STOP_CONFIG = {
    'enabled': True,
    'atr_period': 14,
    'data_dir': 'bit/data/bit_positions',
}

LADDER_TAKE_PROFIT_CONFIG = {
    'enabled': False,
    'data_dir': 'bit/data/bit_positions',
}

TRAILING_TAKE_PROFIT_CONFIG = {
    'enabled': True,
    'atr_period': 14,
    'data_dir': 'bit/data/bit_positions',
}

_config_change_callbacks = []


def register_config_change_callback(callback):
    if callback not in _config_change_callbacks:
        _config_change_callbacks.append(callback)


def unregister_config_change_callback(callback):
    if callback in _config_change_callbacks:
        _config_change_callbacks.remove(callback)


def get_adaptive_correction_config(long_timeframe, short_timeframe):
    """按（长周期, 短周期）返回纠错配置；多币种引擎的 make_symbol_config 按币种调用。

    示例不带纠错序列表，所以任何组合都按原策略「没有匹配序列」时的自适应规则取值：
    长周期 ≥ 1h 阈值 0.0005，≥ 15m 为 0.0003，更短为 0.0001。
    纠错在 DMR 越过 ±阈值且方向与持仓相反时触发；阈值越小越灵敏，0 表示 DMR 一旦与持仓方向相反就触发。
    """
    long_minutes = TIMEFRAME_MINUTES.get(long_timeframe, 240)
    short_minutes = TIMEFRAME_MINUTES.get(short_timeframe, 60)
    if long_minutes >= 60:
        base_threshold = 0.0005
    elif long_minutes >= 15:
        base_threshold = 0.0003
    else:
        base_threshold = 0.0001
    return {
        'correction_threshold': base_threshold,
        'correction_min_interval_long': max(long_minutes * 60 * 2, 3600),   # 秒，最少 1 小时
        'correction_min_interval_short': max(short_minutes * 60, 1800),     # 秒，最少 30 分钟
        'position_correction_enabled': True,
        'sequence_id': None,
        'timeframe_combination': f"{long_timeframe}/{short_timeframe}",
        'matched_sequence': 'N/A',
        'match_type': 'adaptive',
        'match_score': 0.0,
        'description': f"自适应生成配置 - {long_timeframe}/{short_timeframe}",
        'is_matched_sequence': False,
    }


def get_current_correction_config():
    """返回当前全局周期组合（TIMEFRAME_LONG / TIMEFRAME_SHORT）的纠错配置。

    键名是公开代码的硬契约：bit/config/bit_short_term_config.py 等模块
    直接按这些键取值，缺任何一个都会在 import 期抛 KeyError。
    """
    return get_adaptive_correction_config(TIMEFRAME_LONG, TIMEFRAME_SHORT)


def get_correction_threshold():
    return get_current_correction_config()['correction_threshold']


def get_sequence_by_timeframes(long_timeframe=None, short_timeframe=None):
    return None

import logging
import logging.handlers
import os
import sys
import threading
from bit.config.config import LOG_LEVEL, LOG_FILE

# 【多币种改造 BM-08】同一个进程里，每个日志文件只建一个文件输出通道，控制台输出通道共用一个；
# 重复调用 setup_logger 时直接复用，不再每次清空重建（多个线程同时清空重建会丢日志）
_handler_lock = threading.Lock()
_file_handlers = {}        # 日志文件绝对路径 -> 该文件唯一的文件处理器
_console_handler = None    # 共用的控制台处理器

def _make_emit_safe(handler):
    """【多币种改造 BM-08】让文件通道写日志失败时不向调用方抛异常（与改造前的 FileHandler 一致：出错只走 handleError）。
    WatchedFileHandler 每次写之前会检查并重开文件，这一步在标准库里没有保护，日志目录被删或不可写时会把异常抛进策略代码。"""
    original_emit = handler.emit

    def safe_emit(record):
        try:
            original_emit(record)
        except Exception:
            handler.handleError(record)

    handler.emit = safe_emit


def setup_logger(name=None, log_file=None, rotate=False):
    """设置日志记录器
    
    Args:
        name: 日志记录器名称，默认为'TradingBot'
        log_file: 日志文件路径，默认使用配置文件中的LOG_FILE
        rotate: 【多币种改造 BM-08】为 True 时这个日志文件按 10MB、保留 5 份滚动；只在该文件第一次建立
                输出通道时起作用，之后对同一个文件的调用一律复用已建好的通道。默认 False
    """
    global _console_handler
    logger_name = name if name else 'TradingBot'
    log_file_path = log_file if log_file else LOG_FILE
    
    logger = logging.getLogger(logger_name)
    logger.setLevel(LOG_LEVEL)
    
    # 【多币种改造 BM-08】同一个日志文件只建一次输出通道，重复调用直接复用；
    # 查找、清空、挂载都在同一把锁内完成，多个线程同时调用不会互相清掉对方刚挂好的通道
    log_file_key = os.path.abspath(log_file_path)
    with _handler_lock:
        file_handler = _file_handlers.get(log_file_key)
        console_handler = _console_handler
        # 控制台通道绑定的是它创建当时的 sys.stderr。之后 sys.stderr 被换掉时（例如离线回归驱动逐轮重定向输出）
        # 重建一个，使每次调用绑定的仍是调用当时的 sys.stderr，与改造前每次新建 StreamHandler 的效果一致；
        # 正常运行时 sys.stderr 不变，全进程只有这一个控制台通道
        if console_handler is not None and console_handler.stream is not sys.stderr:
            console_handler = None

        # 这个日志对象已经正好挂着「该文件的通道 + 控制台通道」：原样返回，不清空重建
        if (file_handler is not None and console_handler is not None
                and logger.handlers == [file_handler, console_handler]):
            return logger

        # 清除现有的处理器，避免重复添加
        logger.handlers.clear()

        formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')

        if file_handler is None:
            if rotate:
                file_handler = logging.handlers.RotatingFileHandler(
                    log_file_key, maxBytes=10 * 1024 * 1024, backupCount=5, encoding='utf-8')
            else:
                # 不滚动时用 WatchedFileHandler：日志文件被删除或替换后会自动重新打开，保持「始终写到这个路径」
                file_handler = logging.handlers.WatchedFileHandler(log_file_key)
                _make_emit_safe(file_handler)
            file_handler.setLevel(LOG_LEVEL)
            file_handler.setFormatter(formatter)
            _file_handlers[log_file_key] = file_handler

        if console_handler is None:
            console_handler = logging.StreamHandler()
            console_handler.setLevel(LOG_LEVEL)
            console_handler.setFormatter(formatter)
            _console_handler = console_handler

        logger.addHandler(file_handler)
        logger.addHandler(console_handler)

    return logger
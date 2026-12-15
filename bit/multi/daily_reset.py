# -*- coding: utf-8 -*-
"""BM-17 24 小时重置（方案 13.5 节；契约 §9）。

日界是 UTC 00:00（和选币平台、原策略风控账本的换日一致，DV-09）。本模块只做三件事：
换日时写一条闸门事件 day_roll、把当日开仓数和当日拦截次数清零、记下新的业务日。

- 名单换日由 Watchlist.usable 负责（业务日必须等于当天的 UTC 日期）；持仓不强制平仓；
  杠杆闸不需要重置（每轮按实际持仓重算）；风控账本由原代码自己换日。
- 业务日存在引擎账本的 engine_state.business_date 里，所以同一天内重启不会多记一次换日。
- 公开方法都不抛异常。导入时不导入 bit.config（契约 A1），不写文件，不起线程。
"""
import logging
import threading
import time
from datetime import datetime, timezone

_log = logging.getLogger(__name__)


def _real_now_ms():
    return int(time.time() * 1000)


class DailyReset:
    def __init__(self, ledger, now_ms=None):
        self._ledger = ledger
        self._now_ms = now_ms or _real_now_ms
        self._lock = threading.Lock()       # 只保护 _stored；持有时只调用账本（锁顺序：在账本锁之前）
        self._stored = self._load()         # 账本里存的业务日；None = 还没有存过

    def _load(self):
        try:
            value = self._ledger.get_state('business_date')
            return value if isinstance(value, str) and value else None
        except Exception:
            _log.exception('换日检查：读取 business_date 出错')
            return None

    def business_date(self) -> str:
        """现在所在的 UTC 日期，'YYYY-MM-DD'。"""
        try:
            now = int(self._now_ms())
        except Exception:
            now = _real_now_ms()
        try:
            return datetime.fromtimestamp(now / 1000.0, tz=timezone.utc).strftime('%Y-%m-%d')
        except Exception:
            return datetime.now(timezone.utc).strftime('%Y-%m-%d')

    def check(self) -> bool:
        """只有 UTC 日期和存着的业务日不同时才返回 True（写 day_roll 事件、当日计数清零、存新的业务日）。

        账本里还没有业务日（全新的账本）：只存日期，返回 False，不写事件。
        """
        try:
            with self._lock:
                today = self.business_date()
                if self._stored is None:
                    self._stored = self._load()         # 构造时没读到的话，再读一次
                if self._stored is None:
                    self._ledger.set_state('business_date', today)
                    self._stored = today
                    return False
                if self._stored == today:
                    return False
                previous = self._stored
                self._ledger.add_gate_event('day_roll', None, '%s -> %s' % (previous, today), None)
                self._ledger.set_states({'opens_today': 0, 'denials_today': 0, 'business_date': today})
                self._stored = today
                _log.info('换日：%s -> %s，当日计数清零', previous, today)
                return True
        except Exception:
            _log.exception('换日检查出错')
            return False

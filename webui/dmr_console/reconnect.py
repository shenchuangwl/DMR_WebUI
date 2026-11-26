"""浏览器断线重连后的「补发作废」窗口（P-91）：纯逻辑，可注入时钟，不碰 NiceGUI。

为什么需要：浏览器与控制台断线时，Socket.IO 客户端把界面事件（点击、输入）放进发送缓冲；重连时它先补发缓冲、
再触发自己的 connect 回调。NiceGUI 的隐式握手在服务端的 connect 处理里就做完了，所以补发的事件到达时会话已经就绪，
会照常执行——操作员以为没点上的操作，在恢复后被执行。

这里只做记账：页面客户端每次连上、断开都告诉它。重连（之前已经连过一次，通常其间登记过断开）时，从重连那一刻起开一个
``window_s`` 秒的作废窗口，窗口内 ``allow()`` 返回 False 并计数，由调用方丢弃这次事件并提示；首次连接不开窗口。
服务端有时先看到新连接、后才察觉旧连接断了（半开的 TCP），这种「连上之后又连上」同样按重连处理。

提示的显示时长也在这里算：重连时开始，窗口内每丢弃一次事件重新计时，``notice_s`` 秒后不再显示。

时钟：``clock()`` 返回秒（浮点）。时钟回拨（读数早于起点）时按窗口外、提示已过期处理，不会把窗口拉长。
"""
from __future__ import annotations

import time
from collections.abc import Callable

RECONNECT_WINDOW_S = 1.5
NOTICE_S = 10.0


class ReconnectGuard:
    def __init__(self, window_s: float = RECONNECT_WINDOW_S, *, notice_s: float = NOTICE_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.window_s = window_s
        self.notice_s = notice_s
        self._clock = clock
        self.connects = 0
        self.disconnects = 0
        self.reconnects = 0
        self.dropped = 0
        self._window_from: float | None = None
        self._notice_from: float | None = None

    def disconnected(self) -> None:
        """登记一次断开（只记账；窗口在重连时才开）。"""
        self.disconnects += 1

    def connected(self) -> bool:
        """登记一次连接。是重连就从现在起开作废窗口并返回 True；首次连接返回 False。"""
        first = self.connects == 0
        self.connects += 1
        if first:
            return False
        now = self._clock()
        self.reconnects += 1
        self._window_from = now
        self._notice_from = now
        return True

    def in_window(self) -> bool:
        if self._window_from is None:
            return False
        return 0 <= self._clock() - self._window_from < self.window_s

    def allow(self) -> bool:
        """这次界面事件能不能交给页面处理：作废窗口内返回 False（计数，并让提示重新计时）。"""
        if not self.in_window():
            return True
        self.dropped += 1
        self._notice_from = self._clock()
        return False

    def notice_visible(self) -> bool:
        if self._notice_from is None:
            return False
        return 0 <= self._clock() - self._notice_from < self.notice_s

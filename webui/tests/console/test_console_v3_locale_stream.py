"""v3：事件流触发的刷新按本会话的当前语言产生控制台文字（W1-A 报告 §10-2）。

事件流任务在第一个页面 attach 时创建，继承当时的语言；切换语言后整页重载但事件流不重启。控制器因此按
``locale_provider``（服务层传入：读 ``prefs.locale_for(browser_id)``）给事件流触发的刷新设语言，
失联原因等控制台文字与页面语言一致；没有提供时按默认语言（zh-CN），与 v2 相同。
"""
from __future__ import annotations

import re
from datetime import timedelta, timezone

from console_kit import GOOD_TOKEN, FakeKernelClient, ManualClock
from dmr_console import prefs
from dmr_console.client import _unreachable
from dmr_console.i18n import EN_US, current_locale
from dmr_console.live import LiveController
from dmr_console.service import ConsoleService
from dmr_console.session import ConsoleSession, SessionStore

UTC7 = timezone(timedelta(hours=7))
CJK = re.compile(r"[　-〿一-鿿＀-￯]")
PARTS = ("state", "positions", "positions_external", "oplog", "alerts")
PASSWORD = "pw-admin"  # 与 FakeKernelClient 默认账户一致（见 test_console_service.py）


def _controller(provider=None) -> tuple[LiveController, FakeKernelClient]:
    api = FakeKernelClient()
    clock = ManualClock()
    session = ConsoleSession(browser_id="b-loc", token=GOOD_TOKEN, operator="admin", session_id="s-loc", idle_timeout_min=30,
                             opened_ms=clock.now_ms(), last_seen_ms=clock.now_ms())
    for name in PARTS:  # 失联原因在拉取时（即当前语言下）产生
        api.set(name, lambda *a, **k: _unreachable("timeout"))
    return LiveController(api, session, clock, tz=UTC7, locale_provider=provider), api


async def test_a_stream_frame_refresh_writes_console_text_in_the_session_language():
    current = {"locale": EN_US}
    controller, _ = _controller(lambda: current["locale"])
    await controller.handle_frame({"type": "state"})
    status = controller.link.status
    assert status.lost and status.reason and not CJK.search(status.reason), status.reason
    current["locale"] = "zh-CN"  # 会话切回中文：下一帧就按中文
    await controller.handle_connected()
    assert controller.link.status.reason == "请求内核超时"
    assert current_locale() == "zh-CN"  # 作用域不外泄


async def test_without_a_provider_the_stream_keeps_the_default_language_as_in_v2():
    controller, _ = _controller()
    await controller.handle_frame({"type": "state"})
    assert controller.link.status.reason == "请求内核超时"


async def test_the_service_wires_each_controller_to_its_browser_sessions_language_preference():
    api = FakeKernelClient()
    clock = ManualClock()
    service = ConsoleService(api=api, clock=clock, sessions=SessionStore(clock), tz=UTC7, stream_grace_s=0)
    await service.login("b-wire", "admin", PASSWORD)
    controller = service.controller_for("b-wire")
    assert controller is not None
    try:
        for name in PARTS:
            api.set(name, lambda *a, **k: _unreachable("timeout"))
        await controller.handle_frame({"type": "state"})
        assert controller.link.status.reason == "请求内核超时"  # 没选过语言：默认中文
        prefs.set_locale("b-wire", EN_US)  # 本会话切到英文（不重建控制器）
        await controller.handle_frame({"type": "state"})
        assert controller.link.status.reason and not CJK.search(controller.link.status.reason)
    finally:
        prefs.set_locale("b-wire", "zh-CN")

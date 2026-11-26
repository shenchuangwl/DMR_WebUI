"""P-91 断线重连后的补发作废：纯逻辑（``dmr_console.reconnect``，注入时钟）与页面外壳（NiceGUI 用户模拟里走真实的
``client.handle_event`` 入口，模拟「断开 → 重连 → 补发」）。"""
from __future__ import annotations

import ast
import logging
from pathlib import Path
from uuid import uuid4

from console_kit import FakeKernelClient, make_state
from ui_kit import running_console

from dmr_console.reconnect import NOTICE_S, RECONNECT_WINDOW_S, ReconnectGuard

WEBUI = Path(__file__).resolve().parents[2]
NOTICE = "连接刚恢复：断线期间的操作未执行，请确认当前状态后重新操作"


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def guard(clock: FakeClock) -> ReconnectGuard:
    return ReconnectGuard(clock=clock)


# ------------------------------------------------------------------ 纯逻辑

def test_defaults_are_a_one_and_a_half_second_window_and_a_ten_second_notice():
    g = ReconnectGuard()
    assert (RECONNECT_WINDOW_S, NOTICE_S) == (1.5, 10.0)
    assert (g.window_s, g.notice_s) == (1.5, 10.0)


def test_the_first_connect_opens_no_window():
    clock = FakeClock()
    g = guard(clock)
    assert g.connected() is False
    assert not g.in_window() and g.allow() and g.allow()
    assert (g.connects, g.reconnects, g.dropped) == (1, 0, 0)
    assert not g.notice_visible()


def test_a_disconnect_alone_opens_no_window():
    clock = FakeClock()
    g = guard(clock)
    g.connected()
    g.disconnected()
    assert g.disconnects == 1 and not g.in_window() and g.allow()
    assert not g.notice_visible()


def test_a_reconnect_after_a_disconnect_opens_the_window_and_events_inside_it_are_refused_and_counted():
    clock = FakeClock()
    g = guard(clock)
    g.connected()
    clock.now += 60
    g.disconnected()
    clock.now += 0.7
    assert g.connected() is True
    assert g.reconnects == 1
    assert g.allow() is False  # 补发：重连同一刻到达
    clock.now += 1.49
    assert g.allow() is False
    assert g.dropped == 2
    clock.now += 0.01  # 正好 1.5 秒：窗口外
    assert g.allow() is True
    clock.now += 3
    assert g.allow() is True
    assert g.dropped == 2


def test_every_reconnect_opens_a_fresh_window_and_the_count_adds_up():
    clock = FakeClock()
    g = guard(clock)
    g.connected()
    for _ in range(3):
        clock.now += 30
        assert g.allow()
        g.disconnected()
        clock.now += 1
        assert g.connected() is True
        assert not g.allow() and not g.allow()
        clock.now += 2
        assert g.allow()
    assert (g.connects, g.disconnects, g.reconnects, g.dropped) == (4, 3, 3, 6)


def test_a_second_connect_counts_as_a_reconnect_even_if_the_old_socket_is_reported_gone_later():
    """服务端先看到新连接、后察觉旧连接断开（半开的 TCP）：照样开窗口；迟到的断开不影响窗口。"""
    clock = FakeClock()
    g = guard(clock)
    g.connected()
    clock.now += 5
    assert g.connected() is True
    g.disconnected()
    assert g.allow() is False
    clock.now += 1.5
    assert g.allow() is True


def test_the_window_uses_the_injected_clock_only():
    clock = FakeClock(50.0)
    g = ReconnectGuard(0.25, notice_s=1.0, clock=clock)
    g.connected()
    g.disconnected()
    g.connected()
    assert not g.allow()
    clock.now = 50.24
    assert not g.allow()
    clock.now = 50.25
    assert g.allow()


def test_a_clock_that_steps_back_never_stretches_the_window():
    clock = FakeClock()
    g = guard(clock)
    g.connected()
    g.disconnected()
    g.connected()
    clock.now -= 3600
    assert g.allow() is True
    assert not g.notice_visible()


def test_the_notice_shows_from_the_reconnect_restarts_on_each_dropped_event_and_ends_after_ten_seconds():
    clock = FakeClock()
    g = guard(clock)
    g.connected()
    g.disconnected()
    g.connected()
    assert g.notice_visible()
    clock.now += 1.0
    assert not g.allow()  # 窗口内丢弃一次：提示从这一刻重新计时
    clock.now += 9.5
    assert g.notice_visible()
    clock.now += 0.5
    assert not g.notice_visible()


def test_the_reconnect_module_is_pure_logic_without_nicegui():
    tree = ast.parse((WEBUI / "dmr_console" / "reconnect.py").read_text(encoding="utf-8"))
    imported = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    imported += [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    assert imported and not any(name.split(".")[0] == "nicegui" for name in imported)


# ------------------------------------------------------------------ 页面外壳

def _free_seat_api() -> FakeKernelClient:
    allowed = {k: {"allowed": True, "reason": "", "needs_live_read": False, "note": ""} for k in ("start", "stop")}
    api = FakeKernelClient()
    api.set("state", make_state(seat={"holder_session_id": None, "holder_operator": None, "lease_until_ms": None,
                                      "mine": False}, allowed=allowed))
    return api


def _click_message(client, button) -> dict:
    """浏览器补发的点击事件（与 nicegui.js 发出的 ``event`` 包同形）；带一个不该进日志的参数。"""
    listener = next(lst for lst in button._event_listeners.values() if lst.type == "click")
    return {"id": button.id, "client_id": client.id, "listener_id": listener.id, "args": ['"secret-arg-value"']}


async def _drop_and_reconnect(h) -> None:
    from nicegui.nicegui import _on_handshake

    client = h.user.client
    sid, document_id = next(iter(client._socket_to_document_id.items()))
    client.handle_disconnect(sid)
    assert await _on_handshake(f"test-{uuid4()}", {"client_id": client.id, "tab_id": h.user.tab_id,
                                                   "document_id": document_id})


async def test_events_replayed_right_after_a_reconnect_are_discarded_with_a_notice_and_later_clicks_work(caplog):
    api = _free_seat_api()
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("btn-seat-acquire"), "申请席位按钮")
        assert h.text("reconnect-notice") == ""  # 首次连接：没有提示
        client = h.user.client
        button = h.element("btn-seat-acquire")

        with caplog.at_level(logging.WARNING, logger="dmr_console.pages.shell"):
            await _drop_and_reconnect(h)
            assert h.text("reconnect-notice") == NOTICE
            client.handle_event(_click_message(client, button))  # 补发的点击：在作废窗口内
            client.handle_event(_click_message(client, button))
        await h.wait_until(lambda: "discarded UI event" in caplog.text, "丢弃记进日志")
        assert api.posts_to("/seat/acquire") == []
        dropped = [r.getMessage() for r in caplog.records if "discarded UI event" in r.getMessage()]
        assert dropped == [f"discarded UI event after reconnect: type=click element={button.id}"] * 2
        assert "secret-arg-value" not in caplog.text  # 参数不进日志

        h.clock.advance(RECONNECT_WINDOW_S)  # 窗口外：同一个按钮照常执行
        client.handle_event(_click_message(client, button))
        await h.wait_until(lambda: len(api.posts_to("/seat/acquire")) == 1, "窗口外的点击发出申请")
        assert h.text("reconnect-notice") == NOTICE  # 提示还在（10 秒内）

        h.clock.advance(NOTICE_S)
        await h.wait_text("reconnect-notice", "")


async def test_without_a_reconnect_events_pass_straight_through():
    api = _free_seat_api()
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("btn-seat-acquire"), "申请席位按钮")
        client = h.user.client
        client.handle_event(_click_message(client, h.element("btn-seat-acquire")))
        await h.wait_until(lambda: len(api.posts_to("/seat/acquire")) == 1, "正常点击发出申请")
        assert h.text("reconnect-notice") == ""

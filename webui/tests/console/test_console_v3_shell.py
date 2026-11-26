"""v3 外壳（W1-B）：顶栏（品牌、环境徽标、链路点、账户摘要、席位、告警铃、时区、语言、涨跌色、主题、操作员）、左侧分组导航、
紧凑状态条、页头新鲜度、语言切换（建页、定时刷新、事件回调都按当前语言出字）、涨跌色切换、告警已读、地标与跳转链接、两个骨架页。

只新增用例。既有安全与语义断言（失联全部按钮禁用、P-91 作废窗口、席位规则、操作流程）仍由原测试文件断言，这里另外确认新加的
按钮同样遵守「失联即禁用」。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta, timezone

import pytest

from console_kit import START_MS, FakeKernelClient, lost, make_alert, make_state
from dmr_console.client import KernelError
from test_console_pages_ops import api_with, ops_state
from ui_kit import running_console


def _children(element) -> list:
    return list(element.default_slot.children)


def _query(h, selector: str):
    from nicegui.elements.query import QueryElement

    found = [e for e in h.user.client.elements.values() if isinstance(e, QueryElement) and e.props["selector"] == selector]
    assert len(found) == 1, f"期望恰好一个 ui.query({selector!r})"
    return found[0]


def _html_lang(h) -> str:
    return _query(h, "html").props["props"]["lang"]


def _body_classes(h) -> list[str]:
    return list(_query(h, "body").props["classes"])


# ------------------------------------------------------------------ 纯函数

def test_freshness_is_the_age_of_the_oldest_part_and_turns_stale_after_three_polls():
    from dmr_console.pages import shell

    fetched = {"state": START_MS - 2_000, "alerts": START_MS - 9_000}
    assert shell.freshness(fetched, ("state", "alerts"), now_ms=START_MS, poll_s=5.0) == (9_000, False)
    assert shell.freshness(fetched, ("state",), now_ms=START_MS, poll_s=2.0) == (2_000, False)
    assert shell.freshness(fetched, ("state", "alerts"), now_ms=START_MS, poll_s=2.0) == (9_000, True)  # > 3 × 2 s
    assert shell.freshness(fetched, ("state", "positions"), now_ms=START_MS, poll_s=5.0) == (None, False)  # 有部分没拉到
    assert shell.freshness({"state": START_MS + 50}, ("state",), now_ms=START_MS, poll_s=5.0) == (0, False)  # 时钟回拨按 0
    assert shell.FRESH_STALE_POLLS == 3
    assert shell.freshness_text(None) == "尚未取得数据" and shell.freshness_text(400) == "刚刚更新"
    assert shell.freshness_text(7_000) == "更新于 7 秒前" and shell.freshness_text(125_000) == "更新于 2 分钟前"


def test_new_alerts_count_everything_after_the_seen_marker():
    from dmr_console.pages import shell

    alerts = [make_alert(id=7, level="critical"), make_alert(id=5), make_alert(id=3, level="info"), {"id": "x"}, "junk"]
    assert shell.newest_alert_id(alerts) == 7 and shell.newest_alert_id([]) is None and shell.newest_alert_id(None) is None
    assert [a.get("id") for a in shell.new_alerts(alerts, None)] == [7, 5, 3, "x"]  # 没看过：全部算新（坏条目不抛异常）
    assert [a["id"] for a in shell.new_alerts(alerts, "4")] == [7, 5]
    assert shell.new_alerts(alerts, "7") == [] and len(shell.new_alerts(alerts, "not-a-number")) == 4
    assert shell.bell_tone(shell.new_alerts(alerts, "4")) == "danger"
    assert shell.bell_tone([make_alert(level="warning")]) == "warn" and shell.bell_tone([make_alert(level="info")]) == "info"


def test_utc_offset_label_and_page_titles():
    from dmr_console.i18n import locale_scope
    from dmr_console.pages import shell

    assert shell.utc_offset_label(timezone(timedelta(hours=7)), START_MS) == "UTC+07:00"
    assert shell.utc_offset_label(timezone(timedelta(hours=-3, minutes=-30)), START_MS) == "UTC-03:30"
    assert shell.utc_offset_label(timezone.utc, START_MS) == "UTC+00:00"
    assert shell.page_title("overview") == "总览 · DMR 控制台"  # 中文下与 v2 的 title= 相同
    assert shell.page_title("dev") == "替身开发 · DMR 控制台" and shell.page_title("nope") == "DMR 控制台"
    with locale_scope("en-US"):
        assert shell.page_title("oplog") == "Audit log · DMR Console" and shell.page_title("risk") == "Risk · DMR Console"


def test_every_nav_entry_has_an_outlined_material_icon():
    from dmr_console.pages import shell

    keys = [key for key, _, _ in shell.NAV] + [shell.DEV_NAV[0]]
    assert set(shell.NAV_ICONS) == set(keys)
    for name in shell.NAV_ICONS.values():
        assert name.startswith("o_") and name[2:].replace("_", "").isalpha() and name == name.lower(), name


async def test_the_icon_rail_names_each_link_with_a_native_title_instead_of_a_hover_layer():
    """W3-fix（G5 N3，WCAG 1.4.13）：图标栏的悬停提示改用原生 title（浏览器控制，用户代理例外），不再是按 Esc 关不掉、
    指针移上去就消失的 QTooltip；可访问名称仍是链接文字（title 与它同字）。"""
    from nicegui import ui

    from dmr_console.pages import shell

    async with running_console() as h:
        await h.login()
        for key, text, _ in shell.NAV:
            link = h.element(f"nav-{key}")
            assert link.text == text and link.props["title"] == text
            assert not [e for e in link.descendants() if isinstance(e, ui.tooltip)]
        nav = h.element("nav-menu")
        assert not [e for e in nav.descendants() if isinstance(e, ui.tooltip)]


# ------------------------------------------------------------------ 顶栏与地标

async def test_the_top_bar_carries_brand_environment_link_account_seat_bell_tz_and_settings():
    async with running_console() as h:
        await h.login()
        header_bar = h.element("topbar-tools").parent_slot.parent
        assert "dmr-topbar" in header_bar.classes
        env = h.element("env-badge")
        assert env in _children(header_bar) and h.element("banner-standin") in _children(env)  # 环境徽标 = v2 的替身横幅元素
        assert h.text("banner-text-standin") == "替身环境 · 非真实交易"
        await h.wait_until(lambda: h.text("topbar-equity") == "1,000.00" and h.text("topbar-available") == "900.00", "账户摘要")
        await h.wait_until(lambda: "dmr-dot--ok" in h.element("link-status").classes, "链路点变绿")
        assert h.text("link-status-label") == "内核连接正常"
        assert h.element("topbar-seat").props["title"] == "席位：无人持有"
        assert "UTC+07:00" in [c.text for c in _children(h.element("topbar-tz")) if hasattr(c, "text")]
        bell = h.element("alerts-bell")
        assert bell.props["href"] == "/oplog?section=alerts" and bell.props["aria-label"] == "告警：没有新告警"
        tools = _children(h.element("topbar-tools"))
        assert tools.index(h.element("locale")) < tools.index(h.element("updown")) < tools.index(h.element("theme-switch"))
        assert tools[-2:] == [h.element("operator-name"), h.element("btn-logout")]


async def test_landmarks_skip_link_and_live_regions():
    from nicegui.elements.skip_link import SkipLink

    async with running_console() as h:
        await h.login()
        nav = h.element("nav-menu")
        main = h.element("statusbar").parent_slot.parent
        assert nav.tag == "nav" and nav.props["aria-label"] == "主导航"
        assert main.tag == "div" and "dmr-main" in main.classes  # W3-fix（G5 N7）：正文容器不再是第二个 main
        landmarks = [e.tag for e in h.user.client.elements.values() if e.tag in ("main", "q-page")]
        assert landmarks == ["q-page"]  # 唯一的 main 地标：Quasar 的 q-page（渲染为 <main>）
        (skip,) = [e for e in h.user.client.elements.values() if isinstance(e, SkipLink)]
        body = h.element("page-header").parent_slot.parent  # 各页正文（页头在最前）
        assert "dmr-body" in body.classes and body.parent_slot.parent is main
        assert skip.text == "跳到正文" and skip.props["href"] == f"#{body.html_id}"  # W3-fix（G5 N6）：跳过状态条
        assert h.element("part-errors").props["role"] == "status" and h.element("reconnect-notice").props["role"] == "alert"
        assert "dmr-kernel-text" in h.element("part-errors").classes  # 承载内核原文（WCAG 3.1.2 的另一种标注）
        assert _html_lang(h) == "zh-CN"  # <html lang> 跟随语言（3.1.1）
        assert h.user.client.title == "总览 · DMR 控制台"


async def test_the_lost_banner_sits_under_the_top_bar_with_role_alert():
    async with running_console() as h:
        await h.login()
        h.api.fail_all(lost("connect"))
        h.advance(60)
        await h.wait_until(lambda: h.has("banner-lost"), "失联横幅")
        assert h.element("banner-lost") in _children(h.element("banners"))
        assert h.element("banner-text-lost").props["role"] == "alert"
        assert h.element("banner-standin") in _children(h.element("env-badge"))  # 环境徽标仍在顶栏
        await h.wait_until(lambda: "dmr-dot--danger" in h.element("link-status").classes, "链路点变红")
        assert h.text("link-status-label") == "与内核失联"
        for marker in ("locale-zh-CN", "locale-en-US", "updown-global", "updown-cn", "chip-toggle-run"):
            await h.wait_until(lambda m=marker: not h.enabled(m), f"{marker} 失联时禁用")
        from nicegui import ui

        assert isinstance(h.element("alerts-bell"), ui.link) and "disabled" not in h.element("alerts-bell").props  # 链接照常可用


async def test_the_shell_polls_alerts_on_every_page_for_the_bell():
    api = FakeKernelClient()
    api.set("alerts", [make_alert(id=4, level="warning")])
    async with running_console(api) as h:
        await h.login()
        await h.goto("/stats", "nav-stats")
        before = len(api.calls_of("alerts"))
        h.advance(60)
        await h.wait_until(lambda: len(api.calls_of("alerts")) > before, "统计页也拉告警")
        await h.wait_until(lambda: h.has("alerts-bell-count") and h.text("alerts-bell-count") == "1", "铃上 1 条")


# ------------------------------------------------------------------ 告警铃与已读

async def test_the_bell_counts_new_alerts_and_clears_when_the_alerts_section_is_viewed():
    from dmr_console import prefs

    api = FakeKernelClient()
    api.set("alerts", [make_alert(id=2, level="warning"), make_alert(id=1)])
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("alerts-bell-count") and h.text("alerts-bell-count") == "2", "两条新告警")
        count = h.element("alerts-bell-count")
        assert "dmr-bell__count--warn" in count.classes and count.props["aria-hidden"] == "true"
        assert h.element("alerts-bell").props["aria-label"] == "告警：2 条新告警"
        await h.goto("/oplog?section=alerts", "btn-load-more")
        await h.wait_until(lambda: prefs.alerts_seen(h.browser_id()) == "2", "看过告警分区后记为已读")
        await h.wait_until(lambda: not h.has("alerts-bell-count"), "铃上清零")
        _disconnect(h)  # 浏览器离开这一页（用户模拟不会自己断开旧页面）
        api.set("alerts", [make_alert(id=3, level="critical"), make_alert(id=2, level="warning"), make_alert(id=1)])
        await h.goto("/", "chip-gate")
        h.advance(60)
        await h.wait_until(lambda: h.has("alerts-bell-count") and h.text("alerts-bell-count") == "1", "新到一条")
        assert "dmr-bell__count--danger" in h.element("alerts-bell-count").classes
        await h.goto("/oplog", "btn-load-more")  # 不带 section：不算看过
        await asyncio.sleep(0.3)
        assert prefs.alerts_seen(h.browser_id()) == "2"


async def test_pages_can_mark_alerts_seen_through_the_shell():
    from dmr_console import prefs
    from dmr_console.pages import shell as shell_module

    seen: list = []
    api = FakeKernelClient()
    api.set("alerts", [make_alert(id=9)])
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("alerts-bell-count"), "一条新告警")
        shells = [s for s in _live_shells(h)]
        assert shells, "能取到本页外壳"
        shells[0].mark_alerts_seen()
        seen.append(prefs.alerts_seen(h.browser_id()))
        assert seen == ["9"] and shells[0].new_alert_count() == 0 and isinstance(shells[0], shell_module.Shell)


def _disconnect(h) -> None:
    client = h.user.client
    for sid in list(client._socket_to_document_id):
        client.handle_disconnect(sid)


def _real_click(h, marker: str) -> None:
    """像浏览器那样经 ``client.handle_event`` 投递点击：P-91 的作废判定与本页语言都在这一层（用户模拟的 click 绕过它）。"""
    client = h.user.client
    button = h.element(marker)
    listener = next(lst for lst in button._event_listeners.values() if lst.type == "click")
    client.handle_event({"id": button.id, "client_id": client.id, "listener_id": listener.id, "args": []})


def _live_shells(h) -> list:
    """从本页定时器的回调里找回外壳实例（测试用：页面函数没有把外壳交出来）。"""
    from nicegui import ui

    out = []
    for element in h.user.client.elements.values():
        if isinstance(element, ui.timer):
            job = getattr(element, "callback", None)
            for cell in getattr(job, "__closure__", None) or ():
                owner = getattr(cell.cell_contents, "__self__", None)
                if owner is not None and owner.__class__.__name__ == "Shell" and owner not in out:
                    out.append(owner)
    return out


# ------------------------------------------------------------------ 语言切换

async def test_switching_to_english_reloads_the_page_in_english_everywhere():
    from dmr_console import prefs

    async with running_console(api_with(ops_state(seat="other"))) as h:
        await h.login()
        assert h.element("locale-zh-CN").props["aria-pressed"] == "true" and h.element("locale-en-US").text == "English"
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "整页按英文重建")
        assert prefs.locale_for(h.browser_id()) == "en-US"
        assert _html_lang(h) == "en-US" and h.user.client.title == "Overview · DMR Console"
        assert h.text("operator-name") == "Operator: admin" and h.text("btn-logout") == "Sign out"
        assert [h.text(f"theme-{k}") for k in ("light", "dark", "auto")] == ["Light", "Dark", "System"]
        assert h.element("theme-switch").props["aria-label"] == "Theme" and h.text("nav-toggle") == "Navigation menu"
        assert h.text("nav-group-system") == "Audit & System" and h.text("nav-kline") == "Chart"
        assert [c.text for c in _children(h.element("chip-group-run"))[:1]] == ["Run & model"]
        assert h.element("locale-en-US").props["aria-pressed"] == "true"
        # 定时刷新里的文字：告警铃名字、链路点（每个刷新周期重写）
        await h.wait_until(lambda: h.element("alerts-bell").props["aria-label"] == "Alerts: no new alerts", "刷新周期里出英文")
        await h.wait_until(lambda: h.text("link-status-label") == "Connected to the kernel", "链路点英文")
        # 事件回调里的文字：强制接管弹窗在点击回调里搭
        await h.wait_until(lambda: h.has("btn-seat-force") and h.enabled("btn-seat-force"), "强制接管可点")
        _real_click(h, "btn-seat-force")
        await h.wait_until(lambda: h.has("dlg-seat-force"), "弹窗出现")
        texts = [c.text for c in _children(h.element("dlg-seat-force")) if hasattr(c, "text")]
        assert "Force takeover of the operator seat" in texts
        assert h.text("seat-force-confirm") == "Confirm takeover" and h.text("seat-force-cancel") == "Cancel"
        h.click("seat-force-cancel")
        # 切回中文
        h.click("locale-zh-CN")
        await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "总览", "切回中文")
        assert _html_lang(h) == "zh-CN" and prefs.locale_for(h.browser_id()) == "zh-CN"
        assert h.text("operator-name") == "操作员：admin"


async def test_partition_errors_in_the_tick_use_the_page_language():
    async with running_console() as h:
        await h.login()
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "英文")
        h.api.set("state", KernelError(503, "unavailable", "状态暂时读不到"))
        h.advance(60)
        await h.wait_until(lambda: h.text("part-errors") == "Status: 状态暂时读不到", "分区名英文、内核原因原样")


async def test_reconnect_notice_is_in_the_page_language_and_the_p91_window_is_unchanged(caplog):
    from uuid import uuid4

    from nicegui.nicegui import _on_handshake

    from dmr_console.reconnect import RECONNECT_WINDOW_S

    api = FakeKernelClient()
    api.set("state", make_state(seat={"holder_session_id": None, "holder_operator": None, "lease_until_ms": None, "mine": False},
                                allowed={k: {"allowed": True, "reason": "", "needs_live_read": False, "note": ""} for k in ("start", "stop")}))
    async with running_console(api) as h:
        await h.login()
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "英文")
        await h.wait_until(lambda: h.has("btn-seat-acquire"), "申请席位按钮")
        client = h.user.client
        button = h.element("btn-seat-acquire")
        listener = next(lst for lst in button._event_listeners.values() if lst.type == "click")
        message = {"id": button.id, "client_id": client.id, "listener_id": listener.id, "args": []}
        sid, document_id = next(iter(client._socket_to_document_id.items()))
        client.handle_disconnect(sid)
        with caplog.at_level(logging.WARNING, logger="dmr_console.pages.shell"):
            assert await _on_handshake(f"test-{uuid4()}", {"client_id": client.id, "tab_id": h.user.tab_id, "document_id": document_id})
            client.handle_event(message)  # 补发：在作废窗口内
        assert h.text("reconnect-notice").startswith("Connection restored")
        assert api.posts_to("/seat/acquire") == []
        h.clock.advance(RECONNECT_WINDOW_S)
        client.handle_event(message)
        await h.wait_until(lambda: len(api.posts_to("/seat/acquire")) == 1, "窗口外照常执行")


async def test_each_browser_keeps_its_own_language():
    async with running_console() as h:
        await h.login()
        second = h.new_browser()
        await second.login()
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "第一个浏览器英文")
        await second.goto("/positions", "group-strategy")
        assert second.text("nav-overview") == "总览" and _html_lang(second) == "zh-CN"


# ------------------------------------------------------------------ 涨跌色习惯

async def test_the_up_down_switch_swaps_the_body_class_at_once_and_follows_other_tabs():
    from dmr_console import prefs
    from dmr_console.components.theme import UPDOWN_CLASS

    async with running_console() as h:
        await h.login()
        assert UPDOWN_CLASS not in _body_classes(h)
        assert [h.element(f"updown-{k}").props["aria-pressed"] for k in ("global", "cn")] == ["true", "false"]
        assert h.element("updown").props["aria-label"] == "涨跌颜色" and h.text("updown-cn") == "红涨绿跌"
        h.click("updown-cn")
        await h.wait_until(lambda: UPDOWN_CLASS in _body_classes(h), "当前页立即生效")
        assert prefs.updown_for(h.browser_id()) == "cn"
        assert [h.element(f"updown-{k}").props["aria-pressed"] for k in ("global", "cn")] == ["false", "true"]
        await h.goto("/positions", "group-strategy")
        assert UPDOWN_CLASS in _body_classes(h)  # 换页保持（建页时就带上）
        prefs.set_updown(h.browser_id(), "global")  # 同一浏览器的另一个标签页改回
        await h.wait_until(lambda: UPDOWN_CLASS not in _body_classes(h), "下一个刷新周期跟上")
        assert h.element("updown-global").props["aria-pressed"] == "true"


async def test_pages_can_redraw_canvases_when_the_up_down_habit_changes():
    async with running_console() as h:
        await h.login()
        (shell,) = _live_shells(h)
        calls: list[str] = []
        shell.on_updown_change(lambda: calls.append(shell.updown))
        h.click("updown-cn")
        await h.wait_until(lambda: calls == ["cn"], "习惯变了才重画")
        h.click("updown-cn")
        await asyncio.sleep(0.1)
        assert calls == ["cn"]


def test_canvas_up_down_colours_match_the_css_tokens():
    import re

    from dmr_console.components import theme

    light = theme.CSS[theme.CSS.index(":root, body.body--light {"):]
    light = dict(re.findall(r"--dmr-([a-z0-9-]+): (#[0-9a-f]{6})", light[:light.index("}")]))
    dark = theme.CSS[theme.CSS.index("body.body--dark {"):]
    dark = dict(re.findall(r"--dmr-([a-z0-9-]+): (#[0-9a-f]{6})", dark[:dark.index("}")]))
    assert theme.updown_colors("global", None) == (light["up"], light["down"]) == theme.updown_colors("global", False)
    assert theme.updown_colors("cn", False) == (light["down"], light["up"])
    assert theme.updown_colors("global", True) == (dark["up"], dark["down"])
    assert theme.updown_colors("cn", True) == (dark["down"], dark["up"])
    cn_light = theme.CSS[theme.CSS.index("body.body--light.dmr-updown-cn {"):]
    assert f"--dmr-up: {light['down']}; --dmr-down: {light['up']};" in cn_light[:cn_light.index("}")]
    cn_dark = theme.CSS[theme.CSS.index("body.body--dark.dmr-updown-cn {"):]
    assert f"--dmr-up: {dark['down']}; --dmr-down: {dark['up']};" in cn_dark[:cn_dark.index("}")]
    assert theme.chart_palette(None) == [light[f"chart-{i}"] for i in range(1, 7)]
    assert theme.chart_palette(True) == [dark[f"chart-{i}"] for i in range(1, 7)]


# ------------------------------------------------------------------ 紧凑状态条

def test_group_summary_reports_the_worst_tone_the_attention_count_and_hidden_items():
    from dmr_console.components import statusbar as SB
    from dmr_console.state import Chip

    def chip(key, tone):
        return Chip(key=key, label=key, text="x", tone=tone)

    run = [chip("model", "info"), chip("gate", "ok"), chip("suppressions", "ok"), chip("env", "warn")]
    assert SB.group_summary(run, has_data=True) == SB.GroupSummary("warn", 1, 1)  # 主要 2 + 需关注 1，藏 1
    assert SB.group_summary([chip("model", "info"), chip("gate", "ok")], has_data=True).tone == "ok"  # 提示按正常算
    assert SB.group_summary([chip("risk", "danger"), chip("margin_trades", "warn")], has_data=True) == SB.GroupSummary("danger", 2, 0)
    assert SB.group_summary([chip("list", "unknown")], has_data=True) == SB.GroupSummary("unknown", 1, 0)
    assert SB.group_summary([chip("list", "unknown")], has_data=False) == SB.GroupSummary("unknown", 0, 1)  # 还没数据：不算
    assert SB.summary_text(SB.GroupSummary("warn", 2, 0), has_data=True) == "2 项需关注"
    assert SB.summary_text(SB.GroupSummary("ok", 0, 3), has_data=True) == "全部正常"
    assert SB.summary_text(SB.GroupSummary("unknown", 0, 0), has_data=False) == "等待数据"


async def test_the_strip_marks_attention_items_and_summarises_each_group():
    api = FakeKernelClient()
    api.set("state", make_state(counts={"unprotected": 2, "external": 1, "pending": 1}))
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: "dmr-tone-danger" in h.element("chip-box-unprotected").classes, "无保护变红")
        assert "dmr-chip-attn" in h.element("chip-box-unprotected").classes
        assert "dmr-chip-attn" in h.element("chip-box-external").classes  # 警示
        assert "dmr-chip-attn" not in h.element("chip-box-gate").classes
        risk_sum = h.element("chip-sum-risk")
        assert "dmr-chip-sum--danger" in risk_sum.classes and risk_sum.props["role"] == "img"
        assert risk_sum.props["aria-label"] == "风险与余量：2 项需关注"
        assert _children(risk_sum)[1].text == "2"
        data_sum = h.element("chip-sum-data")
        assert data_sum.props["aria-label"] == "数据与连接：1 项需关注"  # 选币名单未接入（有数据后的「未知」）
        assert h.element("chip-sum-account").props["aria-label"] == "账户与席位：全部正常"
        assert "dmr-chip-group-full" not in h.element("chip-group-account").classes  # 持仓模式、交易所限制收起着
        h.api.set("state", make_state(counts={"unprotected": 2}, reconcile={"positions": {"status": "mismatch"}}))
        h.advance(60)
        await h.wait_until(lambda: "dmr-chip-group-full" in h.element("chip-group-data").classes, "数据组没有可藏的项")
        assert h.element("chip-sum-data").props["aria-label"] == "数据与连接：2 项需关注"  # 没有可藏的项：不显示展开按钮


async def test_group_toggles_expand_and_collapse_with_aria_state():
    async with running_console() as h:
        await h.login()
        group, toggle = h.element("chip-group-risk"), h.element("chip-toggle-risk")
        assert toggle in list(_children(group)[0].descendants())  # 按钮在组标题里，组标题文字不变
        assert toggle.props["aria-expanded"] == "false" and toggle.props["icon"] == "expand_more"
        assert toggle.props["aria-label"] == "展开「风险与余量」全部明细"
        h.click("chip-toggle-risk")
        await h.wait_until(lambda: "dmr-chip-group-open" in group.classes, "展开")
        assert toggle.props["aria-expanded"] == "true" and toggle.props["icon"] == "expand_less"
        assert toggle.props["aria-label"] == "收起「风险与余量」明细"
        h.click("chip-toggle-risk")
        await h.wait_until(lambda: "dmr-chip-group-open" not in group.classes, "收起")


async def test_each_strip_item_is_a_keyboard_reachable_disclosure_named_by_its_label():
    from nicegui import ui

    async with running_console() as h:
        await h.login()
        box = h.element("chip-box-heartbeat")
        props = box.props
        assert (props["tabindex"], props["role"], props["aria-haspopup"], props["aria-expanded"]) == ("0", "button", "dialog", "false")
        assert "aria-label" not in props and _children(box)[0].text == "内核心跳"  # 名字取自可见的标签块
        assert props["aria-describedby"] == h.element("chip-heartbeat").html_id
        assert h.element("chip-heartbeat").props["aria-hidden"] == "true"  # 值不进名字，作为说明读出
        (menu,) = [c for c in _children(box) if isinstance(c, ui.menu)]
        assert menu.props["role"] == "dialog" and menu.props["aria-label"] == "内核心跳" and "dmr-chip-pop" in menu.classes
        await h.wait_until(lambda: "0.1.0" in " ".join(c.text for c in _children(menu)), "详情写进弹层")
        menu.open()
        await h.wait_until(lambda: box.props["aria-expanded"] == "true", "打开时 aria-expanded=true")
        menu.close()
        await h.wait_until(lambda: box.props["aria-expanded"] == "false", "关闭后复原")


async def test_a_strip_item_also_opens_its_details_with_the_space_key():
    """W3-fix（G5 N11）：状态卡是 role=button，按空格也打开详情（keydown 时阻止页面随空格滚动）；回车仍由 QMenu 自己处理。"""
    from nicegui import ui

    async with running_console() as h:
        await h.login()
        box = h.element("chip-box-gate")
        (menu,) = [c for c in _children(box) if isinstance(c, ui.menu)]
        (space,) = [l for l in box._event_listeners.values() if l.type == "keydown.space.prevent"]
        assert space.to_dict()["keys"] == ["space"] and space.to_dict()["modifiers"] == ["prevent"]
        h.user.find(marker="chip-box-gate").trigger("keydown.space.prevent")
        await h.wait_until(lambda: menu.value and box.props["aria-expanded"] == "true", "按空格打开详情")
        menu.close()
        await h.wait_until(lambda: box.props["aria-expanded"] == "false", "关闭后复原")


# ------------------------------------------------------------------ 页头与新鲜度、骨架页

# 两个骨架页都已换成正文：/risk（W2-G1）的页头、新鲜度与导航断言在 test_console_v3_risk_page.py，
# /strategy（W2-G4）的在 test_console_v3_strategy*.py；原骨架页用例随之删除（两组的 test-changes 均已登记）。

async def test_freshness_turns_amber_after_three_poll_periods_without_new_data():
    async with running_console() as h:
        await h.login()
        await h.goto("/risk", "page-header")
        await h.wait_until(lambda: h.has("page-header-updated"), "新鲜度出现")
        h.api.set("state", KernelError(503, "unavailable", "状态暂时读不到"))  # 内核活着，但状态拉不到：数据不再更新
        h.advance(60)
        await h.wait_until(lambda: "dmr-fresh-stale" in h.element("page-header-updated").classes, "过期转琥珀色")
        assert h.text("page-header-updated") == "更新于 1 分钟前"
        h.api.heal()
        h.advance(1)
        await h.wait_until(lambda: "dmr-fresh-stale" not in h.element("page-header-updated").classes, "恢复后回到常态")


async def test_freshness_is_amber_while_the_kernel_is_lost():
    async with running_console() as h:
        await h.login()
        await h.goto("/strategy", "page-header")
        await h.wait_until(lambda: h.has("page-header-updated"), "新鲜度出现")
        h.api.fail_all(lost("timeout"))
        h.advance(6)
        await h.wait_until(lambda: h.has("banner-lost"), "失联")
        await h.wait_until(lambda: "dmr-fresh-stale" in h.element("page-header-updated").classes, "失联即转琥珀色")

"""外壳刷新周期的失联保护（W3-fix，独立安全审查 F1）。

v3 在 ``Shell._tick`` 里新增了只管显示的步骤：偏好同步（涨跌色）、状态条与顶栏、告警已读、告警铃、页头新鲜度。其中任何一步抛异常，
都不得跳过失联时的按钮禁用（工具按钮循环）与页面 updaters（总览五个操作按钮、持仓页行内按钮都只靠 updaters 刷新）。

- 告警的 level 是列表、对象等不可哈希的坏数据：告警铃只统计字符串级别，不抛异常；失联后两页按钮照样全部禁用。
- 每个显示步骤单独注入异常：失联后照样全部禁用，异常记日志。

只新增用例；既有「失联全部按钮禁用」的断言仍在原测试文件里，一条未改。
"""
from __future__ import annotations

import logging

import pytest
from nicegui import ui

from console_kit import FakeKernelClient, lost, make_alert, make_position, make_state
from ui_kit import running_console

OPS = ("start", "stop", "partial_close", "close_all", "switch")
ROW_BUTTONS = ("btn-partial-1", "btn-closeone-1", "btn-ignore-2")
BAD_LEVELS = (["critical"], {"code": "critical"}, 3, None)


def seated_api() -> FakeKernelClient:
    """本会话持有席位、内核允许大部分操作：总览四个操作按钮、持仓页托管行与待确认行的按钮在链路正常时可点。"""
    api = FakeKernelClient()
    allowed = {k: {"allowed": True, "reason": "", "needs_live_read": False, "note": ""}
               for k in ("start", "partial_close", "close_one", "close_all", "switch", "ignore", "restore", "cancel_takeover",
                         "hand_stop_to_system")}
    allowed["stop"] = {"allowed": False, "reason": "开仓闸已关闭", "needs_live_read": False, "note": ""}
    allowed["takeover"] = {"allowed": False, "reason": "模型 2 不是生效模型", "needs_live_read": False, "note": ""}
    api.set("state", make_state(seat={"holder_session_id": "sess-1", "holder_operator": "admin", "lease_until_ms": 10**13, "mine": True},
                                allowed=allowed, counts={"managed": 1, "pending": 1}))
    api.set("positions", [make_position()])
    api.set("positions_external", [make_position(id=2, symbol="DOGEUSDT", status="pending", ownership="none",
                                                 pending_reason="out_of_scope", protection_state="none")])
    return api


def _enabled_buttons(h) -> list[tuple[str, list[str]]]:
    return [(b.text, sorted(b._markers)) for b in h.user.find(ui.button).elements if b.enabled]


async def _lose_the_kernel(h, *, banner: bool = True) -> None:
    """让内核失联并等到外壳判定失联。``banner=False``：状态条那一步被弄坏时失联横幅出不来，改看控制器的链路状态。"""
    h.api.fail_all(lost("timeout"))
    h.advance(60)
    if banner:
        await h.wait_until(lambda: h.has("banner-lost"), "失联横幅")
    else:
        controller = h.console.service.controller_for(h.browser_id())
        await h.wait_until(lambda: controller.link.status.lost, "链路判定失联")


# ------------------------------------------------------------------ 纯函数

def test_the_bell_tone_ignores_levels_that_are_not_strings():
    from dmr_console.pages import shell

    for level in BAD_LEVELS:
        assert shell.bell_tone([{"level": level}]) == "info", level
    assert shell.bell_tone([{"level": ["critical"]}, {"level": "warning"}]) == "warn"
    assert shell.bell_tone([{"level": {"x": 1}}, make_alert(level="critical")]) == "danger"
    assert shell.bell_tone([]) == "info"


# ------------------------------------------------------------------ 坏告警数据：失联后两页按钮仍全部禁用

@pytest.mark.parametrize("level", BAD_LEVELS[:2], ids=["list", "object"])
async def test_bad_alert_levels_do_not_keep_the_overview_operations_enabled_when_lost(level):
    async with running_console(seated_api()) as h:
        await h.login()
        await h.wait_until(lambda: h.enabled("btn-start"), "链路正常时启动可点")
        assert {op: h.enabled(f"btn-{op}") for op in OPS} == {"start": True, "stop": False, "partial_close": True, "close_all": True,
                                                            "switch": True}
        h.api.set("alerts", [make_alert(id=9, level=level), make_alert(id=8, level="warning")])
        h.advance(60)
        await h.wait_until(lambda: h.has("alerts-bell-count") and h.text("alerts-bell-count") == "2", "坏告警也计数，铃照常更新")
        assert "dmr-bell__count--warn" in h.element("alerts-bell-count").classes  # 只按字符串级别定语气
        await _lose_the_kernel(h)
        await h.wait_until(lambda: not any(h.enabled(f"btn-{op}") for op in OPS), "总览五个操作按钮全部禁用")
        await h.wait_until(lambda: not _enabled_buttons(h), "页面上所有按钮都禁用")


@pytest.mark.parametrize("level", BAD_LEVELS[:2], ids=["list", "object"])
async def test_bad_alert_levels_do_not_keep_the_position_row_buttons_enabled_when_lost(level):
    async with running_console(seated_api()) as h:
        await h.login()
        await h.goto("/positions", "group-strategy")
        await h.wait_until(lambda: all(h.has(m) and h.enabled(m) for m in ROW_BUTTONS), "链路正常时行内按钮可点")
        h.api.set("alerts", [make_alert(id=9, level=level)])
        h.advance(60)
        await h.wait_until(lambda: h.has("alerts-bell-count") and h.text("alerts-bell-count") == "1", "铃照常更新")
        await _lose_the_kernel(h)
        await h.wait_until(lambda: not any(h.enabled(m) for m in ROW_BUTTONS), "行内按钮全部禁用")
        await h.wait_until(lambda: not _enabled_buttons(h), "页面上所有按钮都禁用")


# ------------------------------------------------------------------ 任何一个显示步骤出错：失联禁用与 updaters 照常

DISPLAY_STEPS = ("_follow_preferences", "_update_statusbar", "_update_topbar", "_update_bell", "_update_freshness")


@pytest.mark.parametrize("step", DISPLAY_STEPS)
async def test_a_failing_display_step_never_skips_the_lost_disable_or_the_page_updaters(step, monkeypatch, caplog):
    from dmr_console.pages.shell import Shell

    def broken(self, *args, **kwargs):
        raise RuntimeError(f"boom in {step}")

    async with running_console(seated_api()) as h:
        await h.login()
        await h.wait_until(lambda: h.enabled("btn-start"), "链路正常时启动可点")
        monkeypatch.setattr(Shell, step, broken)
        caplog.set_level(logging.ERROR, logger="dmr_console.pages.shell")
        await _lose_the_kernel(h, banner=step != "_update_statusbar")
        await h.wait_until(lambda: not any(h.enabled(f"btn-{op}") for op in OPS), "总览五个操作按钮全部禁用（updaters 照常）")
        await h.wait_until(lambda: not _enabled_buttons(h), "页面上所有按钮都禁用（工具按钮循环照常）")
        assert any(f"boom in {step}" in str(r.exc_info[1]) for r in caplog.records if r.exc_info), "异常记了日志"


async def test_marking_alerts_seen_failing_never_skips_the_lost_disable(monkeypatch, caplog):
    from dmr_console.pages.shell import Shell

    def broken(self):
        raise RuntimeError("boom in mark_alerts_seen")

    api = seated_api()
    api.set("alerts", [make_alert(id=9, level="critical")])
    async with running_console(api) as h:
        await h.login()
        await h.goto("/oplog?section=alerts", "btn-load-more")
        await h.wait_until(lambda: not h.has("alerts-bell-count"), "正在看告警分区：外壳自动记为已读")
        await h.wait_until(lambda: bool(_enabled_buttons(h)), "链路正常时有可点的按钮")
        monkeypatch.setattr(Shell, "mark_alerts_seen", broken)
        caplog.set_level(logging.ERROR, logger="dmr_console.pages.shell")
        await _lose_the_kernel(h)
        await h.wait_until(lambda: not _enabled_buttons(h), "页面上所有按钮都禁用")
        assert any("boom in mark_alerts_seen" in str(r.exc_info[1]) for r in caplog.records if r.exc_info)

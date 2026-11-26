"""v3 组件库（``dmr_console.components.kit``）：每个组件在真实页面里建出来（NiceGUI 用户模拟，不连网），断言类名、角色与
可访问名称、标记、句柄的就地更新，以及纯计算部分（度量条比例与语气用 Decimal）。

注意：NiceGUI 的重置会在每个用户模拟结束时把「定义页面函数的模块」从 sys.modules 里弹掉，所以 kit 一律在函数里导入。
"""
from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from typing import Any

import pytest

KIT_PATH = "/kit-under-test"


@contextlib.asynccontextmanager
async def kit_page(build: Callable[[dict], None]) -> AsyncIterator[tuple[Any, dict]]:
    """在用户模拟里开一个只放组件的页面；``build(handles)`` 往 handles 里放句柄，测试拿来断言。"""
    from nicegui import ui
    from nicegui.testing.user_simulation import user_simulation

    handles: dict = {}
    async with user_simulation() as user:
        @ui.page(KIT_PATH)
        def page() -> None:
            build(handles)

        await user.open(KIT_PATH)
        yield user, handles


def _one(user, marker: str):
    found = list(user.find(marker=marker).elements)
    assert len(found) == 1, f"期望恰好一个 {marker!r}，找到 {len(found)} 个"
    return found[0]


def _children(element) -> list:
    return list(element.default_slot.children)


# ------------------------------------------------------------------ 纯计算

def test_meter_ratio_and_tone_use_decimal_and_clamp():
    from dmr_console.components import kit

    assert kit.meter_ratio("20", "30") == Decimal("20") / Decimal("30")
    assert kit.meter_ratio(35, 30) == Decimal(1) and kit.meter_ratio(-5, 30) == Decimal(0)  # 夹在 0 到 1
    for used, limit in ((None, 30), ("x", 30), (5, 0), (5, None), (5, "-1"), (True, 30), ("NaN", 30)):
        assert kit.meter_ratio(used, limit) is None, (used, limit)
    assert kit.meter_tone(None) == "unknown"
    assert kit.meter_tone(Decimal("0.69")) == "ok" and kit.meter_tone(Decimal("0.7")) == "warn"
    assert kit.meter_tone(Decimal("0.9")) == "danger" and kit.meter_tone(Decimal("1")) == "danger"
    assert kit.meter_tone(Decimal("0.5"), warn_at=Decimal("0.4")) == "warn"


def test_unknown_tones_fall_back_instead_of_raising():
    from dmr_console.components import kit

    assert kit.tone_of("warn") == "warn" and kit.tone_of("weird") == "neutral" and kit.tone_of(None) == "neutral"
    assert kit.tone_of("up", kit.VALUE_TONES) == "up" and kit.tone_of("ok", kit.VALUE_TONES) == "neutral"


# ------------------------------------------------------------------ 页头

async def test_page_header_has_an_h1_a_subtitle_freshness_and_an_actions_slot():
    def build(h: dict) -> None:
        from nicegui import ui

        from dmr_console.components import kit

        h["head"] = kit.page_header("持仓", "按归属分组", icon="o_shield", marker="ph")
        with h["head"].actions:
            h["btn"] = ui.button("刷新").mark("ph-refresh")

    async with kit_page(build) as (user, h):
        head = h["head"]
        assert head.title.tag == "h1" and head.title.text == "持仓" and _one(user, "ph-title") is head.title
        assert "dmr-page-head" in head.root.classes and _one(user, "ph") is head.root
        assert head.subtitle.text == "按归属分组" and head.subtitle.visible
        assert not head.updated.visible  # 外壳写入之前不占位
        assert h["btn"] in list(head.actions.descendants())
        head.set_updated("更新于 3 秒前")
        assert head.updated.visible and head.updated.text == "更新于 3 秒前" and "dmr-fresh-stale" not in head.updated.classes
        head.set_updated("更新于 20 秒前", stale=True)
        assert "dmr-fresh-stale" in head.updated.classes and head.stale
        head.set_updated("更新于 1 秒前", stale=False)
        assert "dmr-fresh-stale" not in head.updated.classes
        head.set_subtitle(None)
        assert not head.subtitle.visible


# ------------------------------------------------------------------ 指标块与网格

async def test_kpi_tile_updates_value_sub_and_tones_in_place():
    def build(h: dict) -> None:
        from dmr_console.components import kit

        with kit.kpi_grid(marker="grid") as grid:
            h["grid"] = grid
            h["kpi"] = kit.kpi_tile("净盈亏", "+12.50", sub="今日", value_tone="up", tone="ok", hint="口径：已平仓", marker="pnl")

    async with kit_page(build) as (user, h):
        kpi = h["kpi"]
        assert "dmr-kpi-grid" in h["grid"].classes and kpi.root in _children(h["grid"])
        assert {"dmr-kpi", "dmr-kpi--ok"} <= set(kpi.root.classes)
        assert "aria-label" not in kpi.root.props and kpi.label.text == "净盈亏"  # 名字是可见标签（不设 aria-label）
        assert _one(user, "pnl-value").text == "+12.50" and {"dmr-kpi__value", "dmr-num", "dmr-val--up"} <= set(kpi.value.classes)
        assert kpi.sub.text == "今日" and kpi.hint.text == "口径：已平仓"
        kpi.set_value("-3.00", sub="今日（含手续费）", value_tone="down", tone="danger")
        assert kpi.value.text == "-3.00" and kpi.sub.text == "今日（含手续费）"
        assert "dmr-val--down" in kpi.value.classes and "dmr-val--up" not in kpi.value.classes
        assert "dmr-kpi--danger" in kpi.root.classes and "dmr-kpi--ok" not in kpi.root.classes and kpi.tone == "danger"
        kpi.set_tone("nonsense")  # 不认识的语气按 neutral
        assert "dmr-kpi--neutral" in kpi.root.classes and "dmr-kpi--danger" not in kpi.root.classes
        kpi.set_hint(None)
        assert not kpi.hint.visible


# ------------------------------------------------------------------ 面板

async def test_panel_puts_the_block_content_in_its_body_and_names_the_region():
    def build(h: dict) -> None:
        from nicegui import ui

        from dmr_console.components import kit

        with kit.panel("最近告警", subtitle="最新 8 条", marker="pn", tone="warn") as panel:
            h["panel"] = panel
            h["inner"] = ui.label("表格放这里")
            with panel.actions:
                h["action"] = ui.button("查看全部")
        with kit.panel(None) as bare:
            h["bare"] = bare

    async with kit_page(build) as (user, h):
        panel = h["panel"]
        assert panel.root.tag == "section" and {"dmr-panel", "dmr-panel--warn"} <= set(panel.root.classes)
        assert panel.title.tag == "h2" and panel.title.text == "最近告警"
        assert panel.root.props["aria-labelledby"] == panel.title.html_id
        assert h["inner"] in _children(panel.body) and _one(user, "pn-body") is panel.body
        assert h["action"] in list(panel.actions.descendants())
        assert not h["bare"].head.visible and "aria-labelledby" not in h["bare"].root.props
        panel.set_tone("danger")
        assert "dmr-panel--danger" in panel.root.classes and "dmr-panel--warn" not in panel.root.classes


# ------------------------------------------------------------------ 徽标、胶囊、状态点

async def test_badge_pill_and_status_dot_switch_tone_classes():
    def build(h: dict) -> None:
        from dmr_console.components import kit

        h["badge"] = kit.badge("托管", tone="ok", marker="b")
        h["pill"] = kit.pill("席位：无人持有", tone="info", icon="o_event_seat", marker="p")
        h["dot"] = kit.status_dot("ok", label="内核连接正常", marker="d")
        h["bare"] = kit.status_dot("unknown", label="未知", label_hidden=True)

    async with kit_page(build) as (user, h):
        badge, pill, dot = h["badge"], h["pill"], h["dot"]
        assert badge.root.tag == "span" and {"dmr-badge", "dmr-badge--ok"} <= set(badge.root.classes)
        assert _one(user, "b-text").text == "托管" and not badge.icon.visible
        badge.set_tone("danger", icon="report")
        assert "dmr-badge--danger" in badge.root.classes and "dmr-badge--ok" not in badge.root.classes and badge.icon.visible
        assert {"dmr-pill", "dmr-pill--info"} <= set(pill.root.classes) and pill.icon.visible
        pill.set_text("席位：本会话持有")
        assert pill.label.text == "席位：本会话持有"
        assert {"dmr-dot", "dmr-dot--ok"} <= set(dot.root.classes) and dot.dot.props["aria-hidden"] == "true"
        dot.set("danger", "与内核失联")
        assert "dmr-dot--danger" in dot.root.classes and dot.label.text == "与内核失联" and dot.tone == "danger"
        assert "dmr-sr-only" in h["bare"].label.classes  # 只在视觉上隐藏，名字还在


# ------------------------------------------------------------------ 度量条

async def test_meter_is_a_named_meter_with_value_text_and_a_proportional_fill():
    def build(h: dict) -> None:
        from dmr_console.components import kit

        h["meter"] = kit.meter("合约数余量", used=20, limit=30, text="20 / 30", marker="m")

    async with kit_page(build) as (user, h):
        m = h["meter"]
        props = m.root.props
        assert props["role"] == "meter" and props["aria-label"] == "合约数余量"
        assert (props["aria-valuemin"], props["aria-valuemax"], props["aria-valuenow"]) == ("0", "100", "67")
        assert props["aria-valuetext"] == "20 / 30" and _one(user, "m-value").text == "20 / 30"
        assert m.fill.style["width"] == "67%" and "dmr-meter--ok" in m.root.classes and m.track.props["aria-hidden"] == "true"
        m.set(28, 30, text="28 / 30")
        assert "dmr-meter--danger" in m.root.classes and "dmr-meter--ok" not in m.root.classes and m.fill.style["width"] == "93%"
        m.set(None, 30)
        assert m.tone == "unknown" and "aria-valuenow" not in m.root.props and m.value.text == "—" and m.fill.style["width"] == "0%"


# ------------------------------------------------------------------ 空态、骨架、定义列表

async def test_empty_state_skeleton_and_definition_list():
    def build(h: dict) -> None:
        from dmr_console.components import kit

        h["empty"] = kit.empty_state("没有托管持仓", description="开仓后会出现在这里", icon="o_inbox", marker="e")
        h["skeleton"] = kit.skeleton(lines=3, marker="s")
        h["dl"] = kit.definition_list([("lev", "杠杆", "5x"), ("mode", "保证金模式", "全仓")], columns=2, marker="dl")

    async with kit_page(build) as (user, h):
        empty = h["empty"]
        assert empty.root.props["role"] == "status" and _one(user, "e-title").text == "没有托管持仓"
        assert empty.description.text == "开仓后会出现在这里"
        empty.set("没有数据")
        assert empty.title.text == "没有数据" and not empty.description.visible
        sk = h["skeleton"]
        assert sk.props["role"] == "status" and sk.props["aria-busy"] == "true" and sk.props["aria-label"] == "加载中…"
        lines = _children(sk)
        assert len(lines) == 3 and "dmr-skeleton__line--short" in lines[-1].classes
        dl = h["dl"]
        assert dl.root.tag == "dl" and "dmr-dl--c2" in dl.root.classes
        items = _children(dl.root)
        assert [[c.tag for c in _children(i)] for i in items] == [["dt", "dd"], ["dt", "dd"]]
        assert _one(user, "dl-lev").text == "5x" and dl.value("mode") == "全仓"
        dl.set_value("lev", "10x")
        assert dl.value("lev") == "10x" and dl.value("nope") is None
        dl.set_items([("x", "名义金额", "1,000.00")])
        assert dl.value("x") == "1,000.00" and dl.value("lev") is None


# ------------------------------------------------------------------ 分段选择与分区标签

async def test_segmented_marks_the_current_option_and_calls_back_once_per_change():
    calls: list[str] = []
    made: list[str] = []

    def build(h: dict) -> None:
        from nicegui import ui

        from dmr_console.components import kit

        def factory(text, handler, marker):
            made.append(marker)
            return ui.button(text, on_click=handler).mark(marker)

        h["seg"] = kit.segmented([("7d", "7 天"), ("30d", "30 天")], value="7d", label="时间范围", on_change=calls.append,
                                 marker="range", button_factory=factory)

    async with kit_page(build) as (user, h):
        seg = h["seg"]
        assert made == ["range-7d", "range-30d"]  # 按钮由工厂建（外壳页面传 utility_button，失联时一起禁用）
        assert seg.root.props["role"] == "group" and seg.root.props["aria-label"] == "时间范围"
        assert [b.props["aria-pressed"] for b in seg.buttons.values()] == ["true", "false"]
        assert "dmr-seg-current" in seg.buttons["7d"].classes and "dmr-seg-btn" in seg.buttons["30d"].classes
        user.find(marker="range-30d").click()
        assert calls == ["30d"] and seg.value == "30d"
        assert [b.props["aria-pressed"] for b in seg.buttons.values()] == ["false", "true"]
        user.find(marker="range-30d").click()  # 再点当前项：不触发
        assert calls == ["30d"]


async def test_section_tabs_report_changes_and_carry_markers():
    seen: list[str] = []

    def build(h: dict) -> None:
        from dmr_console.components import kit

        h["tabs"] = kit.section_tabs([("log", "操作日志"), ("alerts", "告警")], value="log", label="日志分区", on_change=seen.append,
                                     marker="sec")

    async with kit_page(build) as (user, h):
        tabs = h["tabs"]
        assert tabs.value == "log" and tabs.root.props["aria-label"] == "日志分区" and "dmr-tabs" in tabs.root.classes
        assert _one(user, "sec-alerts") is tabs.tabs["alerts"]
        tabs.set_value("alerts")
        assert tabs.value == "alerts" and seen == ["alerts"]


@pytest.mark.parametrize("tone", ["neutral", "brand", "ok", "info", "warn", "danger", "unknown"])
def test_every_kit_tone_has_a_style_rule(tone):
    from dmr_console.components.theme import CSS

    for prefix in ("dmr-badge--", "dmr-pill--") if tone != "neutral" else ():
        assert f".{prefix}{tone}" in CSS, (prefix, tone)
    if tone in ("ok", "info", "warn", "danger", "unknown", "brand"):
        assert f".dmr-dot--{tone}" in CSS

"""明暗主题手动切换（P-10）：页眉右侧「浅色 / 深色 / 跟随系统」三选一，默认跟随系统（与 ``run_kwargs`` 的 ``dark=None`` 相同）。

偏好只在控制台进程内存里、按浏览器会话编号记（P-92 选 A；不用 app.storage），切换后当前页立即生效、换页保持，
同一浏览器的其他标签页在下一个刷新周期跟上，不同浏览器互不影响；K 线图按主题重建（深色传主题字典、底板随表面色）。

只新增用例，不改既有断言：``run_kwargs`` 仍由 ``test_console_main.py`` 断言（``dark`` 仍是 None），失联时全部按钮禁用仍由
``test_console_pages_overview.py`` 断言（三个主题按钮同样被禁用）。
"""
from __future__ import annotations

import asyncio
import re

from console_kit import FakeKernelClient, lost, make_candles
from ui_kit import running_console

CHOICES = [("light", "浅色", False, "light_mode"), ("dark", "深色", True, "dark_mode"), ("auto", "跟随系统", None, "brightness_auto")]


def _dark_value(h):
    from nicegui import ui

    (dark,) = h.user.find(ui.dark_mode).elements  # 每页恰好一个
    return dark.value


def _pressed(h) -> dict[str, str]:
    return {key: h.element(f"theme-{key}").props["aria-pressed"] for key, _, _, _ in CHOICES}


def _current(h) -> list[str]:
    return [key for key, _, _, _ in CHOICES if "dmr-theme-current" in h.element(f"theme-{key}").classes]


def _luminance(hex_colour: str) -> float:
    channels = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


# ------------------------------------------------------------------ 偏好（纯数据）

def test_the_three_choices_and_the_in_memory_preference_per_browser():
    from dmr_console.pages import shell

    assert list(shell.THEME_CHOICES) == CHOICES and shell.THEME_GROUP_NAME == "界面主题"
    assert shell.theme_preference(None) is None and shell.theme_preference("p10-nobody") is None  # 没选过 = 跟随系统
    try:
        shell.set_theme_preference("p10-a", True)
        shell.set_theme_preference("p10-b", False)
        assert shell.theme_preference("p10-a") is True and shell.theme_preference("p10-b") is False  # 各记各的
        shell.set_theme_preference("p10-a", None)  # 选回跟随系统：这一项删掉，内存里只留显式选择
        assert shell.theme_preference("p10-a") is None and "p10-a" not in shell._THEME_PREFS
        shell.set_theme_preference(None, True)  # 没有浏览器编号：什么也不记
        assert None not in shell._THEME_PREFS and "" not in shell._THEME_PREFS
    finally:
        for key in ("p10-a", "p10-b"):
            shell._THEME_PREFS.pop(key, None)


def _stop_colours(options: dict) -> set:
    return {(s["lineStyle"]["color"], s["itemStyle"]["color"]) for s in options["series"] if s["name"].startswith("止损")}


def test_only_an_explicit_dark_theme_lightens_the_stop_lines():
    from dmr_console import tradeviews as T
    from dmr_console.pages import kline

    plain = kline.styled_option(T.kline_option(make_candles(), tz=None))
    dark = kline.styled_option(T.kline_option(make_candles(), tz=None), dark=True)
    assert _stop_colours(plain) == {("#c62828", "#c62828")}  # 浅色与跟随系统：原样
    assert _stop_colours(dark) == {("#ef9a9a", "#ef9a9a")}
    assert _contrast("#ef9a9a", "#1a1f24") >= 3 > _contrast("#c62828", "#1a1f24")
    for a, b in zip(plain["series"], dark["series"]):  # 只换止损线颜色：名字、数据、线型、线宽、其他系列都相同
        assert a["name"] == b["name"] and a["data"] == b["data"]
        if a["name"].startswith("止损"):
            assert b["lineStyle"]["type"] == "dashed" and b["lineStyle"]["width"] == a["lineStyle"]["width"] == 2.5
        else:
            assert a == b


def test_the_chart_look_follows_only_an_explicit_choice():
    from dmr_console.components.theme import ECHART_DARK_THEME
    from dmr_console.pages import kline

    theme, classes = kline.chart_look(True)
    assert theme == ECHART_DARK_THEME and theme is not ECHART_DARK_THEME  # 传副本，常量不会被改
    assert classes.split() == ["w-full", "dmr-chart-surface", "dmr-chart-themed"]
    assert kline.chart_look(False) == (None, "w-full dmr-chart-surface dmr-chart-themed")  # 浅色：ECharts 默认 + 表面色底板
    assert kline.chart_look(None) == (None, "w-full dmr-chart-surface")  # 跟随系统：与原来完全相同（白底板）


# ------------------------------------------------------------------ 页眉上的控件

async def test_the_header_offers_light_dark_and_system_and_starts_on_system():
    async with running_console() as h:
        await h.login()
        box = h.element("theme-switch")
        assert box.props["role"] == "group" and box.props["aria-label"] == "界面主题"
        assert "dmr-theme-switch" in box.classes
        buttons = [h.element(f"theme-{key}") for key, _, _, _ in CHOICES]
        assert list(box.default_slot.children) == buttons
        for button, (key, text, _, icon) in zip(buttons, CHOICES):
            assert button.text == text  # 可访问名称就是文字（图标由 Quasar 标为 aria-hidden）
            assert button.props["icon"] == icon and button.props["title"] == text
            assert "dmr-theme-btn" in button.classes and button.enabled
            h.user.find(content=text)  # 是可见文字
        assert _pressed(h) == {"light": "false", "dark": "false", "auto": "true"} and _current(h) == ["auto"]
        assert _dark_value(h) is None  # 默认跟随系统 = 现状
        row = list(h.element("operator-name").parent_slot.children)
        i = row.index(box)
        assert row[i + 1] is h.element("operator-name") and row[i + 2] is h.element("btn-logout")  # 页眉右侧、操作员名之前


async def test_choosing_a_theme_applies_at_once_and_stays_on_the_other_pages():
    from dmr_console.pages import shell

    async with running_console() as h:
        await h.login()
        h.click("theme-dark")
        await h.wait_until(lambda: _dark_value(h) is True, "当前页立即变深色")
        assert _pressed(h) == {"light": "false", "dark": "true", "auto": "false"} and _current(h) == ["dark"]
        assert shell.theme_preference(h.browser_id()) is True

        await h.goto("/positions", "group-strategy")
        assert _dark_value(h) is True and _current(h) == ["dark"]  # 换页保持

        h.click("theme-light")
        await h.wait_until(lambda: _dark_value(h) is False, "变浅色")
        await h.goto("/oplog", "btn-load-more")
        assert _dark_value(h) is False and _pressed(h) == {"light": "true", "dark": "false", "auto": "false"}

        h.click("theme-auto")
        await h.wait_until(lambda: _dark_value(h) is None, "回到跟随系统")
        assert h.browser_id() not in shell._THEME_PREFS and _current(h) == ["auto"]
        await h.goto("/", "chip-gate")
        assert _dark_value(h) is None


async def test_each_browser_keeps_its_own_theme():
    from dmr_console.pages import shell

    async with running_console() as h:
        await h.login()
        second = h.new_browser()
        await second.login()  # 同一个操作员，在另一个浏览器（独立 Cookie，独立的浏览器会话编号）
        h.click("theme-dark")
        await h.wait_until(lambda: _dark_value(h) is True, "第一个浏览器变深色")
        await second.goto("/positions", "group-strategy")
        assert _dark_value(second) is None and _current(second) == ["auto"]  # 第二个浏览器不受影响
        second.click("theme-light")
        await second.wait_until(lambda: _dark_value(second) is False, "第二个浏览器变浅色")
        ids = h.console.service.sessions.browser_ids()
        assert len(ids) == 2 and sorted(shell.theme_preference(b) for b in ids) == [False, True]
        assert _dark_value(h) is True


async def test_another_tab_of_the_same_browser_follows_on_the_next_tick():
    from dmr_console.pages import shell

    async with running_console() as h:
        await h.login()
        shell.set_theme_preference(h.browser_id(), True)  # 同一浏览器的另一个标签页选了深色
        await h.wait_until(lambda: _dark_value(h) is True and _current(h) == ["dark"], "这一页在刷新周期里跟上")
        shell.set_theme_preference(h.browser_id(), None)
        await h.wait_until(lambda: _dark_value(h) is None and _current(h) == ["auto"], "选回跟随系统也跟上")


async def test_the_login_page_keeps_the_browser_theme_after_logout():
    async with running_console() as h:
        await h.login()
        h.click("theme-dark")
        await h.wait_until(lambda: _dark_value(h) is True, "变深色")
        h.user.find(marker="btn-logout").click()
        await h.wait_until(lambda: h.has("login-submit"), "回到登录页")
        assert _dark_value(h) is True  # 偏好按浏览器记，退出后登录页仍是深色
        guest = h.new_browser()
        await guest.open_login()
        assert _dark_value(guest) is None  # 陌生浏览器：跟随系统


async def test_the_theme_buttons_are_disabled_with_the_other_buttons_while_the_kernel_is_lost():
    async with running_console() as h:
        await h.login()
        h.api.fail_all(lost("connect"))
        h.advance(60)
        await h.wait_until(lambda: h.has("banner-lost"), "失联横幅")
        await h.wait_until(lambda: not any(h.enabled(f"theme-{key}") for key, _, _, _ in CHOICES), "主题按钮禁用")
        h.api.heal()
        h.advance(60)
        await h.wait_until(lambda: all(h.enabled(f"theme-{key}") for key, _, _, _ in CHOICES), "恢复后可用")


# ------------------------------------------------------------------ K 线随主题重建

async def test_the_kline_chart_is_rebuilt_with_the_chosen_theme():
    from dmr_console.components.theme import ECHART_DARK_THEME

    api = FakeKernelClient()
    api.set("candles", make_candles())
    async with running_console(api) as h:
        await h.login()
        await h.goto("/kline", "kline-title")
        await h.wait_until(lambda: h.has("kline-chart"), "图表出现")
        first = h.element("kline-chart")
        series = [s["name"] for s in first.options["series"]]
        assert first.props.get("theme") is None and "dmr-chart-themed" not in first.classes  # 跟随系统：与原来相同

        h.click("theme-dark")
        await h.wait_until(lambda: h.element("kline-chart") is not first, "切到深色后整张重建")
        dark = h.element("kline-chart")
        assert dark.props["theme"] == ECHART_DARK_THEME and {"dmr-chart-surface", "dmr-chart-themed"} <= set(dark.classes)
        assert [s["name"] for s in dark.options["series"]] == series  # 数据、系列与图例不随主题变
        assert _stop_colours(dark.options) == {("#ef9a9a", "#ef9a9a")} and _stop_colours(first.options) == {("#c62828", "#c62828")}
        assert h.text("kline-summary") == "K 线 6 根 · 开仓标记 1 个 · 平仓标记 1 个 · 止损线 2 段"

        h.click("theme-light")
        await h.wait_until(lambda: h.element("kline-chart") is not dark, "切到浅色后重建")
        light = h.element("kline-chart")
        assert light.props.get("theme") is None and "dmr-chart-themed" in light.classes
        assert _stop_colours(light.options) == {("#c62828", "#c62828")}

        h.click("theme-auto")
        await h.wait_until(lambda: h.element("kline-chart") is not light, "回到跟随系统后重建")
        auto = h.element("kline-chart")
        assert auto.props.get("theme") is None and "dmr-chart-themed" not in auto.classes

        h.click("theme-auto")  # 再点当前项：主题没变，不重建（缩放不丢）
        await asyncio.sleep(0.1)
        assert h.element("kline-chart") is auto and _current(h) == ["auto"]


async def test_the_kline_page_opens_with_the_theme_already_chosen():
    from dmr_console.components.theme import ECHART_DARK_THEME

    api = FakeKernelClient()
    api.set("candles", make_candles())
    async with running_console(api) as h:
        await h.login()
        h.click("theme-dark")
        await h.wait_until(lambda: _dark_value(h) is True, "变深色")
        await h.goto("/kline", "kline-title")
        await h.wait_until(lambda: h.has("kline-chart"), "图表出现")
        assert h.element("kline-chart").props["theme"] == ECHART_DARK_THEME


# ------------------------------------------------------------------ 常量（主题字典与样式）

def test_the_dark_chart_theme_only_sets_colours_and_its_text_is_readable():
    from dmr_console.components.theme import CSS, ECHART_DARK_THEME as T

    assert set(T) == {"backgroundColor", "textStyle", "legend", "categoryAxis", "valueAxis", "tooltip", "axisPointer"}
    assert "color" not in T  # 不改系列调色板（蜡烛色属 P-09）
    dark_block = CSS[CSS.index("body.body--dark {"):]
    dark_block = dark_block[:dark_block.index("}")]
    token = dict(re.findall(r"--dmr-([a-z0-9-]+): (#[0-9a-f]{6})", dark_block))
    surface = token["surface"]
    assert T["backgroundColor"] == "transparent"  # 底色由容器的 --dmr-surface 给
    assert T["textStyle"]["color"] == T["legend"]["textStyle"]["color"] == token["text"]
    for axis in ("categoryAxis", "valueAxis"):
        assert T[axis]["axisLabel"]["color"] == T[axis]["nameTextStyle"]["color"] == token["text-2"]
        assert T[axis]["axisLine"]["lineStyle"]["color"] == token["border-strong"]
        assert T[axis]["splitLine"]["lineStyle"]["color"] == [token["border"]]
        assert _contrast(T[axis]["axisLabel"]["color"], surface) >= 4.5
        assert _contrast(T[axis]["axisLine"]["lineStyle"]["color"], surface) >= 3
    assert _contrast(T["textStyle"]["color"], surface) >= 4.5
    assert T["tooltip"]["backgroundColor"] == token["surface-2"]
    assert _contrast(T["tooltip"]["textStyle"]["color"], T["tooltip"]["backgroundColor"]) >= 4.5
    label = T["axisPointer"]["label"]
    assert _contrast(label["color"], label["backgroundColor"]) >= 4.5


def test_the_style_hides_the_theme_text_only_visually_between_1024_and_1279():
    from dmr_console.components.theme import CSS

    band = [m.start() for m in re.finditer(r"@media \(min-width: 1024px\) and \(max-width: 1279\.98px\) \{", CSS)]
    blocks = [CSS[i:CSS.index("\n}\n", i)] for i in band]
    (block,) = [b for b in blocks if ".dmr-theme-switch" in b]
    hidden = re.search(r"\.dmr-theme-btn \.q-btn__content > \.block \{([^}]*)\}", block)
    assert hidden and all(part in hidden.group(1) for part in ("position: absolute", "width: 1px", "height: 1px",
                                                                "overflow: hidden", "clip-path: inset(50%)"))
    theme_rules = [r for r in re.findall(r"[^{}]*\{[^{}]*\}", CSS) if "dmr-theme" in r]
    assert theme_rules and not any("display: none" in r or "visibility: hidden" in r for r in theme_rules)  # 名字不会丢
    assert ".nicegui-echart.dmr-chart-surface.dmr-chart-themed { background-color: var(--dmr-surface); }" in CSS
    assert "content:" not in CSS and "url(" not in CSS

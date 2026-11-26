"""导航分组与窄屏菜单（P-23；v3 改为左侧分组导航）：导航分成「工作台 / 交易 / 策略与行情 / 复盘分析 / 审计与系统」五组，
组前是分组文字；「替身开发」排在「审计与系统」组末尾。宽度 < 1024 时整组导航收进「导航菜单」按钮（抽屉）：收起只靠样式里的
媒体查询，链接元素始终只有一份，既有链接的名字、路由不变（K-52）。v3 的分组与先后按方案 §2（登记见 V3/W1-B/test-changes.md）。

只新增用例，不改既有断言：路由清单仍由 ``test_console_main.py`` 断言，「替身开发」入口的出现规则仍由
``test_console_pages_ops.py`` 断言，失联时全部按钮禁用仍由 ``test_console_pages_overview.py`` 断言（菜单按钮同样被禁用）。
"""
from __future__ import annotations

import re

from console_kit import lost
from ui_kit import running_console

NAV_ORDER = [("overview", "总览", "/"), ("positions", "持仓", "/positions"), ("risk", "风险中心", "/risk"),
             ("strategy", "策略", "/strategy"), ("kline", "K 线", "/kline"), ("watchlist", "选币名单", "/watchlist"),
             ("trades", "逐笔交易", "/trades"), ("stats", "统计", "/stats"), ("oplog", "操作日志", "/oplog"),
             ("settings", "设置", "/settings")]
GROUP_TITLES = [("workspace", "工作台"), ("trading", "交易"), ("strategy", "策略与行情"), ("analytics", "复盘分析"),
                ("system", "审计与系统")]
GROUP_STARTS = ("positions", "strategy", "trades", "oplog")  # 第二组起每组的第一项带 dmr-nav-group-start（类名保留）


def _children(element) -> list:
    return list(element.default_slot.children)


# ------------------------------------------------------------------ 分组定义（纯数据）

def test_the_five_groups_split_the_nav_in_its_v3_order():
    from dmr_console.pages import shell

    assert list(shell.NAV) == NAV_ORDER  # 导航项、名字、路由与先后（v3 信息架构）
    groups = shell.nav_groups()
    assert [(key, title) for key, title, _ in groups] == GROUP_TITLES
    assert [[item[0] for item in items] for _, _, items in groups] == [
        ["overview"], ["positions", "risk"], ["strategy", "kline", "watchlist"], ["trades", "stats"], ["oplog", "settings"]]
    assert [item for _, _, items in groups for item in items] == NAV_ORDER  # 拼起来正好是 NAV，一项不多一项不少


def test_a_nav_item_missing_from_the_groups_still_shows_in_the_last_group(monkeypatch):
    from dmr_console.pages import shell

    monkeypatch.setattr(shell, "NAV_GROUPS", (("monitor", "监控", ("overview",)), ("review", "复盘", ("stats", "trades"))))
    groups = shell.nav_groups()
    assert [[item[0] for item in items] for _, _, items in groups] == [  # 组内仍按 NAV 的先后
        ["overview"], ["positions", "risk", "strategy", "kline", "watchlist", "trades", "stats", "oplog", "settings"]]
    flat = sorted(item for _, _, items in groups for item in items)
    assert flat == sorted(NAV_ORDER)


# ------------------------------------------------------------------ 页面上的结构

async def test_the_header_shows_each_group_label_before_its_links():
    async with running_console() as h:
        await h.login()
        from dmr_console.pages import shell

        menu = h.element("nav-menu")
        assert "dmr-navbar" in menu.classes
        kids = _children(menu)
        groups = shell.nav_groups()
        assert menu.tag == "nav" and menu.props["aria-label"] == "主导航"  # 导航地标，带名字
        assert len(kids) == len(groups) == 5  # 五组；「替身开发」在最后一组末尾
        for box, (gkey, title, items) in zip(kids, groups):
            label, *links = _children(box)
            assert {"dmr-nav-group", f"dmr-nav-group-{gkey}"} <= set(box.classes)
            assert label is h.element(f"nav-group-{gkey}") and label.text == title
            assert "dmr-nav-group-label" in label.classes
            expected = [h.element(f"nav-{key}") for key, _, _ in items] + ([h.element("nav-dev")] if gkey == "system" else [])
            assert links == expected  # 每个 .mark 只有一份
            for link, (key, text, href) in zip(links, items):
                assert link.text == text and link.props["href"] == href and "dmr-nav" in link.classes
                assert ("dmr-nav-active" in link.classes) == (key == "overview")
                assert (link.props.get("aria-current") == "page") == (key == "overview")
                assert ("dmr-nav-group-start" in link.classes) == (key in GROUP_STARTS)  # 既有类名保留
            h.user.find(content=title)  # 分组文字是可见文字
        assert h.element("nav-dev").props["href"] == "/dev" and h.element("nav-dev").text == "替身开发"
        assert _children(kids[-1])[-1] is h.element("nav-dev")


async def test_the_menu_button_opens_and_closes_the_same_links():
    async with running_console() as h:
        await h.login()
        toggle, menu = h.element("nav-toggle"), h.element("nav-menu")
        assert toggle.text == "导航菜单"  # 可访问名称就是这段文字（图标由 Quasar 标为 aria-hidden）
        assert "dmr-nav-toggle" in toggle.classes and toggle.enabled
        assert toggle.props["icon"] == "menu" and toggle.props["aria-expanded"] == "false"
        assert toggle.props["aria-controls"] == menu.html_id
        links = [h.element(f"nav-{key}") for key, _, _ in NAV_ORDER]

        h.click("nav-toggle")
        await h.wait_until(lambda: "dmr-nav-open" in menu.classes, "菜单展开")
        assert toggle.props["aria-expanded"] == "true" and toggle.props["icon"] == "close"
        assert "dmr-nav-toggle-open" in toggle.classes and toggle.text == "导航菜单"
        assert [h.element(f"nav-{key}") for key, _, _ in NAV_ORDER] == links  # 同一组元素，没有复制

        h.click("nav-toggle")
        await h.wait_until(lambda: "dmr-nav-open" not in menu.classes, "菜单收起")
        assert toggle.props["aria-expanded"] == "false" and toggle.props["icon"] == "menu"
        assert "dmr-nav-toggle-open" not in toggle.classes
        assert all(h.visible(f"nav-{key}") for key, _, _ in NAV_ORDER)  # 收起只靠样式，服务端从不隐藏链接


async def test_esc_anywhere_in_the_open_drawer_closes_it():
    """W3-fix（G5 N8）：抽屉开着时，焦点在导航链接、收进抽屉的顶栏设置或菜单按钮本身上按 Esc 都收起；关着时 Esc 不做任何事。"""
    async with running_console() as h:
        await h.login()
        toggle, menu = h.element("nav-toggle"), h.element("nav-menu")
        for where in ("nav-menu", "topbar-tools", "nav-toggle"):
            h.click("nav-toggle")
            await h.wait_until(lambda: "dmr-nav-open" in menu.classes, "菜单展开")
            h.user.find(marker=where).trigger("keydown.esc")
            await h.wait_until(lambda: "dmr-nav-open" not in menu.classes, f"在 {where} 里按 Esc 收起")
            assert toggle.props["aria-expanded"] == "false" and toggle.props["icon"] == "menu"
        h.user.find(marker="topbar-tools").trigger("keydown.esc")  # 关着（或宽屏）：什么也不做
        assert "dmr-nav-open" not in menu.classes and toggle.props["aria-expanded"] == "false"


async def test_the_menu_button_is_disabled_with_the_other_buttons_while_the_kernel_is_lost():
    async with running_console() as h:
        await h.login()
        h.api.fail_all(lost("connect"))
        h.advance(60)
        await h.wait_until(lambda: h.has("banner-lost"), "失联横幅")
        await h.wait_until(lambda: not h.enabled("nav-toggle"), "菜单按钮禁用")
        h.api.heal()
        h.advance(60)
        await h.wait_until(lambda: h.enabled("nav-toggle"), "恢复后菜单按钮可用")


# ------------------------------------------------------------------ 样式（断点）

def test_the_style_folds_the_nav_only_below_1024():
    from dmr_console.components.theme import CSS

    narrow = CSS[CSS.index("@media (max-width: 1023.98px) {\n  .q-btn.dmr-nav-toggle"):]
    narrow = narrow[:narrow.index("\n}\n")]
    assert re.search(r"\.q-btn\.dmr-nav-toggle \{ display: inline-flex; \}", narrow)
    assert re.search(r"\.dmr-navbar \{ display: none; \}", narrow)
    assert re.search(r"\.dmr-navbar\.dmr-nav-open \{ display: flex;", narrow)
    wide = CSS[:CSS.index("@media")]  # 断点之外：菜单按钮不显示，导航横排
    assert ".q-btn.dmr-nav-toggle { display: none; }" in wide
    assert ".dmr-navbar { display: flex;" in wide
    assert CSS.count(".dmr-navbar { display: none; }") == 1

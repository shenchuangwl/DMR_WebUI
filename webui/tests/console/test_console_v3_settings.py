"""v3 W2-G5：设置页的页头、指标块、两栏版式（左侧分组导航 + 分组面板）、可访问名称（P-95）与英文界面。

保存、校验、提示与席位规则由 ``test_console_settings.py``、``test_console_p14_settings.py``、``test_console_pages_m5.py`` 覆盖。
"""
from __future__ import annotations

from test_console_p14_settings import CONFIG, EDITABLE, GROUPS, KEYS, open_settings, settings_api
from test_console_v3_dialogs import han, page_texts
from ui_kit import running_console


def test_counts_are_plain_item_counts():
    from dmr_console import configview as C
    from dmr_console.pages.settings import counts

    groups = C.config_groups(CONFIG)
    assert counts(groups) == {"total": len(KEYS), "editable": len(EDITABLE), "readonly": len(KEYS) - len(EDITABLE)}
    assert counts([]) == {"total": 0, "editable": 0, "readonly": 0}


async def test_header_kpis_and_two_column_layout_keep_the_v2_texts_and_markers():
    from nicegui import ui

    async with running_console(settings_api()) as h:
        await open_settings(h)
        title = h.element("settings-title")
        assert title.text == "设置" and title.tag == "h1" and "page-header-title" in title._markers
        assert h.text("page-header-sub") == "改动需要操作席位；每项的「生效」列说明何时生效、是否影响已有持仓。范围与冲突由内核校验。"
        assert h.text("btn-settings-refresh") == "刷新"
        assert h.element("btn-settings-refresh").id in {e.id for e in h.element("page-header").descendants()}
        assert [h.text(f"cfg-kpi-{k}-value") for k in ("total", "editable", "readonly", "unsaved")] == [
            str(len(KEYS)), str(len(EDITABLE)), str(len(KEYS) - len(EDITABLE)), "0"]
        layout = h.element("cfg-layout")
        order = [m for c in layout.default_slot.children for m in c._markers[:1]]
        assert order == ["settings-reason", "settings-error", "cfg-tools", "cfg-search-empty", "cfg-list"]
        nav = h.element("cfg-nav")
        assert nav.tag == "nav" and nav.props["aria-labelledby"]
        # 每个分组一个面板：面板标题即原来的分组标题（文字、标记不变），组名是内核原文
        for i, name in enumerate(GROUPS):
            box = h.element(f"cfg-group-{i}")
            title = h.element(f"cfg-group-title-{i}")
            assert box.tag == "section" and box.props["aria-labelledby"] == title.html_id
            assert title.props["lang"] == "zh-CN" and title.text.startswith(f"{name}（")
            assert h.element(f"cfg-nav-{i}").props["lang"] == "zh-CN"
            inside = {e.id for e in box.descendants()}
            assert all(h.element(f"cfg-row-{c['key']}").id in inside for c in CONFIG if c["group"] == name)
        assert isinstance(h.element("cfg-search"), ui.input)


async def test_every_input_is_named_by_its_visible_display_name_p95():
    async with running_console(settings_api()) as h:
        await open_settings(h)
        by_id = {e.html_id: e for e in h.user.client.elements.values()}
        for c in CONFIG:
            if c["key"] not in EDITABLE:
                continue
            field = h.element(f"cfg-input-{c['key']}")
            name = by_id[field.props["aria-labelledby"]]
            assert name.text == c["label"] and name.visible  # 可访问名称 = 本项可见的显示名
            assert name.id in {e.id for e in h.element(f"cfg-row-{c['key']}").descendants()}
            save = h.element(f"btn-save-{c['key']}")
            assert save.text == "保存" and save.props["aria-describedby"] == name.html_id


async def test_the_unsaved_count_follows_the_unsaved_tags():
    async with running_console(settings_api()) as h:
        await open_settings(h)
        h.type("cfg-input-leverage", "7")
        await h.wait_until(lambda: h.text("cfg-kpi-unsaved-value") == "1", "未保存 1 项")
        assert "dmr-kpi--warn" in h.element("cfg-kpi-unsaved").classes and h.has("cfg-unsaved-leverage")
        h.element("cfg-input-leverage").set_value("5")
        await h.wait_until(lambda: h.text("cfg-kpi-unsaved-value") == "0", "改回去后 0 项")
        assert "dmr-kpi--warn" not in h.element("cfg-kpi-unsaved").classes


async def test_settings_in_english_show_no_chinese_outside_kernel_text():
    async with running_console(settings_api()) as h:
        await h.login()
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "英文")
        await h.goto("/settings", "settings-title")
        await h.wait_until(lambda: h.has("cfg-input-takeover_symbols") and h.has("cfg-nav-2"), "配置项")
        texts = page_texts(h.element("cfg-layout")) + page_texts(h.element("page-header")) + page_texts(h.element("cfg-kpis"))
        assert han(texts) == [], han(texts)
        assert h.text("settings-title") == "Settings" and h.text("btn-save-leverage") == "Save"
        assert h.element("cfg-search").props["label"] == "Search settings"
        assert h.text("cfg-meta-takeover_min_notional").startswith("Default 5 · Range 0 – 1000000 · Unit USDT · Applies:")
        assert h.text("m3-ai-title") == "AI tier" and h.text("m3-ai-current").startswith("Current: ")

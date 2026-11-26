"""P-14 设置页：分组锚点导航、按显示名或配置键搜索（只切显隐）、「未保存」标记（NiceGUI 用户模拟 + 假内核客户端）。

约束（方案 §9 P-14 的批准条件与附录 D 设置页结构锁）：分组默认全部展开；过滤不改任何条目的文字与先后，清空后全部恢复；
仍逐项保存；每项的配置键文字、输入框与「保存」仍在 ``cfg-row-<键>`` 之内，且其中只有这一个输入控件。
"""
from __future__ import annotations

from console_kit import FakeKernelClient
from test_console_pages_ops import ops_state
from test_console_pages_takeover import cfg
from ui_kit import running_console

from dmr_console.client import KernelError

CONFIG = [
    cfg("takeover_symbols", "接管", [], label="接管清单", apply="只影响之后新出现的仓"),
    cfg("takeover_min_notional", "接管", "5", label="自动接管的名义金额下限", min="0", max="1000000", unit="USDT"),
    cfg("takeover_signal_exit", "接管", False, label="接管仓是否启用反向信号平仓"),
    cfg("leverage", "资金", 5, label="杠杆", min=1, max=20),
    cfg("margin_mode", "资金", "cross", label="保证金模式", choices=["cross", "isolated"]),
    cfg("m3_form", "模型3", "strategy_exec_ai_veto", label="模型 3 的形态", choices=["strategy_exec_ai_veto", "ai_autonomous"],
        requires_deploy_switch=True),
    cfg("m3_ai_tier", "模型3", "off", label="AI 档", choices=["off", "shadow", "advise", "veto"], requires_deploy_switch=True),
]
KEYS = [c["key"] for c in CONFIG]
GROUPS = ["接管", "资金", "模型3"]
EDITABLE = [k for k in KEYS if not k.startswith("m3_")]


def settings_api() -> FakeKernelClient:
    api = FakeKernelClient()
    api.set("state", ops_state(seat="mine", model={"active": "m2"}))
    api.set("config", CONFIG)
    return api


async def open_settings(h) -> None:
    await h.login()
    await h.goto("/settings", "settings-title")
    await h.wait_until(lambda: h.has("cfg-input-takeover_symbols") and h.has("cfg-nav-2"), "配置项与锚点出现")


def search(h, text: str) -> None:
    h.element("cfg-search").set_value(text)


def visible_rows(h) -> list[str]:
    return [k for k in KEYS if h.has(f"cfg-row-{k}")]


# ------------------------------------------------------------------ 锚点导航

async def test_one_jump_link_per_group_in_kernel_order_pointing_at_the_group_title():
    from nicegui import ui
    async with running_console(settings_api()) as h:
        await open_settings(h)
        assert h.visible("cfg-tools") and h.visible("cfg-search") and h.visible("cfg-nav")
        links = [h.element(f"cfg-nav-{i}") for i in range(len(GROUPS))]
        assert all(isinstance(link, ui.link) for link in links)
        assert [link.text for link in links] == GROUPS
        for i, link in enumerate(links):
            title = h.element(f"cfg-group-title-{i}")
            assert link.props["href"] == f"#{title.html_id}"  # 页内链接：浏览器原生滚到分组标题
            assert link.props["target"] == "_self"
        assert not h.has("cfg-nav-3")
        # 分组默认全部展开：每一项都可见
        assert visible_rows(h) == KEYS and h.has("m3-section")
        assert [h.text(f"cfg-group-title-{i}") for i in range(3)] == ["接管（3）", "资金（2）", "模型3（2）"]


async def test_tools_band_sits_between_the_reasons_and_the_item_list_and_holds_no_item_input():
    async with running_console(settings_api()) as h:
        await open_settings(h)
        tools = h.element("cfg-tools")
        body = tools.parent_slot.parent
        order = [c for c in body.default_slot.children]
        assert order.index(h.element("settings-error")) < order.index(tools)
        assert order.index(tools) < order.index(h.element("cfg-list"))
        assert h.element("cfg-group-title-0").id in {e.id for e in h.element("cfg-list").descendants()}
        inside = {e.id for e in tools.descendants()}
        assert h.element("cfg-search").id in inside
        assert not any(h.element(f"cfg-input-{k}").id in inside for k in EDITABLE)


# ------------------------------------------------------------------ 搜索

async def test_search_by_key_filters_rows_titles_links_and_the_model_3_section():
    async with running_console(settings_api()) as h:
        await open_settings(h)
        before = {k: h.text(f"cfg-current-{k}") for k in KEYS}
        search(h, "TAKEOVER")  # 不分大小写
        await h.wait_until(lambda: visible_rows(h) == ["takeover_symbols", "takeover_min_notional", "takeover_signal_exit"],
                           "只剩接管三项")
        assert h.has("cfg-group-title-0") and not h.has("cfg-group-title-1") and not h.has("cfg-group-title-2")
        assert h.has("cfg-nav-0") and not h.has("cfg-nav-1") and not h.has("cfg-nav-2")
        assert not h.has("m3-section") and not h.has("cfg-search-empty")
        assert {k: h.text(f"cfg-current-{k}") for k in visible_rows(h)} == {k: before[k] for k in visible_rows(h)}
        assert h.text("cfg-group-title-0") == "接管（3）"  # 标题文字不随过滤改
        search(h, "  m3_ ")  # 去首尾空白
        await h.wait_until(lambda: visible_rows(h) == ["m3_form", "m3_ai_tier"], "只剩模型 3")
        assert h.has("m3-section") and h.has("cfg-group-title-2") and h.has("cfg-nav-2")


async def test_search_by_display_name_and_clearing_restores_everything_in_the_same_order():
    async with running_console(settings_api()) as h:
        await open_settings(h)
        container = h.element("cfg-list")
        order_before = [e.id for e in container.descendants()]
        search(h, "杠杆")
        await h.wait_until(lambda: visible_rows(h) == ["leverage"], "只剩杠杆")
        assert h.has("cfg-group-title-1") and not h.has("cfg-group-title-0")
        search(h, "")
        await h.wait_until(lambda: visible_rows(h) == KEYS, "清空后全部恢复")
        assert all(h.has(f"cfg-group-title-{i}") and h.has(f"cfg-nav-{i}") for i in range(3)) and h.has("m3-section")
        assert [e.id for e in container.descendants()] == order_before  # 只切显隐，不重排、不重建


async def test_no_match_shows_the_empty_line_hides_the_links_and_keeps_the_search_field():
    async with running_console(settings_api()) as h:
        await open_settings(h)
        assert not h.has("cfg-search-empty")
        search(h, "zzz-不存在")
        await h.wait_until(lambda: h.has("cfg-search-empty"), "无匹配提示")
        assert h.text("cfg-search-empty") == "没有匹配的配置项"
        assert visible_rows(h) == [] and not h.has("cfg-nav") and h.has("cfg-search")
        search(h, "")
        await h.wait_until(lambda: not h.has("cfg-search-empty") and h.has("cfg-nav"), "恢复")


async def test_the_filter_is_kept_when_the_list_is_read_again():
    async with running_console(settings_api()) as h:
        await open_settings(h)
        search(h, "leverage")
        await h.wait_until(lambda: visible_rows(h) == ["leverage"], "过滤")
        old = h.element("cfg-row-leverage").id
        h.click("btn-settings-refresh")
        await h.wait_until(lambda: h.has("cfg-row-leverage") and h.element("cfg-row-leverage").id != old, "重新读取")
        assert visible_rows(h) == ["leverage"] and h.has("cfg-nav-1") and not h.has("cfg-nav-0")


# ------------------------------------------------------------------ 「未保存」

async def test_unsaved_tag_follows_the_input_and_goes_after_a_successful_save():
    api = settings_api()
    async with running_console(api) as h:
        await open_settings(h)
        await h.wait_until(lambda: h.enabled("btn-save-leverage"), "可保存")
        assert not any(h.has(f"cfg-unsaved-{k}") for k in EDITABLE)  # 打开时全部与当前值相同
        card = h.element("cfg-row-leverage")
        h.element("cfg-input-leverage").set_value("8")
        await h.wait_until(lambda: h.has("cfg-unsaved-leverage"), "改值后出现")
        assert h.text("cfg-unsaved-leverage") == "未保存" and "dmr-cfg-item-unsaved" in card.classes
        h.element("cfg-input-leverage").set_value(" 5 ")  # 改回与当前值相同
        await h.wait_until(lambda: not h.has("cfg-unsaved-leverage"), "改回后消失")
        assert "dmr-cfg-item-unsaved" not in card.classes
        h.element("cfg-input-leverage").set_value("8")
        await h.wait_until(lambda: h.has("cfg-unsaved-leverage"), "再次改值")
        h.click("btn-save-leverage")
        await h.wait_until(lambda: "已保存" in h.text("cfg-msg-leverage"), "保存成功")
        assert not h.has("cfg-unsaved-leverage") and "dmr-cfg-item-unsaved" not in card.classes
        assert h.text("cfg-current-leverage") == "8" and api.puts_to("leverage")[0]["value"] == 8
        h.element("cfg-input-leverage").set_value("5")  # 与新的当前值不同
        await h.wait_until(lambda: h.has("cfg-unsaved-leverage"), "与新值不同")


async def test_unsaved_tag_stays_after_a_shape_error_or_a_kernel_refusal():
    api = settings_api()
    api.set("PUT /config/leverage", KernelError(422, "invalid", "杠杆 不能大于 20x"))
    async with running_console(api) as h:
        await open_settings(h)
        await h.wait_until(lambda: h.enabled("btn-save-leverage"), "可保存")
        h.element("cfg-input-leverage").set_value("abc")
        h.click("btn-save-leverage")
        await h.wait_until(lambda: "整数" in h.text("cfg-msg-leverage"), "形状错误")
        assert h.has("cfg-unsaved-leverage")
        h.element("cfg-input-leverage").set_value("99")
        h.click("btn-save-leverage")
        await h.wait_until(lambda: "杠杆 不能大于 20x" in h.text("cfg-msg-leverage"), "内核拒绝")
        assert h.has("cfg-unsaved-leverage") and h.text("cfg-current-leverage") == "5"


async def test_unsaved_compares_the_parsed_value_for_each_kind():
    async with running_console(settings_api()) as h:
        await open_settings(h)

        async def check(key: str, value, unsaved: bool) -> None:
            h.element(f"cfg-input-{key}").set_value(value)
            await h.wait_until(lambda: h.has(f"cfg-unsaved-{key}") is unsaved, f"{key}={value!r} → {unsaved}")

        await check("takeover_min_notional", "5.00", False)  # 数字：5 与 5.00 相同
        await check("takeover_min_notional", "6", True)
        await check("takeover_min_notional", "5", False)
        await check("takeover_symbols", "btcusdt", True)  # 合约清单：与空清单不同
        await check("takeover_symbols", " , ", False)  # 拆分后仍是空清单
        await check("takeover_signal_exit", True, True)  # 开关
        await check("takeover_signal_exit", False, False)
        await check("margin_mode", "isolated", True)  # 选项
        await check("margin_mode", "cross", False)


async def test_symbol_list_saved_in_another_spelling_is_not_left_unsaved():
    api = settings_api()
    api.set("PUT /config/takeover_symbols", {"key": "takeover_symbols", "old": [], "new": ["BTCUSDT", "ETHUSDT"],
                                              "applies": "只影响之后新出现的仓", "affects_existing": False})
    async with running_console(api) as h:
        await open_settings(h)
        await h.wait_until(lambda: h.enabled("btn-save-takeover_symbols"), "可保存")
        h.element("cfg-input-takeover_symbols").set_value("btcusdt, ETHUSDT")
        await h.wait_until(lambda: h.has("cfg-unsaved-takeover_symbols"), "改值")
        h.click("btn-save-takeover_symbols")
        await h.wait_until(lambda: "已保存" in h.text("cfg-msg-takeover_symbols"), "保存")
        assert not h.has("cfg-unsaved-takeover_symbols")
        assert h.text("cfg-current-takeover_symbols") == "BTCUSDT, ETHUSDT"
        h.element("cfg-input-takeover_symbols").set_value("BTCUSDT，ETHUSDT")  # 同一清单换个写法
        await h.wait_until(lambda: not h.has("cfg-unsaved-takeover_symbols"), "仍算已保存")


# ------------------------------------------------------------------ 结构锁（附录 D / K-55）

async def test_each_row_still_holds_its_key_one_input_and_the_save_button_and_read_only_rows_have_no_tag():
    from nicegui import ui
    inputs = (ui.input, ui.select, ui.switch)
    async with running_console(settings_api()) as h:
        await open_settings(h)
        for key in EDITABLE:
            row = h.element(f"cfg-row-{key}")
            inside = list(row.descendants())
            assert any(isinstance(e, ui.label) and e.text == key for e in inside)
            fields = [e for e in inside if isinstance(e, inputs)]
            assert [f.id for f in fields] == [h.element(f"cfg-input-{key}").id]  # 仍是唯一、也就是第一个输入控件
            save = h.element(f"btn-save-{key}")
            assert save.text == "保存" and save.id in {e.id for e in inside}
            tag = [e for e in inside if f"cfg-unsaved-{key}" in e._markers]
            assert len(tag) == 1 and isinstance(tag[0], ui.label) and not tag[0].visible
            siblings = save.parent_slot.children
            assert siblings.index(tag[0]) == siblings.index(save) + 1  # 标记紧跟「保存」
        for key in ("m3_form", "m3_ai_tier"):
            row = h.element(f"cfg-row-{key}")
            assert not any(any(m.startswith("cfg-unsaved-") for m in e._markers) for e in row.descendants())
            assert "改档需要部署级开关" in h.text(f"cfg-readonly-{key}")


async def test_the_search_field_has_a_label_and_the_glyph_is_an_icon_only():
    from nicegui import ui
    async with running_console(settings_api()) as h:
        await open_settings(h)
        field = h.element("cfg-search")
        assert isinstance(field, ui.input) and field.props["label"] == "搜索配置项"
        assert field.props["placeholder"] == "显示名或配置键" and field.props["type"] == "search"
        icons = [e for e in field.descendants() if isinstance(e, ui.icon)]
        assert [i.props["name"] for i in icons] == ["search"]


def test_style_tag_has_the_p14_rules_without_generated_content():
    from dmr_console.components.theme import STYLE_TAG
    for rule in (".dmr-cfg-tools", "a.dmr-cfg-nav-link", ".dmr-cfg-unsaved", ".dmr-cfg-item-unsaved", "scroll-margin-top"):
        assert rule in STYLE_TAG
    assert "content:" not in STYLE_TAG.replace(" ", "") and "url(" not in STYLE_TAG

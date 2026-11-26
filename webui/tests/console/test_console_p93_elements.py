"""P-93 新增界面元素（视觉增强批次）：图标、总览「查看全部」、名单成员表标题、表格位加载转圈。

图标只用 NiceGUI 随包 Material Icons 字体的连字名（``theme`` 里的常量）；Quasar 的 q-icon 自带 aria-hidden，按钮名字不变
（浏览器里的可访问名称由演练栈 ARIA 快照核对，见证据目录）。这里断言：

- 状态卡：每张卡在标签块、值块之后有一个色调图标，名字随色调换；标签块、值块仍是前两个子元素（K-61）。
- 横幅：替身 warning、实盘 report、失联 sync_problem，排在横幅文字之后，横幅文字不变。
- 按钮：只给「主要」「危险」两级里方案列了图标的按钮加前置图标，按钮文字与标记不变；其他按钮不加。
- 结果行：成功 check_circle、被拒 report、结果未知 help；中性提示与空行不显示图标；标签的文字与类名照旧。
- 总览「最近告警」旁「查看全部」链接到 ``/oplog?section=alerts``（路由不变）；从这里进操作日志页，数据到齐后告警标题里出现
  一次性的聚焦点（tabindex=-1 + autofocus），直接打开操作日志页没有。
- 名单页成员表上方标题「名单成员」；摘要五行的标记与先后不变。
- 表格位加载中：「加载中…」文字照旧，旁边一个对读屏隐藏的转圈；有数据或真的为空时没有转圈。

只新增用例，不改既有断言。
"""
from __future__ import annotations

from console_kit import FakeKernelClient, lost, make_alert, make_state
from test_console_pages_ops import CA_PREVIEW, SW_PREVIEW, api_with, open_dialog, ops_state
from ui_kit import running_console

from dmr_console.client import KernelError
from dmr_console.components import theme
from dmr_console.state import STATUS_BAR_FIELDS


def _children(element) -> list:
    return list(element.default_slot.children)


def _icons(element) -> list:
    from nicegui import ui

    return [e for e in _children(element) if isinstance(e, ui.icon)]


def _tone_of(box) -> str:
    (tone,) = [c.removeprefix("dmr-tone-") for c in box.classes if c.startswith("dmr-tone-")]
    return tone


def _result_icon(h, marker: str):
    label = h.element(marker)
    line = label.parent_slot.parent
    (icon,) = _icons(line)
    assert "dmr-result-line" in line.classes and _children(line)[0] is label  # 标签在前，图标在后
    return icon


# ------------------------------------------------------------------ 常量

def test_icon_names_are_material_ligatures_and_cover_every_tone_banner_and_result():
    assert set(theme.TONE_ICONS) == set(theme.TONES)
    assert set(theme.BANNER_ICONS) == {"standin", "live", "lost"}
    assert set(theme.RESULT_ICONS) == {"dmr-result-ok", "dmr-result-refused", "dmr-result-unknown"}
    assert set(theme.OPERATION_ICONS) == {"start", "stop", "partial_close", "close_all", "switch"}
    every = [*theme.TONE_ICONS.values(), *theme.BANNER_ICONS.values(), *theme.RESULT_ICONS.values(),
             *theme.OPERATION_ICONS.values(), theme.DANGER_ICON]
    for name in every:  # 只用 Material Icons 的连字名（小写加下划线），不带前缀（不是 img:、svguse:、路径）
        assert name and name.replace("_", "").isalpha() and name == name.lower(), name
    assert theme.tone_icon("danger") == "report" and theme.tone_icon("没有这种色调") == "help"


def test_the_style_has_no_generated_content_and_no_urls():
    css = theme.CSS
    assert "content:" not in css.replace(" ", "") and "url(" not in css


# ------------------------------------------------------------------ 状态卡与横幅

async def test_every_status_card_has_its_tone_icon_after_the_label_and_value():
    api = FakeKernelClient()
    api.set("state", ops_state(seat="free"))
    async with running_console(api) as h:
        await h.login()
        for field in STATUS_BAR_FIELDS:
            box = h.element(f"chip-box-{field}")
            kids = _children(box)
            assert "dmr-chip-label" in kids[0].classes and kids[1] is h.element(f"chip-{field}")  # K-61 不变
            (icon,) = _icons(box)
            assert kids.index(icon) > 1 and "dmr-chip-icon" in icon.classes
            assert icon.props["name"] == theme.TONE_ICONS[_tone_of(box)], field
        seat_box = h.element("chip-box-seat")
        before = _tone_of(seat_box)
        api.set("state", ops_state(seat="mine"))
        h.advance(60)
        await h.wait_until(lambda: _tone_of(seat_box) != before, "席位卡色调变化")
        assert _icons(seat_box)[0].props["name"] == theme.TONE_ICONS[_tone_of(seat_box)]


async def test_banners_carry_their_icon_after_the_unchanged_text():
    async with running_console() as h:
        await h.login()
        standin = h.element("banner-standin")
        assert h.text("banner-text-standin") == "替身环境 · 非真实交易"
        kids = _children(standin)
        (icon,) = _icons(standin)
        assert kids[0] is h.element("banner-text-standin") and kids[-1] is icon
        assert icon.props["name"] == "warning" and "dmr-banner-icon" in icon.classes
        h.api.fail_all(lost("connect"))
        h.advance(60)
        await h.wait_until(lambda: h.has("banner-lost"), "失联横幅")
        assert _icons(h.element("banner-lost"))[0].props["name"] == "sync_problem"


async def test_the_live_banner_gets_the_report_icon():
    api = FakeKernelClient()
    api.set("state", make_state(env="mainnet_live", standin=False))
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("banner-live"), "实盘横幅")
        assert _icons(h.element("banner-live"))[0].props["name"] == "report"


# ------------------------------------------------------------------ 按钮

def _icon_of(button) -> str | None:
    return button.props.get("icon")


async def test_overview_operation_buttons_get_their_icons_and_keep_their_names():
    async with running_console(api_with()) as h:
        await h.login()
        names = {"start": "启动", "stop": "停止", "partial_close": "部分平仓", "close_all": "一键全部平仓", "switch": "切换模型"}
        for key, name in names.items():
            button = h.element(f"btn-{key}")
            assert button.text == name and _icon_of(button) == theme.OPERATION_ICONS[key]
            assert "dmr-btn-icon" in button.classes
        assert _icon_of(h.element("btn-refresh")) is None  # 文本级按钮不加
        assert "dmr-btn-danger" in h.element("btn-close_all").classes  # 层级外观照旧


async def test_dialog_confirm_buttons_of_the_primary_and_danger_levels_get_icons():
    api = api_with()
    api.set("POST /ops/close_all/preview", {"op_id": None, "status": "succeeded", "result": CA_PREVIEW})
    api.set("POST /ops/switch/preview", {"op_id": "x", "status": "succeeded", "result": SW_PREVIEW})
    async with running_console(api) as h:
        await h.login()
        await open_dialog(h, "btn-start", "dlg-start")
        assert h.element("start-confirm").text == "确认启动" and _icon_of(h.element("start-confirm")) == "play_arrow"
        assert _icon_of(h.element("dlg-close")) is None
        h.click("dlg-close")
        await open_dialog(h, "btn-stop", "dlg-stop")
        assert h.element("stop-confirm").text == "确认停止" and _icon_of(h.element("stop-confirm")) == "stop"
        h.click("stop-close-all")  # 勾选后换成危险外观，图标不变
        await h.wait_until(lambda: "dmr-btn-danger" in h.element("stop-confirm").classes, "危险外观")
        assert _icon_of(h.element("stop-confirm")) == "stop"
        h.click("dlg-close")
        await open_dialog(h, "btn-close_all", "dlg-close-all")
        assert h.element("ca-confirm").text == "确认全部平仓" and _icon_of(h.element("ca-confirm")) == "warning"
        assert _icon_of(h.element("ca-abort")) is None and _icon_of(h.element("ca-scope-all_managed")) is None
        h.click("dlg-close")
        await open_dialog(h, "btn-switch", "dlg-switch")
        h.click("sw-target-m2")
        await h.wait_until(lambda: h.has("sw-confirm"), "预览出来")
        assert h.element("sw-confirm").text == "确认切换" and _icon_of(h.element("sw-confirm")) == "swap_horiz"
        assert _icon_of(h.element("sw-cancel")) is None and _icon_of(h.element("sw-mode-close_all_first")) is None


async def test_close_one_buttons_get_the_danger_icon_and_partial_close_does_not():
    async with running_console(api_with()) as h:
        await h.login()
        await h.goto("/positions", "group-strategy")
        await h.wait_until(lambda: h.has("btn-closeone-1"), "持仓行按钮")
        assert h.element("btn-closeone-1").text == "平掉此仓" and _icon_of(h.element("btn-closeone-1")) == "warning"
        assert _icon_of(h.element("btn-partial-1")) is None
        await open_dialog(h, "btn-closeone-1", "dlg-close-one")
        assert h.element("closeone-confirm").text == "确认平掉此仓" and _icon_of(h.element("closeone-confirm")) == "warning"


async def test_the_seat_takeover_confirmation_gets_the_danger_icon_and_force_does_not():
    api = api_with(ops_state(seat="other"))
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("btn-seat-force"), "强制接管按钮")
        assert _icon_of(h.element("btn-seat-force")) is None  # 次要·危险：不在本次范围
        h.click("btn-seat-force")
        await h.wait_until(lambda: h.has("seat-force-confirm"), "接管弹窗")
        assert h.element("seat-force-confirm").text == "确认接管" and _icon_of(h.element("seat-force-confirm")) == "warning"
        assert _icon_of(h.element("seat-force-cancel")) is None


# ------------------------------------------------------------------ 结果行

async def test_the_result_icon_follows_ok_refused_and_unknown_and_hides_when_neutral():
    api = api_with()
    api.set("POST /ops/start", {"op_id": "x", "status": "succeeded", "result": {"gate": "running", "model": "m1", "checks": []}})
    async with running_console(api) as h:
        await h.login()
        await open_dialog(h, "btn-start", "dlg-start")
        icon = _result_icon(h, "start-message")
        assert not icon.visible  # 还没有结果
        h.click("start-confirm")
        await h.wait_until(lambda: "已启动" in h.text("start-message"), "成功")
        assert icon.visible and icon.props["name"] == "check_circle" and "dmr-result-icon-ok" in icon.classes
        assert "dmr-result-ok" in h.element("start-message").classes  # 标签的类名照旧
        api.set("POST /ops/start", KernelError(409, "not_allowed", "自检未通过", {"checks": []}))
        await h.wait_until(lambda: h.enabled("start-confirm"), "可再点")
        h.click("start-confirm")
        await h.wait_until(lambda: "自检未通过" in h.text("start-message"), "被拒")
        assert icon.visible and icon.props["name"] == "report" and "dmr-result-icon-refused" in icon.classes
        assert "dmr-result-icon-ok" not in icon.classes
        api.set("POST /ops/start", lost("timeout"))
        await h.wait_until(lambda: h.enabled("start-confirm"), "可再点")
        h.click("start-confirm")
        await h.wait_until(lambda: "超时" in h.text("start-message"), "结果未知")
        assert icon.visible and icon.props["name"] == "help" and "dmr-result-icon-unknown" in icon.classes


async def test_a_local_hint_in_the_result_line_shows_no_icon():
    async with running_console(api_with()) as h:
        await h.login()
        await h.goto("/positions", "group-strategy")
        await open_dialog(h, "btn-partial-1", "dlg-partial")
        h.type("partial-custom", "abc")
        h.click("partial-custom-go")
        await h.wait_until(lambda: "百分比必须" in h.text("partial-message"), "本地校验提示")
        assert not _result_icon(h, "partial-message").visible


# ------------------------------------------------------------------ 总览「查看全部」与操作日志页的聚焦点

async def test_view_all_sits_next_to_recent_alerts_and_links_to_the_oplog_alerts():
    async with running_console() as h:
        await h.login()
        link = h.element("alerts-view-all")
        assert link.text == "查看全部" and link.props["href"] == "/oplog?section=alerts"
        # v3（W2-G1）：「最近告警」是面板标题栏，链接在标题栏右侧的操作区里（test-changes 已登记）
        actions = link.parent_slot.parent
        assert _children(actions) == [link] and "dmr-panel__actions" in actions.classes
        row = actions.parent_slot.parent
        heading, other = _children(row)
        title = [c for c in _children(heading) if getattr(c, "tag", "") == "h2"]
        assert [t.text for t in title] == ["最近告警"] and other is actions and "dmr-section-head" in row.classes


async def test_arriving_from_view_all_puts_one_focus_point_in_the_alerts_title_after_the_data():
    api = FakeKernelClient()
    api.set("alerts", [make_alert(id=1, message="数据流中断")])
    async with running_console(api) as h:
        await h.login()
        await h.goto("/oplog?section=alerts", "btn-load-more")
        await h.wait_until(lambda: h.has("alerts-focus"), "聚焦点出现")
        focus = h.element("alerts-focus")
        assert focus.props.get("tabindex") == "-1" and focus.props.get("autofocus") is True
        title = focus.parent_slot.parent
        assert title.text == "告警" and _children(title) == [focus]
        h.advance(60)
        await h.wait_until(lambda: len(api.calls_of("oplog")) >= 2, "又拉了一次")
        assert len(h.elements("alerts-focus")) == 1  # 只放一次


async def test_opening_the_oplog_directly_moves_no_focus():
    import asyncio

    async with running_console() as h:
        await h.login()
        await h.goto("/oplog", "btn-load-more")
        await h.wait_until(lambda: h.text("oplog-count").startswith("已载入"), "数据到达")
        await asyncio.sleep(0.3)  # tick_s=0.03：等够十来个刷新周期（「查看全部」进来时这段时间里早已出现聚焦点）
        assert not h.has("alerts-focus")
        await h.goto("/oplog?section=other", "btn-load-more")  # 别的 section 取值也不聚焦
        await h.wait_until(lambda: h.text("oplog-count").startswith("已载入"), "数据到达")
        await asyncio.sleep(0.3)
        assert not h.has("alerts-focus")


# ------------------------------------------------------------------ 名单成员表标题

async def test_the_watchlist_member_table_has_its_title_between_the_summary_and_the_table():
    # v3（W2-G3，登记于 evidence/V3/W2-G3/test-changes.md）：摘要五行搬进指标块与成员面板，成员表标题是成员面板的标题。
    # 仍逐项断言：标题文字与类名；标题就是成员表所在面板的名字、成员表在它正文里；摘要紧挨在成员面板前面、五行的标记都在、
    # 各自的位置与先后固定；成员面板后面紧跟「被拒收的成员」面板。
    async with running_console() as h:
        await h.login()
        await h.goto("/watchlist", "watchlist-status")
        await h.wait_until(lambda: h.has("watchlist-grid"), "名单到达")
        title = h.element("watchlist-members-title")
        assert title.text == "名单成员" and "dmr-h2" in title.classes
        panel = h.element("watchlist-members")
        assert panel.props["aria-labelledby"] == title.html_id and title in list(panel.descendants())
        assert h.element("watchlist-grid") in list(h.element("watchlist-members-body").descendants())  # 标题下面就是成员表
        body = _children(panel.parent_slot.parent)
        summary = h.element("wl-kpis")
        assert "dmr-wl-summary" in summary.classes and body.index(summary) + 1 == body.index(panel)  # 摘要紧挨在成员面板前
        in_tiles = ("watchlist-status", "watchlist-valid-until", "watchlist-fetched", "watchlist-date")
        wanted = [h.element(m) for m in in_tiles]
        assert [e for e in summary.descendants() if any(e is w for w in wanted)] == wanted  # 有效性、有效期、最近拉取、业务日
        assert h.text("watchlist-status") == "有效" and h.text("watchlist-valid-until").startswith("有效期至：")
        assert h.text("watchlist-fetched").startswith("最近拉取：") and h.text("watchlist-date").startswith("业务日：")
        count = h.element("watchlist-count")  # 「成员 N 个」在成员面板的标题栏
        assert count in list(panel.descendants()) and count not in list(h.element("watchlist-members-body").descendants())
        assert body.index(panel) + 1 == body.index(h.element("watchlist-rejected"))  # 后面紧跟被拒收的成员
        assert h.text("watchlist-rejected-title") == "被拒收的成员"


# ------------------------------------------------------------------ 表格位加载转圈

async def test_a_loading_table_slot_shows_a_hidden_spinner_next_to_the_unchanged_text():
    from nicegui import ui

    api = FakeKernelClient()
    api.set("watchlist", KernelError(404, "not_found", "没有这个接口"))  # 名单一直取不到：两个表格位停在加载中
    async with running_console(api) as h:
        await h.login()
        await h.goto("/watchlist", "watchlist-status")
        await h.wait_until(lambda: "没有这个接口" in h.text("watchlist-error"), "错误显示")
        label = h.element("watchlist-empty")
        assert label.text == "加载中…" and "dmr-loading" in label.classes and "dmr-empty" in label.classes
        slot = label.parent_slot.parent
        assert "dmr-loading-slot" in slot.classes
        first, spinner = _children(slot)
        assert first is label and isinstance(spinner, ui.spinner)
        assert spinner.props.get("aria-hidden") == "true" and "dmr-loading-spinner" in spinner.classes


async def test_loaded_table_slots_have_no_spinner():
    from nicegui import ui

    async with running_console() as h:
        await h.login()
        await h.goto("/watchlist", "watchlist-status")
        await h.wait_until(lambda: h.has("watchlist-grid") and h.has("rejected-grid"), "名单到达")
        # v3（W2-G3，登记于 test-changes.md）：成员表标题进了面板标题栏，改用页头所在的正文列代表整页正文
        page = h.element("page-header").parent_slot.parent
        assert h.element("watchlist-grid") in list(page.descendants())  # 确实是整页正文（含两张表）
        assert not [e for e in page.descendants() if isinstance(e, ui.spinner)]
    api = FakeKernelClient()
    api.set("alerts", [])
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("alerts-empty") and h.text("alerts-empty") == "（暂无告警）", "真的为空")
        holder = h.element("alerts-empty").parent_slot.parent
        assert "dmr-loading-slot" not in holder.classes
        assert not [e for e in holder.descendants() if isinstance(e, ui.spinner)]

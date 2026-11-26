"""v3 W2-G5：统一操作弹窗的框架（标题栏 / 正文 / 底部按钮区）、预览表格、关闭顺序（P-15）与英文界面。

文字、标记、输入、步骤、确认短语、请求与流程由 ``test_console_pages_ops.py`` 等既有用例覆盖；这里只验证 v3 新增的外观结构，
以及中文下既有文字逐字不变、英文下弹窗里没有汉字（内核原文除外）。
"""
from __future__ import annotations

import re

from console_kit import make_position
from test_console_pages_ops import CA_PREVIEW, PREVIEW, SW_PREVIEW, api_with, open_dialog
from ui_kit import running_console

HAN = re.compile(r"[　-〿㐀-鿿＀-￯]")
TEXT_PROPS = ("label", "placeholder", "aria-label", "title", "no-data-label")


def _kernel(element) -> bool:
    return element.props.get("lang") == "zh-CN" or "dmr-kernel-text" in element.classes


def page_texts(root) -> list[str]:
    """可见元素上的界面文字（文字、标签类属性、表格列头与非内核列的单元格）；内核原文元素（lang=zh-CN 或 dmr-kernel-text）
    及其子孙不算。"""
    from nicegui import ui

    out: list[str] = []

    def walk(element) -> None:
        if not element.visible or _kernel(element):
            return
        text = getattr(element, "text", None)
        if isinstance(text, str) and text:
            out.append(text)
        out.extend(v for p in TEXT_PROPS if isinstance(v := element.props.get(p), str) and v)
        if isinstance(element, ui.table):
            for column in element.columns:
                out.append(column["label"])
                if "dmr-kernel-text" not in column.get("classes", ""):
                    out.extend(str(row.get(column["field"], "")) for row in element.rows)
        for slot in element.slots.values():
            for child in slot.children:
                walk(child)

    walk(root)
    return out


def han(texts: list[str]) -> list[str]:
    return [t for t in texts if HAN.search(t)]


def click(h, marker: str) -> None:
    """按浏览器的路径投递点击：经 ``client.handle_event``（外壳在这里先设本页语言，再交给元素）；没有点击监听的元素（复选框）
    按同样的做法在本页语言里改值。"""
    from dmr_console.i18n import locale_scope

    element = h.element(marker)
    listener = next((lst for lst in element._event_listeners.values() if lst.type == "click"), None)
    if listener is None:
        with locale_scope("en-US"):
            h.click(marker)
        return
    client = h.user.client
    client.handle_event({"id": element.id, "client_id": client.id, "listener_id": listener.id, "args": []})


def frame(h, marker: str):
    """弹窗卡片的三段：标题栏、正文、底部按钮区。"""
    card = h.element(marker)
    head, body, foot = card.default_slot.children
    return card, head, body, foot


def test_preview_rows_turn_kernel_positions_into_table_rows_without_raising():
    from dmr_console.components.opdialogs import preview_rows

    included = [{"id": 1, "symbol": "BTCUSDT", "side": "LONG", "qty": "0.010"}, "坏条目", {"symbol": "ETHUSDT"}]
    assert preview_rows(included) == [
        {"key": "0", "symbol": "BTCUSDT", "side": "多 LONG", "qty": "0.010"},
        {"key": "1", "symbol": "", "side": "", "qty": ""},
        {"key": "2", "symbol": "ETHUSDT", "side": "", "qty": ""}]
    excluded = [{"position": {"symbol": "ETHUSDT", "side": "SHORT", "qty": "1"}, "reason": "外部持仓永不包含"}, {"reason": 3}]
    assert preview_rows(excluded, with_reason=True) == [
        {"key": "0", "symbol": "ETHUSDT", "side": "空 SHORT", "qty": "1", "reason": "外部持仓永不包含"},
        {"key": "1", "symbol": "", "side": "", "qty": "", "reason": "3"}]
    assert preview_rows(None) == [] and preview_rows({"x": 1}) == []


def test_the_close_button_keeps_its_v2_word_in_chinese_and_says_dismiss_in_english():
    from dmr_console.components.opdialogs import close_text
    from dmr_console.i18n import locale_scope

    assert close_text() == "关闭"
    with locale_scope("en-US"):
        assert close_text() == "Dismiss"  # W3-fix（安全审查 S2）：不与「Confirm close」并列成两个 Close


async def test_a_dialog_has_a_titled_head_a_body_and_a_footer_and_is_named_by_its_title():
    from nicegui import ui

    async with running_console(api_with()) as h:
        await h.login()
        await open_dialog(h, "btn-start", "dlg-start")
        card, head, body, foot = frame(h, "dlg-start")
        assert "dmr-dlg" in card.classes and "dmr-dialog" in card.classes
        assert "dmr-dlg__head" in head.classes and "dmr-dlg__body" in body.classes and "dmr-dlg__foot" in foot.classes
        icon = head.default_slot.children[0]
        assert isinstance(icon, ui.icon) and "dmr-dlg__icon" in icon.classes
        title = next(e for e in head.descendants() if "dmr-dlg__title" in e.classes)
        sub = next(e for e in head.descendants() if "dmr-dlg__sub" in e.classes)
        assert title.tag == "h2" and title.text == "启动"
        assert sub.text == "打开开仓闸，按信号自动开仓" and sub.props.get("lang") == "zh-CN"  # 内核给的按钮含义：原文
        dialog = card.parent_slot.parent
        assert isinstance(dialog, ui.dialog)
        assert dialog.props["aria-labelledby"] == title.html_id and dialog.props["aria-describedby"] == sub.html_id
        # 既有文字与标记都在，先后不变：说明、口令、自检、结果行在正文；确认与关闭在底部
        inside = {e.id for e in body.descendants()}
        for marker in ("start-password", "start-checks", "start-message"):
            assert h.element(marker).id in inside
        assert h.element("start-password").props["label"] == "口令（实盘启动需要）"
        assert [b.text for b in foot.descendants() if isinstance(b, ui.button)] == ["确认启动", "关闭"]
        assert any(getattr(e, "text", "") == "启动前内核会逐项自检，全部通过才开闸。" for e in body.descendants())


async def test_closing_hides_the_dialog_first_and_removes_it_after_the_fade():
    from dmr_console.components.opdialogs import DISPOSE_AFTER_S

    async with running_console(api_with()) as h:
        await h.login()
        await open_dialog(h, "btn-start", "dlg-start")
        dialog = h.element("dlg-start").parent_slot.parent
        h.click("dlg-close")
        assert dialog.value is False  # 先只关：浏览器里的 QDialog 隐藏时把焦点还给触发按钮（P-15）
        await h.wait_until(lambda: dialog.is_deleted, "淡出之后删掉", timeout_s=DISPOSE_AFTER_S + 5)
        assert not h.has("dlg-start") and h.enabled("btn-start")


async def test_close_all_preview_is_three_titled_tables_with_the_v2_titles():
    api = api_with()
    preview = {**CA_PREVIEW, "mixed_included": [{"id": 7, "symbol": "SOLUSDT", "side": "SHORT", "qty": "3"}]}
    api.set("POST /ops/close_all/preview", {"op_id": None, "status": "succeeded", "result": preview})
    async with running_console(api) as h:
        await h.login()
        await open_dialog(h, "btn-close_all", "dlg-close-all")
        assert not h.has("ca-included-table")  # 预览之前整块不显示
        h.click("ca-scope-all_managed")
        await h.wait_until(lambda: h.has("ca-included-table"), "预览表格")
        assert [h.text(m) for m in ("ca-included", "ca-excluded", "ca-mixed")] == [
            "将平掉（1）：", "不在范围内（1）：", "其中混合仓（单独标出）："]
        assert h.rows_of_table("ca-included-table") == [{"key": "0", "symbol": "BTCUSDT", "side": "多 LONG", "qty": "0.010"}]
        assert h.rows_of_table("ca-mixed-table") == [{"key": "0", "symbol": "SOLUSDT", "side": "空 SHORT", "qty": "3"}]
        columns = h.element("ca-excluded-table").columns
        assert [c["label"] for c in columns] == ["合约", "方向", "数量", "原因"]
        assert columns[2]["align"] == "right" and "dmr-num" in columns[2]["classes"]  # 数量右对齐、等宽
        assert "dmr-kernel-text" in columns[3]["classes"]  # 原因是内核原文
        assert not h.has("ca-results")  # 逐仓结果表：确认之后才出现


async def test_switch_preview_summary_is_a_key_value_table_with_the_v2_names():
    api = api_with()
    api.set("POST /ops/switch/preview", {"op_id": "x", "status": "succeeded", "result": SW_PREVIEW})
    async with running_console(api) as h:
        await h.login()
        await open_dialog(h, "btn-switch", "dlg-switch")
        h.click("sw-target-m3")
        await h.wait_until(lambda: h.has("sw-summary-target"), "预览摘要")
        terms = [e.text for e in h.element("sw-summary").descendants() if e.tag == "dt"]
        assert terms == ["目标：", "各归属持仓数：", "未完成订单："]
        assert h.text("sw-summary-target") == "模型 3 · AI（预留）"
        assert h.text("sw-summary-counts") == "策略 2" and h.text("sw-summary-orders") == "0 个"
        assert h.text("sw-notes") == "切到模型 3：不开仓，也不接管新仓" and h.element("sw-notes").props["lang"] == "zh-CN"
        # 「确认切换」「取消切换」在底部按钮区，排在「关闭」之前
        foot = frame(h, "dlg-switch")[3]
        markers = [m for e in foot.descendants() for m in e._markers]
        assert markers.index("sw-confirm") < markers.index("sw-cancel") < markers.index("dlg-close")


async def test_dialogs_in_english_show_no_chinese_outside_kernel_text():
    api = api_with(positions=[make_position(id=1)])
    api.set("POST /ops/close_all/preview", {"op_id": None, "status": "succeeded", "result": CA_PREVIEW})
    api.set("POST /ops/switch/preview", {"op_id": "x", "status": "succeeded", "result": SW_PREVIEW})
    api.set("POST /ops/partial_close/preview", {"op_id": None, "status": "succeeded", "result": PREVIEW})
    async with running_console(api) as h:
        await h.login()
        h.click("locale-en-US")
        await h.wait_until(lambda: h.has("nav-overview") and h.text("nav-overview") == "Overview", "英文")
        seen: dict[str, list[str]] = {}
        for button, marker, steps in (
                ("btn-start", "dlg-start", ()), ("btn-stop", "dlg-stop", ("stop-close-all",)),
                ("btn-close_all", "dlg-close-all", ("ca-scope-model",)), ("btn-switch", "dlg-switch", ("sw-target-m2", "sw-mode-keep")),
                ("btn-partial_close", "dlg-pick-partial", ())):
            await h.wait_until(lambda b=button: h.enabled(b), button)
            click(h, button)
            await h.wait_until(lambda m=marker: h.has(m), marker)
            for step in steps:
                await h.wait_until(lambda s=step: h.has(s), step)
                click(h, step)
            if marker == "dlg-close-all":
                await h.wait_until(lambda: h.has("ca-included-table"), "预览")
            if marker == "dlg-switch":
                await h.wait_until(lambda: h.text("sw-mode-label").startswith("Selected:"), "已选择")
            texts = page_texts(h.element(marker))
            seen[marker] = texts
            assert han(texts) == [], (marker, han(texts))
            if marker == "dlg-pick-partial":
                click(h, "pick-partial-1")
                # 选仓弹窗先关、淡出后才删（P-15）：等它删掉，页面上只剩部分平仓弹窗的「关闭」
                await h.wait_until(lambda: h.has("dlg-partial") and len(h.elements("dlg-close")) == 1, "部分平仓")
                click(h, "partial-ratio-50")
                await h.wait_until(lambda: "0.005" in h.text("partial-preview"), "预览")
                assert han(page_texts(h.element("dlg-partial"))) == []
                assert h.text("partial-preview").startswith("Actual close qty: 0.005")
                click(h, "dlg-close")
                await h.wait_until(lambda: not h.has("dlg-partial"), "关闭")
            else:
                click(h, "sw-cancel" if marker == "dlg-switch" else "dlg-close")
                await h.wait_until(lambda m=marker: not h.has(m), f"关闭 {marker}")
        assert "Dismiss" in seen["dlg-start"] and "Confirm start" in seen["dlg-start"]
        assert "Password (required to start live)" in seen["dlg-start"]
        assert "To be closed (1):" in seen["dlg-close-all"] and "Not in scope (1):" in seen["dlg-close-all"]
        assert {"Symbol", "Side", "Qty", "BTCUSDT", "Long"} <= set(seen["dlg-close-all"])
        assert "Target:" in seen["dlg-switch"] and "Positions by ownership:" in seen["dlg-switch"]

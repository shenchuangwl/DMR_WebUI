"""状态条分组（P-16）：22 张卡分进「运行与模型 / 风险与余量 / 数据与连接 / 账户与席位」四组，组内保持原有先后；
主要卡另有类名；外壳的席位条在「账户与席位」组里、紧跟本组卡片。一个字段都不少，标签与值仍是两个先后排列的块（K-40、K-61）。

只新增用例，不改既有断言：字段集合与顺序（``bar.chips``）仍由 ``test_console_statusbar.py`` 断言，席位按钮的出现规则仍由
``test_console_pages_ops.py`` 断言。
"""
from __future__ import annotations

from console_kit import FakeKernelClient, make_state
from dmr_console.components import statusbar as SB
from dmr_console.state import CHIP_LABELS, STATUS_BAR_FIELDS
from ui_kit import running_console

GROUP_TITLES = {"run": "运行与模型", "risk": "风险与余量", "data": "数据与连接", "account": "账户与席位"}


# ------------------------------------------------------------------ 分组定义（纯数据）

def test_the_four_groups_partition_the_22_fields_in_their_original_order():
    groups = SB.chip_groups()
    assert [(key, title) for key, title, _ in groups] == list(GROUP_TITLES.items())
    flat = [field for _, _, fields in groups for field in fields]
    assert sorted(flat) == sorted(STATUS_BAR_FIELDS) and len(flat) == len(STATUS_BAR_FIELDS) == 22
    for _, _, fields in groups:  # 组内是原有先后的子序列
        positions = [STATUS_BAR_FIELDS.index(f) for f in fields]
        assert positions == sorted(positions), fields
    assert set(SB.CHIP_GROUP_OF) == set(STATUS_BAR_FIELDS)


def test_the_groups_hold_the_planned_fields():
    groups = {key: fields for key, _, fields in SB.chip_groups()}
    assert groups["run"] == ("model", "gate", "suppressions", "op_locks", "env", "run_mode")
    assert groups["risk"] == ("unprotected", "external", "margin_symbols", "margin_daily_loss", "margin_drawdown",
                              "margin_trades", "margin_model_loss", "risk")
    assert groups["data"] == ("list", "stream", "reconcile", "heartbeat")
    assert groups["account"] == ("account", "position_mode", "restrictions", "seat")
    assert SB.SEAT_GROUP == "account"


def test_primary_cards_are_real_fields_and_every_group_has_one():
    assert SB.PRIMARY_CHIPS <= set(STATUS_BAR_FIELDS)
    for key, _, fields in SB.chip_groups():
        assert SB.PRIMARY_CHIPS & set(fields), key


def test_a_field_without_a_group_still_shows_up_in_the_last_group(monkeypatch):
    partial = {k: v for k, v in SB.CHIP_GROUP_OF.items() if k != "heartbeat"}
    monkeypatch.setattr(SB, "CHIP_GROUP_OF", partial)
    groups = SB.chip_groups()
    assert sorted(f for _, _, fields in groups for f in fields) == sorted(STATUS_BAR_FIELDS)
    assert groups[-1][2][-1] == "heartbeat"


# ------------------------------------------------------------------ 页面

def _children(element) -> list:
    return list(element.default_slot.children)


async def test_the_page_shows_four_titled_groups_with_every_card_in_its_group():
    async with running_console() as h:
        await h.login()
        for key, title, fields in SB.chip_groups():
            group = h.element(f"chip-group-{key}")
            title_label, cards = _children(group)
            assert title_label.text == title
            assert "dmr-chip-group-title" in title_label.classes and "dmr-chip-group-cards" in cards.classes
            boxes = [h.element(f"chip-box-{field}") for field in fields]
            assert _children(cards)[:len(boxes)] == boxes  # 本组的卡片，按原有先后
            for field, box in zip(fields, boxes):
                label, value = _children(box)[:2]  # 标签块在前、值块紧跟（K-61）
                assert label.text == CHIP_LABELS[field] and "dmr-chip-label" in label.classes
                assert value is h.element(f"chip-{field}") and "dmr-chip-value" in value.classes
                assert ("dmr-chip-primary" in box.classes) == (field in SB.PRIMARY_CHIPS)
            h.user.find(content=title)  # 组标题是可见文字
        assert h.text("chip-gate") == "已停止开仓 · 托管中 0 个"
        assert h.text("chip-seat") == "无人持有"


async def test_the_seat_bar_sits_in_the_account_group_right_after_the_seat_card():
    api = FakeKernelClient()
    api.set("state", make_state())
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("btn-seat-acquire"), "申请席位按钮")
        cards = _children(h.element("chip-group-account"))[1]
        children = _children(cards)
        seat_bar = h.element("seat-bar")
        assert children.index(seat_bar) == children.index(h.element("chip-box-seat")) + 1 == len(children) - 1
        assert "dmr-seat-bar" in seat_bar.classes
        assert h.element("statusbar") in list(seat_bar.ancestors())
        assert h.visible("btn-seat-acquire") and not h.has("btn-seat-release") and not h.has("btn-seat-force")

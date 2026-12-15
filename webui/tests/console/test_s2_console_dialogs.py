"""第二阶段 S2-T-86（约定 §4.3；C 层 C-2 第 4、5 条、C-3，WP-18）：高风险操作的二次确认。

- 设置页 ``CONFIRM_KEYS`` 里的项在引擎模式下「保存」「清空」之前弹确认框：取消不调接口、行内写「已取消，没有提交」，确认才调；
  清空也弹；改全局单笔金额而单币种表不空时多一行「单独设置了金额的 {count} 个币不跟着变」；不在 ``CONFIRM_KEYS`` 里的项不弹。
- 「真实模式确认」由否改是的口令框：不勾「我已知晓」不能提交（按钮禁用、不发 /auth/reauth、不 PUT）。
- 启动框：引擎模式的模式徽标；真实模式的参数摘要、「真实模式确认现在是『否』」的警示、「确认启动」危险级；演练的「演练不需要口令」；
  缺省模式不变。写法照 ``test_console_engine_dialogs.py``。
- ``engine_expected_multi_assets``（可空布尔）：三选一下拉、初值「未设（只记录）」，不改动直接保存提交的是 null（不是 False），
  确认框的原值、新值都是「未设（只记录）」。
- 投资人：能改的项（单币种金额）同样弹确认框；只有项目总开发师能改的项照旧禁用（DEC-20261204-01）。

页面跑在 NiceGUI 的用户模拟里（无浏览器、无网络），内核换成假客户端。
"""
from __future__ import annotations

import asyncio

from console_kit import START_MS, FakeKernelClient, make_engine_state
from test_console_engine_pages import (CONFIG, SEAT_MINE, allowed_all, config_item, engine_api, login_engine, open_settings)
from test_console_pages_ops import open_dialog, ops_state
from ui_kit import running_console

EXTRA_CONFIG = [
    config_item("engine_expected_multi_assets", None, group="引擎", nullable=True, kind="bool"),
    config_item("trade_notional_by_symbol", {"LTCUSDT": "20"}, group="引擎", editable_by=("developer", "investor"),
                kind="symbol_amounts", default={}, effective={"LTCUSDT": "20"}),
    config_item("engine_expected_leverage_max", None, group="引擎", nullable=True, kind="int"),
    config_item("engine_capital_usdt", "500", group="引擎", editable_by=("developer", "investor"), nullable=True),
]


def config_with_extras() -> list[dict]:
    keys = {item["key"] for item in EXTRA_CONFIG}
    return [item for item in CONFIG if item["key"] not in keys] + EXTRA_CONFIG


def api_with(state: dict | None = None):
    api = engine_api(state)
    api.set("config", config_with_extras())
    return api


async def confirm_dialog_opened(h) -> None:
    await h.wait_until(lambda: h.has("cfg-confirm-submit"), "确认框")


# ------------------------------------------------------------------ CONFIRM_KEYS：保存、清空

async def test_saving_a_confirm_key_asks_first_cancel_submits_nothing_confirm_submits():
    api = api_with()
    async with running_console(api) as h:
        await open_settings(h)
        await h.wait_until(lambda: h.enabled("btn-save-trade_notional_usdt"), "可保存")
        h.element("cfg-input-trade_notional_usdt").set_value("12")
        h.click("btn-save-trade_notional_usdt")
        await confirm_dialog_opened(h)
        assert h.text("cfg-confirm-title") == "确认修改 trade_notional_usdt"
        assert h.text("cfg-confirm-change") == "原值 10 → 新值 12"
        assert h.text("cfg-confirm-applies") == "生效：引擎下一轮起生效"
        assert h.text("cfg-confirm-mode") == "引擎当前模式：演练"
        assert "dmr-eng-live-warning" not in h.element("cfg-confirm-mode").classes  # 演练不用危险色
        assert h.text("cfg-confirm-estimate-0") == "估算：每笔新开仓名义 12 USDT；按名额上限 30 个满额约 360.00 USDT 名义"
        assert h.element("cfg-confirm-submit").text == "确认保存"
        assert api.puts_to("trade_notional_usdt") == []  # 确认之前不提交
        h.click("cfg-confirm-cancel")
        await h.wait_text("cfg-msg-trade_notional_usdt", "已取消，没有提交")
        await asyncio.sleep(0.1)
        assert api.puts_to("trade_notional_usdt") == []
        h.click("btn-save-trade_notional_usdt")
        await confirm_dialog_opened(h)
        h.click("cfg-confirm-submit")
        await h.wait_until(lambda: api.puts_to("trade_notional_usdt"), "确认后提交")
        assert [b["value"] for b in api.puts_to("trade_notional_usdt")] == ["12"]
        await h.wait_text("cfg-msg-trade_notional_usdt", "已保存：立即生效")
        # 再改一次：确认框的原值是刚保存的现值（不是进页面时的值）
        h.element("cfg-input-trade_notional_usdt").set_value("13")
        h.click("btn-save-trade_notional_usdt")
        await confirm_dialog_opened(h)
        assert h.text("cfg-confirm-change") == "原值 12 → 新值 13"
        h.click("cfg-confirm-cancel")
        await h.wait_text("cfg-msg-trade_notional_usdt", "已取消，没有提交")
        assert [b["value"] for b in api.puts_to("trade_notional_usdt")] == ["12"]


async def test_clearing_a_confirm_key_also_asks_first():
    api = api_with()
    async with running_console(api) as h:
        await open_settings(h)
        await h.wait_until(lambda: h.enabled("btn-clear-engine_capital_usdt"), "「清空」可点")
        h.click("btn-clear-engine_capital_usdt")
        await confirm_dialog_opened(h)
        assert h.text("cfg-confirm-change") == "原值 500 → 新值 未设置"
        assert h.element("cfg-confirm-submit").text == "确认清空"
        assert h.text("cfg-confirm-estimate-0") == "估算：总资金 全部权益 1,000.00 × 10 倍 ≈ 10,000.00 USDT 名义上限"
        h.click("cfg-confirm-cancel")
        await h.wait_text("cfg-msg-engine_capital_usdt", "已取消，没有提交")
        assert api.puts_to("engine_capital_usdt") == []
        h.click("btn-clear-engine_capital_usdt")
        await confirm_dialog_opened(h)
        h.click("cfg-confirm-submit")
        await h.wait_until(lambda: api.puts_to("engine_capital_usdt"), "确认后提交清空")
        assert api.puts_to("engine_capital_usdt")[0]["value"] is None


async def test_live_mode_shows_the_engine_mode_in_the_danger_colour_and_keys_outside_the_list_do_not_ask():
    state = make_engine_state(seat=SEAT_MINE, allowed=allowed_all(), engine={"mode": "live"})
    api = api_with(state)
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "真实", "真实模式的外壳")
        await h.goto("/settings", "cfg-list")
        await h.wait_until(lambda: h.has("btn-save-timeframe_short") and h.enabled("btn-save-timeframe_short"), "可保存")
        h.click("btn-save-timeframe_short")
        await confirm_dialog_opened(h)
        assert h.text("cfg-confirm-mode") == "引擎当前模式：真实"
        assert "dmr-eng-live-warning" in h.element("cfg-confirm-mode").classes
        assert h.text("cfg-confirm-estimate-0") == "估算：没有持仓的币下一轮起用新周期，有持仓的币平仓后才换"
        h.click("cfg-confirm-submit")
        await h.wait_until(lambda: api.puts_to("timeframe_short"), "确认后提交")
        # 「真实模式确认」由是改否：不在 CONFIRM_KEYS 里，也不要口令，直接提交（现有行为不变）
        api.set("config", [*(item for item in config_with_extras() if item["key"] != "engine_live_confirm"),
                           config_item("engine_live_confirm", True, group="引擎", effective=True)])
        h.click("btn-settings-refresh")
        await h.wait_until(lambda: h.has("cfg-input-engine_live_confirm") and h.element("cfg-input-engine_live_confirm").value is True,
                           "清单重建")
        h.element("cfg-input-engine_live_confirm").set_value(False)
        await h.wait_until(lambda: h.enabled("btn-save-engine_live_confirm"), "可保存")
        h.click("btn-save-engine_live_confirm")
        await h.wait_until(lambda: api.puts_to("engine_live_confirm"), "直接提交")
        assert not h.has("cfg-confirm-dialog") and api.posts_to("/auth/reauth") == []


async def test_changing_the_global_notional_with_a_per_symbol_table_says_those_symbols_do_not_follow():
    state = make_engine_state(seat=SEAT_MINE, allowed=allowed_all(),
                              engine={"bridge": {"effective": {"trade_notional_by_symbol": {"LTCUSDT": 20.0}}}})
    api = api_with(state)
    async with running_console(api) as h:
        await open_settings(h)
        await h.wait_until(lambda: h.enabled("btn-save-trade_notional_usdt"), "可保存")
        h.element("cfg-input-trade_notional_usdt").set_value("12")
        h.click("btn-save-trade_notional_usdt")
        await confirm_dialog_opened(h)
        assert h.text("cfg-confirm-estimate-0") == "估算：按名额上限 30 个、取生效金额最大的 30 个币，满额约 368.00 USDT 名义"
        assert h.text("cfg-confirm-estimate-1") == "单独设置了金额的 1 个币不跟着变（最高 20 USDT）"
        h.click("cfg-confirm-cancel")
        await h.wait_text("cfg-msg-trade_notional_usdt", "已取消，没有提交")


# ------------------------------------------------------------------ 可空的布尔项（I-M2）

async def test_nullable_bool_is_a_three_way_select_and_saving_unchanged_submits_null():
    api = api_with()
    async with running_console(api) as h:
        await open_settings(h)
        await h.wait_until(lambda: h.has("cfg-input-engine_expected_multi_assets")
                           and h.enabled("btn-save-engine_expected_multi_assets"), "三选一下拉可用")
        field = h.element("cfg-input-engine_expected_multi_assets")
        assert list(field.options.values()) == ["未设（只记录）", "是", "否"]
        assert field.options[field.value] == "未设（只记录）"
        assert h.text("cfg-current-engine_expected_multi_assets") == "未设（只记录）"
        assert not h.has("cfg-unsaved-engine_expected_multi_assets")
        h.click("btn-save-engine_expected_multi_assets")  # 不改动直接保存
        await confirm_dialog_opened(h)
        assert h.text("cfg-confirm-change") == "原值 未设（只记录） → 新值 未设（只记录）"
        assert h.text("cfg-confirm-estimate-0") == "估算：填了以后，交易所设置不符或读不到的币不再新开仓；留空只记录展示"
        h.click("cfg-confirm-submit")
        await h.wait_until(lambda: api.puts_to("engine_expected_multi_assets"), "提交")
        assert api.puts_to("engine_expected_multi_assets")[0]["value"] is None  # 是 null，不是 False
        await h.wait_text("cfg-current-engine_expected_multi_assets", "未设（只记录）")
        # 选「否」再保存：提交 False
        field.set_value("no")
        await h.wait_until(lambda: h.has("cfg-unsaved-engine_expected_multi_assets"), "显示未保存")
        h.click("btn-save-engine_expected_multi_assets")
        await confirm_dialog_opened(h)
        assert h.text("cfg-confirm-change") == "原值 未设（只记录） → 新值 否"
        h.click("cfg-confirm-submit")
        await h.wait_until(lambda: len(api.puts_to("engine_expected_multi_assets")) == 2, "第二次提交")
        assert api.puts_to("engine_expected_multi_assets")[1]["value"] is False


# ------------------------------------------------------------------ 真实模式确认的口令框（C-2 第 5 条）

async def test_live_confirm_box_cannot_be_submitted_without_ticking_i_understand():
    api = api_with()
    api.set("POST /auth/reauth", {"op_id": None, "status": "succeeded", "result": {"reauth_valid_until_ms": START_MS + 300_000}})
    async with running_console(api) as h:
        await open_settings(h)
        h.element("cfg-input-engine_live_confirm").set_value(True)
        h.click("btn-save-engine_live_confirm")
        await h.wait_until(lambda: h.has("cfg-reauth-password"), "口令框")
        assert h.text("cfg-reauth-danger") == "将用真实资金按原策略自动下单"
        assert "dmr-eng-live-warning" in h.element("cfg-reauth-danger").classes
        assert h.text("cfg-reauth-summary") == ("参数：单笔 10 USDT · 投入资金 全部权益 · 总杠杆上限 10 倍 · 名额 30 · "
                                                "模型 模型 1 · 完全自动化量化交易")
        assert h.text("cfg-reauth-after") == "确认之后，还要项目负责人在服务器上把引擎改成真实模式启动、重启引擎，再按「启动」"
        assert h.element("cfg-reauth-ack").text == "我已知晓" and h.element("cfg-reauth-ack").value is False
        h.type("cfg-reauth-password", "pw-admin")
        assert not h.enabled("cfg-reauth-confirm")  # 不勾不能确认
        h.click("cfg-reauth-confirm")
        await asyncio.sleep(0.2)
        assert api.posts_to("/auth/reauth") == [] and api.puts_to("engine_live_confirm") == []
        h.element("cfg-reauth-ack").set_value(True)
        await h.wait_until(lambda: h.enabled("cfg-reauth-confirm"), "勾了才能确认")
        h.element("cfg-reauth-ack").set_value(False)
        await h.wait_until(lambda: not h.enabled("cfg-reauth-confirm"), "取消勾选又禁用")
        h.element("cfg-reauth-ack").set_value(True)
        await h.wait_until(lambda: h.enabled("cfg-reauth-confirm"), "再勾上")
        h.click("cfg-reauth-confirm")
        await h.wait_until(lambda: api.puts_to("engine_live_confirm"), "口令通过后提交")
        assert api.posts_to("/auth/reauth") == [{"password": "pw-admin"}]
        assert api.puts_to("engine_live_confirm")[0]["value"] is True


# ------------------------------------------------------------------ 启动框（C-3）

async def test_start_dialog_in_dry_run_has_the_mode_badge_and_says_no_password_is_needed():
    api = engine_api()
    async with running_console(api) as h:
        await login_engine(h)
        await open_dialog(h, "btn-start", "dlg-start")
        assert h.text("start-engine-mode-text") == "引擎当前模式：演练"
        assert "dmr-badge--warn" in h.element("start-engine-mode").classes
        assert h.text("start-dry-note") == "演练不需要口令"
        assert not h.has("start-live-summary") and not h.has("start-live-unconfirmed")
        assert "dmr-btn-danger" not in h.element("start-confirm").classes
        body = [e.id for e in h.element("dlg-start").descendants()]
        assert body.index(h.element("start-engine-mode").id) < body.index(h.element("start-password").id)  # 徽标在最上面


async def test_start_dialog_in_live_mode_lists_the_parameters_warns_when_unconfirmed_and_is_dangerous():
    state = make_engine_state(seat=SEAT_MINE, allowed=allowed_all(), engine={"mode": "live"})
    api = engine_api(state)
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "真实", "真实模式的外壳")
        await open_dialog(h, "btn-start", "dlg-start")
        assert h.text("start-engine-mode-text") == "引擎当前模式：真实"
        assert "dmr-badge--danger" in h.element("start-engine-mode").classes
        assert h.text("start-live-summary").startswith("参数：单笔 10 USDT · 投入资金 全部权益 · 总杠杆上限 10 倍 · 名额 30")
        assert h.text("start-live-unconfirmed") == "真实模式确认现在是「否」：每一笔开仓都会被拒绝（live_not_confirmed）"
        assert "dmr-btn-danger" in h.element("start-confirm").classes
        assert not h.has("start-dry-note")


async def test_start_dialog_in_live_mode_with_live_confirmed_has_no_warning():
    state = make_engine_state(seat=SEAT_MINE, allowed=allowed_all(),
                              engine={"mode": "live", "bridge": {"effective": {"live_confirm": True}}})
    async with running_console(engine_api(state)) as h:
        await h.login()
        await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "真实", "真实模式的外壳")
        await open_dialog(h, "btn-start", "dlg-start")
        assert h.has("start-live-summary") and not h.has("start-live-unconfirmed")
        assert "dmr-btn-danger" in h.element("start-confirm").classes


async def test_default_mode_start_dialog_is_unchanged():
    api = FakeKernelClient()
    api.set("state", ops_state())
    async with running_console(api) as h:
        await h.login()
        await open_dialog(h, "btn-start", "dlg-start")
        assert not h.has("start-engine-mode") and not h.has("start-dry-note") and not h.has("start-live-summary")
        assert "dmr-btn-danger" not in h.element("start-confirm").classes


# ------------------------------------------------------------------ 投资人（DEC-20261204-01）

async def test_investor_can_edit_the_per_symbol_table_through_the_confirm_box_and_developer_only_rows_stay_disabled():
    state = make_engine_state(seat=SEAT_MINE, allowed=allowed_all(),
                              me={"operator": "inv1", "role": "investor", "role_label": "投资人", "role_stored": "investor"})
    api = api_with(state)
    async with running_console(api) as h:
        await login_engine(h)
        await h.goto("/settings", "cfg-list")
        await h.wait_until(lambda: h.has("btn-save-trade_notional_by_symbol") and h.enabled("btn-save-trade_notional_by_symbol"),
                           "单币种金额投资人可改")
        assert not h.enabled("cfg-input-engine_expected_leverage_max") and not h.enabled("btn-save-engine_expected_leverage_max")
        assert h.text("cfg-readonly-engine_expected_leverage_max") == "只有项目总开发师能改"
        assert not h.enabled("cfg-input-engine_expected_multi_assets")  # 三选一下拉同样置灰
        h.element("cfg-input-trade_notional_by_symbol").set_value("LTC=20")
        h.click("btn-save-trade_notional_by_symbol")
        await h.wait_text("cfg-msg-trade_notional_by_symbol",
                          "trade_notional_by_symbol：LTC 不是交易所合约代码（要以 USDT 结尾，例如 LTCUSDT）")
        assert not h.has("cfg-confirm-dialog") and api.puts_to("trade_notional_by_symbol") == []  # 写法不对：不弹框、不提交
        h.element("cfg-input-trade_notional_by_symbol").set_value("ltcusdt=25\nETHUSDT=15")
        h.click("btn-save-trade_notional_by_symbol")
        await confirm_dialog_opened(h)
        assert h.text("cfg-confirm-change") == "原值 LTCUSDT=20 → 新值 ETHUSDT=15, LTCUSDT=25"
        assert h.text("cfg-confirm-estimate-0") == "估算：共 2 个币单独设置，最高 25 USDT"
        h.click("cfg-confirm-submit")
        await h.wait_until(lambda: api.puts_to("trade_notional_by_symbol"), "提交")
        assert api.puts_to("trade_notional_by_symbol")[0]["value"] == {"LTCUSDT": "25", "ETHUSDT": "15"}

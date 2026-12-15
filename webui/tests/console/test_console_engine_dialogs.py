"""引擎模式的操作弹窗（P4 接口约定 §6.6，§9.1 C2）：「部分平仓」「平掉此仓」收到「进行中」后轮询到终态的各种文字
（C1-R6：轮询结果先取里层的 result）、90 秒还在进行中、持仓编号变了；一键全平成功但带警告的收尾、没有「中止」；
切换弹窗只列模型一、模型二，立即得到 ``unknown`` 时不说「已切换」。

页面跑在 NiceGUI 的用户模拟里（无浏览器、无网络），内核换成 ``console_kit`` 的假客户端。
"""
from __future__ import annotations

import asyncio

import pytest
from console_kit import START_MS, EngineFakeKernelClient, make_engine_state, make_position
from ui_kit import running_console

from dmr_console.client import KernelError

ENGINE_HEALTH = {"status": "ok", "env": "engine", "version": "0.1.0", "time_ms": START_MS}
SEAT_MINE = {"holder_session_id": "sess-1", "holder_operator": "admin", "lease_until_ms": None, "mine": True}
ALL_OPS = ("start", "stop", "switch", "switch_confirm", "switch_cancel", "partial_close", "close_one", "close_all", "abort")
PREVIEW = {"position_id": 1, "position_version": 3, "live_qty": "0.010", "close_qty": "0.005", "remaining_qty": "0.005",
           "remaining_notional": "300", "min_notional": "100", "mark_price": "60100", "warnings": []}
RUNNING = {"op_id": "x", "status": "running", "result": {"status": "running"}}
CA_PREVIEW = {"scope": "all_managed", "model_version": 12,
              "included": [{"id": 1, "symbol": "BTCUSDT", "side": "LONG", "qty": "0.010"}], "excluded": [], "mixed_included": []}
SW_PREVIEW = {"model_version": 12, "current": {"active": "m1", "gate": "stopped"}, "counts_by_ownership": {"strategy": 1},
              "open_orders": [], "expires_ms": 1, "notes": []}


def engine_api() -> EngineFakeKernelClient:
    allowed = {k: {"allowed": True, "reason": "", "needs_live_read": False, "note": ""} for k in ALL_OPS}
    api = EngineFakeKernelClient()
    api.set("health", ENGINE_HEALTH)
    api.set("state", make_engine_state(seat=SEAT_MINE, allowed=allowed))
    api.set("positions", [make_position(id=1)])
    api.set("POST /ops/partial_close/preview", {"op_id": None, "status": "succeeded", "result": PREVIEW})
    return api


def script_operation(api, final: dict, *, running_polls: int = 2) -> None:
    """``GET /operations/{op_id}``：前几次 running，之后一直回 ``final``（整条操作记录：结果在里层的 result）。"""
    seen = {"n": 0}

    def answer(op_id):
        seen["n"] += 1
        if seen["n"] <= running_polls:
            return {"op_id": op_id, "status": "running", "result": None}
        return {"op_id": op_id, **final}

    api.set("GET /operations", answer)


async def open_positions(h) -> None:
    await h.login()
    await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "演练", "引擎模式的外壳")
    await h.goto("/positions", "group-strategy")
    await h.wait_until(lambda: h.has("btn-partial-1") and h.enabled("btn-partial-1"), "行内按钮可点")


async def partial_confirm(h) -> None:
    h.click("btn-partial-1")
    await h.wait_until(lambda: h.has("partial-ratio-50"), "部分平仓弹窗")
    h.click("partial-ratio-50")
    await h.wait_until(lambda: h.enabled("partial-confirm"), "可确认")
    h.click("partial-confirm")


async def close_one_confirm(h) -> None:
    h.click("btn-closeone-1")
    await h.wait_until(lambda: h.has("closeone-confirm"), "平掉此仓弹窗")
    h.click("closeone-confirm")


def warnings_of(h, marker: str) -> list[str]:
    return [e.text for e in h.element(marker).descendants() if getattr(e, "tag", "") == "li"]


# ------------------------------------------------------------------ 部分平仓、平掉此仓：进行中 → 轮询到终态

async def test_partial_close_running_then_polled_to_partial_success_shows_the_remaining_amount():
    api = engine_api()
    api.set("POST /ops/partial_close/confirm", RUNNING)
    script_operation(api, {"status": "succeeded", "result": {"position_closed": False, "remaining_amount": "0.005",
                                                             "outcome": "closed", "intent_id": None, "filled_qty": None}})
    async with running_console(api) as h:
        await open_positions(h)
        await partial_confirm(h)
        await h.wait_text("partial-message", "指令已交给引擎，进行中……")
        await h.wait_text("partial-message", "已部分平仓，剩余 0.005")
        assert "dmr-result-ok" in h.element("partial-message").classes
        assert ("/ops/partial_close/confirm", 8.0) in api.post_timeouts  # 引擎模式：操作请求的总时限放宽到 8 秒
        calls = len(api.calls_of("GET /operations"))
        await asyncio.sleep(0.3)
        assert len(api.calls_of("GET /operations")) == calls  # 到终态后不再轮询
        assert "0" not in h.text("partial-message").replace("0.005", "")  # intent_id、filled_qty 不写成 0


async def test_partial_close_polled_to_fully_closed():
    api = engine_api()
    api.set("POST /ops/partial_close/confirm", RUNNING)
    script_operation(api, {"status": "succeeded", "result": {"position_closed": True, "remaining_amount": "0"}})
    async with running_console(api) as h:
        await open_positions(h)
        await partial_confirm(h)
        await h.wait_text("partial-message", "已全部平掉")


@pytest.mark.parametrize("final,expected,kind", [
    ({"status": "succeeded", "result": {"position_closed": True, "outcome": "closed"}}, "已平仓", "dmr-result-ok"),
    ({"status": "succeeded", "result": {"position_closed": True, "outcome": "closed_externally"}}, "这笔仓已经不在了",
     "dmr-result-ok"),
    ({"status": "succeeded", "result": {"position_closed": None}}, "已执行，请到持仓页核对", "dmr-result-ok"),
    ({"status": "failed", "result": {"message": "引擎回执：交易所拒单 -2019"}}, "引擎回执：交易所拒单 -2019", "dmr-result-refused"),
    ({"status": "unknown", "result": {"reason": "回执超时"}}, "结果未知：请到持仓页和 Binance 页面核对（回执超时）",
     "dmr-result-unknown"),
    ({"status": "aborted", "result": {}}, "结果未知：请到持仓页和 Binance 页面核对", "dmr-result-unknown"),
])
async def test_close_one_running_then_polled_to_each_ending(final, expected, kind):
    api = engine_api()
    api.set("POST /ops/close_one", RUNNING)
    script_operation(api, final)
    async with running_console(api) as h:
        await open_positions(h)
        await close_one_confirm(h)
        await h.wait_text("closeone-message", expected)
        assert kind in h.element("closeone-message").classes


async def test_close_one_success_with_engine_warnings_lists_them_in_warn_tone():
    api = engine_api()
    api.set("POST /ops/close_one", {"op_id": "x", "status": "succeeded",
                                    "result": {"position_closed": True, "outcome": "closed",
                                               "warnings": ["stop_cancel_failed BTCUSDT"]}})
    async with running_console(api) as h:
        await open_positions(h)
        await close_one_confirm(h)
        await h.wait_text("closeone-message", "已平仓")
        assert "dmr-eng-result-warn" in h.element("closeone-message").classes
        assert "dmr-result-ok" not in h.element("closeone-message").classes
        assert warnings_of(h, "closeone-warnings") == ["stop_cancel_failed BTCUSDT"]  # 引擎原文，不翻译


async def test_close_one_still_running_after_90_seconds_says_so_and_stops_polling():
    api = engine_api()
    api.set("POST /ops/close_one", RUNNING)
    script_operation(api, {"status": "succeeded", "result": {}}, running_polls=10_000)
    async with running_console(api) as h:
        await open_positions(h)
        await close_one_confirm(h)
        await h.wait_text("closeone-message", "指令已交给引擎，进行中……")
        await h.wait_until(lambda: len(api.calls_of("GET /operations")) >= 2, "在轮询")
        h.advance(91)
        await h.wait_text("closeone-message", "还在等引擎处理，请稍后到操作日志看结果")
        calls = len(api.calls_of("GET /operations"))
        await asyncio.sleep(0.3)
        assert len(api.calls_of("GET /operations")) == calls


async def test_close_one_on_a_position_whose_id_changed_says_refreshed_and_refetches():
    api = engine_api()
    api.set("POST /ops/close_one", KernelError(404, "not_found", "持仓不存在"))
    async with running_console(api) as h:
        await open_positions(h)
        before = len(api.calls_of("positions"))
        await close_one_confirm(h)
        await h.wait_text("closeone-message", "持仓已变化，已刷新")
        await h.wait_until(lambda: len(api.calls_of("positions")) > before, "重拉持仓")


async def test_partial_preview_on_a_position_whose_id_changed_says_refreshed_and_refetches():
    api = engine_api()
    api.set("POST /ops/partial_close/preview", KernelError(404, "not_found", "持仓不存在"))
    async with running_console(api) as h:
        await open_positions(h)
        before = len(api.calls_of("positions"))
        h.click("btn-partial-1")
        await h.wait_until(lambda: h.has("partial-ratio-50"), "部分平仓弹窗")
        h.click("partial-ratio-50")
        await h.wait_text("partial-message", "持仓已变化，已刷新")
        await h.wait_until(lambda: len(api.calls_of("positions")) > before, "重拉持仓")
        assert not h.enabled("partial-confirm")


async def test_closing_the_dialog_stops_polling():
    api = engine_api()
    api.set("POST /ops/close_one", RUNNING)
    script_operation(api, {"status": "succeeded", "result": {}}, running_polls=10_000)
    async with running_console(api) as h:
        await open_positions(h)
        await close_one_confirm(h)
        await h.wait_until(lambda: len(api.calls_of("GET /operations")) >= 2, "在轮询")
        h.click("dlg-close")
        await asyncio.sleep(0.1)
        calls = len(api.calls_of("GET /operations"))
        await asyncio.sleep(0.3)
        assert len(api.calls_of("GET /operations")) == calls


# ------------------------------------------------------------------ 一键全平

async def open_close_all_and_confirm(h) -> None:
    await h.login()
    await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "演练", "引擎模式的外壳")
    await h.wait_until(lambda: h.enabled("btn-close_all"), "一键全平可点")
    h.click("btn-close_all")
    await h.wait_until(lambda: h.has("dlg-close-all"), "一键全平弹窗")
    h.click("ca-scope-all_managed")
    await h.wait_until(lambda: "BTCUSDT" in [r["symbol"] for r in h.rows_of_table("ca-included-table")], "包含列表")
    h.type("ca-password", "pw-admin")
    await h.wait_until(lambda: h.enabled("ca-confirm"), "可确认")
    h.click("ca-confirm")


WARNED = {"status": "ok", "warnings": ["account_positions_unreadable", "BTCUSDT: exchange_remainder_untracked 0.001",
                                       "something_else_from_engine"],
          "per_position": [{"position_id": None, "symbol": "BTCUSDT", "side": "LONG", "result": "closed", "detail": "",
                            "remaining_amount": "0.001"},
                           {"position_id": None, "symbol": "SOLUSDT", "side": "SHORT", "result": "skipped",
                            "detail": "no_engine_record"}]}


async def test_close_all_success_with_warnings_ends_in_warn_tone_and_lists_the_warnings_in_chinese_where_known():
    api = engine_api()
    api.set("POST /ops/close_all/preview", {"op_id": None, "status": "succeeded", "result": CA_PREVIEW})
    api.set("POST /ops/close_all/confirm", RUNNING)
    script_operation(api, {"status": "succeeded", "per_position": WARNED["per_position"], "result": WARNED})
    async with running_console(api) as h:
        await open_close_all_and_confirm(h)
        await h.wait_text("ca-message", "引擎已执行，但带有警告，请到持仓页和 Binance 页面核对")
        assert "dmr-eng-result-warn" in h.element("ca-message").classes
        assert warnings_of(h, "ca-warnings") == [
            "平完之后没能读到账户持仓：账户里有没有引擎没记录的仓，不知道",
            "BTCUSDT 下了平仓单，交易所上还剩 0.001",
            "something_else_from_engine",
        ]
        rows = h.rows_of_table("ca-results")
        assert [r["key"] for r in rows] == ["BTCUSDT-多 LONG-0", "SOLUSDT-空 SHORT-1"]  # position_id 是空也照常显示
        assert "交易所上还剩 0.001" in rows[0]["detail"]
        assert rows[1]["detail"] == "账户里有、引擎没有记录：没有动它，请在 Binance 页面处理"
        assert not h.has("ca-abort")  # 引擎模式不显示「中止」


async def test_close_all_immediate_success_with_a_warning_is_not_shown_as_plain_success():
    api = engine_api()
    api.set("POST /ops/close_all/preview", {"op_id": None, "status": "succeeded", "result": CA_PREVIEW})
    api.set("POST /ops/close_all/confirm", {"op_id": "x", "status": "succeeded",
                                            "result": {"status": "ok", "warnings": ["account_positions_unreadable"],
                                                       "per_position": []}})
    async with running_console(api) as h:
        await open_close_all_and_confirm(h)
        await h.wait_text("ca-message", "引擎已执行，但带有警告，请到持仓页和 Binance 页面核对")
        assert warnings_of(h, "ca-warnings") == ["平完之后没能读到账户持仓：账户里有没有引擎没记录的仓，不知道"]


async def test_close_all_success_without_warnings_keeps_the_plain_ending():
    api = engine_api()
    api.set("POST /ops/close_all/preview", {"op_id": None, "status": "succeeded", "result": CA_PREVIEW})
    api.set("POST /ops/close_all/confirm", {"op_id": "x", "status": "succeeded", "result": {"status": "ok", "per_position": []}})
    async with running_console(api) as h:
        await open_close_all_and_confirm(h)
        await h.wait_text("ca-progress", "完成：succeeded")
        assert h.text("ca-message") == ""
        assert not h.has("ca-warnings")


# ------------------------------------------------------------------ 切换

async def open_switch(h) -> None:
    await h.login()
    await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "演练", "引擎模式的外壳")
    await h.wait_until(lambda: h.enabled("btn-switch"), "切换可点")
    h.click("btn-switch")
    await h.wait_until(lambda: h.has("sw-target-m1"), "切换弹窗")


async def test_switch_lists_only_model_one_and_two():
    async with running_console(engine_api()) as h:
        await open_switch(h)
        assert h.has("sw-target-m1") and h.has("sw-target-m2")
        assert not h.has("sw-target-m3")


async def test_switch_that_immediately_answers_unknown_does_not_say_switched():
    api = engine_api()
    api.set("POST /ops/switch/preview", {"op_id": "x", "status": "succeeded", "result": SW_PREVIEW})
    api.set("POST /ops/switch/confirm", {"op_id": "x", "status": "succeeded",
                                         "result": {"status": "unknown", "active_model": "m1", "reason": "等引擎回执超时"}})
    async with running_console(api) as h:
        await open_switch(h)
        h.click("sw-target-m2")
        await h.wait_until(lambda: h.has("sw-mode-keep") and h.enabled("sw-mode-keep"), "选方式")
        h.click("sw-mode-keep")  # 保留规则的切换：内核 2 秒内就答出终态 unknown
        h.type("sw-password", "pw-admin")
        await h.wait_until(lambda: h.enabled("sw-confirm"), "可确认")
        h.click("sw-confirm")
        await h.wait_until(lambda: h.text("sw-message") != "", "切换结果")
        text = h.text("sw-message")
        assert text == "切换结果未知：引擎的模型可能已经变了，请看状态条的『生效模型』一格和操作日志（等引擎回执超时）"
        assert "已切换" not in text
        assert "dmr-result-unknown" in h.element("sw-message").classes


async def test_switch_keeping_rules_shows_waiting_for_the_engine_while_running():
    api = engine_api()
    api.set("POST /ops/switch/preview", {"op_id": "x", "status": "succeeded", "result": SW_PREVIEW})
    api.set("POST /ops/switch/confirm", {"op_id": "x", "status": "running", "result": {"status": "running"}})
    script_operation(api, {"status": "succeeded", "result": {"status": "succeeded", "active_model": "m2"}}, running_polls=10_000)
    async with running_console(api) as h:
        await open_switch(h)
        h.click("sw-target-m2")
        await h.wait_until(lambda: h.has("sw-mode-keep") and h.enabled("sw-mode-keep"), "选方式")
        h.click("sw-mode-keep")
        h.type("sw-password", "pw-admin")
        await h.wait_until(lambda: h.enabled("sw-confirm"), "可确认")
        h.click("sw-confirm")
        await h.wait_text("sw-progress", "切换进行中：等引擎回执")

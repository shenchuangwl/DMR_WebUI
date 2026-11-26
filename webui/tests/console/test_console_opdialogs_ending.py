"""P-18e：一键全平与模型切换弹窗的终态。

内核操作状态全集（OperationStatus）：accepted、running、succeeded、partial、failed、rejected、aborted、unknown。
只有 accepted、running 表示还没结束；其余都是终态，弹窗要停轮询、running 置 False、「中止」变灰，并写明结局：
partial、rejected、unknown 各有结束文字；succeeded、failed、aborted 保持原有「完成：…」写法。
"""
from __future__ import annotations

import asyncio

import pytest
from test_console_pages_ops import CA_PREVIEW, SW_PREVIEW, api_with, open_dialog
from ui_kit import running_console

from dmr_console.labels import MODEL_LABELS

RUNNING_POLLS = 2  # 先回两次 running，再回终态


def script_operation(api, final: dict) -> None:
    """``GET /operations/{op_id}``：前 RUNNING_POLLS 次 running（逐仓结果 0 条），之后一直回 ``final``。"""
    seen = {"n": 0}

    def answer(op_id):
        seen["n"] += 1
        if seen["n"] <= RUNNING_POLLS:
            return {"op_id": op_id, "status": "running", "per_position": [], "result": None}
        return {"op_id": op_id, **final}

    api.set("GET /operations", answer)


def poll_timers(h, dialog_marker: str) -> list:
    """弹窗里还在的计时器（取消后计时器循环退出、元素随即从父级移除）。"""
    from nicegui import ui

    return [e for e in h.element(dialog_marker).descendants() if isinstance(e, ui.timer)]


async def assert_polling_stopped(h, api, dialog_marker: str) -> None:
    await h.wait_until(lambda: not poll_timers(h, dialog_marker), "轮询计时器已取消")
    calls = len(api.calls_of("GET /operations"))
    await asyncio.sleep(0.3)  # tick_s=0.03：若还在轮询，这段时间会再查约 10 次
    assert len(api.calls_of("GET /operations")) == calls, "到终态后不应再查进度"


# ------------------------------------------------------------------ 一键全平

ROWS_PARTIAL = [
    {"position_id": 1, "symbol": "BTCUSDT", "side": "LONG", "result": "unknown", "detail": "订单还没到终态，转入后台继续回查"},
    {"position_id": 2, "symbol": "ETHUSDT", "side": "LONG", "result": "closed", "detail": "0.055/0.055"},
]
ROW_CLOSED = [{"position_id": 1, "symbol": "BTCUSDT", "side": "LONG", "result": "closed", "detail": ""}]


async def close_all_until_running(h) -> None:
    await h.login()
    await open_dialog(h, "btn-close_all", "dlg-close-all")
    h.click("ca-scope-all_managed")
    await h.wait_until(lambda: "BTCUSDT" in [r["symbol"] for r in h.rows_of_table("ca-included-table")], "包含列表")
    h.type("ca-password", "pw-admin")
    await h.wait_until(lambda: h.enabled("ca-confirm"), "可确认")
    h.click("ca-confirm")
    await h.wait_until(lambda: h.enabled("ca-abort"), "进行中：「中止」可点")
    assert h.text("ca-progress").startswith("进行中")
    assert len(poll_timers(h, "dlg-close-all")) == 1  # 进行中有一个轮询计时器


def close_all_api(final: dict):
    api = api_with()
    api.set("POST /ops/close_all/preview", {"op_id": None, "status": "succeeded", "result": CA_PREVIEW})
    api.set("POST /ops/close_all/confirm", {"op_id": "x", "status": "running", "result": {"status": "running"}})
    script_operation(api, final)
    return api


@pytest.mark.parametrize("final,expected,rows", [
    ({"status": "partial", "per_position": ROWS_PARTIAL,
      "result": {"per_position": ROWS_PARTIAL, "aborted": False, "timed_out": False}},
     "部分完成：逐仓结果共 2 条，未全部平掉，请到持仓页核对", 2),
    ({"status": "rejected", "per_position": None, "result": {"message": "已有别的批量操作在进行（操作锁 bulk_closing）"}},
     "被拒绝：已有别的批量操作在进行（操作锁 bulk_closing）", 0),
    ({"status": "unknown", "per_position": ROWS_PARTIAL[:1], "result": {}},
     "结果未知：请到持仓页与操作日志核对", 1),
])
async def test_close_all_ending_partial_rejected_unknown_stops_polling_and_greys_abort(final, expected, rows):
    api = close_all_api(final)
    async with running_console(api) as h:
        await close_all_until_running(h)
        await h.wait_text("ca-progress", expected)
        await assert_polling_stopped(h, api, "dlg-close-all")
        await h.wait_until(lambda: not h.enabled("ca-abort"), "「中止」置灰")
        assert not h.enabled("ca-confirm")  # 原有规则：口令已清空，不能直接再确认
        assert len(h.rows_of_table("ca-results")) == rows  # 结果表保留（partial 两行：未知 + 已平）
        assert h.text("ca-progress") == expected
        if rows == 2:
            assert [r["result"] for r in h.rows_of_table("ca-results")] == ["未知", "已平"]


@pytest.mark.parametrize("status", ["succeeded", "failed", "aborted"])
async def test_close_all_other_endings_keep_the_original_done_text(status):
    api = close_all_api({"status": status, "per_position": ROW_CLOSED, "result": {"per_position": ROW_CLOSED}})
    async with running_console(api) as h:
        await close_all_until_running(h)
        await h.wait_text("ca-progress", f"完成：{status}，逐仓结果共 1 条")
        await assert_polling_stopped(h, api, "dlg-close-all")
        await h.wait_until(lambda: not h.enabled("ca-abort"), "「中止」置灰")


async def test_close_all_accepted_is_still_in_progress():
    api = close_all_api({"status": "accepted", "per_position": [], "result": None})
    async with running_console(api) as h:
        await close_all_until_running(h)
        await h.wait_until(lambda: len(api.calls_of("GET /operations")) > RUNNING_POLLS + 3, "accepted 之后继续轮询")
        assert h.text("ca-progress").startswith("进行中") and h.enabled("ca-abort")
        assert len(poll_timers(h, "dlg-close-all")) == 1


# ------------------------------------------------------------------ 模型切换

def switch_api(final: dict):
    api = api_with()
    api.set("POST /ops/switch/preview", {"op_id": "x", "status": "succeeded", "result": SW_PREVIEW})
    api.set("POST /ops/switch/confirm", {"op_id": "x", "status": "running",
                                         "result": {"status": "running", "active_model": "m1", "gate": "stopped",
                                                    "detail": "先全部平仓，全部已平后再切换模型"}})
    script_operation(api, final)
    return api


async def switch_until_running(h) -> None:
    await h.login()
    await open_dialog(h, "btn-switch", "dlg-switch")
    h.click("sw-target-m3")
    await h.wait_until(lambda: h.has("sw-mode-close_all_first"), "预览出来")
    h.click("sw-mode-close_all_first")
    h.type("sw-password", "pw-admin")
    await h.wait_until(lambda: h.enabled("sw-confirm"), "可确认")
    h.click("sw-confirm")
    await h.wait_until(lambda: h.text("sw-progress") == "切换进行中：先全部平仓，再停旧模型", "进行中")
    assert len(poll_timers(h, "dlg-switch")) == 1


@pytest.mark.parametrize("final,expected", [
    ({"status": "rejected", "per_position": None,
      "result": {"status": "failed", "reason": "已有别的批量操作在进行", "active_model": "m1", "gate": "stopped"}},
     "切换被拒绝：已有别的批量操作在进行"),
    ({"status": "unknown", "per_position": None, "result": {}}, "切换结果未知：请到持仓页与操作日志核对"),
    ({"status": "succeeded", "per_position": ROW_CLOSED,
      "result": {"status": "succeeded", "active_model": "m3", "gate": "stopped", "detail": ""}},
     f"已切换到 {MODEL_LABELS['m3']}；开仓闸为已停止，需要时请重新启动"),
    ({"status": "failed", "per_position": ROWS_PARTIAL,
      "result": {"status": "failed", "reason": "一键全平没有全部完成，留在旧模型的已停止", "active_model": "m1", "gate": "stopped"}},
     f"切换失败，留在旧模型（{MODEL_LABELS['m1']}）：一键全平没有全部完成，留在旧模型的已停止"),
])
async def test_switch_ending_stops_polling_and_says_how_it_ended(final, expected):
    api = switch_api(final)
    async with running_console(api) as h:
        await switch_until_running(h)
        await h.wait_text("sw-message", expected)
        await assert_polling_stopped(h, api, "dlg-switch")
        await h.wait_until(lambda: h.enabled("sw-cancel"), "不再进行中：「取消切换」恢复可点")
        assert not h.enabled("sw-confirm")  # 已结束：不能再确认

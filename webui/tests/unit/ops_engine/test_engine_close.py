"""引擎模式的平掉此仓、部分平仓（``ops.close_one``、``ops.partial_close`` 的引擎分支），和它们共用的
``ops.common``：``run_engine_command``、``EngineTasks``、``engine_response``、``engine_position``。

内核不下单：写一条指令、等引擎的回执。不因为引擎链路状态拒绝；等不到回执记「结果未知」。
用真的账本、模型状态、操作登记、指令通道和读取器；引擎一侧是建在 ``tmp_path`` 里的假账本和假引擎。
"""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from dmr_kernel.core.types import OperationStatus, OperationType
from dmr_kernel.ops import close_one as close_one_module
from dmr_kernel.ops import common
from dmr_kernel.ops.common import EngineTasks, OpRejected, engine_response, run_engine_command, running_response
from engine_ops_kit import BRIEF_S, cid, engine_world, fail_writes

D = Decimal
COMMON_KEYS = {"engine", "command_op_id", "kind", "ack_status", "reason", "warnings", "mode", "finished_ms",
               "waited_ms", "message", "engine_link", "engine_link_reason"}
CLOSE_KEYS = COMMON_KEYS | {"outcome", "intent_id", "state", "filled_qty", "order_id", "remaining_amount", "position_closed"}
COMMAND_KEYS = ["op_id", "kind", "symbol", "side", "fraction", "model", "operator", "created_ms", "expires_ms"]
PREVIEW_KEYS = ["position_id", "position_version", "live_qty", "close_qty", "remaining_qty", "remaining_notional",
                "min_notional", "mark_price", "warnings"]
ROUNDING_NOTE = "实际平仓数量由引擎按交易所精度取整，以回执为准"
AFTER_WRITE_ERROR = ("内部错误（RuntimeError），详情见内核日志；指令已经写出，引擎可能照常执行，"
                     "请到持仓页和 Binance 页面核对；请先看持仓再操作")
DRY_NOTE = "演练模式：不发真实订单"


@pytest.fixture
def world(tmp_path):
    with engine_world(tmp_path) as built:
        yield built


@pytest.fixture
def slow(tmp_path):
    """同步等待很短的世界：指令晚回、不回时接口先答「进行中」。"""
    with engine_world(tmp_path, sync_wait_s=BRIEF_S) as built:
        yield built


def entry(result: str, *, symbol: str = "EULUSDT", side: str | None = "long", order_id: str | None = None,
          reason: str | None = None, remaining: float | None = None) -> dict:
    """回执逐仓明细里的一项（引擎的写法）。"""
    return {"symbol": symbol, "side": side, "result": result, "order_id": order_id, "reason": reason,
            "remaining_amount": remaining}


async def close(world, position_id: int, op_id: str = "close-1", *, version: int = 1, caller=None) -> dict:
    return await world.close_one.confirm(caller or world.cli(), op_id=op_id, position_id=position_id,
                                         position_version=version)


async def preview(world, position_id: int, *, caller=None, **kwargs) -> dict:
    return await world.partial.preview(caller or world.cli(), position_id=position_id, **kwargs)


async def partial(world, position_id: int, op_id: str = "part-1", *, version: int = 1, preview_qty="10",
                  close_qty="5", caller=None) -> dict:
    return await world.partial.confirm(caller or world.cli(), op_id=op_id, position_id=position_id,
                                       position_version=version, preview_qty=preview_qty, close_qty=close_qty)


# ====================================================================== 平掉此仓：回执的各种结局


async def test_close_one_writes_a_command_and_records_the_ack(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    fake = world.start_fake({"close_one": {"per_position": [entry("closed", order_id="77", remaining=0.0)],
                                           "warnings": ["EULUSDT: note"]}})

    response = await close(world, pid)

    assert response["op_id"] == "close-1" and response["status"] == "succeeded"
    result = response["result"]
    assert set(result) == CLOSE_KEYS
    assert result["engine"] is True and result["kind"] == "close_one" and result["command_op_id"] == "close-1"
    assert result["ack_status"] == "ok" and result["reason"] is None and result["warnings"] == ["EULUSDT: note"]
    assert result["mode"] == "dry" and result["finished_ms"] == world.clock.now_ms()
    assert isinstance(result["waited_ms"], int) and result["waited_ms"] >= 0
    assert result["message"] == "引擎已执行"
    assert result["engine_link"] == "ok" and result["engine_link_reason"] is None
    assert result["outcome"] == "closed" and result["state"] == "ok"
    assert result["intent_id"] is None and result["filled_qty"] is None
    assert result["order_id"] == "77" and result["remaining_amount"] == 0.0

    assert world.command_names() == ["000001-close-1.json"]
    command = world.sent()[0]
    assert list(command) == COMMAND_KEYS
    assert command == {"op_id": "close-1", "kind": "close_one", "symbol": "EULUSDT", "side": "long",
                       "fraction": None, "model": None, "operator": "cli", "created_ms": world.clock.now_ms(),
                       "expires_ms": world.clock.now_ms() + 55_000}
    assert fake.executed == ["close-1"]
    record = await world.op("close-1")
    assert record.op_type is OperationType.CLOSE_ONE and record.status is OperationStatus.SUCCEEDED
    assert record.scope == f"position:{pid}" and record.params == {"position_id": pid}
    assert record.state_version == 1
    await world.close()


@pytest.mark.parametrize("plan, status, outcome, message", [
    ({"status": "ok", "per_position": [entry("already_flat", reason="already_flat_local_state_cleaned", remaining=0.0)]},
     "succeeded", "closed_externally", "引擎已执行"),
    ({"status": "failed", "reason": "exchange_unreachable", "per_position": [entry("failed", reason="exchange_unreachable")]},
     "failed", "failed", "引擎没有执行成功：exchange_unreachable"),
    ({"status": "failed", "reason": "malformed"}, "failed", "failed", "引擎没有执行成功：malformed"),
    ({"status": "refused", "reason": "dry_only"}, "rejected", "failed", "引擎拒绝了这条指令：dry_only"),
    ({"status": "expired", "reason": "expired"}, "failed", "failed", "指令在引擎执行前已过期，没有执行"),
    ({"status": "partial", "reason": "some_positions_not_closed"}, "partial", "failed",
     "引擎只完成了一部分：some_positions_not_closed"),
    ({"status": "failed", "reason": "interrupted_outcome_unknown"}, "unknown", "unknown",
     "引擎执行时中断或出错，结果未知：interrupted_outcome_unknown；请到持仓页和 Binance 页面核对"),
    ({"status": "failed", "reason": "internal_error", "warnings": ["outcome_unknown: KeyError"]}, "unknown", "unknown",
     "引擎执行时中断或出错，结果未知：internal_error；请到持仓页和 Binance 页面核对"),
    ({"status": "failed", "reason": "close_order_not_submitted",
      "per_position": [entry("failed", reason="close_order_not_submitted", remaining=None)]}, "unknown", "unknown",
     "引擎执行时中断或出错，结果未知：close_order_not_submitted；请到持仓页和 Binance 页面核对"),
    ({"status": "failed", "reason": "close_order_not_submitted",
      "per_position": [entry("failed", reason="close_order_not_submitted", remaining=10.0)]}, "failed", "failed",
     "引擎没有执行成功：close_order_not_submitted"),
    ({"status": "weird"}, "unknown", "unknown", "引擎回执的状态不认识（weird），结果未知：请到持仓页和 Binance 页面核对"),
])
async def test_close_one_outcome_follows_the_ack(world, plan, status, outcome, message):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    world.start_fake({"close_one": plan})

    response = await close(world, pid)

    assert response["status"] == status
    result = response["result"]
    assert set(result) == CLOSE_KEYS
    assert result["outcome"] == outcome and result["message"] == message
    assert result["ack_status"] == plan["status"] and result["state"] == plan["status"]
    assert result["reason"] == plan.get("reason")
    assert (await world.op("close-1")).status.value == status
    assert len(world.sent()) == 1
    await world.close()


async def test_close_one_sends_the_side_in_engine_spelling_and_takes_no_cooldown(world):
    await world.begin()
    pid = world.position("TIA/USDT", "short", origin="claimed")
    world.start_fake({"close_one": {"per_position": [entry("closed", symbol="TIAUSDT", side="short")]}})

    response = await close(world, pid, caller=world.session(operator="bob"))

    assert response["status"] == "succeeded"
    command = world.sent()[0]
    assert command["symbol"] == "TIAUSDT" and command["side"] == "short" and command["operator"] == "bob"
    # 登记簿、协调者在引擎模式下都没有装配（这里是 None）：走到冷却、意图那几句就会抛错
    assert world.deps.registry is None and world.deps.coordinator is None
    await world.close()


# ====================================================================== 链路状态不拦平仓


async def test_command_is_written_while_the_link_is_lost_and_no_ack_means_unknown(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    world.lose_engine()
    assert (await world.facade.link())[0] == "lost"
    fake = world.start_fake({"close_one": {"silent": True}})
    world.deps.wait_s = 0.2

    response = await close(world, pid)

    assert response["status"] == "unknown"
    result = response["result"]
    assert result["engine_link"] == "lost" and "心跳" in result["engine_link_reason"]
    assert result["message"].startswith("等了 0.2 秒没有收到引擎回执，结果未知：请到持仓页和 Binance 页面核对（发指令时引擎心跳已")
    assert result["outcome"] == "unknown" and result["state"] == "no_ack"
    assert result["ack_status"] is None and result["mode"] is None and result["finished_ms"] is None
    assert result["order_id"] is None and result["remaining_amount"] is None
    assert world.command_names() == ["000001-close-1.json"]          # 指令照写，留在目录里等引擎

    # 之后回执到了：操作记录不再改（只能结束一次），监视发一条「晚到的回执」
    fake.script["close_one"] = {"per_position": [entry("closed")]}
    fake.poll_once()
    await world.watch.tick()
    assert (await world.op("close-1")).status is OperationStatus.UNKNOWN
    late = world.alerts("engine_late_ack")
    assert len(late) == 1 and "close-1" in late[0]["message"]
    await world.close()


async def test_a_lost_link_does_not_refuse_and_an_ack_still_decides(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    world.lose_engine()
    world.start_fake({"close_one": {"per_position": [entry("closed")]}})

    response = await close(world, pid)

    assert response["status"] == "succeeded"                         # 心跳线程卡住而指令线程还活着：照常执行
    assert response["result"]["engine_link"] == "lost" and response["result"]["outcome"] == "closed"
    await world.close()


async def test_no_ack_with_a_good_link_says_nothing_about_the_link(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    world.deps.wait_s = 0.15                                          # 没有引擎在读指令

    response = await close(world, pid)

    assert response["status"] == "unknown"
    assert response["result"]["message"] == "等了 0.15 秒没有收到引擎回执，结果未知：请到持仓页和 Binance 页面核对"
    assert response["result"]["engine_link"] == "ok"


# ====================================================================== 准入被拒：不占操作号，不写指令


async def test_unreadable_ledger_answers_503_takes_no_op_id_and_writes_no_command(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    world.hide_ledger()

    with pytest.raises(OpRejected) as caught:
        await close(world, pid)
    assert caught.value.status == 503 and caught.value.code == "unavailable"
    assert caught.value.message == ("读不到引擎账本（pointer_missing），找不到这笔持仓；"
                                    "需要马上平仓请用「一键全平」或在 Binance 页面上操作")
    with pytest.raises(OpRejected) as confirm:
        await partial(world, pid)
    assert confirm.value.status == 503
    with pytest.raises(OpRejected) as previewed:
        await preview(world, pid, ratio="0.5")
    assert previewed.value.status == 503

    assert await world.op("close-1") is None and await world.op("part-1") is None
    assert world.command_names() == []


async def test_missing_position_and_stale_version_are_refused(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long", version=4)

    with pytest.raises(OpRejected) as missing:
        await close(world, pid + 1)
    assert missing.value.status == 404 and missing.value.code == "not_found"
    assert missing.value.message == f"没有这个持仓（编号 {pid + 1}，或已平仓）"

    with pytest.raises(OpRejected) as stale:
        await close(world, pid, version=3)                            # 页面拿的是旧版本
    assert stale.value.status == 409 and stale.value.code == "stale_version"
    assert "请求基于 3，当前 4" in stale.value.message

    with pytest.raises(OpRejected) as seat:
        await close(world, pid, version=4, caller=world.session(seat=False))
    assert seat.value.code == "seat_required"

    assert await world.op("close-1") is None and world.command_names() == []


async def test_a_reopened_position_has_a_new_id_so_the_old_page_cannot_close_it(world):
    await world.begin()
    old = world.position("EUL/USDT", "long", entry_ms=1_796_000_000_000)
    world.engine_ledger.remove_position("EUL/USDT", "long")
    new = world.position("EUL/USDT", "long", entry_ms=1_796_000_600_000)   # 平掉再开：版本又从 1 数起

    assert new != old
    with pytest.raises(OpRejected) as caught:
        await close(world, old, version=1)
    assert caught.value.status == 404 and world.command_names() == []


# ====================================================================== 指令文件写不出去


async def test_unwritable_command_file_is_a_failure_and_frees_the_position(world, monkeypatch):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    fail_writes(monkeypatch, commands=True)

    response = await close(world, pid)

    assert response["status"] == "failed"
    result = response["result"]
    assert result["message"] == "指令文件写不进去（OSError），指令没有发出；需要马上平仓请在 Binance 页面上操作"
    assert result["command_op_id"] == "" and result["ack_status"] is None
    assert result["outcome"] == "failed" and result["state"] == "no_ack" and result["engine_link"] == "ok"
    assert world.command_names() == [] and world.temp_files() == []

    monkeypatch.undo()                                                # 磁盘恢复后，这个持仓可以再发一条
    world.start_fake({"close_one": {"per_position": [entry("closed")]}})
    again = await close(world, pid, "close-2")
    assert again["status"] == "succeeded" and len(world.sent()) == 1
    await world.close()


# ====================================================================== 2 秒规则


async def test_terminal_answer_when_the_ack_arrives_within_the_sync_wait(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    world.start_fake({"close_one": {"per_position": [entry("closed")]}})

    response = await close(world, pid)

    assert response["status"] == "succeeded" and response["result"]["outcome"] == "closed"
    assert world.progress("close-1") == ["running", "succeeded"]
    assert world.tasks.holder(f"position:{pid}") is None
    await world.close()


async def test_running_answer_first_when_the_ack_is_late_then_the_terminal_record(slow):
    world = slow
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    world.start_fake({"close_one": {"delay_s": 0.5, "per_position": [entry("closed", order_id="5")]}})

    response = await close(world, pid)

    assert response == running_response("close-1")
    assert response == {"op_id": "close-1", "status": "running", "result": {
        "status": "running", "message": "指令已写出，正在等引擎回执；结果看 operation 帧或 GET /operations/{op_id}"}}
    assert (await world.op("close-1")).status is OperationStatus.RUNNING     # GET /operations/{op_id}：进行中
    assert world.progress("close-1") == ["running"]
    assert world.tasks.holder(f"position:{pid}") == "close-1"

    record = await world.finished("close-1")                         # 后台任务继续等，回执到了记终态
    assert record.status is OperationStatus.SUCCEEDED
    assert record.result["outcome"] == "closed" and record.result["order_id"] == "5"
    assert world.progress("close-1") == ["running", "succeeded"]     # operation 帧两个
    assert engine_response(record)["status"] == "succeeded" and engine_response(record)["result"] == record.result
    await world.close()


async def test_resending_the_same_op_id_never_writes_a_second_command(slow):
    world = slow
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    world.start_fake({"close_one": {"delay_s": 0.5, "per_position": [entry("closed")]}})

    first = await close(world, pid)
    again = await close(world, pid, version=99)                      # 还在等：答「进行中」；重复的操作号先于版本校验
    assert first == again == running_response("close-1")
    assert world.command_names() == ["000001-close-1.json"]

    record = await world.finished("close-1")
    world.engine_ledger.remove_position("EUL/USDT", "long")          # 仓已经没有了：重发照样拿到第一次的结果
    world.clock.advance(1000)
    after = await close(world, pid)
    assert after["status"] == "succeeded" and after["result"] == record.result
    assert len(world.sent()) == 1 and world.progress("close-1") == ["running", "succeeded"]

    with pytest.raises(OpRejected) as caught:                        # 操作号不能换一种操作用
        await partial(world, pid, "close-1")
    assert caught.value.status == 422
    await world.close()


# ====================================================================== 同一个持仓上的互斥


async def test_another_close_or_partial_close_is_refused_while_a_command_is_waiting(slow):
    world = slow
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    other = world.position("TIA/USDT", "long")
    world.start_fake({"close-1": {"delay_s": 0.5, "per_position": [entry("closed")]},
                      "close_one": {"per_position": [entry("closed", symbol="TIAUSDT")]}})

    assert (await close(world, pid))["status"] == "running"

    with pytest.raises(OpRejected) as second:
        await close(world, pid, "close-2")
    assert second.value.status == 409 and second.value.code == "not_allowed"
    assert second.value.message == "这个持仓有一条平仓指令正在等引擎回执（操作 close-1），等它结束后再试"
    with pytest.raises(OpRejected) as third:
        await partial(world, pid, "part-1")
    assert third.value.status == 409 and "操作 close-1" in third.value.message
    assert await world.op("close-2") is None and await world.op("part-1") is None   # 不占操作号

    elsewhere = await close(world, other, "close-other")             # 别的持仓不受影响
    assert elsewhere["status"] in ("running", "succeeded")
    await world.finished("close-other")
    await world.finished("close-1")
    assert [command["op_id"] for command in world.sent()] == ["close-1", "close-other"]

    again = await close(world, pid, "close-3")                       # 那条指令结束之后可以再发
    assert again["status"] in ("running", "succeeded")
    await world.finished("close-3")
    await world.close()


async def test_simultaneous_close_and_partial_close_admit_exactly_one(slow):
    world = slow
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    world.rules.add("EULUSDT")
    world.start_fake({"close_one": {"delay_s": 0.4, "per_position": [entry("closed")]},
                      "partial_close": {"delay_s": 0.4, "per_position": [entry("partially_closed", remaining=5.0)]}})

    outcomes = await asyncio.gather(close(world, pid, "race-close"), partial(world, pid, "race-partial"),
                                    return_exceptions=True)

    refused = [item for item in outcomes if isinstance(item, OpRejected)]
    admitted = [item for item in outcomes if isinstance(item, dict)]
    assert len(refused) == 1 and len(admitted) == 1, outcomes
    assert refused[0].status == 409 and "正在等引擎回执" in refused[0].message
    assert world.command_names() == [f"000001-{admitted[0]['op_id']}.json"]   # 只有一条指令
    loser = "race-partial" if admitted[0]["op_id"] == "race-close" else "race-close"
    assert await world.op(loser) is None
    await world.finished(admitted[0]["op_id"])
    assert len(world.sent()) == 1
    await world.close()


# ====================================================================== 同一持仓有指令还在等引擎处理（R26）
#
# 内核重启之后，内存里「谁占着这个持仓」已经没有了，而上一条指令可能还在 control/commands/ 里等引擎取。


async def leave_command(world, op_id: str = "old-1", *, kind: str = "partial_close", symbol: str = "EULUSDT",
                        side: str = "long"):
    """桥接目录里留一条上一个内核进程写的指令（没有引擎在读，所以没有回执）。"""
    return await world.commands.send(op_id=op_id, kind=kind, operator="alice", wait_s=60, symbol=symbol, side=side,
                                     fraction=0.5 if kind == "partial_close" else None)


@pytest.mark.parametrize("pending_kind", ["partial_close", "close_one"])
async def test_close_and_partial_close_are_refused_while_a_command_for_the_position_is_pending(world, pending_kind):
    await world.begin()
    pid = world.position("EUL/USDT", "long", amount=10.0)
    world.rules.add("EULUSDT", step="1")
    sent = await leave_command(world, kind=pending_kind)
    assert sent.expires_ms == world.clock.now_ms() + 55_000

    with pytest.raises(OpRejected) as first:
        await partial(world, pid, "part-2")
    with pytest.raises(OpRejected) as second:
        await close(world, pid, "close-2")

    for caught in (first, second):
        assert caught.value.status == 409 and caught.value.code == "not_allowed"
        assert caught.value.message == ("这笔持仓有一条指令还在等引擎处理（操作号 old-1，最晚 2026-12-02 20:01:01 UTC 过期），"
                                        "请等它有结果后再操作")
    assert await world.op("part-2") is None and await world.op("close-2") is None    # 不占操作号
    assert world.command_names() == ["000001-old-1.json"]                            # 不写指令
    assert world.tasks.holder(f"position:{pid}") is None                             # 不占持仓


async def test_an_expired_pending_command_does_not_block(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    sent = await leave_command(world)
    world.clock.set(sent.expires_ms)                                  # 恰好到点：引擎还会执行，仍然挡
    world.engine_ledger.heartbeat(world.clock.now_ms())
    with pytest.raises(OpRejected):
        await close(world, pid, "close-2")

    world.clock.advance(1)                                            # 过期了：引擎不会再执行这一条
    world.start_fake({"close-3": {"per_position": [entry("closed")]}})
    response = await close(world, pid, "close-3")

    assert response["status"] == "succeeded"
    assert [command["op_id"] for command in world.sent()] == ["old-1", "close-3"]
    await world.close()


async def test_a_pending_command_with_an_ack_does_not_block(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    await leave_command(world)
    world.start_fake({"old-1": {"per_position": [entry("partially_closed", remaining=5.0)]}}, inline=False)
    world.fake.poll_once()                                            # 引擎处理了那一条：回执在了，文件进了 done/
    assert "old-1" in world.fake.acks
    world.fake.script["close_one"] = {"per_position": [entry("closed")]}

    response = await close(world, pid, "close-2")
    await world.finished("close-2")

    assert response["status"] in ("running", "succeeded")
    assert (await world.op("close-2")).status is OperationStatus.SUCCEEDED
    await world.close()


async def test_an_ack_already_written_but_not_yet_archived_does_not_block(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    await leave_command(world)
    (world.layout.acks / "old-1.json").write_text('{"op_id": "old-1", "status": "ok"}', encoding="utf-8")
    assert world.command_names() == ["000001-old-1.json"]             # 文件还在 commands/ 里
    world.deps.wait_s = 0.1

    response = await close(world, pid, "close-2")

    assert response["status"] == "unknown" and len(world.command_names()) == 2       # 受理了：指令写出去了


@pytest.mark.parametrize("left", [
    {"side": "short"},                                                # 同一个币的另一个方向
    {"symbol": "TIAUSDT"},                                            # 别的币
    {"kind": "close_all", "symbol": None, "side": None},              # 不是平掉此仓、部分平仓
    {"kind": "reset_symbol"},
])
async def test_pending_commands_for_something_else_do_not_block(world, left):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    await leave_command(world, **left)
    world.deps.wait_s = 0.1

    response = await close(world, pid, "close-2")

    assert response["status"] == "unknown"                            # 受理了（没有引擎在读，所以等不到回执）
    assert world.command_names() == ["000001-old-1.json", "000002-close-2.json"]


async def test_a_repeated_op_id_is_answered_before_the_pending_check(slow):
    world = slow
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    world.start_fake({"close_one": {"silent": True}})
    world.deps.wait_s = 30.0
    assert (await close(world, pid, "close-1"))["status"] == "running"
    await world.tasks.stop()                                          # 任务没了，指令还在目录里：就是重启之后的样子
    assert world.tasks.holder(f"position:{pid}") is None

    again = await close(world, pid, "close-1")                        # 同一个操作号：答第一次的记录，不是 409

    assert again == running_response("close-1")
    with pytest.raises(OpRejected) as other:                          # 换一个操作号：被自己留下的那一条挡住
        await close(world, pid, "close-2")
    assert other.value.status == 409 and "操作号 close-1" in other.value.message
    assert world.command_names() == ["000001-close-1.json"]
    await world.close()


async def test_an_unreadable_command_directory_does_not_block_and_is_only_logged(world, caplog):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    await leave_command(world)
    asked: list[dict] = []

    async def unreadable(**query):
        asked.append(query)
        raise PermissionError(13, "Permission denied")

    world.commands.pending = unreadable
    world.deps.wait_s = 0.1

    with caplog.at_level("ERROR", logger="dmr_kernel.ops.common"):
        response = await close(world, pid, "close-2")

    assert asked == [{"command_op_id": None, "symbol": "EULUSDT", "side": "long",
                      "kinds": ("close_one", "partial_close")}]      # 币种是原始代码、方向小写：和指令文件里的写法一样
    assert response["status"] == "unknown"                            # 受理了
    assert world.command_names() == ["000001-old-1.json", "000002-close-2.json"]
    assert any("读指令目录出错" in record.getMessage() for record in caplog.records)


# ====================================================================== EngineTasks


async def test_engine_tasks_guard_holder_spawn_settle_wait_and_stop():
    tasks = EngineTasks(sync_wait_s=0.05)
    assert tasks.guard("position:1") is tasks.guard("position:1")     # 同一个 key 永远是同一把锁
    assert tasks.guard("position:1") is not tasks.guard("position:2")
    assert tasks.holder("position:1") is None
    assert await tasks.settle("nobody") is True                       # 没有这个任务
    await tasks.wait("nobody")

    gate = asyncio.Event()

    async def work() -> str:
        await gate.wait()
        return "done"

    task = tasks.spawn("op-a", work(), key="position:1")
    assert tasks.holder("position:1") == "op-a" and tasks.holder("position:2") is None

    with pytest.raises(ValueError):                                   # key 被占着：程序错误
        tasks.spawn("op-b", work(), key="position:1")
    with pytest.raises(ValueError):                                   # 同一个操作号已有任务在跑
        tasks.spawn("op-a", work())
    free = tasks.spawn("op-c", work())                                # 不带 key 的任务不占任何名字
    assert tasks.holder("position:1") == "op-a"

    assert await tasks.settle("op-a") is False                        # 同步等待之内没结束
    assert not task.done()
    gate.set()
    await tasks.wait("op-a")
    await tasks.wait("op-c")
    assert task.result() == "done" and free.done()
    await asyncio.sleep(0)
    assert tasks.holder("position:1") is None                         # 结束后自己从表里去掉
    assert await tasks.settle("op-a") is True
    tasks.spawn("op-d", work(), key="position:1").cancel()            # 名字空出来了，可以再占


async def test_engine_tasks_swallow_task_errors_and_stop_cancels_everything(caplog):
    tasks = EngineTasks(sync_wait_s=5.0)

    async def boom() -> None:
        raise RuntimeError("坏了")

    tasks.spawn("op-x", boom(), key="k")
    assert await tasks.settle("op-x") is True                         # 任务里漏出的异常不往外抛，只记日志
    await asyncio.sleep(0)
    assert tasks.holder("k") is None
    assert any("op-x" in record.getMessage() for record in caplog.records)

    forever = asyncio.Event()
    cancelled: list[str] = []

    async def wait_forever(name: str) -> None:
        try:
            await forever.wait()
        except asyncio.CancelledError:
            cancelled.append(name)
            raise

    one, two = tasks.spawn("op-1", wait_forever("one"), key="a"), tasks.spawn("op-2", wait_forever("two"))
    await asyncio.sleep(0)
    await tasks.stop()
    assert one.cancelled() and two.cancelled() and sorted(cancelled) == ["one", "two"]
    assert tasks.holder("a") is None
    await tasks.stop()                                                # 可以重复调


async def test_stop_cancels_the_waiting_task_and_leaves_the_operation_running(slow):
    world = slow
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    world.start_fake({"close_one": {"silent": True}})
    world.deps.wait_s = 30.0                                          # 不取消的话要等 30 秒

    assert (await close(world, pid))["status"] == "running"
    assert world.command_names() == ["000001-close-1.json"]

    await world.tasks.stop()                                          # 内核关停

    record = await world.op("close-1")
    assert record.status is OperationStatus.RUNNING                   # 留在进行中：没有被记成 failed
    assert record.result is None and record.ended_ms is None
    assert world.progress("close-1") == ["running"]                   # 没有第二个 operation 帧
    assert world.tasks.holder(f"position:{pid}") is None
    await world.close()


async def test_an_internal_error_in_the_background_task_marks_the_operation_failed(world, monkeypatch):
    await world.begin()
    pid = world.position("EUL/USDT", "long")

    async def broken(*args, **kwargs):
        raise RuntimeError("坏了")

    monkeypatch.setattr(close_one_module, "run_engine_command", broken)

    response = await close(world, pid)

    assert response["status"] == "failed"
    assert response["result"] == {"message": "内部错误（RuntimeError），详情见内核日志"}
    assert world.tasks.holder(f"position:{pid}") is None


# ====================================================================== run_engine_command


async def test_wait_override_does_not_shorten_the_expiry(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    fake = world.start_fake({"close_one": {"per_position": [entry("closed")]}})
    world.deps.wait_s = 0.5                                           # 只覆盖等回执的时长

    response = await close(world, pid)

    command = world.sent()[0]
    assert command["expires_ms"] == command["created_ms"] + 55_000    # 仍按 60 秒的上限算，不是 0.5 − 5 秒
    assert fake.acks["close-1"]["status"] == "ok"                     # 假引擎照引擎的规则查过期：没有答 expired
    assert response["status"] == "succeeded"
    await world.close()


async def test_run_engine_command_never_raises_and_reports_internal_errors(world):
    await world.begin()
    world.start_fake()

    async def no_link():
        raise RuntimeError("读不了")

    world.facade.link = no_link                                       # 链路只是记一笔：读不出来也照发
    sent = await run_engine_command(world.deps, op_id="a-1", kind="close_all", operator="cli", wait_s=60)
    assert sent.status is OperationStatus.SUCCEEDED and sent.command_op_id == "a-1"
    assert sent.result["engine_link"] == "missing" and "RuntimeError" in sent.result["engine_link_reason"]
    assert world.sent()[0]["expires_ms"] == world.sent()[0]["created_ms"] + 55_000

    async def broken_wait(*args, **kwargs):
        raise RuntimeError("坏了")

    world.commands.wait_ack = broken_wait
    after = await run_engine_command(world.deps, op_id="a-2", kind="close_all", operator="cli", wait_s=120)
    assert after.status is OperationStatus.UNKNOWN and after.ack is None and after.per_position == []   # R28：结果不明
    assert after.command_op_id == "a-2"                               # 指令已经写出去了，结果里说明白
    assert after.result["message"] == AFTER_WRITE_ERROR
    assert world.sent()[1]["expires_ms"] == world.sent()[1]["created_ms"] + 115_000   # 一键全平：等待上限减 5 秒
    await world.close()


async def test_an_internal_error_before_the_command_is_written_is_still_a_failure(world):
    await world.begin()

    async def broken_send(**command):
        raise RuntimeError("坏了")

    world.commands.send = broken_send
    outcome = await run_engine_command(world.deps, op_id="a-1", kind="close_one", operator="cli", symbol="EULUSDT",
                                       side="long")

    assert outcome.status is OperationStatus.FAILED and outcome.command_op_id == "" and outcome.ack is None
    assert outcome.result["message"] == "内部错误（RuntimeError），详情见内核日志；指令没有发出"
    assert world.command_names() == []


@pytest.mark.parametrize("which", ["close", "partial"])
async def test_an_internal_error_after_the_command_was_written_records_the_operation_as_unknown(world, which):
    await world.begin()
    pid = world.position("EUL/USDT", "long", amount=10.0)
    world.rules.add("EULUSDT", step="1")

    async def broken_wait(*args, **kwargs):
        raise RuntimeError("坏了")

    world.commands.wait_ack = broken_wait

    response = await (close(world, pid, "op-1") if which == "close" else partial(world, pid, "op-1"))

    assert response["status"] == "unknown"                            # 不是 failed：指令在目录里，引擎可能照常执行
    result = response["result"]
    assert set(result) == CLOSE_KEYS and result["command_op_id"] == "op-1"
    assert result["message"] == AFTER_WRITE_ERROR
    assert result["outcome"] == "unknown" and result["state"] == "no_ack" and result["ack_status"] is None
    assert world.command_names() == ["000001-op-1.json"]
    assert (await world.op("op-1")).status is OperationStatus.UNKNOWN
    assert world.tasks.holder(f"position:{pid}") is None


async def test_run_engine_command_uses_the_hashed_id_for_op_ids_the_engine_would_not_accept(world):
    await world.begin()
    world.start_fake()

    outcome = await run_engine_command(world.deps, op_id="parent:ca", kind="close_all", operator="cli")

    assert outcome.status is OperationStatus.SUCCEEDED
    assert outcome.command_op_id == cid("parent:ca") and outcome.command_op_id.startswith("x-")
    assert outcome.result["command_op_id"] == outcome.command_op_id   # 操作记录里查得到两者的对应
    assert world.command_names() == [f"000001-{outcome.command_op_id}.json"]
    await world.close()


def test_response_helpers_and_new_fields_default_to_none():
    assert common.ENGINE_SYNC_WAIT_S == 2.0
    assert running_response("op-9")["result"]["status"] == "running"
    fields = common.OpsDeps.__dataclass_fields__
    assert list(fields)[-2:] == ["engine", "engine_tasks"]            # 加在末尾，缺省 None：缺省模式不受影响
    assert fields["engine"].default is None and fields["engine_tasks"].default is None


# ====================================================================== 部分平仓：预览


async def test_partial_close_preview_has_the_nine_keys(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long", amount=10.0, mark_price=1.5, version=3)
    world.rules.add("EULUSDT", step="1", min_notional="5")

    result = await preview(world, pid, ratio="0.5")

    assert list(result) == PREVIEW_KEYS
    assert result == {"position_id": pid, "position_version": 3, "live_qty": "10.0", "close_qty": "5",
                      "remaining_qty": "5.0", "remaining_notional": "7.50", "min_notional": "5",
                      "mark_price": "1.5", "warnings": [ROUNDING_NOTE, DRY_NOTE]}
    assert world.command_names() == [] and world.events == []         # 只读：不登记操作，不写指令


async def test_partial_close_preview_rounds_down_to_the_step_and_prefers_the_market_step(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long", amount=10.0, mark_price=2.0)
    world.rules.add("EULUSDT", step="1", market_step="0.5")

    by_ratio = await preview(world, pid, ratio="0.33")
    assert by_ratio["close_qty"] == "3.0" and D(by_ratio["remaining_qty"]) == D("7")
    by_qty = await preview(world, pid, qty="2.74")
    assert D(by_qty["close_qty"]) == D("2.5") and D(by_qty["remaining_notional"]) == D("15")


async def test_partial_close_preview_without_rules_or_mark_skips_the_notional_checks(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long", amount=10.0, mark_price=1.5)
    bare = world.position("TIA/USDT", "long", amount=4.0, mark_price=None)
    world.rules.add("TIAUSDT", step="1", min_notional="5")

    no_rules = await preview(world, pid, ratio="0.33")                # 没有合约规则：不取整
    assert D(no_rules["close_qty"]) == D("3.3") and D(no_rules["remaining_qty"]) == D("6.7")
    assert no_rules["min_notional"] is None and D(no_rules["remaining_notional"]) == D("10.05")
    assert no_rules["warnings"][:2] == [ROUNDING_NOTE, DRY_NOTE]
    assert "没有合约规则" in no_rules["warnings"][2]

    no_mark = await preview(world, bare, ratio="0.5")                 # 没有标记价
    assert no_mark["mark_price"] is None and no_mark["remaining_notional"] is None
    assert no_mark["min_notional"] == "5" and no_mark["close_qty"] == "2"
    assert "没有标记价" in no_mark["warnings"][2]


async def test_partial_close_preview_refusals(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long", amount=10.0, mark_price=1.5)
    empty = world.position("TIA/USDT", "long", amount=None, mark_price=1.0)
    world.rules.add("EULUSDT", step="1", min_notional="5")

    async def refused(**kwargs) -> OpRejected:
        with pytest.raises(OpRejected) as caught:
            await preview(world, kwargs.pop("pid", pid), **kwargs)
        return caught.value

    assert (await refused()).status == 422                            # ratio、qty 都没给
    assert (await refused(ratio="0.5", qty="1")).status == 422
    assert (await refused(ratio="0")).message == "ratio 必须大于 0 且不超过 1"
    assert (await refused(ratio="1.5")).status == 422
    assert (await refused(qty="-1")).message == "qty 必须大于 0"
    assert (await refused(ratio="abc")).status == 422

    whole = await refused(ratio="1")
    assert whole.status == 409 and whole.message == "平仓数量不小于持仓（等于全平），请改用「平掉此仓」"
    assert (await refused(qty="50")).message == whole.message         # 超过持仓按持仓算
    assert (await refused(ratio="0.05")).message == "平仓数量按步长取整后为 0，请改用「平掉此仓」"
    small = await refused(ratio="0.8")                                # 剩 2 张 × 1.5 = 3 < 5
    assert small.status == 409 and small.message.startswith("剩余名义金额 3.00 低于最小名义金额 5")
    world.config["ex_close_min_notional_exempt"] = False              # 平仓单 2 张 × 1.5 = 3 < 5
    assert (await refused(ratio="0.2")).message.startswith("平仓单名义金额 3.0 低于最小名义金额 5")

    assert (await refused(pid=empty, ratio="0.5")).status == 409      # 账本里数量是空：按 0，部分平仓被数量复核拒绝
    assert (await refused(pid=pid + 1, ratio="0.5")).status == 404
    assert (await refused(ratio="0.5", caller=world.session(seat=False))).code == "seat_required"
    assert world.command_names() == []


# ====================================================================== 部分平仓：确认


async def test_partial_close_confirm_sends_the_fraction(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long", amount=10.0, mark_price=1.5)
    world.rules.add("EULUSDT", step="1")
    world.start_fake({"partial_close": {"per_position": [entry("partially_closed", order_id="31", remaining=7.5)]}})

    response = await partial(world, pid, preview_qty="10", close_qty="2.5")

    assert response["status"] == "succeeded"
    result = response["result"]
    assert set(result) == CLOSE_KEYS and result["kind"] == "partial_close"
    assert result["outcome"] == "closed" and result["order_id"] == "31" and result["remaining_amount"] == 7.5
    command = world.sent()[0]
    assert list(command) == COMMAND_KEYS
    assert command["kind"] == "partial_close" and command["symbol"] == "EULUSDT" and command["side"] == "long"
    assert command["fraction"] == 0.25 and command["model"] is None
    assert command["expires_ms"] == command["created_ms"] + 55_000
    record = await world.op("part-1")
    assert record.op_type is OperationType.PARTIAL_CLOSE and record.scope == f"position:{pid}"
    assert record.params == {"position_id": pid, "preview_qty": "10", "close_qty": "2.5"}
    await world.close()


@pytest.mark.parametrize("plan, status, outcome", [
    ({"status": "ok", "per_position": [entry("closed", remaining=0.0)]}, "succeeded", "closed"),
    ({"status": "failed", "reason": "exchange_flat_state_untouched",
      "per_position": [entry("already_flat", reason="exchange_flat_state_untouched", remaining=0.0)]},
     "failed", "closed_externally"),
    ({"status": "failed", "reason": "close_order_not_submitted",
      "per_position": [entry("failed", reason="close_order_not_submitted")]}, "unknown", "unknown"),
])
async def test_partial_close_outcome_follows_the_ack(world, plan, status, outcome):
    await world.begin()
    pid = world.position("EUL/USDT", "long", amount=10.0)
    world.start_fake({"partial_close": plan})

    response = await partial(world, pid)

    assert response["status"] == status and response["result"]["outcome"] == outcome
    await world.close()


async def test_partial_close_confirm_rechecks_against_the_engine_quantity(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long", amount=10.0)
    loose = world.position("TIA/USDT", "long", amount=10.0)
    world.rules.add("EULUSDT", step="1")

    async def refused(target: int = pid, **kwargs) -> OpRejected:
        with pytest.raises(OpRejected) as caught:
            await partial(world, target, **kwargs)
        return caught.value

    moved = await refused(preview_qty="12", close_qty="5")            # 和预览相差超过一个步长
    assert moved.status == 409 and moved.code == "stale_version"
    assert moved.message == "即时持仓（10.0）与预览时（12）相差超过一个步长，请重新预览"
    assert (await refused(loose, preview_qty="10.5", close_qty="5")).code == "stale_version"   # 步长未知：不相等就算
    whole = await refused(preview_qty="10", close_qty="10")
    assert whole.status == 409 and whole.code == "not_allowed" and "等于全平" in whole.message
    assert (await refused(preview_qty="10", close_qty="11")).code == "not_allowed"
    edge = await refused(preview_qty="10", close_qty="9.99999999999999999999")   # 比例换成浮点数就是 1.0
    assert edge.status == 422 and edge.code == "invalid"
    assert (await refused(preview_qty="0", close_qty="5")).status == 422          # 现有的两行校验仍在
    assert (await refused(preview_qty="10", close_qty="abc")).status == 422
    assert (await refused(version=7)).code == "stale_version"

    assert await world.op("part-1") is None and world.command_names() == []       # 复核不过：不占操作号

    world.start_fake({"partial_close": {"per_position": [entry("partially_closed", remaining=5.0)]}})
    within = await partial(world, pid, preview_qty="10.5", close_qty="5")        # 相差不超过一个步长：受理
    assert within["status"] == "succeeded" and world.sent()[0]["fraction"] == 0.5
    await world.close()


# ====================================================================== P4 K3：§4.10、§4.11、§4.14


async def test_p4_engine_outcome_ack_wait_names_each_of_the_four_exits(world, monkeypatch):
    """§4.10：ack_wait 是 EngineOutcome 的属性，取值 acked / timeout / error / not_sent，不进结果字典。"""
    await world.begin()
    assert common.EngineOutcome.__dataclass_fields__["ack_wait"].default == "acked"
    fake = world.start_fake({"a-timeout": {"silent": True}})

    acked = await run_engine_command(world.deps, op_id="a-acked", kind="close_one", operator="cli", symbol="EULUSDT",
                                     side="long")
    assert (acked.status, acked.ack_wait) == (OperationStatus.SUCCEEDED, "acked")

    world.deps.wait_s = 0.2
    timeout = await run_engine_command(world.deps, op_id="a-timeout", kind="close_one", operator="cli",
                                       symbol="EULUSDT", side="long")
    assert (timeout.status, timeout.ack, timeout.ack_wait) == (OperationStatus.UNKNOWN, None, "timeout")
    await fake.stop()
    world.fake = None

    async def broken_wait(*args, **kwargs):
        raise RuntimeError("坏了")

    real_wait = world.commands.wait_ack
    world.commands.wait_ack = broken_wait
    error = await run_engine_command(world.deps, op_id="a-error", kind="close_one", operator="cli", symbol="EULUSDT",
                                     side="long")
    assert (error.status, error.ack, error.ack_wait) == (OperationStatus.UNKNOWN, None, "error")
    assert error.result["message"] == AFTER_WRITE_ERROR
    world.commands.wait_ack = real_wait

    fail_writes(monkeypatch, commands=True)
    not_sent = await run_engine_command(world.deps, op_id="a-unsent", kind="close_one", operator="cli",
                                        symbol="EULUSDT", side="long")
    assert (not_sent.status, not_sent.command_op_id, not_sent.ack_wait) == (OperationStatus.FAILED, "", "not_sent")
    monkeypatch.undo()

    async def broken_send(**command):
        raise RuntimeError("坏了")

    world.commands.send = broken_send
    unsent_error = await run_engine_command(world.deps, op_id="a-unsent-2", kind="close_one", operator="cli",
                                            symbol="EULUSDT", side="long")
    assert (unsent_error.status, unsent_error.ack_wait) == (OperationStatus.FAILED, "not_sent")

    for outcome in (acked, timeout, error, not_sent, unsent_error):
        assert set(outcome.result) == COMMON_KEYS                         # 公共结果仍是 12 个键
    await world.close()


async def test_p4_the_link_note_gives_up_after_its_limit_and_the_command_is_still_sent(world, monkeypatch):
    """§4.3：写指令之前那次「记一笔」的链路读最多等 ENGINE_LINK_NOTE_TIMEOUT_S；到时链路记 missing，指令照发。"""
    await world.begin()
    assert common.ENGINE_LINK_NOTE_TIMEOUT_S == 1.0
    monkeypatch.setattr(common, "ENGINE_LINK_NOTE_TIMEOUT_S", 0.05)
    world.start_fake()
    released = asyncio.Event()

    async def stuck_link():
        await released.wait()
        return "ok", None

    world.facade.link = stuck_link
    outcome = await asyncio.wait_for(
        run_engine_command(world.deps, op_id="a-1", kind="close_one", operator="cli", symbol="EULUSDT", side="long"),
        timeout=50)
    assert outcome.status is OperationStatus.SUCCEEDED and outcome.ack_wait == "acked"
    assert (outcome.result["engine_link"], outcome.result["engine_link_reason"]) == (
        "missing", "读链路状态超时（引擎账本被占用）")
    assert [command["op_id"] for command in world.sent()] == ["a-1"]
    released.set()
    await world.close()


async def test_p4_a_pending_command_with_an_out_of_range_expiry_still_blocks_with_an_unknown_time(world):
    """§4.11：外来指令文件的 expires_ms 超出日期范围：同一持仓的平仓仍被挡（409），时间写「时间未知」，不变成 500。"""
    from tests.unit.bridge.bridge_kit import read_json, write_json

    await world.begin()
    pid = world.position("EUL/USDT", "long", amount=10.0)
    world.rules.add("EULUSDT", step="1")
    sent = await leave_command(world, kind="close_one")
    command = read_json(sent.path)
    write_json(sent.path, {**command, "expires_ms": 10**17})

    for attempt in (lambda: close(world, pid, "close-2"), lambda: partial(world, pid, "part-2")):
        with pytest.raises(OpRejected) as caught:
            await attempt()
        assert caught.value.status == 409 and caught.value.code == "not_allowed"
        assert caught.value.message == ("这笔持仓有一条指令还在等引擎处理（操作号 old-1，最晚 时间未知 过期），"
                                        "请等它有结果后再操作")
    assert await world.op("close-2") is None and await world.op("part-2") is None
    assert world.command_names() == ["000001-old-1.json"]


@pytest.mark.parametrize("plan, position_closed, remaining", [
    ({"per_position": [entry("closed", order_id="7", remaining=0.0)]}, True, 0.0),
    ({"per_position": [entry("already_flat", remaining=0.0)]}, True, 0.0),
    ({"per_position": [entry("partially_closed", order_id="8", remaining=4.0)]}, False, 4.0),
    ({"status": "failed", "reason": "exchange_unreachable", "per_position": [entry("failed")]}, None, None),
])
async def test_p4_position_closed_follows_the_per_position_result(world, plan, position_closed, remaining):
    """§4.14：closed、already_flat → 真；partially_closed → 假；失败 → None。outcome 的取值集合不变。"""
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    world.start_fake({"close_one": plan})

    result = (await close(world, pid))["result"]

    assert set(result) == CLOSE_KEYS
    assert result["position_closed"] is position_closed and result["remaining_amount"] == remaining
    assert result["outcome"] in ("closed", "closed_externally", "failed", "unknown")
    await world.close()


async def test_p4_a_partial_close_that_leaves_a_remainder_says_the_position_is_not_closed(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long", amount=10.0)
    world.rules.add("EULUSDT", step="1")
    world.start_fake({"partial_close": {"per_position": [entry("partially_closed", order_id="9", remaining=5.0)]}})

    result = (await partial(world, pid))["result"]

    assert (result["outcome"], result["position_closed"], result["remaining_amount"]) == ("closed", False, 5.0)
    await world.close()


async def test_p4_without_an_ack_position_closed_is_none(world):
    await world.begin()
    pid = world.position("EUL/USDT", "long")
    world.lose_engine()
    world.deps.wait_s = 0.2                                           # 没有引擎读指令：等不到回执

    result = (await close(world, pid))["result"]

    assert (result["outcome"], result["state"], result["position_closed"]) == ("unknown", "no_ack", None)
    assert set(result) == CLOSE_KEYS


def test_p4_close_keys_from_ack_is_public_and_gives_the_seven_keys():
    assert {"ack_text", "ack_verdict", "close_keys_from_ack", "ENGINE_LINK_NOTE_TIMEOUT_S"} <= set(common.__all__)
    assert not hasattr(common, "_ack_text") and not hasattr(common, "_ack_verdict")   # 不留下划线别名
    ack = {"status": "ok", "per_position": [entry("partially_closed", order_id="3", remaining=2.5)]}
    assert common.close_keys_from_ack(OperationStatus.SUCCEEDED, ack) == {
        "outcome": "closed", "position_closed": False, "intent_id": None, "state": "ok", "filled_qty": None,
        "order_id": "3", "remaining_amount": 2.5}
    assert common.close_keys_from_ack(OperationStatus.UNKNOWN, None) == {
        "outcome": "unknown", "position_closed": None, "intent_id": None, "state": "no_ack", "filled_qty": None,
        "order_id": None, "remaining_amount": None}
    assert common.ack_verdict({"status": "ok"}) == (OperationStatus.SUCCEEDED, "引擎已执行")
    assert common.ack_text(5) == "5" and common.ack_text(None) is None

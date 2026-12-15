"""引擎模式的一键全平和模型切换（``ops.close_all.EngineCloseAll``、``ops.switch.EngineSwitch``）。

一键全平：内核写一条 ``close_all`` 指令，引擎逐仓平掉它有记录的全部持仓；不因为引擎链路状态、账本读不到、设置文件写不成而不发。
切换：先看链路，再拿「切换中」锁、关闸、重写设置文件，写一条 ``switch_model`` 指令，引擎回执 ``ok`` 之后内核才改生效模型。

用真的账本、模型状态、操作登记、写入器、指令通道和读取器；引擎一侧是建在 ``tmp_path`` 里的假账本和假引擎。
"""
from __future__ import annotations

import asyncio

import pytest

from dmr_kernel.core.types import Gate, Model, OperationStatus, OperationType, OpLock, Ownership
from dmr_kernel.ops import close_all as close_all_module
from dmr_kernel.ops.close_all import EngineCloseAll
from dmr_kernel.ops.common import OpRejected
from dmr_kernel.ops.switch import BulkOps, EngineSwitch, Switch
from engine_ops_kit import BRIEF_S, cid, engine_world, fail_writes

COMMON_KEYS = {"engine", "command_op_id", "kind", "ack_status", "reason", "warnings", "mode", "finished_ms",
               "waited_ms", "message", "engine_link", "engine_link_reason"}
CLOSE_ALL_KEYS = COMMON_KEYS | {"per_position", "unknown_open_orders", "duration_ms", "timed_out", "aborted", "rounds",
                                "settings_written"}
ROW_KEYS = ["position_id", "symbol", "side", "result", "detail", "order_id", "remaining_amount"]
EXCLUDED_REASON = "账户里有、引擎没有记录：一键全平不会动它，请在 Binance 页面上处理"
AFTER_WRITE_ERROR = ("内部错误（RuntimeError），详情见内核日志；指令已经写出，引擎可能照常执行，"
                     "请到持仓页和 Binance 页面核对；请先看持仓再操作")
PREVIEW_NOTES = ["切换由引擎执行：内核写一条指令，引擎回执后才改生效模型", "已有持仓继续按原策略管理",
                 "切换完成后开仓闸一律是已停止，需要手动启动", "等引擎回执期间不能停止、不能一键全平；平掉此仓不受影响"]


@pytest.fixture
def world(tmp_path):
    with engine_world(tmp_path) as built:
        yield built


@pytest.fixture
def slow(tmp_path):
    """同步等待很短的世界：指令晚回、不回时接口先答「进行中」。"""
    with engine_world(tmp_path, sync_wait_s=BRIEF_S) as built:
        yield built


def entry(result: str, symbol: str, side: str | None = "long", *, order_id: str | None = None,
          reason: str | None = None, remaining: float | None = None) -> dict:
    """回执逐仓明细里的一项（引擎的写法）。"""
    return {"symbol": symbol, "side": side, "result": result, "order_id": order_id, "reason": reason,
            "remaining_amount": remaining}


def version(world) -> int:
    return world.modelstate.current().version


async def start_close_all(world, op_id: str = "ca-1", *, scope: str = "all_managed", caller=None, **kwargs):
    kwargs.setdefault("model_version", version(world))
    return await world.close_all.start(caller or world.cli(), op_id=op_id, scope=scope, **kwargs)


async def preview_switch(world, target: str = "m2", op_id: str = "pv-1", caller=None) -> dict:
    return await world.switch.preview(caller or world.session(), op_id=op_id, target=target)


async def confirm_switch(world, op_id: str = "sw-1", *, mode: str = "keep", caller=None, model_version=None):
    """先预览、再确认。返回（记录, 报文）。"""
    previewed = await preview_switch(world, op_id=f"{op_id}-pv", caller=caller)
    return await world.switch.confirm(caller or world.session(), op_id=op_id, mode=mode,
                                      model_version=previewed["model_version"] if model_version is None
                                      else model_version)


async def command_written(world) -> None:
    """等后台任务把指令文件写出去（不设真实时间的上界，等不到由协程测试自己的超时兜底）。"""
    while not world.command_names():
        await asyncio.sleep(0.01)


def lock_spy(world) -> list[OpLock]:
    """记下之后每一次取操作锁要的是哪一把。"""
    asked: list[OpLock] = []
    acquire = world.modelstate.acquire_op_lock

    async def spying(lock, **kwargs):
        asked.append(OpLock(lock))
        return await acquire(lock, **kwargs)

    world.modelstate.acquire_op_lock = spying
    return asked


# ====================================================================== 一键全平：预览


async def test_close_all_preview_shape_and_untracked_dedupe(world):
    await world.begin()
    eul = world.position("EUL/USDT", "long")
    tia = world.position("TIA/USDT", "short", origin="claimed")
    world.account(untracked=[
        {"symbol": "EUL/USDT:USDT", "side": "long", "contracts": 10.0, "notional": 15.0},   # 引擎已经有记录的那一笔
        {"symbol": "EUL/USDT", "side": "short", "contracts": 3.0, "notional": 4.5},         # 同币种、另一个方向
        {"symbol": "DOGE/USDT", "side": "long", "contracts": 100.0, "notional": 20.0},
    ])

    for scope in ("model", "all_managed"):                            # 两种范围结果相同
        preview = await world.close_all.preview(scope)
        assert list(preview) == ["scope", "model_version", "included", "excluded", "mixed_included"]
        assert preview["scope"] == scope and preview["model_version"] == version(world)
        assert [(rec.id, rec.symbol, rec.side.value) for rec in preview["included"]] == [
            (eul, "EULUSDT", "LONG"), (tia, "TIAUSDT", "SHORT")]
        assert [rec.ownership for rec in preview["included"]] == [Ownership.STRATEGY, Ownership.TAKEOVER]
        # 同一笔仓只在 included：未记录清单里和持仓同币种同方向的那一项不进 excluded
        assert [(item["position"].symbol, item["position"].side.value, item["reason"])
                for item in preview["excluded"]] == [("EULUSDT", "SHORT", EXCLUDED_REASON),
                                                     ("DOGEUSDT", "LONG", EXCLUDED_REASON)]
        assert preview["mixed_included"] == []
    assert world.command_names() == [] and world.events == []         # 预览只读


async def test_close_all_preview_refusals_and_unreadable_ledger(world):
    await world.begin()
    world.position("EUL/USDT", "long")

    with pytest.raises(OpRejected) as bad_scope:
        await world.close_all.preview("everything")
    assert bad_scope.value.status == 422

    world.hide_ledger()                                               # 读不到账本：预览照常返回，两个表都是空的
    preview = await world.close_all.preview("model")
    assert preview["included"] == [] and preview["excluded"] == [] and preview["mixed_included"] == []

    await world.modelstate.acquire_op_lock(OpLock.BULK_CLOSING, owner="someone")
    with pytest.raises(OpRejected) as locked:
        await world.close_all.preview("model")
    assert locked.value.status == 409 and "批量平仓进行中" in locked.value.message


# ====================================================================== 一键全平：确认


async def test_close_all_takes_the_lock_closes_the_gate_and_converts_the_rows(world):
    await world.begin(gate=Gate.RUNNING)
    eul = world.position("EUL/USDT", "long")
    tia = world.position("TIA/USDT", "short")
    world.start_fake({"close_all": {"status": "partial", "reason": "some_positions_not_closed", "per_position": [
        entry("closed", "EULUSDT", "long", order_id="1", remaining=0.0),
        entry("already_flat", "TIAUSDT", "short", reason="already_flat_local_state_cleaned", remaining=0.0),
        entry("failed", "XRPUSDT", "long", reason="exchange_unreachable"),          # 预览时没有这笔仓
        entry("skipped", "DOGEUSDT", "long", reason="no_engine_record", remaining=100.0),
        entry("failed", "BTCUSDT", None, reason="internal_error"),                  # 方向是空
    ], "warnings": ["BTCUSDT: outcome_unknown KeyError"]}})
    seen: dict = {}
    send = world.commands.send

    async def spying_send(**command):                                 # 指令写出的那一刻内核是什么状态
        seen.update(locks=world.locks(), gate=world.gate(), file_gate=world.settings()["gate"])
        return await send(**command)

    world.commands.send = spying_send

    record, is_new = await start_close_all(world)

    assert is_new is True and record.op_id == "ca-1" and record.status is OperationStatus.RUNNING
    assert record.op_type is OperationType.CLOSE_ALL and record.params == {"scope": "all_managed"}
    final = await world.finished("ca-1")
    assert seen == {"locks": frozenset({OpLock.BULK_CLOSING}), "gate": Gate.STOPPED, "file_gate": "stopped"}
    assert world.locks() == frozenset() and world.gate() is Gate.STOPPED          # 做完：锁放了，闸保持已停止
    assert world.settings()["gate"] == "stopped"

    assert final.status is OperationStatus.PARTIAL
    result = final.result
    assert set(result) == CLOSE_ALL_KEYS
    assert result["kind"] == "close_all" and result["ack_status"] == "partial"
    assert result["message"] == "引擎只完成了一部分：some_positions_not_closed"
    assert result["warnings"] == ["BTCUSDT: outcome_unknown KeyError"]
    assert result["unknown_open_orders"] == [] and result["timed_out"] is False and result["aborted"] is False
    assert result["rounds"] == 1 and result["settings_written"] is True and "write_error" not in result
    assert isinstance(result["duration_ms"], int)
    rows = result["per_position"]
    assert [list(row) for row in rows] == [ROW_KEYS] * 5
    assert rows == [
        {"position_id": eul, "symbol": "EULUSDT", "side": "LONG", "result": "closed", "detail": "",
         "order_id": "1", "remaining_amount": 0.0},
        {"position_id": tia, "symbol": "TIAUSDT", "side": "SHORT", "result": "closed_externally",
         "detail": "already_flat_local_state_cleaned", "order_id": None, "remaining_amount": 0.0},
        {"position_id": None, "symbol": "XRPUSDT", "side": "LONG", "result": "failed",        # 对不上预览持仓
         "detail": "exchange_unreachable", "order_id": None, "remaining_amount": None},
        {"position_id": None, "symbol": "DOGEUSDT", "side": "LONG", "result": "skipped",
         "detail": "no_engine_record", "order_id": None, "remaining_amount": 100.0},
        {"position_id": None, "symbol": "BTCUSDT", "side": None, "result": "failed",
         "detail": "internal_error", "order_id": None, "remaining_amount": None},
    ]
    assert final.per_position == rows

    command = world.sent()[0]
    assert command["kind"] == "close_all" and command["op_id"] == "ca-1"
    assert command["symbol"] is None and command["side"] is None and command["fraction"] is None
    assert command["expires_ms"] == command["created_ms"] + 115_000   # close_all_timeout_s 是 120 秒
    assert world.progress("ca-1") == ["running", "partial"]
    await world.close()


async def test_close_all_wait_is_never_shorter_than_sixty_seconds(world):
    await world.begin()
    world.config["close_all_timeout_s"] = 30
    world.start_fake()

    await start_close_all(world)
    final = await world.finished("ca-1")

    assert final.status is OperationStatus.SUCCEEDED and final.result["per_position"] == []
    assert world.sent()[0]["expires_ms"] == world.sent()[0]["created_ms"] + 55_000
    await world.close()


async def test_close_all_is_still_sent_when_the_ledger_is_unreadable(world):
    await world.begin()
    world.position("EUL/USDT", "long")
    world.hide_ledger()
    world.start_fake({"close_all": {"per_position": [entry("closed", "EULUSDT", "long", order_id="4")]}})

    record, is_new = await start_close_all(world)                     # 没有预检：不需要读持仓就能发
    final = await world.finished("ca-1")

    assert is_new and final.status is OperationStatus.SUCCEEDED
    assert final.result["engine_link"] == "missing" and final.result["engine_link_reason"] == "pointer_missing"
    assert [command["kind"] for command in world.sent()] == ["close_all"]
    assert final.result["per_position"] == [{"position_id": None, "symbol": "EULUSDT", "side": "LONG",
                                             "result": "closed", "detail": "", "order_id": "4",
                                             "remaining_amount": None}]
    await world.close()


async def test_close_all_without_an_ack_is_unknown_with_one_row_per_position(world):
    await world.begin(gate=Gate.RUNNING)
    eul = world.position("EUL/USDT", "long")
    world.lose_engine()
    world.deps.wait_s = 0.2                                           # 引擎不在：没有人读指令

    await start_close_all(world)
    final = await world.finished("ca-1")

    assert final.status is OperationStatus.UNKNOWN
    result = final.result
    assert result["timed_out"] is True and result["ack_status"] is None and result["engine_link"] == "lost"
    assert result["message"].startswith("等了 0.2 秒没有收到引擎回执，结果未知")
    assert result["per_position"] == [{"position_id": eul, "symbol": "EULUSDT", "side": "LONG", "result": "unknown",
                                       "detail": "没有收到引擎回执", "order_id": None, "remaining_amount": None}]
    assert world.command_names() == ["000001-ca-1.json"]              # 指令照写
    assert world.locks() == frozenset() and world.gate() is Gate.STOPPED


async def test_close_all_is_sent_even_when_the_settings_file_cannot_be_written(world, monkeypatch):
    await world.begin(gate=Gate.RUNNING)
    world.position("EUL/USDT", "long")
    world.start_fake({"close_all": {"per_position": [entry("closed", "EULUSDT", "long")]}})
    fail_writes(monkeypatch, settings=True)

    await start_close_all(world)
    final = await world.finished("ca-1")

    assert final.status is OperationStatus.SUCCEEDED                  # 操作状态按回执定，不因此降级
    assert final.result["settings_written"] is False
    assert final.result["write_error"] == ("开仓闸已关闭，但设置文件没有写成；引擎最迟 60 秒后会因设置过期停止新开仓。"
                                           "这段时间里刚平掉的币有可能被重新开仓，请核对持仓")
    assert [command["kind"] for command in world.sent()] == ["close_all"]
    assert world.gate() is Gate.STOPPED and world.settings()["gate"] == "running"   # 闸关了，文件没更新
    assert world.alerts("bridge_write_failed")                        # 告警由写入器自己发
    await world.close()


async def test_an_internal_error_after_the_close_all_command_was_written_is_unknown(world):
    await world.begin(gate=Gate.RUNNING)
    world.position("EUL/USDT", "long")

    async def broken_wait(*args, **kwargs):
        raise RuntimeError("坏了")

    world.commands.wait_ack = broken_wait

    await start_close_all(world)
    final = await world.finished("ca-1")

    assert final.status is OperationStatus.UNKNOWN                    # R28：指令在目录里，引擎可能照常执行
    assert final.result["message"] == AFTER_WRITE_ERROR and final.result["command_op_id"] == "ca-1"
    assert final.result["ack_status"] is None
    assert world.command_names() == ["000001-ca-1.json"]
    assert world.locks() == frozenset() and world.gate() is Gate.STOPPED


async def test_a_pending_close_command_blocks_neither_stop_nor_close_all(world):
    await world.begin(gate=Gate.RUNNING)
    world.position("EUL/USDT", "long")
    await world.commands.send(op_id="old-1", kind="partial_close", operator="alice", wait_s=60, symbol="EULUSDT",
                              side="long", fraction=0.5)              # 上一个内核进程留下的，还没过期、没有回执
    asked: list[dict] = []
    pending = world.commands.pending

    async def spying(**query):
        asked.append(query)
        return await pending(**query)

    world.commands.pending = spying

    stopped = await world.startstop.stop(world.cli(), op_id="stop-1", model_version=version(world))
    assert stopped["status"] == "succeeded" and world.gate() is Gate.STOPPED

    world.start_fake({"old-1": {"silent": True},
                      "close_all": {"per_position": [entry("closed", "EULUSDT", "long", order_id="8")]}})
    record, is_new = await start_close_all(world)
    final = await world.finished("ca-1")

    assert is_new and final.status is OperationStatus.SUCCEEDED
    assert [command["op_id"] for command in world.sent()] == ["old-1", "ca-1"]
    assert asked == []                                                # 应急操作不查「有没有指令在等」
    await world.close()


async def test_close_all_admission(world):
    await world.begin()
    world.start_fake()

    with pytest.raises(OpRejected) as bad_scope:
        await start_close_all(world, scope="everything")
    assert bad_scope.value.status == 422
    with pytest.raises(OpRejected) as stale:
        await start_close_all(world, model_version=version(world) + 3)
    assert stale.value.code == "stale_version"
    with pytest.raises(OpRejected) as reauth:                         # 一键全平要重新输入口令
        await start_close_all(world, caller=world.session(checked=False))
    assert reauth.value.status == 403 and reauth.value.code == "reauth_required"
    assert await world.op("ca-1") is None and world.command_names() == []

    record, is_new = await start_close_all(world, caller=world.session())
    assert is_new
    await world.finished("ca-1")
    again, is_new_again = await start_close_all(world, model_version=1)      # 重复的操作号：第一次的记录
    assert is_new_again is False and again.status is OperationStatus.SUCCEEDED
    assert len(world.sent()) == 1
    await world.close()


async def test_close_all_abort_is_refused_and_the_remaining_surface_matches(world):
    await world.begin()

    with pytest.raises(OpRejected) as caught:
        await world.close_all.abort(world.cli(), op_id="ab-1", target_op_id="ca-1")
    assert caught.value.status == 409 and caught.value.code == "not_allowed"
    assert caught.value.message == "引擎模式的一键全平不能中止：指令已经交给引擎"
    assert await world.op("ab-1") is None

    assert await world.close_all.tick() == 0 and world.close_all.crashed is None
    await world.close_all.wait("nobody")                              # 没有这个任务：立刻返回
    assert "EngineCloseAll" in close_all_module.__all__
    bulk = BulkOps(world.close_all, world.switch)                     # 路由层照旧从这一对里取
    assert isinstance(bulk.close_all, EngineCloseAll) and isinstance(bulk.switch, EngineSwitch)


async def test_close_all_internal_error_releases_the_lock_and_fails(world, monkeypatch):
    await world.begin()

    async def broken(*args, **kwargs):
        raise RuntimeError("坏了")

    monkeypatch.setattr(close_all_module, "run_engine_command", broken)

    await start_close_all(world)
    final = await world.finished("ca-1")

    assert final.status is OperationStatus.FAILED
    assert final.result == {"message": "内部错误（RuntimeError），详情见内核日志"}
    assert world.locks() == frozenset()


async def test_stopping_the_tasks_leaves_a_waiting_close_all_running(world):
    await world.begin()
    world.position("EUL/USDT", "long")
    world.start_fake({"close_all": {"silent": True}})
    world.deps.wait_s = 30.0

    await start_close_all(world)
    await command_written(world)
    await world.tasks.stop()                                          # 内核关停

    record = await world.op("ca-1")
    assert record.status is OperationStatus.RUNNING and record.result is None      # 没有被记成 failed
    assert world.locks() == frozenset({OpLock.BULK_CLOSING})          # 锁留着，下次启动时清掉
    assert world.progress("ca-1") == ["running"]
    await world.close()


# ====================================================================== 切换：预览


async def test_switch_preview_counts_engine_positions_by_origin(world):
    await world.begin()
    world.position("EUL/USDT", "long")
    world.position("TIA/USDT", "short", origin="claimed")
    world.position("ZK/USDT", "long", origin="claimed")

    result = await preview_switch(world)

    assert list(result) == ["target", "model_version", "current", "counts_by_ownership", "open_orders", "expires_ms",
                            "notes"]
    assert result["target"] == "m2" and result["model_version"] == version(world)
    assert result["current"] == {"active_model": "m1", "gate": "stopped", "suppressions": [],
                                 "op_locks": ["switch_preview"]}
    assert result["counts_by_ownership"] == {"strategy": 1, "takeover": 2, "ai": 0, "none": 0}
    assert result["open_orders"] == [] and result["notes"] == PREVIEW_NOTES
    assert result["expires_ms"] == world.clock.now_ms() + 60_000
    assert world.locks() == frozenset({OpLock.SWITCH_PREVIEW})
    assert world.command_names() == []
    assert await preview_switch(world) == result                      # 重复的操作号：同一份


async def test_switch_preview_with_an_unreadable_ledger_says_the_counts_are_unknown(world):
    await world.begin()
    world.position("EUL/USDT", "long")
    world.hide_ledger()

    result = await preview_switch(world)

    assert result["counts_by_ownership"] == {"strategy": 0, "takeover": 0, "ai": 0, "none": 0}
    assert result["notes"] == PREVIEW_NOTES + ["读不到引擎账本，持仓数未知"]


async def test_switch_target_must_be_model_one_or_two(world):
    await world.begin()

    for target in ("m3", "m9", None, 2):
        with pytest.raises(OpRejected) as caught:
            await preview_switch(world, target, op_id="pv-bad")
        assert caught.value.status == 422 and caught.value.message == "引擎模式只能在模型一、模型二之间切换"
    with pytest.raises(OpRejected) as same:
        await preview_switch(world, "m1", op_id="pv-same")
    assert same.value.status == 422 and same.value.message == "目标模型就是当前生效模型，无需切换"
    with pytest.raises(OpRejected) as token:                          # 本机令牌不能切换模型
        await preview_switch(world, caller=world.cli())
    assert token.value.code == "seat_required"
    assert world.locks() == frozenset() and await world.op("pv-bad") is None


async def test_switch_preview_can_still_be_cancelled(world):
    await world.begin()
    await preview_switch(world)

    assert await world.switch.cancel(world.session(), op_id="cancel-1") == {"cancelled": True}
    assert world.locks() == frozenset() and world.command_names() == []
    assert await world.switch._unsettled() == []                      # 引擎模式没有要等停稳的东西
    assert issubclass(EngineSwitch, Switch)


# ====================================================================== 切换：确认（保留原规则）


async def test_switch_changes_the_active_model_only_after_the_engine_acks_ok(world):
    await world.begin(gate=Gate.RUNNING)
    fake = world.start_fake()
    asked = lock_spy(world)
    acked_before_commit: list[bool] = []
    set_active_model = world.modelstate.set_active_model

    async def spying_set_active_model(model, **kwargs):
        acked_before_commit.append("sw-1" in fake.acks)
        return await set_active_model(model, **kwargs)

    world.modelstate.set_active_model = spying_set_active_model

    record, payload = await confirm_switch(world)

    assert acked_before_commit == [True]                              # 回执到了之后才改生效模型
    assert record.status is OperationStatus.SUCCEEDED and record.op_type is OperationType.SWITCH
    assert record.scope == "m2" and record.params == {"mode": "keep"}
    assert set(payload) == {"status", "active_model", "gate", "detail", "engine", "settings_written"}
    assert payload["status"] == "succeeded" and payload["active_model"] == "m2" and payload["gate"] == "stopped"
    assert payload["detail"] == "生效模型已由 m1 切换为 m2（保留原规则继续托管）；开仓闸已停止，需要手动启动"
    assert payload["settings_written"] is True
    assert set(payload["engine"]) == COMMON_KEYS and payload["engine"]["kind"] == "switch_model"
    assert payload["engine"]["ack_status"] == "ok" and payload["engine"]["engine_link"] == "ok"

    state = world.modelstate.current()
    assert state.active_model is Model.M2 and state.gate is Gate.STOPPED and state.op_locks == frozenset()
    settings = world.settings()
    assert settings["model"] == "m2" and settings["gate"] == "stopped"
    assert asked == [OpLock.SWITCH_PREVIEW, OpLock.SWITCHING]
    command = world.sent()[0]
    assert command == {"op_id": "sw-1", "kind": "switch_model", "symbol": None, "side": None, "fraction": None,
                       "model": "m2", "operator": "alice", "created_ms": command["created_ms"],
                       "expires_ms": command["created_ms"] + 55_000}
    assert len(await world.audits("model_state.switch")) == 1
    assert world.progress("sw-1") == ["running", "succeeded"]

    replay, replayed = await world.switch.confirm(world.session(), op_id="sw-1", model_version=1, mode="keep")
    assert replay.status is OperationStatus.SUCCEEDED and replayed == payload and len(world.sent()) == 1
    await world.close()


@pytest.mark.parametrize("trouble", ["lost", "missing"])
async def test_switch_fails_before_taking_the_lock_when_the_engine_is_unreachable(world, trouble):
    await world.begin(gate=Gate.RUNNING)
    world.config["switch_preview_ttl_s"] = 600                        # 预览不能在引擎失联的这 61 秒里先过期
    world.start_fake()
    previewed = await preview_switch(world)
    if trouble == "lost":
        world.lose_engine(61_000)
    else:
        world.hide_ledger()
    asked = lock_spy(world)

    record, payload = await world.switch.confirm(world.session(), op_id="sw-1", mode="keep",
                                                 model_version=previewed["model_version"])

    assert record.status is OperationStatus.FAILED
    assert payload["status"] == "failed" and payload["active_model"] == "m1" and payload["gate"] == "stopped"
    assert payload["reason"].startswith("引擎不可达（") and payload["reason"].endswith("切换指令送不到，留在旧模型的已停止")
    assert asked == []                                                # 没有拿过「切换中」锁
    assert world.command_names() == []                                # 没有写指令
    state = world.modelstate.current()
    assert state.active_model is Model.M1 and state.op_locks == frozenset() and state.gate is Gate.STOPPED
    await world.close()


async def test_switch_fails_without_a_command_when_settings_cannot_be_written(world, monkeypatch):
    await world.begin()
    world.start_fake()
    previewed = await preview_switch(world)
    fail_writes(monkeypatch, settings=True)

    record, payload = await world.switch.confirm(world.session(), op_id="sw-1", mode="keep",
                                                 model_version=previewed["model_version"])

    assert record.status is OperationStatus.FAILED
    assert payload == {"status": "failed", "active_model": "m1", "gate": "stopped",
                       "reason": "设置文件写不进去，切换取消，留在旧模型的已停止"}
    assert world.command_names() == []
    assert world.modelstate.current().active_model is Model.M1 and world.locks() == frozenset()
    await world.close()


@pytest.mark.parametrize("plan, reason", [
    ({"status": "failed", "reason": "model_state_not_saved", "warnings": ["engine_model_now: m2"]},
     "引擎没有执行成功：model_state_not_saved"),
    ({"status": "refused", "reason": "model_not_supported"}, "引擎拒绝了这条指令：model_not_supported"),
    ({"status": "expired", "reason": "expired"}, "指令在引擎执行前已过期，没有执行"),
])
async def test_switch_stays_on_the_old_model_when_the_ack_is_not_ok(world, plan, reason):
    await world.begin(gate=Gate.RUNNING)
    world.start_fake({"switch_model": plan})

    record, payload = await confirm_switch(world)

    assert record.status is OperationStatus.FAILED
    assert payload == {"status": "failed", "active_model": "m1", "gate": "stopped", "reason": reason}
    state = world.modelstate.current()
    assert state.active_model is Model.M1 and state.gate is Gate.STOPPED and state.op_locks == frozenset()
    assert world.settings()["model"] == "m1" and world.settings()["gate"] == "stopped"
    assert len(world.sent()) == 1 and await world.audits("model_state.switch") == []
    await world.close()


async def test_switch_without_an_ack_is_unknown_and_the_locks_are_released(world):
    await world.begin()
    world.start_fake({"switch_model": {"silent": True}})
    world.deps.wait_s = 0.2

    record, payload = await confirm_switch(world)

    assert record.status is OperationStatus.UNKNOWN
    assert set(payload) == {"status", "active_model", "gate", "reason", "engine"}
    assert payload["status"] == "unknown" and payload["active_model"] == "m1" and payload["gate"] == "stopped"
    assert payload["reason"] == ("没有收到引擎回执，引擎的模型可能已经变了。"
                                 "看状态里的引擎模型；和这里不一致时再做一次切换")
    assert payload["engine"]["ack_status"] is None and payload["engine"]["command_op_id"] == "sw-1"
    state = world.modelstate.current()
    assert state.active_model is Model.M1 and state.op_locks == frozenset() and state.gate is Gate.STOPPED
    assert world.command_names() == ["000001-sw-1.json"]
    await world.close()


async def test_switch_with_an_outcome_unknown_ack_is_unknown_too(world):
    await world.begin()
    world.start_fake({"switch_model": {"status": "failed", "reason": "internal_error"}})

    record, payload = await confirm_switch(world)

    assert record.status is OperationStatus.UNKNOWN and payload["status"] == "unknown"
    assert payload["reason"].startswith("引擎执行时中断或出错，结果未知：internal_error")
    assert "引擎的模型可能已经变了" in payload["reason"]
    assert world.modelstate.current().active_model is Model.M1 and world.locks() == frozenset()
    await world.close()


async def test_keep_switch_answers_running_first_when_the_ack_is_late(slow):
    world = slow
    await world.begin(gate=Gate.RUNNING)
    world.start_fake({"switch_model": {"delay_s": 0.5}})              # 引擎正在跑一轮：指令留到下一次轮询

    record, payload = await confirm_switch(world)

    assert record.status is OperationStatus.RUNNING
    assert set(payload) == {"status", "active_model", "gate", "detail"}
    assert payload["status"] == "running" and payload["active_model"] == "m1"
    assert payload["gate"] in ("running", "stopped")                  # 写现值：后台任务可能还没走到关闸
    assert payload["detail"] == "切换进行中：正在等引擎回执，或正在等一键全平结束"
    assert world.modelstate.current().active_model is Model.M1        # 回执没到：生效模型还是旧的
    again, replayed = await world.switch.confirm(world.session(), op_id="sw-1", model_version=1, mode="keep")
    assert again.status is OperationStatus.RUNNING and replayed["status"] == "running"

    final = await world.finished("sw-1")                              # 后台完成后生效模型才变
    assert final.status is OperationStatus.SUCCEEDED and final.result["active_model"] == "m2"
    state = world.modelstate.current()
    assert state.active_model is Model.M2 and state.gate is Gate.STOPPED and state.op_locks == frozenset()
    assert world.progress("sw-1") == ["running", "succeeded"] and len(world.sent()) == 1
    await world.close()


async def test_a_switch_cancelled_while_waiting_for_the_ack_stays_running(slow):
    world = slow
    await world.begin()
    world.start_fake({"switch_model": {"silent": True}})
    world.deps.wait_s = 30.0

    record, payload = await confirm_switch(world)
    assert payload["status"] == "running"
    await command_written(world)

    await world.tasks.stop()                                          # 内核关停

    record = await world.op("sw-1")
    assert record.status is OperationStatus.RUNNING and record.result is None
    assert world.progress("sw-1") == ["running"]
    state = world.modelstate.current()
    assert state.active_model is Model.M1 and OpLock.SWITCHING in state.op_locks   # 锁留着，下次启动时清掉
    await world.close()


async def test_an_internal_error_after_the_switch_command_was_written_is_unknown_and_releases_the_locks(world):
    await world.begin()
    world.start_fake({"switch_model": {"silent": True}})

    async def broken_wait(*args, **kwargs):
        raise RuntimeError("坏了")

    world.commands.wait_ack = broken_wait

    record, payload = await confirm_switch(world)

    assert record.status is OperationStatus.UNKNOWN and payload["status"] == "unknown"   # R28：不是 failed
    assert payload["active_model"] == "m1" and payload["gate"] == "stopped"
    assert "引擎的模型可能已经变了" in payload["reason"]
    assert payload["engine"]["message"] == AFTER_WRITE_ERROR and payload["engine"]["command_op_id"] == "sw-1"
    state = world.modelstate.current()
    assert state.active_model is Model.M1 and state.op_locks == frozenset() and state.gate is Gate.STOPPED
    assert world.command_names() == ["000001-sw-1.json"]
    await world.close()


# ====================================================================== 切换：没拿到「切换中」锁的任务不放别人的锁（R27）


def hold_link(world, *, second_raises: bool = False) -> list[asyncio.Event]:
    """后台任务第一步是看引擎链路：让头两个来的各等自己的放行（之后再来的照常读）。

    两个确认因此都能在对方拿到「切换中」锁之前通过准入，再由测试决定谁先往下走。"""
    gates = [asyncio.Event(), asyncio.Event()]
    arrived: list[asyncio.Event] = []
    link = world.facade.link

    async def held():
        if len(arrived) >= len(gates):
            return await link()
        gate = gates[len(arrived)]
        arrived.append(gate)
        await gate.wait()
        if second_raises and gate is gates[1]:
            raise RuntimeError("读不了")
        return await link()

    world.facade.link = held
    return gates


async def two_confirms(world, gates: list[asyncio.Event]) -> None:
    """同一个会话、同一次预览，换一个操作号确认两次；放第一个往下走，直到它拿着锁在等回执。"""
    previewed = await preview_switch(world)
    for op_id in ("sw-1", "sw-2"):
        record, payload = await world.switch.confirm(world.session(), op_id=op_id, mode="keep",
                                                     model_version=previewed["model_version"])
        assert record.status is OperationStatus.RUNNING and payload["status"] == "running"   # 两个都过了准入
    gates[0].set()
    await command_written(world)
    assert OpLock.SWITCHING in world.locks() and world.command_names() == ["000001-sw-1.json"]


@pytest.mark.parametrize("how", ["stale_version", "lock_conflict", "link_lost", "internal_error"])
async def test_a_second_confirm_that_loses_the_race_does_not_release_the_first_ones_lock(slow, how):
    world = slow
    await world.begin(gate=Gate.RUNNING)
    world.config["switch_preview_ttl_s"] = 600
    world.start_fake({"switch_model": {"silent": True}})
    world.deps.wait_s = 30.0
    if how == "lock_conflict":                                        # 不带版本取锁（先平后切走这条路）：撞的是锁本身
        acquire = world.modelstate.acquire_op_lock

        async def unversioned(lock, **kwargs):
            kwargs["expected_version"] = None
            return await acquire(lock, **kwargs)

        world.modelstate.acquire_op_lock = unversioned
    gates = hold_link(world, second_raises=how == "internal_error")
    await two_confirms(world, gates)
    version_held = version(world)
    if how == "link_lost":
        world.lose_engine(61_000)

    gates[1].set()                                                    # 第二个往下走：拿不到锁（或根本没走到拿锁）
    loser = await world.finished("sw-2")

    assert loser.status is OperationStatus.FAILED and loser.result["status"] == "failed"
    assert loser.result["active_model"] == "m1" and loser.result["gate"] == "stopped"    # 闸是第一个切换关的
    reason = loser.result["reason"]
    if how == "stale_version":
        assert reason.startswith("模型状态版本已过期") and reason.endswith("另一个切换操作正在进行，这次确认没有执行")
    elif how == "lock_conflict":
        assert reason == "切换中已经在进行，不能重复获取；另一个切换操作正在进行，这次确认没有执行"
    elif how == "link_lost":
        assert reason.startswith("引擎不可达（") and reason.endswith("另一个切换操作正在进行，这次确认没有执行")
    else:
        assert reason == "内部错误（RuntimeError），详情见内核日志"
    state = world.modelstate.current()
    assert OpLock.SWITCHING in state.op_locks                         # 第一个任务的锁还在
    assert state.version == version_held                              # 输的那个没有动过模型状态
    assert (await world.op("sw-1")).status is OperationStatus.RUNNING
    assert world.command_names() == ["000001-sw-1.json"]              # 输的那个没有写指令

    world.fake.script["switch_model"] = {}                            # 引擎回执：第一个切换照常做完
    if how == "link_lost":
        world.fake.script["switch_model"] = {"status": "refused", "reason": "model_not_supported"}
    winner = await world.finished("sw-1")
    if how == "link_lost":                                            # 指令已过期与否不是这里要看的：只看锁由它自己放掉
        assert winner.status is not OperationStatus.RUNNING
    else:
        assert winner.status is OperationStatus.SUCCEEDED
        assert world.modelstate.current().active_model is Model.M2
    assert world.locks() == frozenset()
    await world.close()


async def test_a_stale_version_without_another_switch_still_drops_the_preview_and_stops(slow):
    world = slow
    await world.begin(gate=Gate.RUNNING)
    world.start_fake()
    gates = hold_link(world)
    previewed = await preview_switch(world)
    record, _ = await world.switch.confirm(world.session(), op_id="sw-1", mode="keep",
                                           model_version=previewed["model_version"])
    assert record.status is OperationStatus.RUNNING
    await world.modelstate.set_gate(Gate.STOPPED, reason="测试：确认之后、拿锁之前状态变了")
    await world.modelstate.set_gate(Gate.RUNNING, reason="测试：又开了")

    gates[0].set()
    final = await world.finished("sw-1")

    assert final.status is OperationStatus.FAILED
    assert final.result["status"] == "failed" and final.result["gate"] == "stopped"
    assert final.result["reason"].startswith("模型状态版本已过期")
    assert final.result["reason"].endswith("，留在旧模型的已停止")
    state = world.modelstate.current()                                # 没有别的切换在进行：和以前一样，预览作废、闸停下
    assert state.op_locks == frozenset() and state.gate is Gate.STOPPED and state.active_model is Model.M1
    assert world.command_names() == []
    await world.close()


async def test_a_switch_that_took_the_lock_releases_it_on_an_internal_error(world):
    await world.begin(gate=Gate.RUNNING)
    world.start_fake()
    previewed = await preview_switch(world)
    asked = lock_spy(world)

    async def broken_write() -> bool:
        raise RuntimeError("坏了")

    world.writer.write_now = broken_write

    record, payload = await world.switch.confirm(world.session(), op_id="sw-1", mode="keep",
                                                 model_version=previewed["model_version"])

    assert asked == [OpLock.SWITCHING]                                # 拿到过锁
    assert record.status is OperationStatus.FAILED and payload["reason"] == "内部错误（RuntimeError），详情见内核日志"
    assert world.locks() == frozenset()                               # 自己拿的锁自己放
    assert world.command_names() == []
    await world.close()


# ====================================================================== 切换：先平后切


async def test_close_all_first_closes_then_switches_and_the_child_op_id_is_hashed(world):
    await world.begin(gate=Gate.RUNNING)
    eul = world.position("EUL/USDT", "long")
    world.start_fake({"close_all": {"per_position": [
        entry("closed", "EULUSDT", "long", order_id="8", remaining=0.0),
        entry("skipped", "DOGEUSDT", "long", reason="no_engine_record", remaining=100.0)]}})   # skipped 不妨碍继续

    record, payload = await confirm_switch(world, mode="close_all_first")

    assert record.status is OperationStatus.RUNNING and payload["status"] == "running"       # 立刻答进行中
    assert payload["detail"] == "切换进行中：正在等引擎回执，或正在等一键全平结束"
    await world.switch.wait("sw-1")

    inner = await world.op("sw-1:ca")
    assert inner.op_type is OperationType.CLOSE_ALL and inner.status is OperationStatus.SUCCEEDED
    assert inner.params == {"scope": "all_managed", "parent_op_id": "sw-1"}
    parent = await world.op("sw-1")
    assert parent.status is OperationStatus.SUCCEEDED
    assert parent.result["active_model"] == "m2" and parent.result["status"] == "succeeded"
    assert parent.result["detail"].startswith("生效模型已由 m1 切换为 m2（先全部平仓再切换）")
    assert parent.per_position == inner.per_position
    assert [row["position_id"] for row in parent.per_position] == [eul, None]
    state = world.modelstate.current()
    assert state.active_model is Model.M2 and state.gate is Gate.STOPPED and state.op_locks == frozenset()

    sent = world.sent()
    assert [(command["kind"], command["op_id"]) for command in sent] == [
        ("close_all", cid("sw-1:ca")), ("switch_model", "sw-1")]
    assert sent[0]["op_id"].startswith("x-") and ":" not in sent[0]["op_id"]      # 带冒号的子操作号换成 x-…
    assert inner.result["command_op_id"] == sent[0]["op_id"]
    assert world.command_names() == [f"000001-{sent[0]['op_id']}.json", "000002-sw-1.json"]
    await world.close()


async def test_close_all_first_does_not_switch_when_the_close_all_is_not_complete(world):
    await world.begin()
    world.position("EUL/USDT", "long")
    world.start_fake({"close_all": {"status": "failed", "reason": "no_position_closed", "per_position": [
        entry("failed", "EULUSDT", "long", reason="exchange_unreachable")]}})

    await confirm_switch(world, mode="close_all_first")
    await world.switch.wait("sw-1")

    parent = await world.op("sw-1")
    assert parent.status is OperationStatus.FAILED
    assert parent.result["reason"] == "一键全平没有全部完成（EULUSDT LONG：failed），留在旧模型的已停止"
    assert world.modelstate.current().active_model is Model.M1 and world.locks() == frozenset()
    assert [command["kind"] for command in world.sent()] == ["close_all"]         # 没有发切换指令
    await world.close()


async def test_stopping_the_tasks_during_close_all_first_fails_the_parent_and_leaves_the_child_running(world):
    await world.begin(gate=Gate.RUNNING)
    world.position("EUL/USDT", "long")
    world.start_fake({"close_all": {"silent": True}})
    world.deps.wait_s = 30.0

    record, payload = await confirm_switch(world, mode="close_all_first")
    assert payload["status"] == "running"
    await command_written(world)                                      # 一键全平的指令已经写出，正在等回执

    await world.tasks.stop()                                          # 内核关停：内层的一键全平任务被取消
    await world.switch.wait("sw-1")

    parent, inner = await world.op("sw-1"), await world.op("sw-1:ca")
    assert parent.status is OperationStatus.FAILED                    # 切换确实没有做
    assert parent.result["status"] == "failed" and parent.result["active_model"] == "m1"
    assert parent.result["reason"] == "一键全平没有全部完成，留在旧模型的已停止"
    assert inner.status is OperationStatus.RUNNING and inner.result is None       # 下次启动按回执收尾
    assert world.modelstate.current().active_model is Model.M1        # 生效模型没变
    assert [command["kind"] for command in world.sent()] == ["close_all"]
    await world.close()


# ====================================================================== P4 K3：§4.3（含 §13 N3）、§4.6、§4.10


async def test_p4_close_all_command_is_written_within_two_limits_while_the_ledger_is_stuck(world, monkeypatch):
    """§4.3、§13 N3：读取器卡住、同时有并发的轮询时，一键全平的指令文件在 2 × 时限 + 0.5 秒之内写出
    （受理时读持仓一次、写指令前记链路一次，各最多等一个时限）；链路记 missing、原因是超时那一句；逐仓明细的编号可以是空。"""
    import threading

    from dmr_kernel.ops import common

    limit = 0.05
    monkeypatch.setattr(common, "ENGINE_LINK_NOTE_TIMEOUT_S", limit)
    await world.begin(gate=Gate.RUNNING)
    world.position("EUL/USDT", "long")
    world.start_fake({"close_all": {"per_position": [entry("closed", "EULUSDT", "long", order_id="5")]}})
    released = threading.Event()
    real_snapshot = world.reader.snapshot

    def stuck_snapshot():
        released.wait(60)
        return real_snapshot()

    world.reader.snapshot = stuck_snapshot
    world.clock.advance(2000)                                         # 缓存过期：轮询和受理时的读都要真的去读
    polls = [asyncio.ensure_future(world.facade.snapshot()) for _ in range(5)]
    await asyncio.sleep(0)
    loop = asyncio.get_running_loop()
    try:
        began = loop.time()
        record, is_new = await start_close_all(world)
        while not world.command_names() and loop.time() - began < 30:
            await asyncio.sleep(0.005)
        elapsed = loop.time() - began
        assert is_new and world.command_names() == ["000001-ca-1.json"]
        assert elapsed < 2 * limit + 0.5, elapsed
        assert not released.is_set()                                  # 读取器还卡着：指令没有等它
        final = await asyncio.wait_for(world.finished("ca-1"), timeout=50)
    finally:
        released.set()
    await asyncio.wait_for(asyncio.gather(*polls), timeout=50)
    assert final.status is OperationStatus.SUCCEEDED
    assert (final.result["engine_link"], final.result["engine_link_reason"]) == (
        "missing", "读链路状态超时（引擎账本被占用）")
    assert final.result["per_position"] == [{"position_id": None, "symbol": "EULUSDT", "side": "LONG",
                                             "result": "closed", "detail": "", "order_id": "5",
                                             "remaining_amount": None}]
    assert world.gate() is Gate.STOPPED and world.locks() == frozenset()
    await world.close()


async def test_p4_held_gives_an_empty_list_when_reading_the_positions_times_out(world, monkeypatch, caplog):
    """§13 N3：EngineCloseAll._held 的读最多等一个时限；超时记一条日志、给空表。"""
    from dmr_kernel.ops import common

    monkeypatch.setattr(common, "ENGINE_LINK_NOTE_TIMEOUT_S", 0.05)
    await world.begin()
    released = asyncio.Event()

    async def stuck_positions():
        await released.wait()
        return []

    world.facade.positions = stuck_positions
    with caplog.at_level("WARNING", logger="dmr_kernel.ops.close_all"):
        held = await asyncio.wait_for(world.close_all._held("ca-9"), timeout=50)
    released.set()
    assert held == []
    assert [item.getMessage() for item in caplog.records] == ["一键全平 ca-9：读引擎持仓超时，指令照发"]


@pytest.mark.parametrize("value", ["missing", "abc", 0, -5, float("inf"), float("nan"), True, None])
async def test_p4_close_all_still_sends_and_waits_120_seconds_when_the_timeout_setting_is_unusable(world, value):
    """§4.6：close_all_timeout_s 读不到（抛异常）、不是数、不大于 0 时，指令照发，按 120 秒等（指令 115 秒后过期）。"""
    await world.begin()
    if value == "missing":
        del world.config["close_all_timeout_s"]                       # config_get 抛 KeyError
    else:
        world.config["close_all_timeout_s"] = value
    world.start_fake()

    record, is_new = await start_close_all(world)
    final = await world.finished("ca-1")

    assert is_new and final.status is OperationStatus.SUCCEEDED
    assert [command["kind"] for command in world.sent()] == ["close_all"]
    assert world.sent()[0]["expires_ms"] == world.sent()[0]["created_ms"] + 115_000
    await world.close()


def test_p4_the_wait_helper_keeps_usable_values_and_the_sixty_second_floor(world):
    from decimal import Decimal

    from dmr_kernel.ops.close_all import _wait_s

    for value, expected in ((300, 300), (30, 60), (90.7, 90), (Decimal("200"), 200), ("90", 120),
                            (float("-inf"), 120)):
        world.config["close_all_timeout_s"] = value
        assert _wait_s(world.deps) == expected, value


async def test_p4_an_internal_error_after_the_close_all_command_was_written_is_not_a_timeout(world):
    """§4.10：写出指令之后出内部错误：结果未知，但 timed_out 为假（不是等到时限没有回执）。"""
    await world.begin(gate=Gate.RUNNING)

    async def broken_wait(*args, **kwargs):
        raise RuntimeError("坏了")

    world.commands.wait_ack = broken_wait
    await start_close_all(world)
    final = await world.finished("ca-1")

    assert final.status is OperationStatus.UNKNOWN and final.result["message"] == AFTER_WRITE_ERROR
    assert final.result["timed_out"] is False
    assert set(final.result) == CLOSE_ALL_KEYS


async def test_p4_an_internal_error_after_the_switch_command_was_written_does_not_say_no_ack(world):
    """§4.10：切换写出指令之后出内部错误：原因照实说出错，不说「没有收到引擎回执」。"""
    from dmr_kernel.ops.switch import ENGINE_MODEL_HINT

    await world.begin()
    world.start_fake({"switch_model": {"silent": True}})

    async def broken_wait(*args, **kwargs):
        raise RuntimeError("坏了")

    world.commands.wait_ack = broken_wait
    record, payload = await confirm_switch(world)

    assert record.status is OperationStatus.UNKNOWN and payload["status"] == "unknown"
    assert payload["reason"] == f"{AFTER_WRITE_ERROR}。引擎的模型可能已经变了：{ENGINE_MODEL_HINT}"
    assert "没有收到引擎回执" not in payload["reason"]
    await world.close()


async def test_p4_a_switch_that_times_out_still_says_no_ack(world):
    from dmr_kernel.ops.switch import ENGINE_MODEL_HINT

    await world.begin()
    world.start_fake({"switch_model": {"silent": True}})
    world.deps.wait_s = 0.2

    record, payload = await confirm_switch(world)

    assert record.status is OperationStatus.UNKNOWN
    assert payload["reason"] == f"没有收到引擎回执，引擎的模型可能已经变了。{ENGINE_MODEL_HINT}"
    await world.close()

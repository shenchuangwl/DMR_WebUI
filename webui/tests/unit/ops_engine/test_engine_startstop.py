"""引擎模式的启动和停止（``ops.startstop`` 的 ``_start_engine``、``_stop_engine``）。

启动：六项自检取自引擎，一项不过就 409 带 ``checks``、闸不开；全过才开闸，开闸之前先把自检时看到的引擎启动编号交给监视，
开闸之后立即重写设置文件，写不进去就把闸退回。停止：关闸、重写设置文件，不产生指令，不看引擎链路。

用真的账本、模型状态、操作登记、写入器和监视；引擎一侧是建在 ``tmp_path`` 里的假账本和假引擎。
"""
from __future__ import annotations

import pytest

from dmr_kernel.core.modelstate import StaleVersion
from dmr_kernel.core.types import Gate, Model, OperationStatus, OperationType, OpLock
from dmr_kernel.ops.common import OpRejected
from engine_ops_kit import NOW, cid, engine_world, fail_writes
from tests.unit.bridge.bridge_kit import make_engine

CHECK_NAMES = ["engine_ledger", "engine_heartbeat", "engine_selfcheck", "engine_model", "engine_armed", "bridge_write"]


@pytest.fixture
def world(tmp_path):
    with engine_world(tmp_path) as built:
        yield built


def version(world) -> int:
    return world.modelstate.current().version


def failed_names(checks: list[dict]) -> list[str]:
    return [check["name"] for check in checks if not check["ok"]]


async def start(world, op_id: str = "start-1", **kwargs):
    kwargs.setdefault("model_version", version(world))
    return await world.startstop.start(kwargs.pop("caller", world.cli()), op_id=op_id, **kwargs)


async def stop(world, op_id: str = "stop-1", **kwargs):
    kwargs.setdefault("model_version", version(world))
    return await world.startstop.stop(kwargs.pop("caller", world.cli()), op_id=op_id, **kwargs)


# ====================================================================== 启动：自检


async def test_start_opens_the_gate_and_rewrites_settings_when_all_checks_pass(world):
    await world.begin()
    assert world.settings()["gate"] == "stopped"

    response = await start(world)

    assert response["op_id"] == "start-1" and response["status"] == "succeeded"
    result = response["result"]
    assert set(result) == {"gate", "model", "checks", "settings_version", "engine_mode"}
    assert result["gate"] == "running" and result["model"] == "m1" and result["engine_mode"] == "dry"
    assert [check["name"] for check in result["checks"]] == CHECK_NAMES
    assert all(check["ok"] for check in result["checks"])
    assert world.gate() is Gate.RUNNING
    settings = world.settings()
    assert settings["gate"] == "running" and settings["settings_version"] == result["settings_version"]
    assert world.command_names() == []                      # 启动不写指令
    record = await world.op("start-1")
    assert record.op_type is OperationType.START and record.status is OperationStatus.SUCCEEDED
    assert record.scope == "m1" and record.params == {"model": "m1"}


@pytest.mark.parametrize("broken, expected", [
    ("armed", "engine_armed"),
    ("selfcheck", "engine_selfcheck"),
    ("model", "engine_model"),
    ("heartbeat", "engine_heartbeat"),
    ("ledger", "engine_ledger"),
])
async def test_start_is_refused_with_checks_and_the_gate_stays_closed(world, broken, expected):
    await world.begin()
    if broken == "armed":
        world.engine_ledger.set_state("gate_armed", "0")
    elif broken == "selfcheck":
        world.engine_ledger.set_state("selfcheck", '{"hedge_mode": {"ok": false, "detail": "单向持仓"}}')
    elif broken == "model":
        world.engine_ledger.set_state("model", "m2")
    elif broken == "heartbeat":
        world.lose_engine()
        await world.writer.write_now()                      # 设置文件是新的：只有心跳这一项不过
    else:
        world.hide_ledger()

    with pytest.raises(OpRejected) as caught:
        await start(world)

    rejected = caught.value
    assert rejected.status == 409 and rejected.code == "not_allowed"
    assert rejected.message.startswith("启动自检未通过：")
    checks = rejected.body()["checks"]
    assert {check["name"] for check in checks} == set(CHECK_NAMES)
    assert expected in failed_names(checks)
    if broken != "ledger":
        assert failed_names(checks) == [expected]
    assert world.gate() is Gate.STOPPED and world.settings()["gate"] == "stopped"
    record = await world.op("start-1")                      # 自检不过的启动留有记录：被拒绝，带全部自检结果
    assert record.status is OperationStatus.REJECTED and record.result == {"checks": checks}


async def test_start_is_refused_when_settings_contain_an_invalid_value(world):
    await world.begin()
    world.config["trade_notional_usdt"] = 150               # 不在 6 到 100 之间：文件照写，但 settings_ok 为假
    await world.writer.write_now()

    with pytest.raises(OpRejected) as caught:
        await start(world)

    checks = caught.value.body()["checks"]
    assert failed_names(checks) == ["bridge_write"]
    assert world.gate() is Gate.STOPPED and world.settings()["gate"] == "stopped"


async def test_start_is_refused_when_the_settings_file_is_stale(world):
    await world.begin()
    world.clock.advance(31_000)
    world.engine_ledger.heartbeat(world.clock.now_ms())     # 引擎还在；只是内核已经 31 秒没有重写设置

    with pytest.raises(OpRejected) as caught:
        await start(world)

    assert failed_names(caught.value.body()["checks"]) == ["bridge_write"]
    assert world.gate() is Gate.STOPPED


async def test_requests_refused_before_registration_do_not_take_the_op_id(world):
    await world.begin(gate=Gate.RUNNING)

    with pytest.raises(OpRejected) as running:              # 已在运行中：允许表拒绝
        await start(world)
    assert running.value.code == "not_allowed" and "已在运行中" in running.value.message
    assert await world.op("start-1") is None

    with pytest.raises(OpRejected) as stale:                # 版本不对
        await stop(world, model_version=version(world) + 5)
    assert stale.value.code == "stale_version"
    assert await world.op("stop-1") is None
    assert world.gate() is Gate.RUNNING


async def test_start_asks_for_the_password_only_when_the_engine_is_live(tmp_path):
    with engine_world(tmp_path) as world:
        await world.begin()
        stale_session = world.session(checked=False)

        dry = await start(world, "start-dry", caller=stale_session)        # 演练模式：不要口令
        assert dry["status"] == "succeeded"

    with engine_world(tmp_path / "live") as world:
        world.engine_ledger.close()
        world.engine_ledger = make_engine(world.bridge_dir, mode="live", heartbeat_ms=NOW)   # 指向文件改指真实账本
        await world.begin()
        stale_session = world.session(checked=False)

        with pytest.raises(OpRejected) as caught:                           # 真实模式：要重新输入口令
            await start(world, "start-live", caller=stale_session)
        assert caught.value.status == 403 and caught.value.code == "reauth_required"
        assert await world.op("start-live") is None and world.gate() is Gate.STOPPED

        seen: list[str] = []

        async def verify(password: str) -> None:
            seen.append(password)

        live = await start(world, "start-live", caller=stale_session, password="pw", verify=verify)
        assert live["status"] == "succeeded" and live["result"]["engine_mode"] == "live" and seen == ["pw"]


# ====================================================================== 启动：监视的基线（note_boot）


async def test_start_hands_the_boot_id_seen_by_the_checks_to_the_watch(world):
    await world.begin()
    assert world.watch.known_boot_id == "boot-a"
    world.restart_engine("boot-b")                          # 引擎重启并已解锁；监视还没来得及做下一次检查
    assert world.watch.known_boot_id == "boot-a"

    response = await start(world)

    assert response["status"] == "succeeded"
    assert world.watch.known_boot_id == "boot-b"            # 基线就是自检时看到的那个引擎进程
    assert world.settings()["gate"] == "running"            # 写入器没有因为「启动编号变了」把这一次写成 stopped
    await world.watch.tick()                                # 监视的下一次检查不会把刚开的闸关掉
    assert world.gate() is Gate.RUNNING and world.alerts("engine_restarted") == []

    world.restart_engine("boot-c", gate_armed="0")          # 之后引擎再重启：监视照常关闸
    await world.watch.tick()
    assert world.gate() is Gate.STOPPED and world.settings()["gate"] == "stopped"


async def test_note_boot_comes_before_set_gate(world):
    await world.begin()
    order: list[str] = []
    note_boot, set_gate = world.watch.note_boot, world.modelstate.set_gate

    def spy_note_boot(boot_id: str) -> None:
        order.append(f"note_boot:{boot_id}")
        note_boot(boot_id)

    async def spy_set_gate(gate, **kwargs):
        order.append(f"set_gate:{Gate(gate).value}")
        return await set_gate(gate, **kwargs)

    world.watch.note_boot = spy_note_boot
    world.modelstate.set_gate = spy_set_gate

    await start(world)

    assert order == ["note_boot:boot-a", "set_gate:running"]


async def test_baseline_stays_at_the_checked_boot_id_when_opening_the_gate_hits_a_stale_version(world):
    await world.begin()
    world.restart_engine("boot-b")
    set_gate = world.modelstate.set_gate

    async def stale_set_gate(gate, **kwargs):
        if Gate(gate) is Gate.RUNNING:
            raise StaleVersion(kwargs.get("expected_version") or 0, 99)
        return await set_gate(gate, **kwargs)

    world.modelstate.set_gate = stale_set_gate

    with pytest.raises(OpRejected) as caught:
        await start(world)

    assert caught.value.status == 409 and caught.value.code == "stale_version"
    assert world.watch.known_boot_id == "boot-b"            # 交出去的基线不退回：它就是当前这个引擎进程的编号
    assert world.gate() is Gate.STOPPED
    record = await world.op("start-1")
    assert record.status is OperationStatus.REJECTED and "版本" in record.result["message"]


# ====================================================================== 启动：设置文件写不进去


async def test_start_is_withdrawn_when_the_settings_file_cannot_be_written(world, monkeypatch):
    await world.begin()
    fail_writes(monkeypatch, settings=True)

    response = await start(world)

    assert response["status"] == "failed"
    result = response["result"]
    assert result["gate"] == "stopped" and result["message"] == "设置文件写不进去，开仓闸已退回已停止"
    assert [check["name"] for check in result["checks"]] == CHECK_NAMES
    assert world.gate() is Gate.STOPPED                     # 闸退回
    assert world.settings()["gate"] == "stopped"            # 文件里还是上一次写成的 stopped
    reasons = await world.reasons("model_state.gate")
    assert any("启动（操作 start-1" in reason for reason in reasons)
    assert reasons[-1] == "设置文件写不进去，启动撤回"


# ====================================================================== 启动：落盘的设置不是「合格且运行中」（R25）


def after_opening_the_gate(world, change) -> None:
    """自检通过、闸刚打开之后（重写设置文件之前）出一件事。"""
    set_gate = world.modelstate.set_gate

    async def set_gate_then_change(gate, **kwargs):
        snapshot = await set_gate(gate, **kwargs)
        if Gate(gate) is Gate.RUNNING:
            change()
        return snapshot

    world.modelstate.set_gate = set_gate_then_change


async def test_start_is_withdrawn_when_the_engine_restarts_between_the_checks_and_the_write(world):
    await world.begin()
    after_opening_the_gate(world, lambda: world.restart_engine("boot-b"))

    response = await start(world)
    if world.watch._scheduled is not None:                  # 写入器发现启动编号变了时安排的那一次监视检查
        await world.watch._scheduled

    assert response["status"] == "failed"                   # 这一次落盘被强制写成 stopped：不算启动成功
    result = response["result"]
    assert set(result) == {"gate", "checks", "message"}
    assert result["gate"] == "stopped"
    assert result["message"] == "写给引擎的设置没有按运行中落盘（引擎重启了，等监视处理），开仓闸已退回已停止"
    assert [check["name"] for check in result["checks"]] == CHECK_NAMES and all(c["ok"] for c in result["checks"])
    assert world.gate() is Gate.STOPPED and world.settings()["gate"] == "stopped"
    record = await world.op("start-1")
    assert record.status is OperationStatus.FAILED and record.result["gate"] == "stopped"
    assert world.command_names() == []


async def test_start_is_withdrawn_when_a_setting_turns_invalid_between_the_checks_and_the_write(world):
    await world.begin()
    after_opening_the_gate(world, lambda: world.config.__setitem__("trade_notional_usdt", 150))

    response = await start(world)

    assert response["status"] == "failed"
    result = response["result"]
    assert set(result) == {"gate", "checks", "message"} and result["gate"] == "stopped"
    assert result["message"].startswith("写给引擎的设置没有按运行中落盘（")
    assert result["message"].endswith("），开仓闸已退回已停止")
    assert world.writer.status["settings_problem"] in result["message"]      # 原文照搬
    assert world.gate() is Gate.STOPPED and world.settings()["gate"] == "stopped"
    assert (await world.op("start-1")).status is OperationStatus.FAILED
    reasons = await world.reasons("model_state.gate")
    assert any("启动（操作 start-1" in reason for reason in reasons)
    assert reasons[-1] == "写给引擎的设置不是运行中，启动撤回"


async def test_the_withdrawn_start_writes_stopped_once_more_and_does_not_raise_when_that_write_fails(world,
                                                                                                     monkeypatch):
    await world.begin()
    writes: list[bool] = []
    write_now = world.writer.write_now

    async def counting_write() -> bool:
        if len(writes) == 1:                                # 退回之后的那一遍：写不进去
            fail_writes(monkeypatch, settings=True)
        wrote = await write_now()
        writes.append(wrote)
        return wrote

    world.writer.write_now = counting_write
    after_opening_the_gate(world, lambda: world.config.__setitem__("trade_notional_usdt", 150))

    response = await start(world)

    assert writes == [True, False]                          # 开闸后一遍、退回后再一遍；第二遍没写成也不抛
    assert response["status"] == "failed" and response["result"]["gate"] == "stopped"
    assert world.gate() is Gate.STOPPED


async def test_an_internal_error_after_opening_the_gate_closes_it_again(world):
    await world.begin()

    async def broken_write() -> bool:
        raise RuntimeError("坏了")

    world.writer.write_now = broken_write

    with pytest.raises(RuntimeError):
        await start(world)

    assert world.gate() is Gate.STOPPED                     # 不留下「操作失败而闸开着」
    record = await world.op("start-1")
    assert record.status is OperationStatus.FAILED and "RuntimeError" in record.result["message"]
    assert (await world.reasons("model_state.gate"))[-1] == "启动出错，开仓闸退回已停止"


# ====================================================================== 停止


async def test_stop_closes_the_gate_rewrites_settings_and_writes_no_command(world):
    await world.begin(gate=Gate.RUNNING)
    world.position("EUL/USDT", "long")
    world.position("TIA/USDT", "short")
    assert world.settings()["gate"] == "running"

    response = await stop(world)

    assert response["status"] == "succeeded"
    assert response["result"] == {"gate": "stopped", "cancelled_open_orders": 0, "managed_remaining": 2,
                                  "settings_written": True}
    assert world.gate() is Gate.STOPPED and world.settings()["gate"] == "stopped"
    assert world.command_names() == []                      # 停止不产生指令
    record = await world.op("stop-1")
    assert record.op_type is OperationType.STOP and record.params == {"close_all": False}


@pytest.mark.parametrize("trouble", ["lost", "missing"])
async def test_stop_succeeds_while_the_engine_is_lost_or_its_ledger_is_unreadable(world, trouble):
    await world.begin(gate=Gate.RUNNING)
    world.position("EUL/USDT", "long")
    if trouble == "lost":
        world.lose_engine()
    else:
        world.hide_ledger()
    assert (await world.facade.link())[0] == trouble

    response = await stop(world)

    assert response["status"] == "succeeded"
    assert response["result"]["gate"] == "stopped" and response["result"]["settings_written"] is True
    assert response["result"]["managed_remaining"] == (1 if trouble == "lost" else None)
    assert world.gate() is Gate.STOPPED and world.settings()["gate"] == "stopped"
    assert world.command_names() == []


async def test_stop_still_writes_stopped_when_settings_contain_an_invalid_value(world):
    await world.begin(gate=Gate.RUNNING)
    world.config["max_symbols"] = 99

    response = await stop(world)

    assert response["status"] == "succeeded" and response["result"]["settings_written"] is True
    assert world.gate() is Gate.STOPPED and world.settings()["gate"] == "stopped"


async def test_stop_is_partial_when_the_settings_file_cannot_be_written(world, monkeypatch):
    await world.begin(gate=Gate.RUNNING)
    fail_writes(monkeypatch, settings=True)

    response = await stop(world)

    assert response["status"] == "partial"
    result = response["result"]
    assert result["gate"] == "stopped" and result["settings_written"] is False
    assert result["write_error"] == "开仓闸已关闭，但设置文件没有写成；引擎最迟 60 秒后会因设置过期停止新开仓"
    assert world.gate() is Gate.STOPPED                     # 闸是内核的状态：照样关了
    assert world.settings()["gate"] == "running"            # 文件没有更新，引擎靠它变旧来停


async def test_stop_and_close_all_hands_over_to_the_engine_close_all(world):
    await world.begin(gate=Gate.RUNNING)
    world.position("EUL/USDT", "long")
    fake = world.start_fake({"close_all": {"per_position": [
        {"symbol": "EULUSDT", "side": "long", "result": "closed", "order_id": "9", "reason": None,
         "remaining_amount": 0.0}]}})

    response = await stop(world, "stop-ca", close_all=True)

    assert response["status"] == "succeeded"
    assert response["result"]["close_all_op_id"] == "stop-ca:ca"
    assert (await world.op("stop-ca")).op_type is OperationType.STOP_AND_CLOSE_ALL
    inner = await world.finished("stop-ca:ca")
    assert inner.op_type is OperationType.CLOSE_ALL and inner.status is OperationStatus.SUCCEEDED
    assert inner.params == {"scope": "all_managed", "parent_op_id": "stop-ca"}
    sent = world.sent()
    assert [command["kind"] for command in sent] == ["close_all"]
    assert sent[0]["op_id"] == cid("stop-ca:ca") and sent[0]["op_id"].startswith("x-")   # 带冒号的子操作号换了写法
    assert inner.result["command_op_id"] == sent[0]["op_id"]
    assert fake.executed == [sent[0]["op_id"]]
    assert world.gate() is Gate.STOPPED and OpLock.BULK_CLOSING not in world.locks()
    await world.close()


# ====================================================================== 重复的操作号


async def test_a_repeated_op_id_returns_the_first_result_without_doing_it_again(world):
    await world.begin()

    first = await start(world, "same")
    assert first["status"] == "succeeded" and world.gate() is Gate.RUNNING
    again = await start(world, "same", model_version=1)     # 版本早就过期了：重复的操作号先于一切校验
    assert again == first
    assert len([reason for reason in await world.reasons("model_state.gate") if "启动（操作 same" in reason]) == 1

    stopped = await stop(world, "same-stop")
    assert stopped["status"] == "succeeded" and world.gate() is Gate.STOPPED
    await world.modelstate.set_gate(Gate.RUNNING, reason="测试：别处又开了闸")
    repeated = await stop(world, "same-stop", model_version=1)
    assert repeated == stopped
    assert world.gate() is Gate.RUNNING                     # 没有再停一次

    with pytest.raises(OpRejected) as caught:               # 同一个操作号不能换一种操作用
        await stop(world, "same")
    assert caught.value.status == 422 and caught.value.code == "invalid"


async def test_start_in_model_two_uses_the_plain_gate_switch(world):
    await world.begin(model=Model.M2)

    response = await start(world)

    assert response["status"] == "succeeded" and response["result"]["model"] == "m2"
    state = world.modelstate.current()
    assert state.gate is Gate.RUNNING and state.m2_started_ms is None      # 不记内核自己的接管服务用的启动时刻
    assert world.settings()["model"] == "m2" and world.settings()["gate"] == "running"


# ====================================================================== P4 K3：§4.9、§13.0 N8、§4.3


async def test_p4_start_is_withdrawn_when_the_gate_is_closed_between_opening_it_and_the_write(world):
    """§4.9：开闸之后、落盘之前闸被别人关掉（监视或另一个操作）：落盘的闸是已停止，settings_ok 却为真。启动不算成功。"""
    await world.begin()
    real_write = world.writer.write_now
    calls: list[int] = []

    async def close_then_write():
        calls.append(len(calls))
        if len(calls) == 1:                                     # 开闸之后的第一次落盘之前：监视把闸关了
            await world.modelstate.set_gate(Gate.STOPPED, reason="测试：监视关闸")
        return await real_write()

    world.writer.write_now = close_then_write

    response = await start(world)

    assert response["status"] == "failed"
    result = response["result"]
    assert set(result) == {"gate", "checks", "message"} and result["gate"] == "stopped"
    assert result["message"] == "开仓闸在写给引擎之前已被关闭（引擎监视或另一个操作），启动没有生效，请看告警后重试"
    assert all(check["ok"] for check in result["checks"])
    assert len(calls) == 2                                      # 撤回分支把已停止再写了一遍
    assert world.writer.status["settings_ok"] is True and world.writer.last_values.gate == "stopped"
    assert world.gate() is Gate.STOPPED and world.settings()["gate"] == "stopped"
    record = await world.op("start-1")
    assert record.status is OperationStatus.FAILED and record.result["message"] == result["message"]
    reasons = await world.reasons("model_state.gate")
    assert reasons[-2].startswith("启动（操作 start-1") and reasons[-1] == "测试：监视关闸"   # 闸已是已停止：撤回不再改一次


def engine_mode_reads(world, mode) -> None:
    """让「启动」现读到的引擎状态里的模式是 ``mode``（None = 没有写模式）。真的读取器只放过 dry / live
    （模式必须和指向文件一致），这里在门面上换掉那一份快照，用来钉住「不是演练就按真实模式」的判法。"""
    import dataclasses

    real = world.facade.start_checks

    async def tampered(model):
        checks, snap = await real(model)
        state = dict(snap.state)
        if mode is None:
            state.pop("mode", None)
        else:
            state["mode"] = mode
        return checks, dataclasses.replace(snap, state=state)

    world.facade.start_checks = tampered


@pytest.mark.parametrize("mode, refusal", [
    ("LIVE", "引擎的模式不是演练（LIVE），按真实模式处理：启动必须由项目总开发师登录后在网页上按，并输入口令；本机令牌不能代按"),
    (None, "引擎的模式不是演练（没有写模式），按真实模式处理：启动必须由项目总开发师登录后在网页上按，并输入口令；"
           "本机令牌不能代按"),
])
async def test_p4_a_mode_that_is_not_dry_counts_as_live_for_the_local_token_and_the_password(world, mode, refusal):
    """§13.0 N8：判「引擎是真实模式」按「不是演练」判（mode != "dry"）：LIVE 这类写法、模式缺失都按真实模式。"""
    await world.begin()
    engine_mode_reads(world, mode)

    with pytest.raises(OpRejected) as token:
        await start(world, "start-token")
    assert (token.value.status, token.value.code, token.value.message) == (403, "forbidden", refusal)
    assert await world.op("start-token") is None and world.gate() is Gate.STOPPED

    with pytest.raises(OpRejected) as no_password:
        await start(world, "start-stale", caller=world.session(checked=False))
    assert (no_password.value.status, no_password.value.code) == (403, "reauth_required")
    assert await world.op("start-stale") is None and world.gate() is Gate.STOPPED

    seen: list[str] = []

    async def verify(password: str) -> None:
        seen.append(password)

    response = await start(world, "start-pw", caller=world.session(checked=False), password="pw", verify=verify)
    assert seen == ["pw"] and response["status"] == "succeeded" and response["result"]["engine_mode"] == mode
    assert world.gate() is Gate.RUNNING


async def test_p4_a_dry_engine_still_starts_with_the_local_token_without_a_password(world):
    await world.begin()
    engine_mode_reads(world, "dry")
    response = await start(world)
    assert response["status"] == "succeeded" and response["result"]["engine_mode"] == "dry"


async def test_p4_stop_lands_stopped_before_a_stuck_ledger_read_is_released(world):
    """§4.3：引擎账本被占住、页面又在轮询时，「停止」的 settings.json 在读取器放开之前就已经是 stopped。"""
    import asyncio
    import threading

    await world.begin(gate=Gate.RUNNING)
    assert world.settings()["gate"] == "running"
    released = threading.Event()
    real_snapshot = world.reader.snapshot

    def stuck_snapshot():
        released.wait(60)
        return real_snapshot()

    world.reader.snapshot = stuck_snapshot
    world.clock.advance(2000)                                   # 缓存过期：轮询要真的去读
    polls = [asyncio.ensure_future(world.facade.snapshot()) for _ in range(5)]
    stopping = asyncio.ensure_future(stop(world))
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 30
        while world.settings()["gate"] != "stopped" and loop.time() < deadline:
            await asyncio.sleep(0.01)
        assert world.settings()["gate"] == "stopped" and world.gate() is Gate.STOPPED
        assert not released.is_set() and not stopping.done()   # 答复还在等「停止这一刻的持仓数」那一次现读
    finally:
        released.set()
    response = await asyncio.wait_for(stopping, timeout=50)
    await asyncio.wait_for(asyncio.gather(*polls), timeout=50)
    assert response["status"] == "succeeded" and response["result"]["settings_written"] is True
